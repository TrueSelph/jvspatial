"""SQLite database implementation for jvspatial.

This module provides a lightweight SQLite-based database implementation that
conforms to the simplified Database interface used throughout jvspatial. Data
is stored in a single table with JSON payloads to maintain compatibility with
the JSON database structure and query behaviour.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import re
import uuid
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from ._sqlite_translate import (
    translate_partial_filter_expression,
    translate_query,
    translate_sort,
)
from .database import (
    BulkSaveResult,
    Database,
    InsertIfAbsentResult,
    finalize_find_results,
)
from .query import QueryEngine

logger = logging.getLogger(__name__)

try:
    import aiosqlite
except ImportError:  # pragma: no cover - handled by raising in __init__
    aiosqlite = None  # type: ignore[assignment]

if TYPE_CHECKING:  # pragma: no cover - typing only
    from aiosqlite import Connection


class SQLiteDB(Database):
    """SQLite-based database implementation.

    Stores records in a single table and keeps payloads as JSON to mirror the
    structure used by other database backends.

    Index Creation Behavior:
        SQLite index creation is synchronous and blocks until the index is built.
        For typical use cases with small to medium datasets, index creation is very fast
        (milliseconds to seconds). For very large databases, index creation may take longer
        but is generally much faster than DynamoDB GSI creation.

    Connection model:
        One persistent ``aiosqlite`` connection per :class:`SQLiteDB`
        instance, created lazily on first use and held until :meth:`close`.
        We do not pool connections: SQLite is in-process and the cost of
        opening a new connection is negligible, while WAL mode already
        gives us reader/writer parallelism (concurrent readers, one
        writer) on the single connection.

        Writes are serialized through ``self._lock`` (an
        :class:`asyncio.Lock`). Reads run unlocked to take advantage of
        WAL.

        The single-connection model assumes a single event loop per
        :class:`SQLiteDB` instance. Sharing a single instance across
        loops is not supported -- if you need that, instantiate one
        :class:`SQLiteDB` per loop. (Mongo and DynamoDB adapters have
        explicit cross-loop handling because they speak to a network
        service; SQLite does not.)
    """

    supports_native_graph_paging: bool = True

    def __init__(
        self,
        db_path: Optional[Union[str, Path]] = None,
        timeout: float = 5.0,
        journal_mode: str = "WAL",
        synchronous: str = "NORMAL",
        fallback_scan_limit: Optional[int] = None,
    ) -> None:
        if aiosqlite is None:  # pragma: no cover - exercised when dependency missing
            raise ImportError(
                "aiosqlite is required for SQLite support. "
                "Install it with: pip install aiosqlite"
            )

        if db_path is None:
            db_path = "jvdb/sqlite/jvspatial.db"

        # Handle :memory: special case
        if str(db_path) == ":memory:":
            self.db_path_str = ":memory:"
            self.db_path = Path(":memory:")  # Keep for compatibility
        else:
            # Convert to Path and resolve to absolute path
            path_obj = Path(db_path)
            # Always resolve to get absolute path for consistency
            # This handles both absolute and relative paths correctly
            self.db_path = path_obj.resolve()

            # Directory creation happens asynchronously on first connection.

            # Store as string for aiosqlite
            self.db_path_str = str(self.db_path)
            self._entity_cache_identity = ("sqlite", self.db_path_str)

        from .database import _validate_scan_limit

        self.fallback_scan_limit = _validate_scan_limit(fallback_scan_limit)
        self.timeout = timeout
        self.journal_mode = journal_mode
        self.synchronous = synchronous

        self._connection: Optional["Connection"] = None
        self._lock = asyncio.Lock()
        self._initialized = False
        self._created_indexes: Dict[str, Set[str]] = (
            {}
        )  # collection -> set of index names
        # The event loop that owns ``self._connection``. ``aiosqlite``
        # binds its connection to a single loop; using the connection
        # from a different loop produces opaque "Future attached to a
        # different loop" errors. We track the binding here and raise
        # a clear ``DatabaseError`` on cross-loop reuse (audit §5.10).
        self._owning_loop: Optional[asyncio.AbstractEventLoop] = None

    async def _get_connection(self) -> "Connection":
        """Get or create the SQLite connection.

        Cross-loop reuse handling (audit §5.10 / SPEC §4.3):

        * For **file-backed databases**, the connection is silently
          rebound to the current loop — the old loop is presumed gone,
          and on-disk state persists across the rebind so callers do
          not observe data loss.
        * For ``:memory:`` databases, data lives in the connection
          itself; rebinding would silently truncate the dataset. We
          keep the existing connection and trust aiosqlite's internal
          thread to dispatch queries from any loop (this matches
          historical behavior — the audit's concern was an opaque
          failure mode, not data loss).
        """
        current_loop = asyncio.get_running_loop()
        if (
            self._connection is not None
            and self._owning_loop is not None
            and self._owning_loop is not current_loop
            and self.db_path_str != ":memory:"
        ):
            logger.debug(
                "SQLiteDB rebinding to a new event loop; closing "
                "connection owned by %r and reconnecting on %r",
                self._owning_loop,
                current_loop,
            )
            # The aiosqlite worker thread outlives its owning loop. Dropping
            # the reference without closing it leaks that thread and can keep
            # the interpreter alive after the test or server has stopped.
            await self._connection.close()
            self._connection = None
            self._owning_loop = None
            self._initialized = False
            # Reset per-loop state; index re-creation is idempotent.
            self._created_indexes.clear()
        if self._connection is None:
            # Ensure parent directory exists before connecting (for file paths)
            if self.db_path_str != ":memory:":
                # For :memory:, db_path is Path(":memory:") which has no parent
                # For file paths, ensure parent directory exists
                try:
                    parent = self.db_path.parent
                    if parent != self.db_path and str(parent) != ".":
                        await asyncio.to_thread(
                            parent.mkdir, parents=True, exist_ok=True
                        )
                except OSError as e:
                    raise OSError(
                        f"Failed to create directory for SQLite database at {self.db_path.parent}: {e}"
                    ) from e

            # Use the string path (handles :memory: and file paths)
            self._connection = await aiosqlite.connect(
                self.db_path_str, timeout=self.timeout
            )
            self._owning_loop = current_loop
            self._connection.row_factory = aiosqlite.Row
            await self._connection.execute(f"PRAGMA journal_mode={self.journal_mode};")
            await self._connection.execute(f"PRAGMA synchronous={self.synchronous};")
            await self._connection.execute("PRAGMA foreign_keys=ON;")

        if not self._initialized:
            await self._connection.execute(
                """
                CREATE TABLE IF NOT EXISTS records (
                    collection TEXT NOT NULL,
                    id TEXT NOT NULL,
                    data TEXT NOT NULL,
                    PRIMARY KEY (collection, id)
                )
                """
            )
            await self._connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_records_collection
                ON records (collection)
                """
            )
            await self._connection.commit()
            # Drop legacy global unique indexes on session_id before any
            # writes — CREATE INDEX IF NOT EXISTS would leave them in place
            # and Interaction rows sharing a Conversation session_id get wiped.
            await self._repair_non_partial_unique_indexes(self._connection)
            self._initialized = True

        return self._connection

    def _json_path(self, field_path: str) -> str:
        """Convert a field path (e.g., 'context.user_id') to SQLite JSON path expression.

        Args:
            field_path: Field path using dot notation

        Returns:
            SQLite JSON path expression
        """
        # Convert "context.user_id" to "$.context.user_id" for JSON extraction
        return f"$.{field_path}"

    @staticmethod
    def _is_non_partial_session_id_unique_index(sql: Optional[str]) -> bool:
        """True for UNIQUE indexes on context.session_id with no WHERE clause."""
        if not sql:
            return False
        lower = sql.lower()
        if "unique" not in lower:
            return False
        if "where" in lower:
            return False
        return "json_extract(data, '$.context.session_id')" in lower

    async def _repair_non_partial_unique_indexes(
        self, connection: "Connection"
    ) -> None:
        """Drop global unique indexes on ``context.session_id`` that lack WHERE.

        Pre-partial-filter SQLite builds created a blanket UNIQUE on
        ``session_id`` for the whole ``node`` collection. Conversation and
        Interaction share that field; ``INSERT OR REPLACE`` then deleted
        Interaction rows whenever Conversation was saved. Dropping here
        lets the next ``ensure_indexes(Conversation)`` recreate a partial
        unique index.
        """
        cursor = await connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='index' AND sql IS NOT NULL"
        )
        rows = await cursor.fetchall()
        dropped = 0
        for row in rows:
            name = row[0]
            sql = row[1]
            if not self._is_non_partial_session_id_unique_index(sql):
                continue
            # Only drop indexes we (or prior jvspatial) named — avoid
            # touching unrelated user indexes with similar SQL text.
            if not str(name).startswith("idx_"):
                continue
            logger.warning(
                "Dropping non-partial unique index '%s' on connect "
                "(session_id uniqueness must be partial so Interaction "
                "rows are not wiped). It will be recreated with WHERE on "
                "the next Conversation ensure_indexes.",
                name,
            )
            await connection.execute(f'DROP INDEX IF EXISTS "{name}"')
            dropped += 1
            for names in self._created_indexes.values():
                names.discard(name)
        if dropped:
            await connection.commit()

    @staticmethod
    def _resolve_index_where(**kwargs: Any) -> Optional[str]:
        """Resolve a CREATE INDEX WHERE clause from kwargs.

        Rejects raw ``where=`` SQL and translates a Mongo-style partial
        filter under any of the names
        ``get_indexes()`` / annotations may emit. Returns ``None`` when
        no partial filter was requested. Raises ``ValueError`` when a
        partial filter is present but cannot be translated — never
        silently demote a partial unique index to a global unique.
        """
        if kwargs.get("where"):
            raise ValueError(
                "Raw index predicates are unsupported; use a partial filter expression"
            )

        pfe = (
            kwargs.get("index_partial_filter_expression")
            or kwargs.get("partial_filter_expression")
            or kwargs.get("partialFilterExpression")
        )
        if not pfe:
            return None
        translated = translate_partial_filter_expression(pfe)
        if translated is None:
            raise ValueError(
                "SQLiteDB.create_index: cannot translate "
                f"index_partial_filter_expression {pfe!r} to a "
                "SQLite WHERE clause. Use a supported filter shape "
                "(equality / $gt / $exists on safe field paths "
                "with scalar values)."
            )
        return translated

    @staticmethod
    def _index_needs_partial_repair(
        existing_sql: Optional[str], where_sql: Optional[str]
    ) -> bool:
        """Return True when an on-disk index must be dropped and rebuilt.

        A global unique index created before partial-filter support will
        lack a WHERE clause; ``CREATE INDEX IF NOT EXISTS`` would leave
        it in place and keep wiping colliding rows (Conversation vs
        Interaction ``session_id``).
        """
        if not where_sql:
            return False
        if not existing_sql:
            return False
        lower = existing_sql.lower()
        if "where" not in lower:
            return True
        # Require each AND-ed predicate from the desired WHERE to appear
        # (SQLite stores CREATE INDEX SQL as we wrote it).
        return any(
            part.strip() not in existing_sql for part in where_sql.split(" AND ")
        )

    async def create_index(
        self,
        collection: str,
        field_or_fields: Union[str, List[Tuple[str, int]]],
        unique: bool = False,
        **kwargs: Any,
    ) -> None:
        """Create an index on the specified field(s) using JSON path extraction.

        Args:
            collection: Collection name
            field_or_fields: Single field name (str) or list of (field_name, direction) tuples for compound indexes
            unique: Whether the index should enforce uniqueness
            **kwargs: Partial-filter options (``partialFilterExpression``,
                ``partial_filter_expression``, or
                ``index_partial_filter_expression``). Raw ``where=`` SQL is
                rejected. Same Mongo dialect as PostgresDB.create_index.

        Note:
            SQLite indexes on nested JSON fields use json_extract() function.
            The equality index remains ascending; nullable sort companions
            preserve declared direction and an ID tiebreaker.
            When a partial filter is required and an older non-partial
            index of the same name exists, it is dropped and recreated.
        """
        connection = await self._get_connection()

        # Initialize index tracking for this collection if needed
        if collection not in self._created_indexes:
            self._created_indexes[collection] = set()

        # Build index specification
        if isinstance(field_or_fields, str):
            # Single field index
            fields = [(field_or_fields, 1)]
            index_name = f"idx_{collection}_{field_or_fields.replace('.', '_')}"
        else:
            # Compound index
            fields = field_or_fields
            field_names = "_".join(field.replace(".", "_") for field, _ in fields)
            index_name = f"idx_{collection}_{field_names}"

        safe_segment = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
        if not safe_segment.fullmatch(collection) or any(
            not all(safe_segment.fullmatch(seg) for seg in field.split("."))
            for field, _ in fields
        ):
            raise ValueError("Unsafe index collection or field path")

        where_sql = self._resolve_index_where(**kwargs)
        # Keep the equality/uniqueness index and add an order-matching companion.
        # NULL discriminators cannot lead the equality index without harming lookups.
        from .database import _keyset_sort_fields

        ordering = translate_sort(_keyset_sort_fields(fields))
        if ordering is None:
            raise ValueError("Unsafe sort index fields")
        signature = hashlib.sha256(ordering.encode()).hexdigest()[:8]
        companion = f"{index_name}__sort_{signature}"
        companion_where = f" WHERE {where_sql}" if where_sql else ""
        cursor = await connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (companion,)
        )
        companion_row = await cursor.fetchone()
        await cursor.close()
        if self._index_needs_partial_repair(
            companion_row[0] if companion_row else None, where_sql
        ):
            await connection.execute(f"DROP INDEX IF EXISTS {companion}")
        await connection.execute(
            f"CREATE INDEX IF NOT EXISTS {companion} ON records (collection, {ordering}){companion_where}"
        )
        await connection.commit()

        # Inspect on-disk definition so a prior global unique index can
        # be repaired after upgrading to partial-filter support.
        cursor = await connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' AND name=?",
            (index_name,),
        )
        row = await cursor.fetchone()
        existing_sql = row[0] if row else None

        if self._index_needs_partial_repair(existing_sql, where_sql):
            logger.info(
                "Dropping non-partial index '%s' so it can be recreated "
                "with WHERE %s",
                index_name,
                where_sql,
            )
            await connection.execute(f"DROP INDEX IF EXISTS {index_name}")
            await connection.commit()
            self._created_indexes[collection].discard(index_name)
            existing_sql = None

        # Check if index already exists (in-process or on disk, correct form)
        if index_name in self._created_indexes[collection]:
            return
        if existing_sql is not None and not self._index_needs_partial_repair(
            existing_sql, where_sql
        ):
            self._created_indexes[collection].add(index_name)
            return

        # Build SQLite index creation statement
        # For nested fields, use json_extract() to extract values from JSON
        index_expressions = []
        for field_path, direction in fields:
            json_path = self._json_path(field_path)
            expression = (
                "id" if field_path == "id" else f"json_extract(data, '{json_path}')"
            )
            index_expressions.append(
                f"{expression} {'DESC' if direction == -1 else 'ASC'}"
            )

        index_columns = ", ".join(index_expressions)
        unique_clause = "UNIQUE" if unique else ""
        where_clause = f" WHERE {where_sql}" if where_sql else ""

        try:
            # Include collection in the index to support efficient filtering.
            # Partial filters become a SQLite partial index WHERE clause so
            # uniqueness is scoped the same way as Mongo/Postgres.
            sql = f"""
            CREATE {unique_clause} INDEX IF NOT EXISTS {index_name}
            ON records (collection, {index_columns}){where_clause}
            """

            await connection.execute(sql)
            await connection.commit()

            # Track that we created this index
            self._created_indexes[collection].add(index_name)

            logger.debug(
                f"Created index '{index_name}' on collection '{collection}' "
                f"(unique={unique}, fields={[f[0] for f in fields]}"
                f"{', partial' if where_sql else ''})"
            )

        except Exception as e:
            raise RuntimeError(
                f"Failed to create index '{index_name}' on collection '{collection}'"
            ) from e

    async def close(self) -> None:
        """Close the underlying SQLite connection.

        Clears the owning-loop binding so the instance can be reused on
        a fresh event loop (audit §5.10).
        """
        if self._connection is not None:
            await self._connection.close()
            self._connection = None
            self._initialized = False
            self._created_indexes.clear()
            self._owning_loop = None

    async def save(self, collection: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """Save a record to the database.

        Args:
            collection: Collection name
            data: Record data dictionary

        Returns:
            Saved record with generated ID if not provided
        """
        async with self._lock:
            connection = await self._get_connection()

            record = data.copy()
            # Coerce id to ``str`` so non-string ids (int, uuid.UUID)
            # round-trip cleanly through SQLite's TEXT column. The
            # legacy code only stringified the default uuid and bound
            # the raw value; ``get(collection, id)`` then missed when
            # callers passed an int-typed id (audit §5.20).
            record_id = str(record.setdefault("id", str(uuid.uuid4())))
            record["id"] = record_id
            payload = json.dumps(record)

            await connection.execute(
                """
                INSERT OR REPLACE INTO records (collection, id, data)
                VALUES (?, ?, ?)
                """,
                (collection, record_id, payload),
            )
            await connection.commit()
            return record

    async def insert_if_absent(
        self,
        collection: str,
        data: Dict[str, Any],
        *,
        conflict_target: str = "id",
    ) -> InsertIfAbsentResult:
        """Insert only when ``id`` is absent. Never ``INSERT OR REPLACE``.

        Uses ``INSERT OR IGNORE`` so primary-key (and other unique) conflicts
        leave existing rows untouched. On ignore with an existing same-id
        row, returns that stored record with ``created=False``.
        """
        record_id = self._validate_insert_if_absent(data, conflict_target)
        async with self._lock:
            connection = await self._get_connection()
            record = data.copy()
            record["id"] = record_id
            payload = json.dumps(record)
            cursor = await connection.execute(
                """
                INSERT OR IGNORE INTO records (collection, id, data)
                VALUES (?, ?, ?)
                """,
                (collection, record_id, payload),
            )
            await connection.commit()
            if cursor.rowcount and cursor.rowcount > 0:
                return InsertIfAbsentResult(record=record, created=True)
            # Conflict (or ignore for another unique constraint): load by id.
            sel = await connection.execute(
                "SELECT data FROM records WHERE collection = ? AND id = ?",
                (collection, record_id),
            )
            row = await sel.fetchone()
            await sel.close()
            if row is None:
                from jvspatial.db.database import DatabaseError

                raise DatabaseError(
                    "insert_if_absent ignored a constraint conflict but no "
                    f"row with id={record_id!r} exists in collection "
                    f"{collection!r}"
                )
            return InsertIfAbsentResult(record=json.loads(row["data"]), created=False)

    async def get(self, collection: str, id: str) -> Optional[Dict[str, Any]]:
        """Retrieve a record from the database.

        Args:
            collection: Collection name
            id: Record ID

        Returns:
            Record data if found, None otherwise

        Note:
            Read operations don't require the write lock since SQLite WAL mode
            allows concurrent reads. Only write operations are serialized.
        """
        connection = await self._get_connection()
        cursor = await connection.execute(
            "SELECT data FROM records WHERE collection = ? AND id = ?",
            (collection, id),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        return json.loads(row["data"])

    async def delete(self, collection: str, id: str) -> None:
        """Delete a record from the database.

        Args:
            collection: Collection name
            id: Record ID
        """
        async with self._lock:
            connection = await self._get_connection()
            await connection.execute(
                "DELETE FROM records WHERE collection = ? AND id = ?",
                (collection, id),
            )
            await connection.commit()

    async def find_many(
        self, collection: str, ids: List[str]
    ) -> Dict[str, Dict[str, Any]]:
        """Bulk fetch via a single ``WHERE collection=? AND id IN (...)``.

        Chunks ids into groups of 500 to stay safely within SQLite's
        default ``SQLITE_MAX_VARIABLE_NUMBER`` (typically 999 or 32766
        depending on the build, but 500 is conservative for both).
        """
        if not ids:
            return {}
        unique_ids = list(dict.fromkeys(ids))
        connection = await self._get_connection()
        out: Dict[str, Dict[str, Any]] = {}
        chunk_size = 500
        for i in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[i : i + chunk_size]
            placeholders = ",".join("?" * len(chunk))
            sql = (
                f"SELECT id, data FROM records "
                f"WHERE collection = ? AND id IN ({placeholders})"
            )
            cursor = await connection.execute(sql, (collection, *chunk))
            rows = await cursor.fetchall()
            await cursor.close()
            for row in rows:
                out[row["id"]] = json.loads(row["data"])
        return out

    async def bulk_save(self, collection: str, records: List[Dict[str, Any]]) -> int:
        """Atomic batch write under a single transaction.

        Either every record in ``records`` is persisted or none are.
        A constraint violation rolls back the whole batch and re-raises
        the underlying ``sqlite3`` error.
        """
        if not records:
            return 0
        for r in records:
            if "id" not in r:
                raise ValueError(
                    "bulk_save requires every record to have an 'id' field"
                )
        params = [
            (collection, str(r["id"]), json.dumps({**r, "id": str(r["id"])}))
            for r in records
        ]
        async with self._lock:
            connection = await self._get_connection()
            try:
                await connection.execute("BEGIN")
                await connection.executemany(
                    "INSERT OR REPLACE INTO records "
                    "(collection, id, data) VALUES (?, ?, ?)",
                    params,
                )
                await connection.commit()
            except Exception:
                # ``aiosqlite`` rollback is best-effort; if the
                # connection itself is wedged we'd rather surface the
                # original exception.
                with contextlib.suppress(Exception):
                    await connection.rollback()
                raise
        return len(records)

    async def bulk_save_detailed(
        self, collection: str, records: List[Dict[str, Any]]
    ) -> BulkSaveResult:
        """Reuse the atomic executemany transaction; errors roll back and raise."""
        saved = await self.bulk_save(collection, records)
        return BulkSaveResult(len(records), saved, [])

    async def find(
        self,
        collection: str,
        query: Dict[str, Any],
        *,
        limit: Optional[int] = None,
        sort: Optional[List[Tuple[str, int]]] = None,
    ) -> List[Dict[str, Any]]:
        """Find records matching the query.

        Args:
            collection: Collection name
            query: Query dictionary

        Returns:
            List of matching records

        Pushdown
        --------
        For queries built from operators we recognize
        (see :mod:`jvspatial.db._sqlite_translate`), the WHERE clause and
        LIMIT/ORDER BY are pushed into SQL via ``json_extract``. This is
        dramatically cheaper than the previous "load every row, filter in
        Python" path. Queries we don't translate (``$regex``,
        ``$elemMatch``, etc.) fall back to the legacy in-Python filter
        with the same semantics as before.

        Note:
            Read operations don't require the write lock since SQLite WAL
            mode allows concurrent reads. Only write operations are
            serialized.
        """
        if limit == 0:
            return []
        connection = await self._get_connection()
        # An empty sort spec is "no ordering requested", same as None. Without
        # this the ``sort is None`` guard below fails and an empty list takes
        # the untranslatable-sort branch: full-collection load, LIMIT applied
        # only in memory.
        if not sort:
            sort = None
        translated = translate_query(query) if query else ("", [])

        if translated is not None:
            where_extra, params = translated
            sql = "SELECT data FROM records WHERE collection = ?"
            sql_params: List[Any] = [collection]
            if where_extra:
                sql += f" AND ({where_extra})"
                sql_params.extend(params)

            order_by = translate_sort(sort)
            if order_by is not None:
                sql += f" ORDER BY {order_by}"
                # Pushed-down sort means LIMIT can also be pushed.
                if limit is not None:
                    sql += " LIMIT ?"
                    sql_params.append(int(limit))
                cursor = await connection.execute(sql, tuple(sql_params))
                rows = await cursor.fetchall()
                await cursor.close()
                return [json.loads(row["data"]) for row in rows]

            # No sort, or sort not translatable.
            if sort is None and limit is not None:
                sql += " LIMIT ?"
                sql_params.append(int(limit))
                cursor = await connection.execute(sql, tuple(sql_params))
                rows = await cursor.fetchall()
                await cursor.close()
                return [json.loads(row["data"]) for row in rows]

            # Sort spec we can't translate: pull all matching rows, sort
            # in memory via finalize_find_results.
            cursor = await connection.execute(sql, tuple(sql_params))
            rows = await cursor.fetchall()
            await cursor.close()
            return finalize_find_results(
                [json.loads(row["data"]) for row in rows], sort=sort, limit=limit
            )

        # Residual evaluation streams candidates after safe conjunct pushdown.
        from .database import _query_execution

        results = []
        candidates = self._fallback_records(collection, query, sort=sort)
        try:
            async for record in candidates:
                if QueryEngine.match(record, query):
                    results.append(record)
                    if (
                        limit is not None
                        and len(results) >= limit
                        and (not sort or translate_sort(sort) is not None)
                    ):
                        break
        finally:
            await candidates.aclose()
        plan = _query_execution.get()
        if plan is not None:
            plan["returned_rows"] = (
                min(len(results), limit) if limit is not None else len(results)
            )
        return finalize_find_results(results, sort=sort, limit=limit)

    async def _fallback_records(self, collection, query, *, sort=None):
        from .database import DatabaseError, _pushdown_conjuncts, _query_execution

        pushed = _pushdown_conjuncts(query, translate_query)
        where, params = translate_query(pushed) or ("", [])
        sql = "SELECT data FROM records WHERE collection = ?"
        values = [collection]
        if where:
            sql += f" AND ({where})"
            values.extend(params)
        ordering = translate_sort(sort)
        if ordering:
            sql += f" ORDER BY {ordering}"
        plan = {
            "execution_mode": "residual_scan",
            "partial_pushdown": bool(pushed),
            "scanned_rows": 0,
        }
        _query_execution.set(plan)
        connection = await self._get_connection()
        cursor = await connection.execute(sql, tuple(values))
        try:
            while True:
                rows = await cursor.fetchmany(128)
                if not rows:
                    break
                for row in rows:
                    if (
                        self.fallback_scan_limit is not None
                        and plan["scanned_rows"] >= self.fallback_scan_limit
                    ):
                        raise DatabaseError(
                            "SQLite fallback scan exceeded fallback_scan_limit"
                        )
                    plan["scanned_rows"] += 1
                    from .database import _record_decoded_bytes

                    _record_decoded_bytes(row["data"])
                    yield json.loads(row["data"])
        finally:
            await cursor.close()

    async def count_incident_edges(
        self, collection: str, node_ids: List[str]
    ) -> Dict[str, int]:
        """Count incident edges per requested node, counting self-loops once."""
        counts = dict.fromkeys(node_ids, 0)
        connection = await self._get_connection()
        ids = list(counts)
        # Stay below SQLite's host-parameter limit even for large BFS results.
        for offset in range(0, len(ids), 400):
            chunk = ids[offset : offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            source = "json_extract(data, '$.source')"
            target = "json_extract(data, '$.target')"
            sql = f"""SELECT nid, COUNT(*) FROM (
                SELECT {source} AS nid FROM records WHERE collection=? AND {source} IN ({placeholders})
                UNION ALL
                SELECT {target} AS nid FROM records WHERE collection=? AND {target} IN ({placeholders})
                    AND {target} IS NOT {source}
            ) GROUP BY nid"""
            cursor = await connection.execute(
                sql, [collection, *chunk, collection, *chunk]
            )
            try:
                counts.update({row[0]: row[1] for row in await cursor.fetchall()})
            finally:
                await cursor.close()
        return counts

    async def find_ids(
        self,
        collection: str,
        query: Dict[str, Any],
        *,
        limit: Optional[int] = None,
        sort: Optional[List[Tuple[str, int]]] = None,
        offset: int = 0,
    ) -> List[str]:
        """Project IDs and apply offset within SQLite when predicates translate."""
        from .database import _keyset_sort_fields

        if offset < 0 or (limit is not None and limit < 0):
            raise ValueError("offset and limit must be nonnegative")
        translated = translate_query(query)
        ordering = translate_sort(_keyset_sort_fields(sort))
        if translated is None or ordering is None:
            return await super().find_ids(
                collection, query, limit=limit, sort=sort, offset=offset
            )
        where, values = translated
        sql = "SELECT id FROM records WHERE collection = ?"
        params: List[Any] = [collection]
        if where:
            sql += f" AND ({where})"
            params.extend(values)
        sql += f" ORDER BY {ordering} LIMIT ? OFFSET ?"
        params.extend([-1 if limit is None else limit, offset])
        connection = await self._get_connection()
        cursor = await connection.execute(sql, tuple(params))
        try:
            return [row[0] for row in await cursor.fetchall()]
        finally:
            await cursor.close()

    async def count(
        self,
        collection: str,
        query: Optional[Dict[str, Any]] = None,
    ) -> int:
        """Count records using SQL ``COUNT(*)`` whenever possible.

        * Empty query: ``SELECT COUNT(*) … WHERE collection = ?``.
        * Translatable filtered query: ``SELECT COUNT(*) … WHERE
          collection = ? AND <translated WHERE>``.
        * Untranslatable filtered query: streams match counters after safe
          partial pushdown, with an optional ``fallback_scan_limit``.
        """
        q = query or {}
        connection = await self._get_connection()
        if not q:
            cursor = await connection.execute(
                "SELECT COUNT(*) FROM records WHERE collection = ?", (collection,)
            )
            row = await cursor.fetchone()
            await cursor.close()
            return row[0] if row else 0

        translated = translate_query(q)
        if translated is not None:
            where_extra, params = translated
            sql = "SELECT COUNT(*) FROM records WHERE collection = ?"
            sql_params: List[Any] = [collection]
            if where_extra:
                sql += f" AND ({where_extra})"
                sql_params.extend(params)
            cursor = await connection.execute(sql, tuple(sql_params))
            row = await cursor.fetchone()
            await cursor.close()
            return row[0] if row else 0

        total = 0
        candidates = self._fallback_records(collection, q)
        try:
            async for record in candidates:
                total += bool(QueryEngine.match(record, q))
        finally:
            await candidates.aclose()
        return total

    # ---- single-hop neighbour pushdown -------------------------------------

    def _connected_nodes_sql(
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
        sort: Optional[List[Tuple[str, int]]] = None,
        limit: Optional[int] = None,
        count: bool = False,
    ) -> Tuple[str, List[Any]]:
        """Single-hop neighbour SQL over ``records`` (see ``PostgresDB``).

        Join for one edge type in one direction, ``id IN (...)`` semi-join
        otherwise (one row per neighbour). Positional ``?`` parameters follow
        the SQL text, so predicates repeated across ``UNION ALL`` branches
        repeat their parameters.

        Raises:
            ValueError: ``direction`` not in ``{"out", "in", "both"}``.
            NotImplementedError: a query or the sort does not translate.
        """
        if direction not in ("out", "in", "both"):
            raise ValueError(
                f"direction must be 'out', 'in' or 'both', got {direction!r}"
            )

        def entity_clause(
            table: str, entities: Optional[Sequence[str]]
        ) -> Tuple[str, List[Any]]:
            if entities is None:
                return "", []
            if not entities:
                return " AND 0", []
            marks = ",".join("?" * len(entities))
            return (
                f" AND json_extract({table}.data, '$.entity') IN ({marks})",
                list(entities),
            )

        def query_clause(
            table: str, query: Optional[Dict[str, Any]]
        ) -> Tuple[str, List[Any]]:
            if not query:
                return "", []
            translated = translate_query(query, table=table)
            if translated is None:
                raise NotImplementedError(
                    f"find_connected_nodes: {table}-side filter does not "
                    f"translate to SQL: {query!r}"
                )
            sql, params = translated
            return (f" AND ({sql})", list(params)) if sql else ("", [])

        edge_type_sql, edge_type_params = entity_clause("e", edge_entities)
        edge_q_sql, edge_q_params = query_clause("e", edge_query)
        edge_pred, edge_params = (
            edge_type_sql + edge_q_sql,
            edge_type_params + edge_q_params,
        )
        node_type_sql, node_type_params = entity_clause("n", node_entities)
        node_q_sql, node_q_params = query_clause("n", node_query)
        node_pred, node_params = (
            node_type_sql + node_q_sql,
            node_type_params + node_q_params,
        )

        ends = {
            "out": [("source", "target")],
            "in": [("target", "source")],
            "both": [("source", "target"), ("target", "source")],
        }[direction]
        params: List[Any] = []
        if (
            direction != "both"
            and edge_entities is not None
            and len(edge_entities) == 1
        ):
            near, far = ends[0]
            inner = (
                "SELECT n.id AS id, n.data AS data FROM records e "
                f"JOIN records n ON n.collection = ? "
                f"AND n.id = json_extract(e.data, '$.{far}') "
                f"WHERE e.collection = ? AND json_extract(e.data, '$.{near}') = ?"
                f"{edge_pred}{node_pred}"
            )
            params += [node_collection, edge_collection, start_id]
            params += edge_params + node_params
        else:
            far_ids = " UNION ALL ".join(
                f"SELECT json_extract(e.data, '$.{far}') FROM records e "
                f"WHERE e.collection = ? AND json_extract(e.data, '$.{near}') = ?"
                f"{edge_pred}"
                for near, far in ends
            )
            inner = (
                "SELECT n.id AS id, n.data AS data FROM records n "
                f"WHERE n.collection = ? AND n.id IN ({far_ids}){node_pred}"
            )
            params.append(node_collection)
            for _ in ends:
                params += [edge_collection, start_id, *edge_params]
            params += node_params

        if count:
            return f"SELECT COUNT(*) FROM ({inner}) sub", params
        order_sql = ""
        if sort:
            sort_sql = translate_sort(sort, table="sub")
            if sort_sql is None:
                raise NotImplementedError(
                    f"find_connected_nodes: sort does not translate: {sort!r}"
                )
            order_sql = f" ORDER BY {sort_sql}, sub.id ASC"
        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT ?"
            params.append(int(limit))
        return (
            f"SELECT sub.data AS data FROM ({inner}) sub{order_sql}{limit_sql}",
            params,
        )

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
        """Single-hop neighbours in one query (same contract as ``PostgresDB``)."""
        if edge_entities is None and edge_entity is not None:
            edge_entities = [edge_entity]
        sql, params = self._connected_nodes_sql(
            node_collection,
            edge_collection,
            start_id,
            direction=direction,
            edge_entities=edge_entities,
            node_entities=node_entities,
            edge_query=edge_query,
            node_query=node_query,
            sort=sort,
            limit=limit,
        )
        connection = await self._get_connection()
        cursor = await connection.execute(sql, tuple(params))
        rows = await cursor.fetchall()
        await cursor.close()
        return [json.loads(row["data"]) for row in rows]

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
        sql, params = self._connected_nodes_sql(
            node_collection,
            edge_collection,
            start_id,
            direction=direction,
            edge_entities=edge_entities,
            node_entities=node_entities,
            edge_query=edge_query,
            node_query=node_query,
            count=True,
        )
        connection = await self._get_connection()
        cursor = await connection.execute(sql, tuple(params))
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row else 0

    # Context manager helpers for convenience
    async def __aenter__(self) -> "SQLiteDB":
        """Async context manager entry."""
        await self._get_connection()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        """Async context manager exit."""
        await self.close()
