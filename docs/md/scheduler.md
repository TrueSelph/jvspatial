# Scheduling recurring jobs

Use `SchedulerService` for recurring work in a long-running Python server. Each
service owns a timer queue and a worker pool. An async job runs on the event
loop that started the service. A synchronous job runs in a worker thread.

## Quick start

Install `jvspatial`, save the following as `jobs.py`, and run `python jobs.py`.
The server writes one record per minute to its configured graph store.

```python
from datetime import datetime, timezone

from jvspatial.api import Server
from jvspatial.api.integrations.scheduler import SchedulerService
from jvspatial.api.integrations.scheduler.decorators import (
    on_schedule,
    register_scheduled_tasks,
)
from jvspatial.core import Object


class JobRun(Object):
    job_name: str
    completed_at: datetime


@on_schedule("every minute", task_id="heartbeat")
async def record_heartbeat():
    context = server.get_graph_context()
    await context.save(JobRun(job_name="heartbeat", completed_at=datetime.now(timezone.utc)))


scheduler = SchedulerService()


async def start_jobs():
    await register_scheduled_tasks(scheduler)
    scheduler.start()


server = Server(
    db_type="json",
    db_path="./job-data",
    on_startup=[start_jobs],
    on_shutdown=[scheduler.stop],
)

if __name__ == "__main__":
    server.run()
```

Import the modules that declare your jobs before calling
`register_scheduled_tasks`. The decorator records definitions, and registration
installs the timers on the supplied service. Registering the same task ID
replaces its timer. The first invocation is due after the scheduled interval.

## Schedules and task settings

| Schedule | When it runs |
| --- | --- |
| `every 30 seconds` | Every 30 seconds |
| `every 5 to 10 minutes` | At a newly selected interval between 5 and 10 minutes |
| `every day at 09:00` | Daily at 09:00 in the process's local time zone |
| `every monday at 14:30` | Mondays at 14:30 in the process's local time zone |

The decorator's default ID is `module.function_name`. Give the job an explicit
`task_id` when it needs a stable name across module or function renames.
`enabled=False` registers a paused job. `max_concurrent` limits overlapping
invocations of that job in one service and defaults to one. When the limit is
reached, the service skips that tick. `timeout_seconds` bounds how long the
worker waits for an async job and requests cancellation on timeout. Synchronous
jobs must bound their own blocking operations. Jobs that need retries must
implement them in their handler.

## Monitoring and deployment

Call `scheduler.get_status()` for process-local totals and `get_task_list()` for
registered task IDs, schedules and current activity. Use `enable_task(id)`,
`disable_task(id)` and `unregister_task(id)` to change this service's timers.
For persistent job history, write an application-owned `Object` such as
`JobRun` in the example. To schedule a walker, call `await walker.spawn(...)`
from an async job.

Each server process runs its own timers. Run a single scheduler process when
your deployment requires one invocation per interval across workers.
`SchedulerService.start()` skips background scheduling in serverless mode.
Use the host's scheduling service for recurring cloud jobs. See the
[serverless guide](serverless-mode.md).

Both decorator import paths use the same registry. The older
`jvspatial.api.integrations.scheduler.scheduler.on_schedule` keeps its
function-name ID default. Its synchronous `register_scheduled_tasks` helper is
deprecated. New integrations should await the helper from `decorators`.
