"""Simplified MongoDB database implementation.

Index creation
    By default, index creation uses background mode to avoid blocking database operations.
    This allows the database to remain operational during index creation, which is especially
    important for large collections. Background index creation is slower but non-blocking.
    Pass ``background=False`` to ``create_index()`` for foreground (blocking) builds.

    When ``create_index`` fails with MongoDB error **85** (IndexOptionsConflict — same index
    name, different options) or **86** (IndexKeySpecsConflict — same key pattern, different
    name), this implementation drops the conflicting index and retries, so schema changes
    in code can migrate existing databases without manual ``dropIndex`` steps.

    ``drop_deprecated_indexes(deprecated)`` removes named indexes listed by collection
    (e.g. orphan names from earlier releases). Host applications may call it during
    startup along with ``GraphContext.ensure_indexes`` for their entity types.
"""

import asyncio
import contextlib
import inspect
import logging
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import AsyncMongoClient
from pymongo.errors import (
    BulkWriteError,
    ConnectionFailure,
    DuplicateKeyError,
    OperationFailure,
    PyMongoError,
    ServerSelectionTimeoutError,
)

from jvspatial.db.database import BulkSaveResult, Database, InsertIfAbsentResult
from jvspatial.exceptions import DatabaseError
from jvspatial.utils.retry import retry_async

logger = logging.getLogger(__name__)


def _is_connection_error(exc: BaseException) -> bool:
    """Return True if the exception indicates a connection/network error worth retrying."""
    if isinstance(exc, (ConnectionFailure, ServerSelectionTimeoutError)):
        return True
    msg = str(exc).lower()
    return "connection closed" in msg or "connection refused" in msg


def _is_retryable_mongo_error(exc: BaseException) -> bool:
    """Predicate used by the shared retry helper for Mongo ops.

    Captures both the existing ``PyMongoError`` connection-error
    detection and the "Event loop is closed" ``RuntimeError`` we see
    when Motor reuses a stale loop reference across requests.
    """
    if isinstance(exc, RuntimeError):
        msg = str(exc).lower()
        return "event loop is closed" in msg or "closed" in msg
    if isinstance(exc, PyMongoError):
        return _is_connection_error(exc)
    return False


def _native_query(query: Dict[str, Any]) -> Dict[str, Any]:
    """Drop the jvspatial-only ``$fields`` from ``$text``.

    MongoDB's ``$text`` searches the collection's text index and rejects
    unknown keys; ``$fields`` names the searched fields for the other
    backends (Postgres tsvector expression, in-memory evaluation).
    """
    text = query.get("$text") if isinstance(query, dict) else None
    if isinstance(text, dict) and "$fields" in text:
        return {**query, "$text": {k: v for k, v in text.items() if k != "$fields"}}
    return query


async def _resolve_driver_result(value):
    """Bridge only driver methods whose coroutine signature changed."""
    return await value if inspect.isawaitable(value) else value


class MongoDB(Database):
    """Simplified MongoDB-based database implementation."""

    # Advertised capability. The adapter implements the transactional API;
    # actual transactional semantics also require a replica-set (or
    # ``sharded`` 4.2+) deployment. The class attribute stays ``True``
    # so callers branching on the static flag (the documented form) still
    # see "MongoDB supports transactions". Use :meth:`is_transactional`
    # for a runtime probe that honors the deployment topology
    # (audit §5.9 / SPEC §4.2).
    supports_transactions: bool = True
    supports_native_graph_paging: bool = True

    # Native BSON ascending sorts place null/missing before scalar values.
    _keyset_nulls_first = True

    def __init__(
        self,
        uri: str = "mongodb://localhost:27017",
        db_name: str = "jvdb",
        max_pool_size: Optional[int] = None,
        min_pool_size: Optional[int] = None,
        driver: str = "motor",
    ) -> None:
        """Initialize MongoDB database.

        Args:
            uri: MongoDB connection URI
            db_name: Database name
            max_pool_size: Maximum connections in pool (default: 10, Lambda-friendly)
            min_pool_size: Minimum connections in pool (default: 0, Lambda-friendly)
        """
        if driver not in ("motor", "pymongo"):
            raise ValueError("driver must be 'motor' or 'pymongo'")
        self.driver = driver
        self._client_event_loop: Optional[asyncio.AbstractEventLoop] = None
        self._cleanup_tasks: Set[asyncio.Future[Any]] = set()
        self.uri = uri
        self.db_name = db_name
        # Credentials and authentication options may select a distinct principal.
        # Keep those caches context-private and never derive keys from secrets.
        if (
            isinstance(uri, str)
            and uri
            and not any(marker in uri for marker in ("@", "?", "#"))
        ):
            self._entity_cache_identity = ("mongodb", uri, db_name)
        from jvspatial.env import env

        self.max_pool_size = (
            max_pool_size
            if max_pool_size is not None
            else (env("JVSPATIAL_MONGODB_MAX_POOL_SIZE", parse=int) or 10)
        )
        self.min_pool_size = (
            min_pool_size
            if min_pool_size is not None
            else (env("JVSPATIAL_MONGODB_MIN_POOL_SIZE", parse=int) or 0)
        )
        self._client: Optional[Any] = None
        self._db: Optional[Any] = None
        self._created_indexes: Dict[str, Set[str]] = (
            {}
        )  # collection -> set of index names
        # Memoized result of the transactional-topology probe — ``None``
        # until first checked, ``True`` if the deployment supports
        # transactions, ``False`` otherwise. See :meth:`is_transactional`.
        self._transactional_probe: Optional[bool] = None

    async def _ensure_connected(self) -> None:
        """Ensure database connection is established.

        This method handles event loop changes by detecting when the client
        was created with a different (or closed) event loop and recreating
        the connection as needed.
        """
        import asyncio

        # Early return if both client and db are already set (common in tests)
        if self._client is not None and self._db is not None:
            # Detect if this is a mock object (for testing) - if so, skip validation
            is_mock = (
                hasattr(self._client, "__class__")
                and hasattr(self._client.__class__, "__module__")
                and "mock" in self._client.__class__.__module__.lower()
            ) or type(self._client).__name__ in ("MagicMock", "Mock", "AsyncMock")

            # For mocks, always preserve the connection
            if is_mock:
                return

        # Check if client exists and event loop is still valid
        if self._client is not None:
            # Detect if this is a mock object (for testing) - mocks typically have __class__.__module__ == 'unittest.mock'
            # or are instances of MagicMock/Mock. Skip event loop validation for mocks.
            is_mock = (
                hasattr(self._client, "__class__")
                and hasattr(self._client.__class__, "__module__")
                and "mock" in self._client.__class__.__module__.lower()
            ) or type(self._client).__name__ in ("MagicMock", "Mock", "AsyncMock")

            if not is_mock:
                try:
                    # Get the current running event loop
                    current_loop = asyncio.get_running_loop()

                    # Check if the client's event loop is still valid
                    # Motor stores the loop in _io_loop attribute
                    if (
                        hasattr(self._client, "_io_loop")
                        or self._client_event_loop is not None
                    ):
                        client_loop = (
                            self._client._io_loop
                            if self.driver == "motor"
                            else self._client_event_loop
                        )
                        # If loops don't match or client loop is closed, recreate
                        if client_loop is not current_loop:
                            # Different event loop - need to recreate client
                            logger.debug(
                                "MongoDB client created with different event loop, recreating connection"
                            )
                            with contextlib.suppress(Exception):
                                await _resolve_driver_result(
                                    self._client.close()
                                )  # Close old driver resources
                            self._client = None
                            self._db = None
                        elif (
                            hasattr(client_loop, "is_closed")
                            and client_loop.is_closed()
                        ):
                            # Event loop is closed - recreate client
                            logger.debug(
                                "MongoDB client event loop is closed, recreating connection"
                            )
                            with contextlib.suppress(Exception):
                                await _resolve_driver_result(
                                    self._client.close()
                                )  # Close old driver resources
                            self._client = None
                            self._db = None
                except RuntimeError:
                    # No running event loop - this shouldn't happen in async context
                    # but if it does, only recreate if not a mock (mocks should be preserved)
                    if not is_mock:
                        logger.debug(
                            "No running event loop detected, recreating MongoDB connection"
                        )
                        if self._client:
                            with contextlib.suppress(Exception):
                                await _resolve_driver_result(
                                    self._client.close()
                                )  # Close old driver resources
                        self._client = None
                        self._db = None
            # If it's a mock, preserve the existing connection

        # Create new client if needed (but not if we have a mock)
        if self._client is None:
            client_class = (
                AsyncIOMotorClient if self.driver == "motor" else AsyncMongoClient
            )
            self._client = client_class(
                self.uri,
                maxPoolSize=self.max_pool_size,
                minPoolSize=self.min_pool_size,
                maxIdleTimeMS=60000,  # Close idle connections before DocumentDB timeout
            )
            self._client_event_loop = asyncio.get_running_loop()
            self._db = self._client[self.db_name]

        # Ensure _db is set if client exists but _db is None (shouldn't happen, but be defensive)
        if self._client is not None and self._db is None:
            self._db = self._client[self.db_name]

    def _drop_connection_on_retry(
        self, exc: BaseException, attempt: int, sleep_for: float
    ) -> None:
        """``on_retry`` hook that resets the cached client/db.

        Called by :func:`retry_async` between failed attempts. The
        next call to :meth:`_ensure_connected` (which the operation
        re-runs at the top) will re-establish the connection.
        """
        logger.debug(
            "MongoDB op retry %d after %s; resetting client (sleep=%.3fs)",
            attempt,
            type(exc).__name__,
            sleep_for,
        )
        if self._client is not None:
            closing = self._client.close()
            if inspect.isawaitable(closing):
                task = asyncio.ensure_future(closing)
                self._cleanup_tasks.add(task)
                task.add_done_callback(self._cleanup_tasks.discard)
        self._client = None
        self._db = None
        self._client_event_loop = None

    async def _run_with_reconnect(
        self, op_name: str, coro_factory: Callable[[], Awaitable[Any]]
    ) -> Any:
        """Execute ``coro_factory()`` with one reconnect-on-fail retry.

        Any non-retryable exception is wrapped in
        :class:`DatabaseError`. Retry semantics match the previous
        per-method implementations: 2 attempts total (one original +
        one retry), connection state reset between them.
        """
        from .database import _record_io_metric

        async def attempt():
            _record_io_metric("driver_attempts")
            return await coro_factory()

        def retrying(*args: Any) -> None:
            _record_io_metric("retry_count")
            self._drop_connection_on_retry(*args)

        try:
            return await retry_async(
                attempt,
                retry_on=_is_retryable_mongo_error,
                max_attempts=2,
                base_delay=0.0,
                max_delay=0.0,
                jitter=False,
                on_retry=retrying,
            )
        except (RuntimeError, PyMongoError) as e:
            raise DatabaseError(f"MongoDB {op_name} error: {e}") from e

    async def save(self, collection: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """Save a record to the database."""
        # Ensure record has an ID before we hand the closure to the
        # retry helper so the second attempt sees the same payload.
        if "_id" not in data and "id" not in data:
            import uuid

            uuid_obj = uuid.uuid4()
            # Handle both real UUID objects and mocks (for testing)
            if hasattr(uuid_obj, "hex"):
                hex_value = getattr(uuid_obj, "hex", None)
                if hex_value and isinstance(hex_value, str):
                    data["_id"] = hex_value
                else:
                    data["_id"] = str(uuid_obj)
            else:
                data["_id"] = str(uuid_obj)
        elif "id" in data and "_id" not in data:
            data["_id"] = data["id"]

        async def _save_op() -> Dict[str, Any]:
            await self._ensure_connected()
            if self._db is None:
                raise DatabaseError("MongoDB database connection not established")
            collection_obj = self._db[collection]
            await collection_obj.replace_one({"_id": data["_id"]}, data, upsert=True)
            return data

        return await self._run_with_reconnect("save", _save_op)

    async def insert_if_absent(
        self,
        collection: str,
        data: Dict[str, Any],
        *,
        conflict_target: str = "id",
    ) -> InsertIfAbsentResult:
        """Insert via ``insert_one``; on DuplicateKeyError, ``find_one`` winner."""
        record_id = self._validate_insert_if_absent(data, conflict_target)
        payload = dict(data)
        payload["id"] = record_id
        if "_id" not in payload:
            payload["_id"] = record_id

        async def _insert_op() -> InsertIfAbsentResult:
            await self._ensure_connected()
            if self._db is None:
                raise DatabaseError("MongoDB database connection not established")
            collection_obj = self._db[collection]
            try:
                await collection_obj.insert_one(payload)
                return InsertIfAbsentResult(record=payload, created=True)
            except DuplicateKeyError:
                existing = await collection_obj.find_one({"_id": record_id})
                if existing is None:
                    # Rare: conflict on a secondary unique index, not _id
                    existing = await collection_obj.find_one({"id": record_id})
                if existing is None:
                    raise DatabaseError(
                        "insert_if_absent hit DuplicateKeyError but no row "
                        f"with id={record_id!r} exists in collection "
                        f"{collection!r}"
                    )
                return InsertIfAbsentResult(record=existing, created=False)

        return await self._run_with_reconnect("insert_if_absent", _insert_op)

    async def get(self, collection: str, id: str) -> Optional[Dict[str, Any]]:
        """Retrieve a record by ID."""

        async def _get_op() -> Optional[Dict[str, Any]]:
            await self._ensure_connected()
            if self._db is None:
                raise DatabaseError("MongoDB database connection not established")
            collection_obj = self._db[collection]
            return await collection_obj.find_one({"_id": id})

        return await self._run_with_reconnect("get", _get_op)

    async def delete(self, collection: str, id: str) -> None:
        """Delete a record by ID."""

        async def _delete_op() -> None:
            await self._ensure_connected()
            if self._db is None:
                raise DatabaseError("MongoDB database connection not established")
            collection_obj = self._db[collection]
            await collection_obj.delete_one({"_id": id})

        await self._run_with_reconnect("delete", _delete_op)

    async def strip_node_edges(
        self,
        collection: str = "node",
        *,
        batch_size: int = 5000,
        dry_run: bool = False,
    ) -> int:
        """Remove the legacy ``edges`` array from node documents.

        Batched ``$unset`` — idempotent and safe to run while the application
        serves traffic (saves never write the array back).

        Returns:
            Documents stripped, or — with ``dry_run`` — documents that still
            carry the array.
        """
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1, got {batch_size}")
        legacy = {"edges": {"$exists": True}}

        async def _strip_op() -> int:
            await self._ensure_connected()
            if self._db is None:
                raise DatabaseError("MongoDB database connection not established")
            collection_obj = self._db[collection]
            if dry_run:
                return int(await collection_obj.count_documents(legacy))
            stripped = 0
            while True:
                ids = [
                    doc["_id"]
                    async for doc in collection_obj.find(legacy, {"_id": 1}).limit(
                        batch_size
                    )
                ]
                if not ids:
                    return stripped
                result = await collection_obj.update_many(
                    {"_id": {"$in": ids}}, {"$unset": {"edges": ""}}
                )
                stripped += int(result.modified_count)

        return int(await self._run_with_reconnect("strip_node_edges", _strip_op))

    @staticmethod
    def _connected_pipeline(
        node_collection: str,
        start_id: str,
        *,
        direction: str,
        edge_entities: Optional[Sequence[str]],
        node_entities: Optional[Sequence[str]],
        edge_query: Optional[Dict[str, Any]],
        node_query: Optional[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        """Aggregation over the edge collection yielding neighbour node documents.

        One edge type in one direction streams edge → ``$lookup`` → node (the
        ``(source, target, entity)`` unique index makes it duplicate-free, so a
        trailing ``$limit`` stops early). Otherwise neighbour ids are grouped
        first so each neighbour appears once.
        """
        if direction not in ("out", "in", "both"):
            raise ValueError(
                f"direction must be 'out', 'in' or 'both', got {direction!r}"
            )
        endpoints: Dict[str, Dict[str, Any]] = {
            "out": {"source": start_id},
            "in": {"target": start_id},
            "both": {"$or": [{"source": start_id}, {"target": start_id}]},
        }
        edge_match: List[Dict[str, Any]] = [endpoints[direction]]
        if edge_entities is not None:
            edge_match.append({"entity": {"$in": list(edge_entities)}})
        if edge_query:
            edge_match.append(edge_query)
        far: Any = {
            "out": "$target",
            "in": "$source",
            "both": {"$cond": [{"$eq": ["$source", start_id]}, "$target", "$source"]},
        }[direction]
        pipeline: List[Dict[str, Any]] = [
            {"$match": {"$and": edge_match}},
            {"$project": {"_far": far}},
        ]
        if direction == "both" or edge_entities is None or len(edge_entities) != 1:
            pipeline.append({"$group": {"_id": "$_far"}})
            local_field = "_id"
        else:
            local_field = "_far"
        pipeline += [
            {
                "$lookup": {
                    "from": node_collection,
                    "localField": local_field,
                    "foreignField": "_id",
                    "as": "_n",
                }
            },
            {"$unwind": "$_n"},
            {"$replaceRoot": {"newRoot": "$_n"}},
        ]
        node_match: List[Dict[str, Any]] = []
        if node_entities is not None:
            node_match.append({"entity": {"$in": list(node_entities)}})
        if node_query:
            node_match.append(node_query)
        if node_match:
            pipeline.append({"$match": {"$and": node_match}})
        return pipeline

    async def find_connected_nodes(
        self,
        node_collection: str,
        edge_collection: str,
        start_id: str,
        *,
        direction: str = "out",
        edge_entity: Optional[str] = None,
        edge_entities: Optional[Sequence[str]] = None,
        node_entities: Optional[Sequence[str]] = None,
        edge_query: Optional[Dict[str, Any]] = None,
        node_query: Optional[Dict[str, Any]] = None,
        sort: Optional[List[Tuple[str, int]]] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Single-hop neighbours of ``start_id`` in one aggregation round trip.

        Same contract as ``PostgresDB.find_connected_nodes``: entity lists and
        record-path queries filter the edge / node side, ``sort`` / ``limit``
        apply to neighbours.
        """
        if edge_entities is None and edge_entity is not None:
            edge_entities = [edge_entity]
        pipeline = self._connected_pipeline(
            node_collection,
            start_id,
            direction=direction,
            edge_entities=edge_entities,
            node_entities=node_entities,
            edge_query=edge_query,
            node_query=node_query,
        )
        if sort:
            order: Dict[str, int] = {}
            for field, direction_ in sort:
                order[field] = direction_
            order.setdefault("_id", 1)
            pipeline.append({"$sort": order})
        if limit is not None:
            pipeline.append({"$limit": int(limit)})

        async def _op() -> List[Dict[str, Any]]:
            await self._ensure_connected()
            if self._db is None:
                raise DatabaseError("MongoDB database connection not established")
            cursor = await _resolve_driver_result(
                self._db[edge_collection].aggregate(pipeline)
            )
            return await cursor.to_list(length=None)

        return await self._run_with_reconnect("find_connected_nodes", _op)

    async def count_connected_nodes(
        self,
        node_collection: str,
        edge_collection: str,
        start_id: str,
        *,
        direction: str = "out",
        edge_entities: Optional[Sequence[str]] = None,
        node_entities: Optional[Sequence[str]] = None,
        edge_query: Optional[Dict[str, Any]] = None,
        node_query: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Count of the neighbours :meth:`find_connected_nodes` would return."""
        pipeline = self._connected_pipeline(
            node_collection,
            start_id,
            direction=direction,
            edge_entities=edge_entities,
            node_entities=node_entities,
            edge_query=edge_query,
            node_query=node_query,
        )
        pipeline.append({"$count": "n"})

        async def _op() -> int:
            await self._ensure_connected()
            if self._db is None:
                raise DatabaseError("MongoDB database connection not established")
            cursor = await _resolve_driver_result(
                self._db[edge_collection].aggregate(pipeline)
            )
            rows = await cursor.to_list(1)
            return int(rows[0]["n"]) if rows else 0

        return int(await self._run_with_reconnect("count_connected_nodes", _op))

    async def find(
        self,
        collection: str,
        query: Dict[str, Any],
        *,
        limit: Optional[int] = None,
        sort: Optional[List[Tuple[str, int]]] = None,
    ) -> List[Dict[str, Any]]:
        """Find records matching a query."""

        if limit == 0:
            return []

        async def _find_op() -> List[Dict[str, Any]]:
            await self._ensure_connected()
            if self._db is None:
                raise DatabaseError("MongoDB database connection not established")
            collection_obj = self._db[collection]
            cursor = collection_obj.find(_native_query(query))
            if sort:
                cursor = cursor.sort(sort)
            if limit is not None:
                cursor = cursor.limit(limit)
            return await cursor.to_list(length=None)

        return await self._run_with_reconnect("find", _find_op)

    async def count_incident_edges(
        self, collection: str, node_ids: List[str]
    ) -> Dict[str, int]:
        """Count incident edges per requested node, counting self-loops once."""
        counts = dict.fromkeys(node_ids, 0)
        if not counts:
            return counts
        pipeline = [
            {
                "$match": {
                    "$or": [
                        {"source": {"$in": list(counts)}},
                        {"target": {"$in": list(counts)}},
                    ]
                }
            },
            {"$project": {"endpoints": {"$setUnion": [["$source", "$target"], []]}}},
            {"$unwind": "$endpoints"},
            {"$match": {"endpoints": {"$in": list(counts)}}},
            {"$group": {"_id": "$endpoints", "n": {"$sum": 1}}},
        ]

        async def operation():
            await self._ensure_connected()
            cursor = await _resolve_driver_result(
                self._db[collection].aggregate(pipeline)
            )
            try:
                return await cursor.to_list(None)
            finally:
                await cursor.close()

        counts.update(
            {
                row["_id"]: row["n"]
                for row in await self._run_with_reconnect(
                    "count_incident_edges", operation
                )
            }
        )
        return counts

    async def find_iter(
        self, collection, query, *, sort=None, batch_size=100, cursor=None
    ):
        """Stream native cursor records with validated keyset continuation."""
        from .database import _keyset_condition, _keyset_sort_fields, decode_cursor

        if (
            isinstance(batch_size, bool)
            or not isinstance(batch_size, int)
            or batch_size < 1
        ):
            raise ValueError("batch_size must be a positive integer")
        fields = _keyset_sort_fields(sort)
        after = _keyset_condition(fields, decode_cursor(cursor), nulls_first=True)
        predicate = {"$and": [query, after]} if after and query else after or query
        await self._ensure_connected()
        wire_cursor = (
            self._db[collection]
            .find(_native_query(predicate))
            .sort(fields)
            .batch_size(batch_size)
        )
        try:
            async for record in wire_cursor:
                yield record
        finally:
            await wire_cursor.close()

    async def find_ids(
        self,
        collection: str,
        query: Dict[str, Any],
        *,
        limit: Optional[int] = None,
        sort: Optional[List[Tuple[str, int]]] = None,
        offset: int = 0,
    ) -> List[str]:
        """Native ID projection with server-side skip/limit and sorting."""
        from .database import _keyset_sort_fields

        if limit == 0:
            return []
        if offset < 0 or (limit is not None and limit < 0):
            raise ValueError("offset and limit must be nonnegative")
        if limit == 0:
            return []

        async def find() -> List[str]:
            await self._ensure_connected()
            if self._db is None:
                raise DatabaseError("MongoDB database connection not established")
            cursor = self._db[collection].find(_native_query(query), {"id": 1})
            cursor = cursor.sort(_keyset_sort_fields(sort)).skip(offset)
            if limit is not None:
                cursor = cursor.limit(limit)
            return [
                str(r["id"] if "id" in r else r["_id"])
                for r in await cursor.to_list(length=None)
            ]

        return await self._run_with_reconnect("find_ids", find)

    async def find_many(
        self, collection: str, ids: List[str]
    ) -> Dict[str, Dict[str, Any]]:
        """Bulk fetch via a single ``find({"_id": {"$in": ids}})``.

        Returns ``{id: record}`` for ids that exist; missing ids are
        absent from the result. De-duplicates the input id list.
        """
        if not ids:
            return {}
        await self._ensure_connected()
        if self._db is None:
            raise DatabaseError("MongoDB database connection not established")
        unique_ids = list(dict.fromkeys(ids))
        try:
            collection_obj = self._db[collection]
            cursor = collection_obj.find({"_id": {"$in": unique_ids}})
            docs = await cursor.to_list(length=None)
        except (RuntimeError, PyMongoError) as e:
            # Reuse the existing reconnect-on-stale pattern by deferring
            # to the base class default if the wire fails. The base
            # falls back to N serial get() calls which themselves
            # already handle reconnect.
            if isinstance(e, RuntimeError) and "closed" not in str(e).lower():
                raise DatabaseError(f"MongoDB find_many error: {e}") from e
            if isinstance(e, PyMongoError) and not _is_connection_error(e):
                raise DatabaseError(f"MongoDB find_many error: {e}") from e
            self._client = None
            self._db = None
            await self._ensure_connected()
            if self._db is None:
                raise DatabaseError(
                    "Failed to establish MongoDB connection after retry"
                )
            collection_obj = self._db[collection]
            cursor = collection_obj.find({"_id": {"$in": unique_ids}})
            docs = await cursor.to_list(length=None)
        return {str(doc["_id"]): doc for doc in docs}

    async def bulk_save(self, collection: str, records: List[Dict[str, Any]]) -> int:
        """Native unordered bulk write; use detailed outcomes for partial success."""
        result = await self.bulk_save_detailed(collection, records)
        if result.failed_ids:
            raise DatabaseError(
                f"MongoDB bulk_save failed for {len(result.failed_ids)} records"
            )
        return result.saved

    async def bulk_save_detailed(
        self, collection: str, records: List[Dict[str, Any]]
    ) -> BulkSaveResult:
        """Use one native bulk operation with honest per-record failure IDs."""
        if not records:
            return BulkSaveResult(0, 0, [])
        for index, record in enumerate(records):
            if "id" not in record:
                raise ValueError(
                    f"bulk_save: record at index {index} has no 'id' field"
                )
        from pymongo import ReplaceOne

        # Ordered writes for duplicate IDs retain input ordering; otherwise
        # independent records can use the faster unordered native operation.
        ids = [str(r.get("_id", r["id"])) for r in records]
        duplicate_ids = len(set(ids)) != len(ids)
        docs = [dict(r, _id=r.get("_id", r["id"])) for r in records]
        ops = [ReplaceOne({"_id": doc["_id"]}, doc, upsert=True) for doc in docs]

        async def write() -> BulkSaveResult:
            await self._ensure_connected()
            if self._db is None:
                raise DatabaseError("MongoDB database connection not established")
            try:
                result = await self._db[collection].bulk_write(
                    ops, ordered=duplicate_ids
                )
                return BulkSaveResult(
                    len(records),
                    int(result.upserted_count) + int(result.matched_count),
                    [],
                )
            except BulkWriteError as exc:
                details = exc.details
                errors = {int(e["index"]) for e in details.get("writeErrors", [])}
                if details.get("writeConcernErrors"):
                    # Durability is uncertain for every attempted write.
                    errors = set(range(len(records)))
                elif duplicate_ids and errors:
                    # Ordered bulk stops at its first failure.
                    errors.update(range(min(errors), len(records)))
                if not errors:
                    raise DatabaseError(
                        "MongoDB bulk result has no identifiable outcome"
                    ) from exc
                return BulkSaveResult(
                    len(records),
                    len(records) - len(errors),
                    [str(records[i]["id"]) for i in sorted(errors)],
                )

        return await self._run_with_reconnect("bulk_save_detailed", write)

    async def find_one_and_delete(
        self, collection: str, query: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Atomically find and delete the first record matching a query.

        Uses MongoDB native find_one_and_delete for atomicity. Returns the
        deleted document if found, None otherwise. Useful for work claiming
        (e.g., batch processing) where only one consumer should succeed.
        """
        await self._ensure_connected()

        if self._db is None:
            raise DatabaseError("MongoDB database connection not established")

        try:
            collection_obj = self._db[collection]
            return await collection_obj.find_one_and_delete(query)
        except RuntimeError as e:
            if "Event loop is closed" in str(e) or "closed" in str(e).lower():
                logger.debug(
                    "Event loop closed during operation, recreating MongoDB connection"
                )
                self._client = None
                self._db = None
                await self._ensure_connected()
                if self._db is None:
                    raise DatabaseError(
                        "Failed to establish MongoDB connection after retry"
                    )
                collection_obj = self._db[collection]
                return await collection_obj.find_one_and_delete(query)
            raise DatabaseError(f"MongoDB find_one_and_delete error: {e}") from e
        except PyMongoError as e:
            if _is_connection_error(e):
                logger.debug(
                    "MongoDB connection error during find_one_and_delete, recreating and retrying: %s",
                    e,
                )
                self._client = None
                self._db = None
                await self._ensure_connected()
                if self._db is None:
                    raise DatabaseError(
                        "Failed to establish MongoDB connection after retry"
                    )
                collection_obj = self._db[collection]
                return await collection_obj.find_one_and_delete(query)
            raise DatabaseError(f"MongoDB find_one_and_delete error: {e}") from e

    async def count(
        self,
        collection: str,
        query: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Count records using MongoDB's native count_documents / estimated_document_count.

        This is an O(1) server-side operation rather than the base-class
        ``find + len`` fallback.
        """
        await self._ensure_connected()
        if self._db is None:
            raise DatabaseError("MongoDB database connection not established")
        q = query or {}
        try:
            collection_obj = self._db[collection]
            if not q:
                # estimated_document_count is the fastest path for full counts.
                return await collection_obj.estimated_document_count()
            return await collection_obj.count_documents(_native_query(q))
        except PyMongoError as e:
            if _is_connection_error(e):
                logger.debug(
                    "MongoDB connection error during count, recreating and retrying: %s",
                    e,
                )
                self._client = None
                self._db = None
                await self._ensure_connected()
                if self._db is None:
                    raise DatabaseError(
                        "Failed to establish MongoDB connection after retry"
                    )
                collection_obj = self._db[collection]
                if not q:
                    return await collection_obj.estimated_document_count()
                return await collection_obj.count_documents(_native_query(q))
            raise DatabaseError(f"MongoDB count error: {e}") from e

    async def find_one_and_update(
        self,
        collection: str,
        query: Dict[str, Any],
        update: Dict[str, Any],
        upsert: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Atomically find and update the first record matching a query.

        Uses MongoDB native find_one_and_update with ReturnDocument.AFTER.
        Supports update operators: $push, $set, $setOnInsert, etc. Returns the
        updated document (or the newly created document when upsert=True).
        """
        from pymongo import ReturnDocument

        await self._ensure_connected()

        if self._db is None:
            raise DatabaseError("MongoDB database connection not established")

        try:
            collection_obj = self._db[collection]
            return await collection_obj.find_one_and_update(
                query,
                update,
                upsert=upsert,
                return_document=ReturnDocument.AFTER,
            )
        except RuntimeError as e:
            if "Event loop is closed" in str(e) or "closed" in str(e).lower():
                logger.debug(
                    "Event loop closed during operation, recreating MongoDB connection"
                )
                self._client = None
                self._db = None
                await self._ensure_connected()
                if self._db is None:
                    raise DatabaseError(
                        "Failed to establish MongoDB connection after retry"
                    )
                collection_obj = self._db[collection]
                return await collection_obj.find_one_and_update(
                    query,
                    update,
                    upsert=upsert,
                    return_document=ReturnDocument.AFTER,
                )
            raise DatabaseError(f"MongoDB find_one_and_update error: {e}") from e
        except PyMongoError as e:
            if _is_connection_error(e):
                logger.debug(
                    "MongoDB connection error during find_one_and_update, "
                    "recreating and retrying: %s",
                    e,
                )
                self._client = None
                self._db = None
                await self._ensure_connected()
                if self._db is None:
                    raise DatabaseError(
                        "Failed to establish MongoDB connection after retry"
                    )
                collection_obj = self._db[collection]
                return await collection_obj.find_one_and_update(
                    query,
                    update,
                    upsert=upsert,
                    return_document=ReturnDocument.AFTER,
                )
            raise DatabaseError(f"MongoDB find_one_and_update error: {e}") from e

    async def create_index(
        self,
        collection: str,
        field_or_fields: Union[str, List[Tuple[str, int]]],
        unique: bool = False,
        **kwargs: Any,
    ) -> None:
        """Create an index on the specified field(s).

        Args:
            collection: Collection name
            field_or_fields: Single field name (str) or list of (field_name, direction) tuples for compound indexes
            unique: Whether the index should enforce uniqueness
            **kwargs: Additional MongoDB-specific options (e.g., expireAfterSeconds for TTL indexes).
                     By default, background=True is used for non-blocking index creation.
                     Pass background=False to use foreground (blocking) index creation.

        Raises:
            DatabaseError: If index creation fails
        """
        await self._ensure_connected()

        if self._db is None:
            raise DatabaseError("MongoDB database connection not established")

        try:
            collection_obj = self._db[collection]

            # Initialize index tracking for this collection if needed
            if collection not in self._created_indexes:
                self._created_indexes[collection] = set()

            kwargs = dict(kwargs)
            # Custom index name (e.g. from @compound_index name=) so partial indexes
            # do not collide with legacy auto-generated names in MongoDB.
            name_override = kwargs.pop("name", None)

            # Build index specification
            if isinstance(field_or_fields, str):
                # Single field index
                index_spec = [(field_or_fields, 1)]
                index_name = name_override or f"{field_or_fields}_1"
            else:
                # Compound index
                index_spec = field_or_fields
                if name_override:
                    index_name = name_override
                else:
                    index_name = "_".join(
                        f"{field}_{direction}" for field, direction in index_spec
                    )

            # Check if index already exists
            if index_name in self._created_indexes[collection]:
                return  # Index already created

            # Build index options
            index_options: Dict[str, Any] = {}
            if unique:
                index_options["unique"] = True
            if "expireAfterSeconds" in kwargs:
                index_options["expireAfterSeconds"] = kwargs["expireAfterSeconds"]

            # Use background index creation by default to avoid blocking operations
            # This allows the database to remain operational during index creation
            # Can be overridden by passing background=False in kwargs
            index_options["background"] = kwargs.get("background", True)

            # Add any other MongoDB-specific options
            for key, value in kwargs.items():
                if key not in ("expireAfterSeconds", "background"):  # Already handled
                    index_options[key] = value

            # Create the index, auto-dropping if options have changed since last run
            try:
                await collection_obj.create_index(
                    index_spec, name=index_name, **index_options
                )
            except OperationFailure as e:
                if e.code == 85:  # IndexOptionsConflict: same name, different options
                    logger.info(
                        f"Index '{index_name}' on '{collection}' exists with "
                        f"different options; dropping and recreating"
                    )
                    try:
                        await collection_obj.drop_index(index_name)
                    except OperationFailure as drop_err:
                        if drop_err.code != 27:  # 27 = IndexNotFound — already gone
                            raise DatabaseError(
                                f"MongoDB index drop error: {drop_err}"
                            ) from drop_err
                    await collection_obj.create_index(
                        index_spec, name=index_name, **index_options
                    )
                elif (
                    e.code == 86
                ):  # IndexKeySpecsConflict: same key pattern, different name
                    # The conflicting index has the same key pattern but a different
                    # name. Scan index_information() to find it and drop by actual name.
                    existing_indexes = await collection_obj.index_information()
                    spec_keys = [(f, d) for f, d in index_spec]
                    conflicting_name = None
                    for ex_name, ex_info in existing_indexes.items():
                        ex_keys = list(ex_info.get("key", {}).items())
                        if ex_keys == spec_keys and ex_name != index_name:
                            conflicting_name = ex_name
                            break
                    if conflicting_name:
                        logger.info(
                            f"Index '{conflicting_name}' on '{collection}' has the "
                            f"same key pattern as '{index_name}'; replacing with "
                            f"updated definition"
                        )
                        await collection_obj.drop_index(conflicting_name)
                    else:
                        logger.warning(
                            f"IndexKeySpecsConflict for '{index_name}' on "
                            f"'{collection}' but no conflicting index found by key "
                            f"scan; attempting create anyway"
                        )
                    await collection_obj.create_index(
                        index_spec, name=index_name, **index_options
                    )
                else:
                    raise DatabaseError(f"MongoDB index creation error: {e}") from e

            # Track that we created this index
            self._created_indexes[collection].add(index_name)

            logger.debug(
                f"Created index '{index_name}' on collection '{collection}' "
                f"(unique={unique}, options={index_options})"
            )

        except PyMongoError as e:
            raise DatabaseError(f"MongoDB index creation error: {e}") from e

    async def is_transactional(self) -> bool:
        """Return True only when the deployment supports MongoDB transactions.

        Probes the cluster topology on first call (``hello`` admin command)
        and caches the result on the instance. Standalone deployments and
        DocumentDB instances without transaction support return ``False``;
        replica sets (single- or multi-node) and sharded clusters at
        version 4.2+ return ``True``.

        Use this instead of branching on the static
        :attr:`supports_transactions` class attribute when the caller
        intends to actually open a transaction (audit §5.9 / SPEC §4.2).
        """
        if self._transactional_probe is not None:
            return self._transactional_probe
        await self._ensure_connected()
        if self._client is None:
            self._transactional_probe = False
            return False
        try:
            info = await self._client.admin.command("hello")
            # Replica sets expose ``setName``; sharded clusters expose
            # ``msg: "isdbgrid"``. Standalone deployments have neither.
            is_replica_set = bool(info.get("setName"))
            is_mongos = info.get("msg") == "isdbgrid"
            self._transactional_probe = is_replica_set or is_mongos
        except Exception:
            logger.debug(
                "MongoDB transaction-support probe failed; treating as "
                "non-transactional",
                exc_info=True,
            )
            self._transactional_probe = False
        return self._transactional_probe

    async def begin_transaction(self):
        """Start a MongoDB transaction (requires replica set).

        Returns a ``MongoDBTransaction`` whose session is bound to a
        ``start_transaction`` call.  If the deployment does not support
        transactions (standalone / DocumentDB without transactions), the
        returned object will be ``None``. Callers requiring atomicity must
        reject that case rather than perform unprotected writes.
        """
        from jvspatial.db.transaction import MongoDBTransaction

        await self._ensure_connected()
        if self._client is None or self._db is None:
            return None
        # Refuse to attempt a transaction on a topology that does not
        # support it — saves an exception round-trip on every call after
        # the first (audit §5.9).
        if not await self.is_transactional():
            return None
        try:
            import uuid

            session = await _resolve_driver_result(self._client.start_session())
            await _resolve_driver_result(session.start_transaction())
            return MongoDBTransaction(str(uuid.uuid4()), session, self._db)
        except Exception:
            logger.debug("Transactions not available on this deployment", exc_info=True)
            # Cache the negative probe so subsequent calls short-circuit.
            self._transactional_probe = False
            return None

    async def commit_transaction(self, txn) -> None:
        """Commit the given transaction and end its session."""
        if txn is not None:
            await txn.commit()
            await _resolve_driver_result(txn.session.end_session())

    async def rollback_transaction(self, txn) -> None:
        """Roll back the given transaction and end its session."""
        if txn is not None:
            await txn.rollback()
            await _resolve_driver_result(txn.session.end_session())

    async def drop_deprecated_indexes(self, deprecated: Dict[str, List[str]]) -> None:
        """Drop indexes that have been removed or renamed in code.

        Silently skips indexes that no longer exist (IndexNotFound). Any other
        error is logged as a warning so that startup can continue.

        Args:
            deprecated: Mapping of collection name to list of index names to drop.
                        Example: ``{"node": ["conv_id_only", "context.session_id_1"]}``
        """
        await self._ensure_connected()
        if self._db is None:
            return
        for collection, names in deprecated.items():
            coll = self._db[collection]
            for name in names:
                try:
                    await coll.drop_index(name)
                    logger.info(f"Dropped deprecated index '{name}' on '{collection}'")
                except OperationFailure as ex:
                    if ex.code == 27:  # IndexNotFound — already removed, fine
                        pass
                    else:
                        logger.warning(
                            f"Could not drop deprecated index '{name}' on "
                            f"'{collection}': {ex}"
                        )

    async def close(self) -> None:
        """Close the database connection."""
        if self._client is not None:
            await _resolve_driver_result(self._client.close())
            self._client = None
            self._db = None
            self._created_indexes.clear()
        if self._cleanup_tasks:
            await asyncio.gather(*self._cleanup_tasks, return_exceptions=True)
        self._client_event_loop = None
