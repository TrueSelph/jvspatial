"""Core scheduler service for jvspatial.

This module provides the main scheduler service that manages scheduled tasks
using the `schedule` package with a background thread execution model,
similar to the AgentPulse pattern.
"""

import asyncio
import inspect
import logging
import threading
import warnings
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

import schedule

from jvspatial.core.context import GraphContext
from jvspatial.core.entities import Walker
from jvspatial.runtime.serverless import is_serverless_mode

from . import decorators, middleware
from .models import (
    ExecutionRecord,
    ScheduledTask,
    SchedulerConfig,
    TaskExecutionRecord,
)

# Availability flag for the schedule package
SCHEDULE_AVAILABLE = True

# Keep the original module-level imports working with the shared registry.
clear_scheduled_registry = decorators.clear_scheduled_registry
get_default_scheduler = decorators.get_default_scheduler
set_default_scheduler = decorators.set_default_scheduler
is_scheduled = decorators.is_scheduled


class SchedulerService:
    """Main scheduler service managing scheduled tasks.

    This service follows the AgentPulse pattern with a background thread
    that continuously checks for and executes scheduled tasks using the
    `schedule` package.

    Features:
    - Background thread execution
    - Integration with GraphContext for database operations
    - Support for both sync and async functions
    - Walker execution support
    - Task timeout and error handling
    - Execution tracking and statistics
    """

    def __init__(
        self,
        config: Optional[SchedulerConfig] = None,
        graph_context: Optional[GraphContext] = None,
    ):
        """Initialize the scheduler service.

        Args:
            config: Scheduler configuration
            graph_context: GraphContext for database operations
        """
        self.config = config or SchedulerConfig()
        self.graph_context = graph_context
        self.logger = logging.getLogger(__name__)

        # Threading components (similar to AgentPulse)
        self._event: Optional[threading.Event] = None
        self._thread: Optional[threading.Thread] = None
        self._executor = ThreadPoolExecutor(
            max_workers=self.config.max_concurrent_tasks
        )
        self._server_loop: Optional[asyncio.AbstractEventLoop] = None

        # Task management
        self._tasks: Dict[str, ScheduledTask] = {}
        self._running_tasks: Dict[Future, str] = {}
        self._running_lock = threading.RLock()
        self._task_execution_count = 0

        # Schedule instance
        self._schedule = schedule.Scheduler()
        self._jobs: Dict[str, schedule.Job] = {}
        self._schedule_lock = threading.Lock()

        # Statistics
        self.start_time: Optional[datetime] = None
        self.total_executions = 0
        self.successful_executions = 0
        self.failed_executions = 0

    @property
    def is_running(self) -> bool:
        """Check if the scheduler is currently running."""
        return (
            self._thread is not None
            and self._thread.is_alive()
            and self._event is not None
            and not self._event.is_set()
        )

    def start(self, interval: Optional[float] = None) -> Optional[threading.Event]:
        """Start the scheduler in a background thread.

        Similar to AgentPulse.start() method.

        Args:
            interval: Time in seconds between each execution cycle

        Returns:
            threading.Event that can be set to stop the scheduler
        """
        if self.is_running:
            self.logger.info("Scheduler is already running")
            return self._event
        if is_serverless_mode():
            self.logger.warning(
                "SchedulerService.start() skipped in serverless mode: "
                "background scheduler thread model is not supported."
            )
            return None

        try:
            self._server_loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise RuntimeError("Scheduler must start on the server event loop") from exc

        if interval is None:
            interval = self.config.interval

        stop_event = threading.Event()
        self._event = stop_event
        self.start_time = datetime.now(timezone.utc)

        class SchedulerThread(threading.Thread):
            def __init__(self, scheduler_service: "SchedulerService"):
                super().__init__(daemon=True, name="jvspatial-scheduler")
                self.scheduler_service = scheduler_service

            def run(self) -> None:
                scheduler_service = self.scheduler_service
                while not stop_event.is_set():
                    try:
                        with scheduler_service._schedule_lock:
                            scheduler_service._schedule.run_pending()
                    except Exception:
                        scheduler_service.logger.exception("Error in scheduler thread")
                    stop_event.wait(interval or 1.0)

        self._thread = SchedulerThread(self)
        self._thread.start()

        self.logger.info(f"Scheduler started with {interval}s interval")
        return self._event

    def stop(self) -> None:
        """Stop the scheduler.

        Similar to AgentPulse.stop() method.
        """
        if self._event and not self._event.is_set():
            self.logger.info("Stopping scheduler...")
            self._event.set()

            if self._thread:
                self._thread.join(timeout=5.0)  # Wait up to 5 seconds

            # Cancel any running tasks
            with self._running_lock:
                for future in list(self._running_tasks):
                    future.cancel()

            self.logger.info("Scheduler stopped")

    async def register_task(self, task: ScheduledTask) -> None:
        """Register a scheduled task.

        Args:
            task: ScheduledTask object to register
        """
        self._register_task(task)

    def _register_task(self, task: ScheduledTask) -> None:
        with self._schedule_lock:
            job = self._create_schedule_job_from_task(task)
            if job is None:
                raise ValueError(
                    f"Invalid schedule for {task.task_id}: {task.schedule.schedule_spec}"
                )
            old_job = self._jobs.get(task.task_id)
            if old_job is not None:
                self._schedule.cancel_job(old_job)
            self._tasks[task.task_id] = task
            self._jobs[task.task_id] = job

    def unregister_task(self, task_id: str) -> bool:
        """Remove the task and its timer from this scheduler."""
        with self._schedule_lock:
            job = self._jobs.pop(task_id, None)
            if job is None:
                return False
            self._schedule.cancel_job(job)
            del self._tasks[task_id]
            return True

    def list_tasks(self) -> List[ScheduledTask]:
        """Get list of all registered tasks.

        Returns:
            List of ScheduledTask objects
        """
        return list(self._tasks.values())

    def get_task(self, task_id: str) -> Optional[ScheduledTask]:
        """Get a specific task by ID.

        Args:
            task_id: Task identifier

        Returns:
            ScheduledTask or None if not found
        """
        return self._tasks.get(task_id)

    def enable_task(self, task_id: str) -> bool:
        """Enable a scheduled task.

        Args:
            task_id: Task identifier

        Returns:
            True if task was enabled, False if not found
        """
        task = self._tasks.get(task_id)
        if task:
            task.enabled = True
            return True
        return False

    def disable_task(self, task_id: str) -> bool:
        """Disable a scheduled task.

        Args:
            task_id: Task identifier

        Returns:
            True if task was disabled, False if not found
        """
        task = self._tasks.get(task_id)
        if task:
            task.enabled = False
            return True
        return False

    def _create_schedule_job_from_task(
        self, task: ScheduledTask
    ) -> Optional[schedule.Job]:
        """Create a schedule job from a ScheduledTask object.

        Args:
            task: ScheduledTask to create job for

        Returns:
            Created schedule job or None if invalid
        """
        try:
            if task.task_type not in (
                "function",
                "async_function",
                "walker",
                "async_walker",
            ):
                self.logger.error(f"Unknown task type: {task.task_type}")
                return None

            # Create wrapper function that handles execution
            def task_wrapper():
                self._execute_task_from_object(task)

            # Set a unique name for the wrapper to help with job removal
            task_wrapper.__name__ = f"task_wrapper_{task.task_id}"

            # Parse the schedule specification
            job = self._parse_schedule_spec(task.schedule.schedule_spec, task_wrapper)

            return job

        except Exception as e:
            self.logger.error(f"Error creating schedule job for {task.task_id}: {e}")
            return None

    def _parse_schedule_spec(self, spec: str, func: Callable) -> Optional[schedule.Job]:
        """Parse schedule specification string into a schedule job.

        Supports formats like:
        - "every 10 seconds"
        - "every 5 minutes"
        - "every hour"
        - "every day"
        - "every day at 10:30"
        - "every monday"
        - "every wednesday at 13:15"
        - "every 5 to 10 minutes"

        Args:
            spec: Schedule specification string
            func: Function to schedule

        Returns:
            Schedule job or None if parsing failed
        """
        spec = spec.lower().strip()

        try:
            if spec.startswith("every "):
                spec = spec[6:]  # Remove "every "

                # Handle "X to Y minutes/seconds/hours" format
                if " to " in spec:
                    parts = spec.split(" to ")
                    if len(parts) == 2:
                        start_num = int(parts[0])
                        end_part = parts[1].split()
                        end_num = int(end_part[0])
                        unit = end_part[1] if len(end_part) > 1 else "minutes"

                        if unit.startswith("minute"):
                            return (
                                self._schedule.every(start_num)
                                .to(end_num)
                                .minutes.do(func)
                            )
                        elif unit.startswith("second"):
                            return (
                                self._schedule.every(start_num)
                                .to(end_num)
                                .seconds.do(func)
                            )
                        elif unit.startswith("hour"):
                            return (
                                self._schedule.every(start_num)
                                .to(end_num)
                                .hours.do(func)
                            )

                # Handle specific time formats
                if " at " in spec:
                    parts = spec.split(" at ", 1)
                    time_spec = parts[1]
                    day_spec = parts[0].strip()

                    if day_spec == "day":
                        return self._schedule.every().day.at(time_spec).do(func)
                    elif day_spec == "monday":
                        return self._schedule.every().monday.at(time_spec).do(func)
                    elif day_spec == "tuesday":
                        return self._schedule.every().tuesday.at(time_spec).do(func)
                    elif day_spec == "wednesday":
                        return self._schedule.every().wednesday.at(time_spec).do(func)
                    elif day_spec == "thursday":
                        return self._schedule.every().thursday.at(time_spec).do(func)
                    elif day_spec == "friday":
                        return self._schedule.every().friday.at(time_spec).do(func)
                    elif day_spec == "saturday":
                        return self._schedule.every().saturday.at(time_spec).do(func)
                    elif day_spec == "sunday":
                        return self._schedule.every().sunday.at(time_spec).do(func)

                # Handle numbered intervals
                parts = spec.split()
                if len(parts) >= 2 and parts[0].isdigit():
                    num = int(parts[0])
                    unit = parts[1]

                    if unit.startswith("second"):
                        return self._schedule.every(num).seconds.do(func)
                    elif unit.startswith("minute"):
                        return self._schedule.every(num).minutes.do(func)
                    elif unit.startswith("hour"):
                        return self._schedule.every(num).hours.do(func)
                    elif unit.startswith("day"):
                        return self._schedule.every(num).days.do(func)
                    elif unit.startswith("week"):
                        return self._schedule.every(num).weeks.do(func)

                # Handle simple units
                if spec == "second":
                    return self._schedule.every().second.do(func)
                elif spec == "minute":
                    return self._schedule.every().minute.do(func)
                elif spec == "hour":
                    return self._schedule.every().hour.do(func)
                elif spec == "day":
                    return self._schedule.every().day.do(func)
                elif spec == "week":
                    return self._schedule.every().week.do(func)
                elif spec == "monday":
                    return self._schedule.every().monday.do(func)
                elif spec == "tuesday":
                    return self._schedule.every().tuesday.do(func)
                elif spec == "wednesday":
                    return self._schedule.every().wednesday.do(func)
                elif spec == "thursday":
                    return self._schedule.every().thursday.do(func)
                elif spec == "friday":
                    return self._schedule.every().friday.do(func)
                elif spec == "saturday":
                    return self._schedule.every().saturday.do(func)
                elif spec == "sunday":
                    return self._schedule.every().sunday.do(func)

        except Exception as e:
            self.logger.error(f"Error parsing schedule spec '{spec}': {e}")

        return None

    def _execute_task_from_object(self, task: ScheduledTask) -> None:
        """Execute a scheduled task from ScheduledTask object.

        Args:
            task: ScheduledTask to execute
        """
        # Check if task is enabled
        if not task.enabled:
            return

        timeout = task.schedule.timeout_seconds or self.config.task_timeout
        try:
            with self._running_lock:
                active = sum(
                    value == task.task_id for value in self._running_tasks.values()
                )
                if active >= task.schedule.max_concurrent:
                    return
                future = self._executor.submit(
                    self._run_task_with_timeout,
                    task.function_ref or (lambda: None),
                    task.task_id,
                    timeout,
                )
                self._running_tasks[future] = task.task_id
                future.add_done_callback(self._discard_future)
        except RuntimeError as exc:
            self.logger.error("Failed to submit task %s: %s", task.task_id, exc)
            self._update_execution_stats(
                ExecutionRecord(
                    task_id=task.task_id,
                    success=False,
                    error_message=str(exc),
                    completed_at=datetime.now(timezone.utc),
                )
            )

    def _discard_future(self, future: Future) -> None:
        with self._running_lock:
            self._running_tasks.pop(future, None)

    def _run_task_with_timeout(
        self, func: Callable, task_id: str, timeout: int
    ) -> None:
        """Run a task with timeout handling.

        Args:
            func: Function to execute
            task_id: Task identifier
            timeout: Timeout in seconds
        """
        execution_record = TaskExecutionRecord(task_id=task_id)

        try:
            if inspect.iscoroutinefunction(func):
                # Handle async functions
                result = self._run_async_task(func, timeout)
            elif inspect.isclass(func) and issubclass(func, Walker):
                # Handle Walker classes
                result = self._run_walker_task(func, timeout)
            else:
                # Handle sync functions
                result = func()

            execution_record.success = True
            execution_record.result = {"status": "completed"}
            if result is not None:
                execution_record.result["return_value"] = result

            self.logger.info(f"Task {task_id} completed successfully")

        except FutureTimeoutError:
            execution_record.success = False
            execution_record.error_message = f"Task timed out after {timeout} seconds"
            self.logger.error(f"Task {task_id} timed out")

        except Exception as e:
            execution_record.success = False
            execution_record.error_message = str(e)
            self.logger.error(f"Task {task_id} failed: {e}")

        finally:
            execution_record.completed_at = datetime.now(timezone.utc)
            if execution_record.started_at and execution_record.completed_at:
                duration = execution_record.completed_at - execution_record.started_at
                execution_record.duration_seconds = duration.total_seconds()

            self._update_execution_stats(execution_record)

    def _run_async_task(self, func: Callable, timeout: int) -> Any:
        """Run an async function.

        Args:
            func: Async function to execute
            timeout: Timeout in seconds

        Returns:
            Function result
        """
        if self._server_loop is None or not self._server_loop.is_running():
            raise RuntimeError("Scheduler server event loop is unavailable")
        future = asyncio.run_coroutine_threadsafe(func(), self._server_loop)
        try:
            return future.result(timeout=timeout)
        except Exception:
            future.cancel()
            raise

    def _run_walker_task(self, walker_class: type, timeout: int) -> Any:
        """Run a Walker class.

        Args:
            walker_class: Walker class to execute
            timeout: Timeout in seconds

        Returns:
            Walker execution result
        """
        if self._server_loop is None or not self._server_loop.is_running():
            raise RuntimeError("Scheduler server event loop is unavailable")

        async def run_walker():
            if self.graph_context:
                async with self.graph_context:
                    walker = walker_class()
                    await walker.spawn()
                    return {"walker_report": await walker.get_report()}
            walker = walker_class()
            await walker.spawn()
            return {"walker_report": await walker.get_report()}

        future = asyncio.run_coroutine_threadsafe(run_walker(), self._server_loop)
        try:
            return future.result(timeout=timeout)
        except Exception:
            future.cancel()
            raise

    def _update_execution_stats(self, execution_record: TaskExecutionRecord) -> None:
        """Update execution statistics.

        Args:
            execution_record: Completed execution record
        """
        self.total_executions += 1
        if execution_record.success:
            self.successful_executions += 1
        else:
            self.failed_executions += 1

    def get_status(self) -> Dict[str, Any]:
        """Get current scheduler status and statistics.

        Returns:
            Status information dictionary
        """
        uptime_seconds: float = 0.0
        if self.start_time:
            uptime_seconds = (
                datetime.now(timezone.utc) - self.start_time
            ).total_seconds()

        return {
            "is_running": self.is_running,
            "start_time": self.start_time.isoformat() if self.start_time else None,
            "uptime_seconds": uptime_seconds,
            "registered_tasks": len(self._tasks),
            "enabled_tasks": len(
                [task for task in self._tasks.values() if task.enabled]
            ),
            "running_tasks": len(self._running_tasks),
            "total_executions": self.total_executions,
            "successful_executions": self.successful_executions,
            "failed_executions": self.failed_executions,
            "success_rate": (
                self.successful_executions / self.total_executions
                if self.total_executions > 0
                else 0.0
            ),
            "scheduled_jobs": len(self._schedule.jobs),
            "config": self.config.model_dump(),
        }

    def get_task_list(self) -> List[Dict[str, Any]]:
        """Get list of all registered tasks with their status.

        Returns:
            List of task information dictionaries
        """
        tasks = []
        for task_id, task in self._tasks.items():
            task_info = {
                "task_id": task_id,
                "enabled": task.enabled,
                "schedule_spec": task.schedule.schedule_spec,
                "function_name": getattr(
                    task.function_ref, "__name__", task.walker_name or "unknown"
                ),
                "is_running": task_id in self._running_tasks.copy().values(),
                "timeout": task.schedule.timeout_seconds or self.config.task_timeout,
                "timezone": "UTC",  # Default timezone from config
            }
            tasks.append(task_info)

        return tasks


# ============================================================================
# Decorator and Registry Functions
# ============================================================================


def on_schedule(
    schedule_spec: str, task_id: Optional[str] = None, description: Optional[str] = None
):
    """Register a definition using the legacy function-name ID default."""

    def decorator(func: Callable) -> Callable:
        task_id_final = task_id or func.__name__
        decorated = decorators.on_schedule(
            schedule_spec,
            task_id=task_id_final,
            timeout_seconds=30,
            description=description or f"Scheduled task: {func.__name__}",
        )(func)
        decorated._schedule_info = {  # type: ignore[attr-defined]
            "schedule": schedule_spec,
            "description": description,
            "task_id": task_id_final,
        }
        return decorated

    return decorator


def get_schedule_info(func: Callable) -> Optional[Dict[str, Any]]:
    """Return the scheduling metadata for either decorator import."""
    return getattr(func, "_schedule_info", None) or decorators.get_schedule_info(func)


def get_scheduled_tasks() -> Dict[str, Dict[str, Any]]:
    """Return the legacy flat representation of all shared definitions."""
    return {
        task_id: {
            "function": info["function"],
            "schedule": info["task"].schedule.schedule_spec,
            "description": info["task"].description,
            "task_id": task_id,
        }
        for task_id, info in decorators.get_scheduled_tasks().items()
    }


def register_scheduled_tasks(scheduler_service: SchedulerService) -> None:
    """Install timers using the synchronous compatibility interface."""
    warnings.warn(
        "Use await scheduler.decorators.register_scheduled_tasks(service)",
        DeprecationWarning,
        stacklevel=2,
    )
    for info in decorators.get_scheduled_tasks().values():
        scheduler_service._register_task(info["task"].model_copy(deep=True))


# ============================================================================
# Middleware and FastAPI Integration
# ============================================================================


SchedulerMiddleware = middleware.SchedulerMiddleware


class SchedulerLifecycleManager:
    """Lifecycle manager for scheduler integration."""

    def __init__(self, scheduler_service: SchedulerService):
        """Initialize lifecycle manager.

        Args:
            scheduler_service: SchedulerService instance
        """
        self.scheduler_service = scheduler_service
        self._is_started = False

    @property
    def is_started(self) -> bool:
        """Check if lifecycle manager is started."""
        return self._is_started

    async def start(self) -> None:
        """Start the scheduler lifecycle."""
        if not self._is_started:
            if is_serverless_mode():
                self.scheduler_service.logger.warning(
                    "Scheduler lifecycle start skipped in serverless mode."
                )
                return
            self.scheduler_service.start()
            self._is_started = True

    async def stop(self) -> None:
        """Stop the scheduler lifecycle."""
        if self._is_started:
            self.scheduler_service.stop()
            self._is_started = False


def add_scheduler_to_app(app, scheduler_service: SchedulerService) -> None:
    """Add scheduler to FastAPI app.

    Args:
        app: FastAPI app instance
        scheduler_service: SchedulerService instance
    """
    # Add middleware
    app.add_middleware(SchedulerMiddleware, scheduler_service=scheduler_service)

    if is_serverless_mode():
        scheduler_service.logger.warning(
            "add_scheduler_to_app: startup/shutdown scheduler hooks disabled in serverless mode."
        )
        return

    # Add startup/shutdown events
    @app.on_event("startup")
    async def startup_scheduler():
        scheduler_service.start()

    @app.on_event("shutdown")
    async def shutdown_scheduler():
        scheduler_service.stop()


# ============================================================================
# Error Handling for Missing Dependencies
# ============================================================================


def _missing_dependency_factory(class_name: str):
    """Factory for creating error classes when dependencies are missing."""

    class MissingDependencyError(ImportError):
        def __init__(self):
            super().__init__(
                f"{class_name} requires the schedule package. Install it with: pip install schedule"
            )

    # Return a class that raises ImportError when instantiated
    class ErrorClass:
        def __init__(self):
            raise MissingDependencyError()

    return ErrorClass
