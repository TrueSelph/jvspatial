"""GraphContext for managing database dependencies."""

import contextvars
import hashlib
import logging
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Dict,
    List,
    Optional,
    Set,
    Tuple,
    Type,
    TypeVar,
    Union,
    cast,
)
from weakref import WeakKeyDictionary

from jvspatial.db.database import Database
from jvspatial.db.factory import create_database, get_current_database
from jvspatial.db.manager import get_database_manager

# Request-scoped identity map — shadows the process-wide entity cache for the
# duration of one HTTP request / unit of work. Cleared at request end so
# mutations within a request are visible without stale cross-request reads.
_request_identity_map: contextvars.ContextVar[Optional[Dict[str, Any]]] = (
    contextvars.ContextVar("jvspatial_request_identity_map", default=None)
)


def begin_request_identity_map() -> contextvars.Token[Optional[Dict[str, Any]]]:
    """Start a request-scoped identity map; returns a reset token."""
    return _request_identity_map.set({})


def end_request_identity_map(
    token: contextvars.Token[Optional[Dict[str, Any]]],
) -> None:
    """Clear the request-scoped identity map."""
    _request_identity_map.reset(token)


if TYPE_CHECKING:
    from .entities import Object
    from .graph_projection import (
        GraphProjection,
        ProjectionAccess,
        ProjectionContextConfig,
        ProjectionRequest,
        ProjectionScope,
        ProjectionSemantics,
    )

T = TypeVar("T", bound="Object")

logger = logging.getLogger(__name__)

# Cache index setup per database instance. A process may host multiple stores or
# schemas; a class ensured on one must not suppress indexes on another.
_ensured_indexes: WeakKeyDictionary[Any, Set[str]] = WeakKeyDictionary()


class _SampleWindow(list):
    """List-compatible bounded diagnostic samples (statistics cover this window)."""

    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit
        self.total_count = 0
        self.total_duration = 0.0
        self.total_bytes_read = 0
        self.total_bytes_written = 0

    def append(self, value):
        self.total_count += 1
        self.total_duration += value.get("duration", 0)
        self.total_bytes_read += value.get("bytes_read") or 0
        self.total_bytes_written += value.get("bytes_written") or 0
        super().append(value)
        if len(self) > self.limit:
            del self[: len(self) - self.limit]

    def clear(self):
        super().clear()
        self.total_count = 0
        self.total_duration = 0.0
        self.total_bytes_read = self.total_bytes_written = 0

    def extend(self, values):
        for value in values:
            self.append(value)


# Simple performance monitor for tracking operations
class PerformanceMonitor:
    """Enhanced performance monitoring for database operations and general operations."""

    def __init__(self, sample_limit: int = 1000) -> None:
        if (
            isinstance(sample_limit, bool)
            or not isinstance(sample_limit, int)
            or sample_limit < 1
        ):
            raise ValueError("sample_limit must be a positive integer")
        self.sample_limit = sample_limit
        self.db_operations: _SampleWindow = _SampleWindow(sample_limit)
        self.hook_executions: _SampleWindow = _SampleWindow(sample_limit)
        self.db_errors: _SampleWindow = _SampleWindow(sample_limit)
        self.general_operations: _SampleWindow = _SampleWindow(sample_limit)
        self.general_errors: _SampleWindow = _SampleWindow(sample_limit)
        self.io_operations: _SampleWindow = _SampleWindow(sample_limit)
        self.cache_stats: Dict[str, int] = {
            "hits": 0,
            "misses": 0,
        }  # Track cache hit/miss ratios

    async def record_db_operation(
        self,
        collection: str,
        operation: str,
        duration: float,
        doc_size: int,
        version_conflict: bool = False,
    ):
        """Record a database operation."""
        self.db_operations.append(
            {
                "collection": collection,
                "operation": operation,
                "duration": duration,
                "doc_size": doc_size,
                "version_conflict": version_conflict,
                "timestamp": time.time(),
            }
        )

    async def record_hook_execution(
        self,
        hook_name: str,
        duration: float,
        walker_type: str,
        target_type: Optional[str],
    ):
        """Record a hook execution."""
        self.hook_executions.append(
            {
                "hook_name": hook_name,
                "duration": duration,
                "walker_type": walker_type,
                "target_type": target_type,
                "timestamp": time.time(),
            }
        )

    async def record_db_error(self, collection: str, operation: str, error: str):
        """Record a database error."""
        self.db_errors.append(
            {
                "collection": collection,
                "operation": operation,
                "error": error,
                "timestamp": time.time(),
            }
        )

    async def record_operation(
        self, operation_name: str, duration: float, **kwargs: Any
    ):
        """Record a general operation.

        Args:
            operation_name: Name of the operation
            duration: Duration in seconds
            **kwargs: Additional operation metadata
        """
        self.general_operations.append(
            {
                "operation_name": operation_name,
                "duration": duration,
                "timestamp": time.time(),
                **kwargs,
            }
        )

    async def record_error(self, operation_name: str, error: str):
        """Record a general error.

        Args:
            operation_name: Name of the operation that failed
            error: Error message
        """
        self.general_errors.append(
            {
                "operation_name": operation_name,
                "error": error,
                "timestamp": time.time(),
            }
        )

    async def record_io_operation(
        self,
        operation_type: str,
        duration: float,
        file_path: Optional[str] = None,
        bytes_read: Optional[int] = None,
        bytes_written: Optional[int] = None,
        **kwargs: Any,
    ):
        """Record an I/O operation (file read/write).

        Args:
            operation_type: Type of I/O operation (e.g., "read", "write", "delete")
            duration: Duration in seconds
            file_path: Optional file path for the operation
            bytes_read: Optional number of bytes read
            bytes_written: Optional number of bytes written
            **kwargs: Additional operation metadata
        """
        self.io_operations.append(
            {
                "operation_type": operation_type,
                "duration": duration,
                "file_path": file_path,
                "bytes_read": bytes_read,
                "bytes_written": bytes_written,
                "timestamp": time.time(),
                **kwargs,
            }
        )

    def record_cache_hit(self) -> None:
        """Record a cache hit."""
        self.cache_stats["hits"] += 1

    def record_cache_miss(self) -> None:
        """Record a cache miss."""
        self.cache_stats["misses"] += 1

    def get_cache_hit_ratio(self) -> float:
        """Get cache hit ratio (0.0 to 1.0).

        Returns:
            Cache hit ratio, or 0.0 if no cache operations recorded
        """
        total = self.cache_stats["hits"] + self.cache_stats["misses"]
        if total == 0:
            return 0.0
        return self.cache_stats["hits"] / total

    async def get_stats(self) -> Dict[str, Any]:
        """Lifetime counts/means and percentiles over retained sample windows."""
        total_db_ops = self.db_operations.total_count
        total_general_ops = self.general_operations.total_count
        total_io_ops = self.io_operations.total_count
        total_ops = total_db_ops + total_general_ops + total_io_ops

        if total_ops == 0:
            return {
                "total_operations": 0,
                "cache_hit_ratio": 0.0,
                "cache_hits": 0,
                "cache_misses": 0,
            }

        # Calculate database operation statistics
        db_stats = {}
        if total_db_ops > 0:
            durations = [op["duration"] for op in self.db_operations]
            avg_db_duration = self.db_operations.total_duration / total_db_ops
            # Calculate percentiles for database operations
            sorted_durations = sorted(durations)
            p50_idx = int(len(sorted_durations) * 0.5)
            p95_idx = int(len(sorted_durations) * 0.95)
            p99_idx = int(len(sorted_durations) * 0.99)
            db_stats = {
                "db_operations": total_db_ops,
                "avg_db_duration": avg_db_duration,
                "p50_db_duration": (
                    sorted_durations[p50_idx] if sorted_durations else 0.0
                ),
                "p95_db_duration": (
                    sorted_durations[p95_idx] if sorted_durations else 0.0
                ),
                "p99_db_duration": (
                    sorted_durations[p99_idx] if sorted_durations else 0.0
                ),
                "db_errors": self.db_errors.total_count,
            }

        # Calculate general operation statistics
        general_stats = {}
        if total_general_ops > 0:
            avg_general_duration = (
                self.general_operations.total_duration / total_general_ops
            )
            general_stats = {
                "general_operations": total_general_ops,
                "avg_general_duration": avg_general_duration,
                "general_errors": self.general_errors.total_count,
            }

        # Calculate I/O operation statistics
        io_stats = {}
        if total_io_ops > 0:
            durations = [op["duration"] for op in self.io_operations]
            avg_io_duration = self.io_operations.total_duration / total_io_ops
            sorted_io_durations = sorted(durations)
            p50_idx = int(len(sorted_io_durations) * 0.5)
            p95_idx = int(len(sorted_io_durations) * 0.95)
            p99_idx = int(len(sorted_io_durations) * 0.99)
            total_bytes_read = self.io_operations.total_bytes_read
            total_bytes_written = self.io_operations.total_bytes_written
            io_stats = {
                "io_operations": total_io_ops,
                "avg_io_duration": avg_io_duration,
                "p50_io_duration": (
                    sorted_io_durations[p50_idx] if sorted_io_durations else 0.0
                ),
                "p95_io_duration": (
                    sorted_io_durations[p95_idx] if sorted_io_durations else 0.0
                ),
                "p99_io_duration": (
                    sorted_io_durations[p99_idx] if sorted_io_durations else 0.0
                ),
                "total_bytes_read": total_bytes_read,
                "total_bytes_written": total_bytes_written,
            }

        # Calculate cache statistics
        cache_hit_ratio = self.get_cache_hit_ratio()
        cache_stats = {
            "cache_hit_ratio": cache_hit_ratio,
            "cache_hits": self.cache_stats["hits"],
            "cache_misses": self.cache_stats["misses"],
        }

        return {
            "total_operations": total_ops,
            "hook_executions": self.hook_executions.total_count,
            **db_stats,
            **general_stats,
            **io_stats,
            **cache_stats,
        }


# Global performance monitor instance
perf_monitor: Optional[PerformanceMonitor] = None


def enable_performance_monitoring():
    """Enable performance monitoring."""
    global perf_monitor
    perf_monitor = PerformanceMonitor()


def disable_performance_monitoring():
    """Disable performance monitoring."""
    global perf_monitor
    perf_monitor = None


async def get_performance_stats() -> Optional[Dict[str, Any]]:
    """Get current performance statistics."""
    return await perf_monitor.get_stats() if perf_monitor else None


class GraphContext:
    """Context manager for graph operations with dependency injection and built-in performance monitoring.

    Provides centralized database management and eliminates the need for
    scattered database selection across classes. Includes integrated performance
    monitoring for tracking operations and optimizing performance.

    Usage:
        # Create context with default database and performance monitoring
        ctx = GraphContext()

        # Create context with specific database and performance monitoring
        ctx = GraphContext(database=my_db, enable_performance_monitoring=True)

        # Use context for operations
        node = ctx.create_node(name="Test")
        retrieved = ctx.get_node(node.id)
    """

    def __init__(
        self,
        database: Optional[Database] = None,
        cache_backend=None,
        enable_performance_monitoring: bool = True,
        auto_persist_migrations: bool = False,
    ):
        """Initialize GraphContext with integrated performance monitoring.

        Args:
            database: Database instance to use. If None, uses factory default.
            cache_backend: Cache backend instance (CacheBackend). If None, creates
                          one based on environment configuration. Can be:
                          - CacheBackend instance
                          - None (auto-detect from environment)
            enable_performance_monitoring: Whether to enable built-in performance monitoring
            auto_persist_migrations: When ``True``, records upgraded by the
                schema-migration framework (see :mod:`jvspatial.core.migrations`)
                are re-saved to the database on read so subsequent reads skip
                the migration work. Default ``False`` — load-path migration
                is in-memory only, preserving the legacy "read doesn't write"
                contract. Set to ``True`` once you trust the migration chain
                end-to-end (or run the ``jvspatial migrate`` CLI for a
                controlled bulk apply).
        """
        self._database = database
        self._perf_monitoring_enabled = enable_performance_monitoring
        self._perf_monitor = (
            PerformanceMonitor() if enable_performance_monitoring else None
        )
        self.auto_persist_migrations = auto_persist_migrations
        # Populated only by graph_transaction to invalidate parent cache entries.
        self._transaction_cache_keys: Optional[Set[str]] = None

        self._cache_store: Optional[Database] = None
        self._cache_scope = ""

        # Initialize cache backend
        if cache_backend is None:
            from jvspatial.cache import create_default_cache

            self._cache = create_default_cache()
        else:
            self._cache = cache_backend

    @property
    def database(self) -> Database:
        """Get the database instance, initializing if needed."""
        if self._database is None:
            # Use current database from manager if available
            try:
                from jvspatial.db.manager import DatabaseManager

                # Check if DatabaseManager exists and was auto-created (not initialized by Server)
                # If it was auto-created, it uses default 'jvdb' path which we want to avoid
                if (
                    DatabaseManager._instance is not None
                    and DatabaseManager._instance._auto_created
                ):
                    # DatabaseManager was auto-created with default 'jvdb' path
                    # Don't use it - require explicit database configuration
                    raise RuntimeError(
                        "Database not configured. GraphContext requires a database to be set "
                        "explicitly or DatabaseManager to be initialized by Server first."
                    )

                self._database = get_current_database()
            except RuntimeError as e:
                # Re-raise our explicit error
                if "Database not configured" in str(e):
                    raise
                # For other RuntimeErrors (e.g., prime database not initialized),
                # fall back to creating default database only if DatabaseManager exists and wasn't auto-created
                from jvspatial.db.manager import DatabaseManager

                if (
                    DatabaseManager._instance is not None
                    and not DatabaseManager._instance._auto_created
                ):
                    # DatabaseManager exists and was explicitly initialized, create default
                    self._database = create_database()
                else:
                    # DatabaseManager doesn't exist or was auto-created - don't create default database
                    raise RuntimeError(
                        "Database not configured. GraphContext requires a database to be set "
                        "explicitly or DatabaseManager to be initialized by Server first."
                    )
            except Exception:
                # For other exceptions, only create default if DatabaseManager exists and wasn't auto-created
                from jvspatial.db.manager import DatabaseManager

                if (
                    DatabaseManager._instance is not None
                    and not DatabaseManager._instance._auto_created
                ):
                    # DatabaseManager exists and was explicitly initialized, create default database
                    self._database = create_database()
                else:
                    # DatabaseManager doesn't exist or was auto-created - don't create default database
                    raise RuntimeError(
                        "Database not configured. GraphContext requires a database to be set "
                        "explicitly or DatabaseManager to be initialized by Server first."
                    )
        return self._database

    async def set_database(self, database: Database) -> None:
        """Set a new database instance."""
        self._database = database
        # Clear cache when database changes
        await self.clear_cache()

    def switch_database(self, name: str) -> None:
        """Switch to a different database by name using DatabaseManager.

        Args:
            name: Database name to switch to

        Raises:
            ValueError: If database is not registered
        """
        manager = get_database_manager()
        manager.set_current_database(name)
        # Update internal database reference
        self._database = manager.get_current_database()

    def use_prime_database(self) -> None:
        """Switch to the prime database for core persistence operations.

        The prime database is always used for authentication, session management,
        and system-level data.
        """
        manager = get_database_manager()
        manager.set_current_database("prime")
        self._database = manager.get_prime_database()

    def _get_entity_type_code(self, entity_class: Type[T]) -> str:
        """Get the type_code for an entity class.

        Args:
            entity_class: The entity class to get type_code for

        Returns:
            The type_code string, defaulting to 'o' if not found
        """
        type_code_field = entity_class.model_fields.get("type_code")
        if type_code_field and hasattr(type_code_field, "default"):
            default_value = type_code_field.default
            if isinstance(default_value, str):
                return default_value
        return "o"

    @staticmethod
    def _is_mongodb(db: Database) -> bool:
        """Check if the database is a MongoDB instance without a hard import."""
        try:
            from jvspatial.db.mongodb import MongoDB

            candidate: Any = db
            for _ in range(6):
                if isinstance(candidate, MongoDB):
                    return True
                candidate = getattr(candidate, "inner", None)
                if candidate is None:
                    break
            return False
        except ImportError:
            return False

    @staticmethod
    def _is_postgres(db: Database) -> bool:
        """Check if the database is a PostgresDB instance (unwraps decorators)."""
        try:
            from jvspatial.db.postgres import PostgresDB

            candidate: Any = db
            for _ in range(6):
                if isinstance(candidate, PostgresDB):
                    return True
                candidate = getattr(candidate, "inner", None)
                if candidate is None:
                    break
            return False
        except ImportError:
            return False

    @staticmethod
    def _fast_deserialize_enabled() -> bool:
        from jvspatial.env import env, parse_bool_basic

        return bool(
            env(
                "JVSPATIAL_FAST_DESERIALIZE",
                default=False,
                parse=parse_bool_basic,
            )
        )

    def _entity_cache_key(self, entity_id: str) -> str:
        """Namespace live objects by context and portable records by backing store."""
        db = self.database
        if db is not self._cache_store:
            scope = uuid.uuid4().hex
            if getattr(self._cache, "stores_entity_records", False) is True:
                # Wrappers forward the configuration of their inner database.
                # Use a private namespace for stores without a reliable identity
                # (e.g. separate in-memory SQLite databases and custom adapters).
                identity = getattr(db, "_entity_cache_identity", None)
                if isinstance(identity, tuple):
                    scope = hashlib.sha256(repr(identity).encode()).hexdigest()
            self._cache_scope = scope
            self._cache_store = db
        return f"entity:{self._cache_scope}:{entity_id}"

    async def _get_from_cache(
        self, entity_id: str, entity_class: Type[T]
    ) -> Optional[T]:
        """Get an entity while preserving the backing store's read policy."""
        if getattr(self.database, "requires_policy_reads", False) is True:
            return None
        key = self._entity_cache_key(entity_id)
        imap = _request_identity_map.get()
        if imap is not None and key in imap:
            result = imap[key]
            # Identity-map entries are context-bound. A transaction replaces
            # the request map, but callers may explicitly use another context
            # while that map is active; do not return an entity attached to a
            # different database handle in that case.
            if getattr(result, "_graph_context", self) is self:
                if self._perf_monitoring_enabled and self._perf_monitor:
                    self._perf_monitor.record_cache_hit()
                return result
        # A graph transaction owns an isolated identity map. Consulting the
        # process cache here could return an entity bound to the outer
        # database context, causing reads to escape the transaction and
        # writes to bypass its connection (or expose uncommitted state).
        if self._transaction_cache_keys is not None:
            if self._perf_monitoring_enabled and self._perf_monitor:
                self._perf_monitor.record_cache_miss()
            return None
        result = await self._cache.get(key)
        if getattr(self._cache, "stores_entity_records", False) is True:
            if isinstance(result, dict) and result.get("id") == entity_id:
                result = await self._deserialize_for_get(entity_class, result)
                if result is not None and imap is not None:
                    imap[key] = result
            else:
                result = None
        # Track cache hit/miss
        if self._perf_monitoring_enabled and self._perf_monitor:
            if result is not None:
                self._perf_monitor.record_cache_hit()
            else:
                self._perf_monitor.record_cache_miss()
        return result

    async def _add_to_cache(
        self, entity_id: str, entity: Any, record: Dict[str, Any]
    ) -> None:
        """Add entity to cache."""
        if self._transaction_cache_keys is not None:
            self._transaction_cache_keys.add(entity_id)
        if getattr(self.database, "requires_policy_reads", False) is True:
            return
        key = self._entity_cache_key(entity_id)
        imap = _request_identity_map.get()
        if imap is not None:
            imap[key] = entity
        if self._transaction_cache_keys is not None:
            return
        value = entity
        if getattr(self._cache, "stores_entity_records", False) is True:
            from pydantic_core import PydanticSerializationError, to_jsonable_python

            try:
                value = to_jsonable_python(record)
            except (ValueError, PydanticSerializationError):
                # A database-specific value may lack a portable JSON encoding.
                await self._cache.delete(key)
                return
        await self._cache.set(key, value)

    async def _evict_from_cache(self, entity_id: str) -> None:
        """Remove an entity from request and process caches."""
        if self._transaction_cache_keys is not None:
            self._transaction_cache_keys.add(entity_id)
        key = self._entity_cache_key(entity_id)
        imap = _request_identity_map.get()
        if imap is not None:
            imap.pop(key, None)
        if getattr(self.database, "requires_policy_reads", False) is not True:
            await self._cache.delete(key)

    async def clear_cache(self) -> None:
        """Clear the entity cache."""
        if getattr(self._cache, "stores_entity_records", False) is True:
            await self._cache.invalidate_by_pattern(self._entity_cache_key("*"))
        else:
            await self._cache.clear()

    async def get_performance_stats(self) -> Optional[Dict[str, Any]]:
        """Get performance statistics for this GraphContext instance.

        Returns:
            Performance statistics dictionary if monitoring is enabled, None otherwise
        """
        if not self._perf_monitoring_enabled or not self._perf_monitor:
            return None

        return await self._perf_monitor.get_stats()

    def enable_performance_monitoring(self) -> None:
        """Enable performance monitoring for this GraphContext instance."""
        if not self._perf_monitoring_enabled:
            self._perf_monitoring_enabled = True
            self._perf_monitor = PerformanceMonitor()

    def disable_performance_monitoring(self) -> None:
        """Disable performance monitoring for this GraphContext instance."""
        self._perf_monitoring_enabled = False
        self._perf_monitor = None

    async def _record_operation(
        self, operation_name: str, duration: float, **kwargs: Any
    ) -> None:
        """Record an operation for performance monitoring.

        Args:
            operation_name: Name of the operation
            duration: Duration in seconds
            **kwargs: Additional operation metadata
        """
        if not self._perf_monitoring_enabled or not self._perf_monitor:
            return

        # Record generic operation
        if hasattr(self._perf_monitor, "record_operation"):
            await self._perf_monitor.record_operation(
                operation_name, duration, **kwargs
            )

    async def _record_error(self, operation_name: str, error: str) -> None:
        """Record an error for performance monitoring.

        Args:
            operation_name: Name of the operation that failed
            error: Error message
        """
        if not self._perf_monitoring_enabled or not self._perf_monitor:
            return

        # Record error
        if hasattr(self._perf_monitor, "record_error"):
            await self._perf_monitor.record_error(operation_name, error)

    def get_cache_stats(self) -> Dict[str, Any]:
        """Get cache statistics."""
        return self._cache.get_stats()

    # Entity creation methods
    async def create(self, entity_class: Type[T], **kwargs) -> T:
        """Create and save an entity instance.

        Args:
            entity_class: The entity class to instantiate
            **kwargs: Entity attributes

        Returns:
            Created and saved entity instance
        """
        # A bare context historically delegates creation to the caller's active
        # store. Preserve that behavior without pinning it across scopes.
        if self._database is None:
            active = _default_context_var.get() or _module_default_context
            if active is not None and active is not self:
                return await active.create(entity_class, **kwargs)

        # Class-level creation can enforce invariants (e.g. Root's singleton)
        # and may call save/flush via the ambient graph context.
        if hasattr(entity_class, "create"):
            async with scoped_default_context_async(self):
                entity = await entity_class.create(**kwargs)
            entity._graph_context = self
            return cast(T, entity)

        # Default behavior: instantiate and save
        entity = entity_class(**kwargs)
        entity._graph_context = self
        await self.save(entity)
        return entity

    async def get(self, entity_class: Type[T], entity_id: str) -> Optional[T]:
        """Retrieve an entity from the database by ID with caching.

        Args:
            entity_class: The entity class type
            entity_id: ID of the entity to retrieve

        Returns:
            Entity instance if found, else None
        """
        # Check cache first
        cached = await self._get_from_cache(entity_id, entity_class)
        if cached and isinstance(cached, entity_class):
            return cast(T, cached)

        # Get type_code from model fields
        type_code = self._get_entity_type_code(entity_class)
        collection = self._get_collection_name(type_code)
        db = self.database
        data = await db.get(collection, entity_id)

        if not data:
            return None

        entity = await self._deserialize_for_get(entity_class, data)
        # Add to cache
        if entity is not None:
            await self._add_to_cache(entity_id, entity, data)

        return entity

    async def _deserialize_for_get(
        self, entity_class: Type[T], data: Dict[str, Any]
    ) -> Optional[T]:
        """Resolve a stored discriminator against the requested entity hierarchy."""
        from .utils import find_subclass_by_name

        stored_entity = data.get("entity")
        if stored_entity and find_subclass_by_name(entity_class, stored_entity) is None:
            from .entities.node import Node
            from .entities.object import Object

            # Reject known siblings. Legacy records whose concrete class has
            # not been imported can still hydrate as the requested base class.
            hierarchy_root: Type[Object]
            if issubclass(entity_class, Node):
                hierarchy_root = Node
            elif issubclass(entity_class, Object):
                hierarchy_root = Object
            else:
                hierarchy_root = entity_class
            if find_subclass_by_name(hierarchy_root, stored_entity) is not None:
                return None

        entity = await self._deserialize_entity(entity_class, data)
        return entity if isinstance(entity, entity_class) else None

    async def _remove_from_cache(self, entity_id: str) -> None:
        """Remove entity from cache."""
        await self._evict_from_cache(entity_id)

    async def _prepare_save(self, entity):
        """Apply the same export/normalization/collection rules to every save."""
        # Export entity - Node, Edge, and Walker return nested format
        if hasattr(entity, "type_code"):
            type_code = getattr(entity, "type_code", "")
            if type_code in ("n", "e", "w"):
                record = await entity.export()
                # Ensure entity field is set
                if "entity" not in record:
                    record["entity"] = entity.entity
            else:
                # For Objects, export returns nested format (id, entity, context)
                record = await entity.export()
                # Ensure ID follows proper format: type_code.entity_name.hex_id
                # entity_name honors ``__entity_name__`` override (SPEC §1.2)
                # so classes that disambiguate from a same-``__name__`` peer
                # round-trip through save/load without ID rewriting.
                entity_id = getattr(entity, "id", None)
                if entity_id:
                    id_parts = entity_id.split(".")
                    entity_name_resolver = getattr(
                        entity.__class__, "_entity_name", None
                    )
                    expected_entity_name = (
                        entity_name_resolver()
                        if callable(entity_name_resolver)
                        else entity.__class__.__name__
                    )
                    if (
                        len(id_parts) != 3
                        or id_parts[0] != entity.type_code
                        or id_parts[1] != expected_entity_name
                    ):
                        # ID doesn't match expected format, regenerate it
                        from jvspatial.core.utils import generate_id

                        new_id = generate_id(entity.type_code, expected_entity_name)
                        object.__setattr__(entity, "id", new_id)
                        record["id"] = new_id
                    # ID is in record from export()
        else:
            record = await entity.export()
            from jvspatial.utils.serialization import serialize_datetime

            record = serialize_datetime(record)
            # Ensure entity field is set
            if "entity" not in record and hasattr(entity, "entity"):
                record["entity"] = entity.entity

        # Apply text normalization if enabled
        # Note: For nodes/edges/walkers, datetimes are already serialized in export()
        # normalize_data only processes strings, so it's safe to apply to all records
        from jvspatial.utils.normalization import (
            is_text_normalization_enabled,
            normalize_data,
        )

        if is_text_normalization_enabled():
            record = normalize_data(record)

        # Use entity's get_collection_name method if available, otherwise use type_code
        if hasattr(entity, "get_collection_name"):
            collection = entity.get_collection_name()
        else:
            # Use type_code-based collection name
            type_code = entity.type_code
            if type_code == "n":
                collection = "node"
            elif type_code == "e":
                collection = "edge"
            else:
                collection = type_code.lower()

        is_node = (
            hasattr(entity, "type_code") and getattr(entity, "type_code", "") == "n"
        )
        if is_node:
            record.pop("edges", None)
        return collection, record

    async def save(self, entity):
        """Save one entity with shared preparation and cache invalidation."""
        collection, record = await self._prepare_save(entity)
        await self.database.save(collection, record)
        entity._graph_context = self
        await self._add_to_cache(entity.id, entity, record)
        return entity

    async def delete(self, entity, cascade: bool = False) -> None:
        """Delete an entity from the database.

        For Node entities, this method delegates to Node.delete() which handles
        cascading deletion of edges and dependent nodes. For Object entities (including
        Edge), this method performs simple entity deletion.

        Args:
            entity: Entity instance to delete
            cascade: Whether to cascade deletion (only applies to Node entities)
        """
        # For Node entities, delegate to Node.delete() to ensure proper edge cleanup
        # and cascade handling. However, if cascade=False and we're being called
        # from within Node.delete() (which has already cleaned up edges), we should
        # do simple deletion to avoid infinite recursion.
        from .entities.node import Node

        if isinstance(entity, Node):
            # Check if this is a recursive call from Node.delete() by checking
            # if cascade=False and the node has no remaining incident edges
            # (cleaned up by Node.delete()).
            if not cascade and await entity.connection_count() == 0:
                # Node.delete() has cleaned up edges, just delete the entity
                collection = self._get_collection_name("n")
                await self.database.delete(collection, entity.id)
                await self._remove_from_cache(entity.id)
                return

            await entity.delete(cascade=cascade)
            return

        collection = self._get_collection_name(entity.type_code)
        db = self.database
        await db.delete(collection, entity.id)
        await self._evict_from_cache(entity.id)

    async def find(
        self, entity_class, query: Dict[str, Any], limit: Optional[int] = None
    ) -> List:
        """Find entities in the current context.

        Args:
            entity_class: Class of entities to find
            query: Database query parameters
            limit: Maximum number of results

        Returns:
            List of matching entity instances
        """
        entity_type_code = self._get_entity_type_code(entity_class)
        if entity_type_code == "n":
            return await self.find_nodes(entity_class, query, limit=limit)

        collection = self._get_collection_name(entity_type_code)
        db_query = {"entity": entity_class._entity_name(), **query}
        results = await self.database.find(collection, db_query, limit=limit)

        entities = []
        for data in results:
            try:
                entity = await self._deserialize_entity(entity_class, data)
                if entity:
                    entities.append(entity)
            except Exception:
                continue
        return entities

    async def export_graph(
        self,
        format: str = "dot",
        output_file: Optional[str] = None,
        **kwargs: Any,
    ) -> str:
        """Export the graph in a renderable format.

        Args:
            format: Output format - "dot" (Graphviz) or "mermaid"
            output_file: Optional file path to save the output. If provided, the graph
                        will be written to this file in addition to being returned.
            **kwargs: Additional format-specific options

        Returns:
            Graph representation string in the specified format

        Example:
            ```python
            context = GraphContext()

            # Generate DOT format
            dot_graph = await context.export_graph(format="dot", rankdir="LR")

            # Generate Mermaid format
            mermaid_graph = await context.export_graph(
                format="mermaid",
                direction="LR",
                include_attributes=True
            )

            # Save to file optionally
            dot_graph = await context.export_graph(
                format="dot",
                output_file="graph.dot",
                rankdir="LR"
            )
            ```

        See `jvspatial.core.graph` for detailed options.
        """
        from .graph import export_graph

        return await export_graph(
            self, format=format, output_file=output_file, **kwargs
        )

    async def project_graph(
        self,
        request: "ProjectionRequest",
        *,
        scope: "ProjectionScope",
        access: Optional["ProjectionAccess"] = None,
        semantics: Optional["ProjectionSemantics"] = None,
        context_config: Optional["ProjectionContextConfig"] = None,
    ) -> "GraphProjection":
        """Capture scoped relationship context for language-model inference.

        See ``ProjectionRequest`` for view, field, traversal, and budget controls.
        The application supplies explicit scope and optional current access rules.
        """
        from .graph_projection import project_graph

        return await project_graph(
            self,
            request,
            scope=scope,
            access=access,
            semantics=semantics,
            context_config=context_config,
        )

    async def expand_node(
        self,
        node_id: str,
        *,
        direction: str = "both",
        limit: int = 50,
        cursor: int = 0,
        after: Optional[str] = None,
        detail_level: str = "full",
        include_counts: bool = True,
    ) -> Dict[str, Any]:
        """Return a page of incident edges and neighbor summaries for progressive UIs.

        See :func:`~jvspatial.core.graph_expansion.expand_node`.
        """
        from .graph_expansion import expand_node as _expand_node

        if detail_level not in ("summary", "full"):
            detail_level = "full"
        return await _expand_node(
            self,
            node_id,
            direction=direction,
            limit=limit,
            cursor=cursor,
            after=after,
            detail_level=detail_level,  # type: ignore[arg-type]
            include_counts=include_counts,
        )

    async def subgraph_bfs(
        self,
        root_id: str,
        *,
        max_depth: int = 2,
        max_nodes: int = 100,
        max_edges_per_node: int = 200,
        detail_level: str = "full",
        include_counts: bool = True,
        priority_node_prefixes: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Return a bounded BFS subgraph from ``root_id``.

        See :func:`~jvspatial.core.graph_expansion.subgraph_bfs`.
        """
        from .graph_expansion import subgraph_bfs as _subgraph_bfs

        if detail_level not in ("summary", "full"):
            detail_level = "full"
        return await _subgraph_bfs(
            self,
            root_id,
            max_depth=max_depth,
            max_nodes=max_nodes,
            max_edges_per_node=max_edges_per_node,
            detail_level=detail_level,  # type: ignore[arg-type]
            include_counts=include_counts,
            priority_node_prefixes=priority_node_prefixes,
        )

    def _get_collection_name(self, type_code: str) -> str:
        """Get the database collection name for a type code."""
        collection_map = {"n": "node", "e": "edge", "o": "object", "w": "walker"}
        return collection_map.get(type_code, "object")

    # Convenience methods for common entity types
    async def create_node(self, node_class=None, **kwargs):
        """Create a node with this context."""
        from .entities import Node

        cls = node_class or Node
        return await self.create(cls, **kwargs)

    async def create_edge(self, edge_class=None, **kwargs):
        """Create an edge with this context."""
        from .entities import Edge

        cls = edge_class or Edge
        return await self.create(cls, **kwargs)

    async def get_node(self, node_class, node_id: str):
        """Get a node by class and ID with this context.

        Args:
            node_class: The node class type to retrieve
            node_id: ID of the node to retrieve

        Returns:
            Node instance if found, else None
        """
        return await self.get(node_class, node_id)

    async def get_edge(self, edge_class, edge_id: str):
        """Get an edge by class and ID with this context.

        Args:
            edge_class: The edge class type to retrieve
            edge_id: ID of the edge to retrieve

        Returns:
            Edge instance if found, else None
        """
        return await self.get(edge_class, edge_id)

    async def save_node(self, node):
        """Save a node with this context.

        Args:
            node: Node instance to save

        Returns:
            The saved node instance
        """
        await self.save(node)
        return node

    async def save_edge(self, edge):
        """Save an edge with this context.

        Args:
            edge: Edge instance to save

        Returns:
            The saved edge instance
        """
        await self.save(edge)
        return edge

    async def delete_node(self, node, cascade: bool = True):
        """Delete a node with this context.

        Note: This method calls Node.delete() which handles cascading deletion
        of edges and dependent nodes. The cascade parameter is passed to Node.delete().

        Args:
            node: Node instance to delete
            cascade: Whether to cascade delete related edges and dependent nodes

        Returns:
            True if deletion was successful
        """
        try:
            # Use Node.delete() which handles cascading
            await node.delete(cascade=cascade)
            return True
        except Exception:
            return False

    async def delete_edge(self, edge):
        """Delete an edge with this context.

        Edge entities are not connected by edges and are simply removed from the database.

        Args:
            edge: Edge instance to delete

        Returns:
            True if deletion was successful
        """
        try:
            await self.delete(edge, cascade=False)
            return True
        except Exception:
            return False

    async def atomic_increment(self, node_id: str, field: str, amount: int = 1) -> bool:
        """Atomically increment a numeric field on a node using $inc.

        Falls back to read-modify-write when the database does not support
        atomic updates or when the document is not found.

        Args:
            node_id: Node document ID
            field: Context field name (e.g. ``total_users``)
            amount: Increment value (can be negative for decrement)

        Returns True on success, False on failure.
        """
        from .annotations import is_protected
        from .entities.node import Node

        if not field.isidentifier() or field.startswith("_"):
            raise ValueError("Invalid increment field")
        node = await self.get(Node, node_id)
        if node is None or not hasattr(node, field):
            return False
        if is_protected(type(node), field):
            raise ValueError("Cannot increment a protected field")
        current = getattr(node, field)
        if not isinstance(current, (int, float)) or isinstance(current, bool):
            raise TypeError("Increment field must be numeric")

        db = self.database
        if self._is_mongodb(db):
            try:
                result = await db.find_one_and_update(
                    "node",
                    {"_id": node_id},
                    {"$inc": {f"context.{field}": amount}},
                )
                if result is not None:
                    cached = await self._get_from_cache(node_id, Node)
                    if cached and hasattr(cached, field):
                        setattr(cached, field, current + amount)
                    await self._evict_from_cache(node_id)
                    return True
            except Exception:
                logger.warning(
                    "atomic_increment failed for node %s field %s",
                    node_id,
                    field,
                    exc_info=True,
                )

        # Fallback: read-modify-write
        setattr(node, field, current + amount)
        await self.save(node)
        return True

    # Advanced query operations for performance optimization
    async def find_nodes(
        self, node_class, query: Dict[str, Any], limit: Optional[int] = None
    ) -> List:
        """Find nodes using database-level queries for better performance.

        Args:
            node_class: Node class to search for
            query: Database query parameters
            limit: Maximum number of results

        Returns:
            List of matching node instances
        """
        collection = self._get_collection_name(self._get_entity_type_code(node_class))

        # Add class name filter to query for type safety
        db_query = {"entity": node_class._entity_name(), **query}

        db = self.database
        results = await db.find(collection, db_query)

        if limit:
            results = results[:limit]

        nodes = []
        for data in results:
            try:
                node = await self._deserialize_entity(node_class, data)
                if node:
                    nodes.append(node)
            except Exception:
                continue  # Skip invalid nodes

        return nodes

    @staticmethod
    def _resolve_entity_name(value: Any) -> Optional[str]:
        """Normalize filter tokens (class/string) to persisted entity names."""
        if isinstance(value, str):
            return value
        if isinstance(value, type):
            resolver = getattr(value, "_entity_name", None)
            return resolver() if callable(resolver) else value.__name__
        return None

    async def find_page(
        self,
        collection: str,
        query: Dict[str, Any],
        sort: List[Tuple[str, int]],
        after: Optional[Union[str, Dict[str, Any]]] = None,
        limit: int = 50,
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """Find one keyset-paginated page and return ``(items, next_cursor)``.

        ``sort`` is expected to include at least one field; ``id`` is appended as
        a deterministic tiebreaker when missing.
        """
        from .pager import (
            decode_keyset_cursor,
            encode_keyset_cursor,
            keyset_filter,
            keyset_sort_fields,
        )

        page_limit = max(1, int(limit))
        sort_fields = keyset_sort_fields(sort)
        final_query: Dict[str, Any] = dict(query or {})
        after_cursor = keyset_filter(
            sort_fields,
            decode_keyset_cursor(after),
            nulls_first=getattr(self.database, "_keyset_nulls_first", False),
        )
        if after_cursor is not None:
            final_query = (
                {"$and": [final_query, after_cursor]} if final_query else after_cursor
            )

        rows = await self.database.find(
            collection, final_query, limit=page_limit + 1, sort=sort_fields
        )
        has_more = len(rows) > page_limit
        page_rows = rows[:page_limit]
        next_cursor = (
            encode_keyset_cursor(page_rows[-1], sort_fields)
            if has_more and page_rows
            else None
        )
        return page_rows, next_cursor

    async def nodes_bulk(
        self,
        node_ids: List[str],
        *,
        direction: str = "out",
        edge: Optional[List[Union[str, Type[Any]]]] = None,
        node: Optional[List[Union[str, Type[Any]]]] = None,
        edge_filter: Optional[Dict[str, Any]] = None,
        node_filter: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
        limit_per_source: Optional[int] = None,
    ) -> Dict[str, List[Any]]:
        """Batch traversal for many source IDs in one edge-query pass.

        ``limit_per_source`` caps the neighbours returned per source id. On
        backends with ``find_connected_nodes_bulk`` (Postgres) an ``out`` /
        ``in`` traversal without the legacy global ``limit`` is one round trip
        (``ROW_NUMBER() OVER (PARTITION BY source)``).
        """
        from .entities.edge import Edge
        from .entities.node import Node

        unique_ids = [nid for nid in dict.fromkeys(node_ids) if nid]
        out: Dict[str, List[Any]] = {nid: [] for nid in unique_ids}
        if not unique_ids:
            return out

        edge_entities = [
            en
            for en in (self._resolve_entity_name(e) for e in (edge or []))
            if en is not None
        ]
        node_entities = [
            en
            for en in (self._resolve_entity_name(n) for n in (node or []))
            if en is not None
        ]

        if direction not in ("out", "in", "both"):
            direction = "out"

        bulk = getattr(self.database, "find_connected_nodes_bulk", None)
        if callable(bulk) and limit is None and direction in ("out", "in"):
            try:
                rows_by_source = await bulk(
                    self._get_collection_name("n"),
                    self._get_collection_name("e"),
                    unique_ids,
                    direction=direction,
                    edge_entities=edge_entities or None,
                    node_entities=node_entities or None,
                    edge_query={
                        f"context.{k}": v for k, v in (edge_filter or {}).items()
                    }
                    or None,
                    node_query={
                        f"context.{k}": v for k, v in (node_filter or {}).items()
                    }
                    or None,
                    limit_per_source=limit_per_source,
                )
            except NotImplementedError:
                rows_by_source = None
            if rows_by_source is not None:
                for src_id, rows in rows_by_source.items():
                    for row in rows:
                        obj = await self._deserialize_entity(Node, row)
                        if obj is not None:
                            out.setdefault(src_id, []).append(obj)
                return out

        edge_query: Dict[str, Any] = {}
        if direction == "out":
            edge_query["source"] = {"$in": unique_ids}
        elif direction == "in":
            edge_query["target"] = {"$in": unique_ids}
        else:
            edge_query["$or"] = [
                {"source": {"$in": unique_ids}},
                {"target": {"$in": unique_ids}},
            ]

        if edge_entities:
            edge_query["entity"] = {"$in": edge_entities}
        if edge_filter:
            for k, v in edge_filter.items():
                edge_query[f"context.{k}"] = v

        edge_docs = await self.database.find(
            self._get_collection_name(self._get_entity_type_code(Edge)),
            edge_query,
            limit=limit,
        )

        neighbor_ids: set = set()
        links: Dict[str, List[str]] = {nid: [] for nid in unique_ids}
        seen_pairs: set = set()

        for edge_doc in edge_docs:
            src = edge_doc.get("source")
            dst = edge_doc.get("target")
            if direction in ("out", "both") and src in links and dst:
                pair = (src, dst)
                if pair not in seen_pairs:
                    links[src].append(dst)
                    seen_pairs.add(pair)
                    neighbor_ids.add(dst)
            if direction in ("in", "both") and dst in links and src:
                pair = (dst, src)
                if pair not in seen_pairs:
                    links[dst].append(src)
                    seen_pairs.add(pair)
                    neighbor_ids.add(src)

        if not neighbor_ids:
            return out

        node_collection = self._get_collection_name(self._get_entity_type_code(Node))
        if node_entities or node_filter:
            query = {"id": {"$in": list(neighbor_ids)}}
            if node_entities:
                query["entity"] = {"$in": node_entities}
            query.update({f"context.{k}": v for k, v in (node_filter or {}).items()})
            node_docs = await self.database.find(node_collection, query)
        else:
            node_docs = list(
                (
                    await self.database.find_many(node_collection, list(neighbor_ids))
                ).values()
            )
        node_by_id: Dict[str, Any] = {}
        for doc in node_docs:
            if node_entities and doc.get("entity") not in node_entities:
                continue
            obj = await self._deserialize_entity(Node, doc)
            if obj is not None:
                node_by_id[doc["id"]] = obj

        caps = [c for c in (limit, limit_per_source) if c is not None]
        cap = max(1, min(caps)) if caps else None
        for src_id, target_ids in links.items():
            matched: List[Any] = []
            for tid in target_ids:
                obj = node_by_id.get(tid)
                if obj is None:
                    continue
                matched.append(obj)
                if cap is not None and len(matched) >= cap:
                    break
            out[src_id] = matched
        return out

    async def ensure_indexes(self, entity_class: Type[T]) -> None:
        """Ensure indexes are created for the given entity class.

        This method retrieves index definitions from the entity class and creates
        them in the database if they don't already exist. Index creation is idempotent.

        By default, automatic index creation is disabled. To enable it, set the
        environment variable:
            JVSPATIAL_AUTO_CREATE_INDEXES=true

        Args:
            entity_class: Entity class to ensure indexes for
        """
        # Check if automatic index creation is enabled.
        # Default is True in non-serverless environments so deployments get the
        # indexes they need without manual configuration.  Serverless runtimes
        # (Lambda, Cloud Functions) default to False to avoid cold-start penalty.
        from jvspatial.env import env, parse_bool_basic
        from jvspatial.runtime.serverless import is_serverless_mode

        serverless = is_serverless_mode()
        auto_create = env(
            "JVSPATIAL_AUTO_CREATE_INDEXES",
            default=not serverless,
            parse=parse_bool_basic,
        )
        if not auto_create:
            return  # Automatic index creation is disabled

        if not hasattr(entity_class, "get_indexes"):
            return  # Class doesn't support indexes

        # Get collection name
        type_code = self._get_entity_type_code(entity_class)
        collection = self._get_collection_name(type_code)

        # Check if we've already ensured indexes for this collection
        collection_key = f"{collection}:{entity_class._entity_name()}"
        ensured = _ensured_indexes.setdefault(self.database, set())
        if collection_key in ensured:
            return  # Already ensured

        # Get index definitions from the class
        indexes = entity_class.get_indexes()
        if not indexes:
            ensured.add(collection_key)
            return  # No indexes defined

        # Check if database supports indexing
        if not hasattr(self.database, "create_index"):
            ensured.add(collection_key)
            return  # Database doesn't support indexing

        # Per-class (annotation-declared) indexes are scoped to the class's
        # entity on Postgres: entity-leading or entity-partial, replacing the
        # unscoped pre-0.0.18 index of the same fields. The scoping keys are
        # Postgres-only; other adapters receive the plain definition, and
        # full-text definitions are skipped where ``$text`` runs in memory.
        is_postgres = self._is_postgres(self.database)
        is_mongodb = self._is_mongodb(self.database)
        scope_keys = ("per_class", "entity_leading", "partial_by_entity", "fulltext")

        def _scoped(index_def: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
            if is_postgres and index_def.get("per_class"):
                extra.update(
                    entity=entity_class._entity_name(),
                    drop_legacy=True,
                    entity_leading=index_def.get("entity_leading", True),
                    partial_by_entity=index_def.get("partial_by_entity", False),
                    fulltext=index_def.get("fulltext", False),
                )
            return extra

        # Create each index
        for index_def in indexes:
            if index_def.get("fulltext") and not is_postgres:
                continue
            try:
                if "field" in index_def:
                    # Single-field index; pass through name and extra kwargs
                    extra = {
                        k: v
                        for k, v in index_def.items()
                        if k not in ("field", "unique", "direction", *scope_keys)
                    }
                    # Preserve existing ascending names; list form carries a
                    # descending declaration to adapters that support it.
                    # Mongo single-key B-trees serve either direction; keep
                    # annotation-created indexes in their canonical shape.
                    direction = index_def.get("direction", 1)
                    field_spec: Union[str, List[Tuple[str, int]]] = (
                        index_def["field"]
                        if direction == 1 or is_mongodb
                        else [(index_def["field"], direction)]
                    )
                    await self.database.create_index(
                        collection,
                        field_spec,
                        unique=index_def.get("unique", False),
                        **_scoped(index_def, extra),
                    )
                elif "fields" in index_def:
                    # Compound index; pass through name and other create_index kwargs
                    extra = _scoped(
                        index_def,
                        {
                            k: v
                            for k, v in index_def.items()
                            if k not in ("fields", "unique", *scope_keys)
                        },
                    )
                    await self.database.create_index(
                        collection,
                        index_def["fields"],
                        unique=index_def.get("unique", False),
                        **extra,
                    )
            except Exception as e:
                from jvspatial.db.indexes import ManagedSchemaError

                if isinstance(e, ManagedSchemaError):
                    raise
                # Log error but continue with other indexes
                logger.warning(
                    f"Failed to create index for {entity_class.__name__} "
                    f"on collection '{collection}': {e}"
                )

        # Mark as ensured
        ensured.add(collection_key)

    async def find_edges_between(
        self,
        source_id: str,
        target_id: Optional[str] = None,
        edge_class=None,
        limit: Optional[int] = None,
        **kwargs,
    ) -> List:
        """Find edges between nodes using database queries.

        Args:
            source_id: Source node ID
            target_id: Target node ID (optional)
            edge_class: Edge class to filter by
            limit: Maximum number of edges to return (pushed to the database)
            **kwargs: Additional edge properties to match

        Returns:
            List of matching edge instances
        """
        from .entities import Edge

        edge_cls = edge_class or Edge

        query: Dict[str, Any] = {}

        if source_id is not None:
            query["source"] = source_id
        if target_id is not None:
            query["target"] = target_id

        # Filter by edge class if specified — honor ``__entity_name__``
        # override so subclasses persisted under a custom discriminator are
        # found (SPEC §1.2).
        if edge_class:
            entity_name_resolver = getattr(edge_class, "_entity_name", None)
            query["entity"] = (
                entity_name_resolver()
                if callable(entity_name_resolver)
                else edge_class.__name__
            )

        # Add additional property filters
        for key, value in kwargs.items():
            query[f"context.{key}"] = value

        collection = self._get_collection_name(self._get_entity_type_code(edge_cls))
        db = self.database
        results = await db.find(collection, query, limit=limit)

        edges = []
        for data in results:
            try:
                edge = await self._deserialize_entity(edge_cls, data)
                if edge is not None:
                    edges.append(edge)
            except Exception:
                continue

        return edges

    async def _deserialize_entity(
        self, entity_class: Type[T], data: Dict[str, Any]
    ) -> Optional[T]:
        """Helper method to deserialize entity data into objects.

        Args:
            entity_class: Entity class to instantiate
            data: Raw entity data from database

        Returns:
            Entity instance or None if deserialization fails
        """
        try:
            # Import here to avoid circular imports
            from .migrations import (
                MigrationError,
                apply_migrations,
                needs_migration,
            )
            from .utils import find_subclass_by_name

            # Use entity field for class identification
            stored_entity = data.get("entity", entity_class._entity_name())
            entity_type_code = self._get_entity_type_code(entity_class)

            # Prefer requested class subtree, then (for Nodes) scan the entire Node hierarchy.
            #
            # If entity_class is Action (or another abstract intermediate) but the concrete
            # class is only linked under Action deeper in the tree, find_subclass_by_name
            # usually still finds it. When the subclass module has not linked into
            # entity_class.__subclasses__ yet, the lookup returns None and we would fall
            # back to the base — model_dump/save then drops fields declared only on the
            # concrete subclass. Falling back to Node covers all persisted node subclasses.
            target_class = find_subclass_by_name(entity_class, stored_entity)
            if target_class is None and entity_type_code == "n":
                from .entities.node import Node

                target_class = find_subclass_by_name(Node, stored_entity)
            if target_class is None:
                target_class = entity_class

            # Migration hook: upgrade the persisted record to the current
            # schema version of ``target_class`` before hydration. Failures
            # log + leave the record as-is so a missing migration step
            # doesn't take down the read path (ROADMAP §2.1). When the
            # context is configured with ``auto_persist_migrations=True``,
            # re-save the upgraded record so downstream reads skip the
            # work.
            if needs_migration(data, target_class):
                try:
                    data, _migrated = apply_migrations(data, target_class)
                    if _migrated and getattr(self, "auto_persist_migrations", False):
                        # Best-effort write-back; failures here log but
                        # don't fail the read.
                        try:
                            collection = self._get_collection_name(entity_type_code)
                            await self.database.save(collection, data)
                        except Exception as save_exc:  # pragma: no cover
                            logger.warning(
                                "auto_persist_migrations: failed to "
                                "re-save %s %s: %s",
                                target_class.__name__,
                                data.get("id"),
                                save_exc,
                            )
                except MigrationError as exc:
                    logger.error(
                        "Skipping migration for %s %s: %s",
                        target_class.__name__,
                        data.get("id"),
                        exc,
                    )

            # Create object with proper subclass
            # All entities use nested format with context field
            if "context" not in data:
                raise ValueError(
                    f"Entity data missing 'context' field: {data.get('id', 'unknown')}"
                )
            context_data = data["context"].copy()

            # entity_type_code already computed above

            if self._fast_deserialize_enabled():
                if entity_type_code == "n":
                    context_data.pop("edge_ids", None)
                    context_data.pop("id", None)
                    context_data.pop("type_code", None)
                    entity = target_class.model_construct(id=data["id"], **context_data)
                elif entity_type_code == "e":
                    context_data.pop("source", None)
                    context_data.pop("target", None)
                    context_data.pop("bidirectional", None)
                    context_data.pop("id", None)
                    context_data.pop("type_code", None)
                    entity = target_class.model_construct(
                        id=data["id"],
                        source=data["source"],
                        target=data["target"],
                        bidirectional=data.get("bidirectional", True),
                        **context_data,
                    )
                else:
                    context_data.pop("id", None)
                    context_data.pop("type_code", None)
                    entity = target_class.model_construct(id=data["id"], **context_data)
                object.__setattr__(entity, "_initializing", False)
                entity._graph_context = self
                return entity

            if entity_type_code == "n":
                # Remove legacy adjacency keys and system fields from context
                context_data.pop("edge_ids", None)
                context_data.pop("id", None)
                context_data.pop("type_code", None)

                entity = target_class(id=data["id"], **context_data)

            elif entity_type_code == "e":
                # Handle Edge-specific logic with source/target at top level
                source = data["source"]
                target = data["target"]
                bidirectional = data.get("bidirectional", True)

                # Remove these from context_data to avoid duplication
                context_data.pop("source", None)
                context_data.pop("target", None)
                context_data.pop("bidirectional", None)
                context_data.pop("id", None)
                context_data.pop("type_code", None)

                entity = target_class(
                    id=data["id"],
                    source=source,
                    target=target,
                    bidirectional=bidirectional,
                    **context_data,
                )

            else:
                # Handle Object types
                # Remove system fields from context_data
                context_data.pop("id", None)
                context_data.pop("type_code", None)
                context_data.pop(
                    "entity", None
                )  # entity is at top level, not in context
                entity = target_class(id=data["id"], **context_data)

            entity._graph_context = self

            return entity
        except Exception:
            return None

    # Batch operations for improved performance
    async def save_batch(self, entities: List[Any]) -> List[Any]:
        """Save per-collection batches, returning only confirmed successes.

        Uses the same preparation as context.save(), including normalization
        and stripping legacy adjacency. This context-level operation does not
        invoke overridden entity.save() methods, matching individual context
        saves. Batches are best-effort, not cross-collection transactions.
        """
        grouped: Dict[str, List[Tuple[Any, Dict[str, Any]]]] = {}
        for entity in entities:
            collection, record = await self._prepare_save(entity)
            grouped.setdefault(collection, []).append((entity, record))
        saved = []
        for collection, items in grouped.items():
            for offset in range(0, len(items), 500):
                chunk = items[offset : offset + 500]
                # Every attempted identity is stale if the batch fails or is
                # cancelled, including when a backend outcome is uncertain.
                try:
                    bulk = getattr(self.database, "bulk_save_detailed", None)
                    if callable(bulk):
                        result = await bulk(collection, [record for _, record in chunk])
                    else:
                        from jvspatial.db.database import BulkSaveResult

                        for _, record in chunk:
                            await self.database.save(collection, record)
                        result = BulkSaveResult(len(chunk), len(chunk), [])
                except BaseException:
                    for entity, _ in chunk:
                        await self._evict_from_cache(entity.id)
                    raise
                failed = set(result.failed_ids)
                if result.saved != len(chunk) and not failed:
                    # Count-only custom adapters cannot identify successful IDs.
                    for entity, _ in chunk:
                        await self._evict_from_cache(entity.id)
                    continue
                for entity, record in chunk:
                    if str(entity.id) in failed:
                        await self._evict_from_cache(entity.id)
                    else:
                        entity._graph_context = self
                        await self._add_to_cache(entity.id, entity, record)
                        saved.append(entity)
        confirmed = {id(entity) for entity in saved}
        return [entity for entity in entities if id(entity) in confirmed]

    async def get_batch(self, entity_class: Type[T], ids: List[str]) -> List[T]:
        """Retrieve multiple entities by ID.

        Args:
            entity_class: Entity class type to retrieve
            ids: List of entity IDs to retrieve

        Returns:
            List of entity instances (may be shorter than input if some not found)
        """
        if not ids:
            return []

        found: Dict[str, T] = {}
        uncached_ids = []
        for entity_id in dict.fromkeys(ids):
            cached = await self._get_from_cache(entity_id, entity_class)
            if isinstance(cached, entity_class):
                found[entity_id] = cached
            else:
                uncached_ids.append(entity_id)

        collection = self._get_collection_name(self._get_entity_type_code(entity_class))
        db = self.database
        chunk_size = 500
        for offset in range(0, len(uncached_ids), chunk_size):
            chunk = uncached_ids[offset : offset + chunk_size]
            find_many = getattr(db, "find_many", None)
            if callable(find_many):
                rows = (await find_many(collection, chunk)).values()
            else:
                rows = await db.find(collection, {"id": {"$in": chunk}})
            for row in rows:
                entity = await self._deserialize_for_get(entity_class, row)
                if entity is not None:
                    await self._add_to_cache(entity.id, entity, row)
                    found[entity.id] = entity
        return [found[entity_id] for entity_id in ids if entity_id in found]

    async def delete_batch(self, entities: List[Any]) -> None:
        """Delete multiple entities in a single transaction.

        Args:
            entities: List of entity instances to delete
        """
        if not entities:
            return

        # Group entities by type for efficient batch operations
        entities_by_type: Dict[str, List[Any]] = {}
        for entity in entities:
            collection = self._get_collection_name(entity.type_code)
            if collection not in entities_by_type:
                entities_by_type[collection] = []
            entities_by_type[collection].append(entity)

        # Process each type group
        for collection, type_entities in entities_by_type.items():
            db = self.database
            for entity in type_entities:
                try:
                    entity_id = entity.id if hasattr(entity, "id") else entity["id"]
                    await db.delete(collection, entity_id)
                    await self._evict_from_cache(entity_id)
                except Exception as e:
                    entity_id = (
                        getattr(entity, "id", None) or entity.get("id", "unknown")
                        if hasattr(entity, "get")
                        else "unknown"
                    )
                    logger.error(
                        f"Failed to delete entity {entity_id}: {e}",
                        exc_info=True,
                    )
                    continue

    # Async iterators for large datasets
    async def async_node_iterator(
        self, node_class, query: Optional[Dict[str, Any]] = None
    ) -> AsyncIterator[T]:
        """Async iterator for large node collections.

        Args:
            node_class: Node class to iterate over
            query: Database query parameters

        Yields:
            Node instances one at a time
        """
        if query is None:
            query = {}

        type_code = self._get_entity_type_code(node_class)
        collection = self._get_collection_name(type_code)
        db = self.database

        # Use database cursor if available, otherwise use find
        if hasattr(db, "async_find"):
            async for data in db.async_find(collection, query):
                entity = await self._deserialize_entity(node_class, data)
                if entity:
                    yield entity
        else:
            # Use regular find
            results = await db.find(collection, query)
            for data in results:
                entity = await self._deserialize_entity(node_class, data)
                if entity:
                    yield entity

    async def async_edge_iterator(
        self, edge_class, query: Optional[Dict[str, Any]] = None
    ) -> AsyncIterator[T]:
        """Async iterator for large edge collections.

        Args:
            edge_class: Edge class to iterate over
            query: Database query parameters

        Yields:
            Edge instances one at a time
        """
        if query is None:
            query = {}

        type_code = self._get_entity_type_code(edge_class)
        collection = self._get_collection_name(type_code)
        db = self.database

        # Use database cursor if available, otherwise use find
        if hasattr(db, "async_find"):
            async for data in db.async_find(collection, query):
                entity = await self._deserialize_entity(edge_class, data)
                if entity:
                    yield entity
        else:
            # Use regular find
            results = await db.find(collection, query)
            for data in results:
                entity = await self._deserialize_entity(edge_class, data)
                if entity:
                    yield entity


# Per-asyncio-task default context.
#
# Backed by a ``ContextVar`` so each task sees an independent value
# (inherited from its parent task at creation time). This eliminates the
# global-mutation race that the previous module-global allowed: Task A
# capturing B's mid-flight context as its "previous" value and restoring
# the wrong context on exit, plus B's swap leaking into every other
# coroutine the worker handles.
#
# Callers that need a short-lived override should prefer
# ``scoped_default_context`` / ``scoped_default_context_async`` (Token-
# based, exception-safe). Direct ``set_default_context`` is fine for
# bootstrap fixtures that set once at startup, but be aware its effect
# is scoped to the current task — child tasks inherit it at creation,
# but tasks spawned in unrelated event loops do not.
_default_context_var: contextvars.ContextVar[Optional["GraphContext"]] = (
    contextvars.ContextVar("jvspatial_default_context", default=None)
)

# Process-wide fallback for the most recently configured GraphContext.
#
# ``_default_context_var`` is a ``ContextVar`` and only propagates to tasks
# that were created from a Context which already had the value set. In
# real deployments the ``ContextVar`` is set during ``Server.__init__``
# (synchronously, before the asyncio loop exists) and most launchers carry
# that value through to request handlers. But several legitimate
# launchers do not — e.g. when ``Server`` is constructed inside an
# ``asyncio.run`` block, in a different thread from the one that
# eventually serves requests, or under custom ASGI adapters that spawn a
# fresh event loop per invocation. In those cases the per-task lookup
# misses and the lazy-init branch raises, even though the database is
# fully configured.
#
# The module-level fallback removes that brittleness: ``set_default_context``
# also records the value here, and ``get_default_context`` falls back to
# it (binding it into the current task's slot for cheap subsequent reads)
# when the per-task ContextVar is empty. Tests and multi-server setups
# that need strict isolation should keep using ``scoped_default_context``
# / ``ServerContext``, which set the ContextVar — the per-task value
# always takes precedence over the fallback.
_module_default_context: Optional["GraphContext"] = None


def get_default_context() -> GraphContext:
    """Get the default GraphContext for the current async task.

    Lookup order:
        1. ContextVar value set in the current task (or inherited from an
           ancestor task at task-creation time).
        2. Process-wide fallback recorded by the most recent
           ``set_default_context`` call (covers task trees that did not
           inherit the ContextVar).
        3. Lazy-init a fresh ``GraphContext`` and bind it to the current
           task's slot.

    Raises ``RuntimeError`` only when no context has ever been configured
    AND the DatabaseManager was auto-created rather than initialized by
    the Server, so callers know to bring up the Server before persisting
    graph state.
    """
    ctx = _default_context_var.get()
    if ctx is not None:
        return ctx

    fallback = _module_default_context
    if fallback is not None:
        # Bind into the current task's slot so subsequent lookups skip
        # the fallback path entirely.
        _default_context_var.set(fallback)
        return fallback

    # Defer the import to avoid a circular dependency on the manager module.
    from jvspatial.db.manager import DatabaseManager

    if (
        DatabaseManager._instance is not None
        and DatabaseManager._instance._auto_created
    ):
        raise RuntimeError(
            "Default GraphContext not initialized. Server must initialize the database "
            "before accessing the default context. Ensure Server is initialized before "
            "calling Root.get() or other operations that require a database."
        )
    ctx = GraphContext()
    _default_context_var.set(ctx)
    return ctx


def set_default_context(context: Optional[GraphContext]) -> contextvars.Token:
    """Set the default GraphContext for the current async task.

    Returns a ``contextvars.Token`` that callers may pass to
    ``reset_default_context`` to restore the previous per-task value
    precisely. New code should prefer ``scoped_default_context`` for
    exception-safe scoping.

    Accepting ``None`` is permitted so the per-task slot can be cleared
    explicitly via ``set_default_context(None)`` (equivalent to
    ``clear_default_context``).

    The non-``None`` value is also recorded as the process-wide fallback
    so request tasks that do not inherit this ContextVar can still
    resolve the configured context via ``get_default_context``. Passing
    ``None`` only clears the per-task slot; use
    ``clear_default_context_global`` to clear the process-wide fallback.
    """
    global _module_default_context
    if context is not None:
        _module_default_context = context
    return _default_context_var.set(context)


def reset_default_context(token: contextvars.Token) -> None:
    """Restore the per-task default context using a previously captured Token.

    Pair with the Token returned from ``set_default_context`` to restore
    the slot to its prior value precisely, even across nested overrides.
    """
    _default_context_var.reset(token)


def clear_default_context() -> None:
    """Clear the current task's default GraphContext (set the slot to None).

    Useful in test teardown or when a previously set context should be
    removed without restoring a specific prior value (i.e. when no Token
    is available). Other tasks are unaffected because the slot is per-task.

    Note: this does not clear the process-wide fallback recorded by
    ``set_default_context``. Subsequent ``get_default_context`` calls in
    this task will fall back to that value. Use
    ``clear_default_context_global`` to also drop the fallback.
    """
    _default_context_var.set(None)


def clear_default_context_global() -> None:
    """Clear per-task slot and process-wide fallback simultaneously.

    Resets both the current task's default GraphContext slot and the
    process-wide fallback recorded by ``set_default_context``. Intended
    for test teardown that needs the next ``get_default_context`` call
    to behave as if no context had ever been configured.
    """
    global _module_default_context
    _module_default_context = None
    _default_context_var.set(None)


@contextmanager
def scoped_default_context(context: GraphContext):
    """Sync context manager: bind ``context`` as the default for the current task.

    The previous value is restored automatically on exit, including when
    the body raises. Prefer this over manual ``set_default_context`` /
    ``reset_default_context`` pairs.
    """
    token = _default_context_var.set(context)
    try:
        yield context
    finally:
        _default_context_var.reset(token)


@asynccontextmanager
async def scoped_default_context_async(context: GraphContext):
    """Async variant of ``scoped_default_context``.

    Equivalent semantics; provided so callers in ``async with`` flows do
    not have to mix sync and async context managers.
    """
    token = _default_context_var.set(context)
    try:
        yield context
    finally:
        _default_context_var.reset(token)


@contextmanager
def graph_context(database: Optional[Database] = None):
    """Context manager for temporary graph context.

    Usage:
        with await graph_context(my_db) as ctx:
            node = ctx.create_node(name="Test")
    """
    ctx = GraphContext(database)
    yield ctx


@asynccontextmanager
async def async_graph_context(database: Optional[Database] = None):
    """Async context manager for temporary graph context.

    Usage:
        async with async_graph_context(my_db) as ctx:
            node = await ctx.create_node(name="Test")
    """
    ctx = GraphContext(database)
    yield ctx


class TransactionUnavailable(RuntimeError):
    """The configured store cannot host a graph transaction."""


def _transaction_database(database: Optional[Any]) -> Any:
    """Unwrap observable/cache wrappers to the adapter that owns connections."""
    current = database
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if callable(getattr(current, "begin_transaction", None)):
            return current
        nested = getattr(current, "inner", None)
        if nested is None:
            break
        current = nested
    return database


@asynccontextmanager
async def graph_transaction(database: Optional[Any] = None):
    """Run Node and Edge writes in one ACID transaction.

    Opens the backend transaction, binds a :class:`GraphContext` to that
    handle, and makes it the task-local default so ``Node.create`` and
    ``Node.connect`` participate. Success commits; any exception rolls
    back every write in the block.

    Requires a backend that exposes ``begin_transaction``,
    ``commit_transaction``, and ``rollback_transaction`` (PostgreSQL and
    transaction-capable MongoDB deployments).

    Usage:
        async with graph_transaction(db) as ctx:
            parent = await Folder.create(name="inbox")
            child = await Note.create(title="hello")
            await parent.connect(child, edge=Contains)
    """
    db = _transaction_database(database)
    if db is None:
        probe = GraphContext()
        db = _transaction_database(probe.database)
    required = ("begin_transaction", "commit_transaction", "rollback_transaction")
    if not all(callable(getattr(db, name, None)) for name in required):
        raise TransactionUnavailable(
            "graph_transaction requires a database with begin/commit/rollback"
        )
    txn = await db.begin_transaction()
    if txn is None:
        raise TransactionUnavailable(
            "The configured deployment cannot start a native transaction"
        )
    ctx = GraphContext(txn)
    parent_ctx = _default_context_var.get() or _module_default_context
    ctx._transaction_cache_keys = set()
    identity_token = begin_request_identity_map()
    try:
        async with scoped_default_context_async(ctx):
            yield ctx
        await db.commit_transaction(txn)
    except BaseException:
        await db.rollback_transaction(txn)
        raise
    finally:
        end_request_identity_map(identity_token)
        touched = ctx._transaction_cache_keys
        ctx._transaction_cache_keys = None
        for entity_id in touched or ():
            await ctx._evict_from_cache(entity_id)
            if parent_ctx is not None:
                await parent_ctx._evict_from_cache(entity_id)


@asynccontextmanager
async def async_transaction_context(database: Optional[Any] = None):
    """Alias for :func:`graph_transaction`.

    The previous implementation opened a transaction but kept writing
    through the pool connection, so ``Node.create`` never joined the
    commit. Callers should use :func:`graph_transaction`.
    """
    async with graph_transaction(database) as ctx:
        yield ctx
