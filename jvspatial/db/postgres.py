"""PostgreSQL database implementation using asyncpg + JSONB.

PostgreSQL is the recommended high-performance distributed backend for
jvspatial in production. It outperforms MongoDB on the workloads that
matter for graph + agentive applications:

* **Bulk writes** via ``COPY FROM STDIN`` — 5-20x ``bulk_write(ordered=False)``
  on typical record sizes.
* **Hot small-doc reads** (auth, session lookup) via asyncpg's binary
  + prepared-statement path — 3-5x lower latency than motor on point lookups.
* **Walker BFS** via a single recursive CTE — collapses N round trips into 1.
* **Mongo-op coverage**: JSONB + ``jsonb_path_query`` gives native pushdown
  of ``$regex``, ``$elemMatch``, ``$size``, ``$mod``, ``$type`` — all the
  operators that fall back to in-memory match on SQLite.
* **Atomicity parity**: ``UPDATE ... RETURNING`` makes ``find_one_and_update``
  / ``find_one_and_delete`` natively atomic.
* **Multi-tenant RLS**: per-connection ``app.tenant_id`` GUC + table policies
  for DB-enforced isolation.
* **pgvector**: vector columns + HNSW indexes + ``$near`` operator for
  hybrid KG-hop + vector-ANN + metadata-filter queries in one SQL.

Connection model
----------------
One :class:`asyncpg.Pool` per :class:`PostgresDB` instance, created lazily
on first use. Pool size auto-tunes via :func:`jvspatial.runtime.serverless.is_serverless_mode`:
Lambda gets ``min_size=0, max_size=3``; long-running processes get
``min_size=2, max_size=10``. Override via constructor kwargs or env.

Pooler compatibility
--------------------
When sitting behind a transaction-mode pooler (PgBouncer, RDS Proxy),
prepared statements are not safe across the pool. Pass
``pooler_mode="transaction"`` to disable asyncpg's statement cache and
use the simple-query protocol. Default ``pooler_mode="session"`` (direct
or session-pooled connection — best performance).

Neon / Aurora Serverless v2
---------------------------
* **Neon**: target the pooler endpoint (``...-pooler.region.aws.neon.tech``).
  pgvector is available on every project by default.
* **Aurora Serverless v2**: ``min_capacity=0`` gives a ~30s scale-from-zero
  cold start. Recommend ``min_capacity=0.5`` for latency-sensitive paths.
  Combine with RDS Proxy + ``pooler_mode="transaction"`` for high-concurrency
  Lambda workloads.

Schema
------
One table per collection::

    CREATE TABLE <collection> (
        id        TEXT PRIMARY KEY,
        entity    TEXT NOT NULL,
        tenant_id TEXT,           -- NULL for single-tenant deployments
        data      JSONB NOT NULL,
        _v        INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX <collection>_data_gin ON <collection> USING GIN (data);
    CREATE INDEX <collection>_entity_idx ON <collection> (entity);

RLS policies and pgvector columns are added on-demand when a tenant scope
or a vector-typed field is encountered.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import hashlib
import json
import logging
import re
import time
from functools import wraps
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncGenerator,
    AsyncIterator,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    Union,
)

from ._postgres_translate import translate_query, translate_sort, tsvector_expression
from .database import (
    BulkSaveResult,
    Database,
    DatabaseError,
    InsertIfAbsentResult,
    finalize_find_results,
)
from .graph_bindings import GraphBindingSummary, LiteralBindingFact
from .query import QueryEngine
from .transaction import Transaction

# Active tenant id for the current async task. ``None`` means no tenant
# scope is in effect — operations run without setting the ``app.tenant_id``
# GUC and RLS policies see no tenant. Set via :meth:`PostgresDB.tenant`.
_active_tenant: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "jvspatial_pg_active_tenant", default=None
)


def current_tenant() -> Optional[str]:
    """Return the tenant id active for the current async task, if any.

    Public read-only accessor — callers wanting to scope an operation
    set the tenant via :meth:`PostgresDB.tenant` rather than mutating the
    context var directly.
    """
    return _active_tenant.get()


logger = logging.getLogger(__name__)


class _TaskReentrantLock:
    """Serialize operations on one asyncpg connection, allowing same-task calls."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._owner: Optional[asyncio.Task[Any]] = None
        self._depth = 0

    async def __aenter__(self) -> "_TaskReentrantLock":
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError(
                "PostgreSQL transaction operations require an asyncio task"
            )
        if self._owner is task:
            self._depth += 1
            return self
        await self._lock.acquire()
        self._owner = task
        self._depth = 1
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        task = asyncio.current_task()
        if task is not self._owner:
            raise RuntimeError("PostgreSQL transaction lock released by non-owner")
        self._depth -= 1
        if self._depth == 0:
            self._owner = None
            self._lock.release()


def _serialized_transaction_operation(method):
    """Guard one transaction operation against concurrent asyncpg commands."""

    @wraps(method)
    async def wrapped(self: Any, *args: Any, **kwargs: Any) -> Any:
        async with self._operation_lock:
            self._ensure_active()
            return await method(self, *args, **kwargs)

    return wrapped


try:
    import asyncpg
except ImportError:  # pragma: no cover - handled at __init__ time
    asyncpg = None  # type: ignore[assignment]

if TYPE_CHECKING:  # pragma: no cover - typing only
    from asyncpg.pool import Pool

    from ._binding_projection_postgres import BindingProjection


# ---- safety: collection / field name validation -----------------------------

# Postgres identifier safety: alpha-num + underscore, must not start with digit,
# max 63 bytes (Postgres limit). We do NOT support quoted identifiers; pin to
# the safe ASCII subset so we never need to worry about escape edge cases.
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
_POSTGRES_MAX_IDENTIFIER_BYTES = 63


def _postgres_index_name(base: str, suffix: str) -> str:
    """Build a stable index name within PostgreSQL's 63-byte identifier limit.

    Keep existing names unchanged when possible. Long compound field paths are
    shortened with a digest of the complete name, preserving collision
    resistance and the ``idx`` / ``uniq`` / ``fts`` suffix.
    """
    full_name = f"{base}_{suffix}"
    if len(full_name.encode("utf-8")) <= _POSTGRES_MAX_IDENTIFIER_BYTES:
        return full_name

    digest = hashlib.sha256(full_name.encode("utf-8")).hexdigest()[:10]
    fixed_bytes = len(digest) + len(suffix) + 2  # two underscores
    prefix_bytes = _POSTGRES_MAX_IDENTIFIER_BYTES - fixed_bytes
    shortened = f"{base[:prefix_bytes]}_{digest}_{suffix}"
    return shortened


_PARAM_RE = re.compile(r"\$(\d+)")


def _shift_placeholders(sql: str, *, shift: int) -> str:
    """Add ``shift`` to every ``$N`` placeholder in *sql*.

    Used when composing a translated query fragment into a larger
    statement that already binds parameters in slots ``$1..$shift``.
    asyncpg requires positional placeholders to be monotonically
    increasing across the whole statement.
    """
    if shift == 0:
        return sql
    return _PARAM_RE.sub(lambda m: f"${int(m.group(1)) + shift}", sql)


def _safe_collection(name: str) -> str:
    """Return ``name`` if it is a safe Postgres identifier, else raise.

    Collection names flow through to ``CREATE TABLE`` / ``SELECT FROM``
    statements; they cannot be parameterized. Reject anything outside the
    ASCII identifier subset to remove a SQL-injection vector entirely.
    """
    if not _SAFE_IDENT_RE.match(name):
        raise ValueError(
            f"PostgresDB rejects collection name {name!r}: "
            "must match [A-Za-z_][A-Za-z0-9_]{0,62}"
        )
    return name


def _pg_string_literal(value: str) -> str:
    """Quote a Python string as a PG string literal (single-quote escape)."""
    return "'" + value.replace("'", "''") + "'"


# An index definition written before 0.0.18: top-level columns indexed as JSONB
# paths (``data #>> '{entity}'``, which the translator never compares against)
# or a descending key without ``NULLS LAST`` (which ``find(sort=...)`` cannot
# walk). ``create_index`` rebuilds such an index in place.
_STALE_INDEX_DEF_RE = re.compile(
    r"'\{(?:entity|id|tenant_id)\}'|\bDESC\b(?! NULLS LAST)"
)


def _uses_containment_ops(query: Any) -> bool:
    """Whether a Mongo-style query uses operators the whole-document GIN serves."""
    if isinstance(query, dict):
        return any(
            key in ("$all", "$elemMatch") or _uses_containment_ops(value)
            for key, value in query.items()
        )
    if isinstance(query, list):
        return any(_uses_containment_ops(item) for item in query)
    return False


def _pg_field_extract(field_path: str) -> Optional[str]:
    """Translate a dotted field path to ``(data #>> '{a,b,c}')``.

    Returns ``None`` if any segment is unsafe. ``entity`` is a top-level
    column on the table — extract it directly rather than out of ``data``.
    """
    if field_path == "entity":
        return "entity"
    if field_path == "id":
        return "id"
    if field_path == "tenant_id":
        return "tenant_id"
    parts = field_path.split(".")
    for seg in parts:
        if not _SAFE_IDENT_RE.match(seg):
            return None
    path_literal = "{" + ",".join(parts) + "}"
    return f"(data #>> '{path_literal}')"


def _translate_partial_filter_expression(
    pfe: Dict[str, Any],
) -> Optional[str]:
    """Translate a Mongo-style ``index_partial_filter_expression`` to PG WHERE.

    Used by ``PostgresDB.create_index`` to honor the cross-backend
    partial-filter kwarg without falling through to a global unique
    index. Supports a deliberately small dialect — enough to express
    the partial filters declared by jvspatial and its downstream
    applications (entity-discriminator equality + ``$gt`` "non-empty"
    sentinels):

    - ``{field: scalar}`` → ``<extract> = '<literal>'``
    - ``{field: {"$eq": scalar}}`` → same
    - ``{field: {"$gt": scalar}}`` → ``<extract> > '<literal>'``
    - ``{field: {"$exists": True}}`` → ``<extract> IS NOT NULL``
    - ``{field: {"$exists": False}}`` → ``<extract> IS NULL``

    Top-level keys are AND-ed together. Returns ``None`` for any shape
    outside this dialect — callers raise so a partial unique index is
    never silently demoted to a global unique.
    """
    if not isinstance(pfe, dict) or not pfe:
        return None
    clauses: List[str] = []
    for field, spec in pfe.items():
        extract = _pg_field_extract(field)
        if extract is None:
            return None
        if isinstance(spec, dict):
            if len(spec) != 1:
                return None
            op, val = next(iter(spec.items()))
            if op == "$eq":
                if not isinstance(val, (str, int, float, bool)):
                    return None
                if isinstance(val, bool):
                    clauses.append(f"{extract} = '{str(val).lower()}'")
                elif isinstance(val, (int, float)):
                    clauses.append(f"({extract})::numeric = {val}")
                else:
                    clauses.append(f"{extract} = {_pg_string_literal(val)}")
            elif op == "$gt":
                if not isinstance(val, (str, int, float)):
                    return None
                if isinstance(val, (int, float)):
                    clauses.append(f"({extract})::numeric > {val}")
                else:
                    clauses.append(f"{extract} > {_pg_string_literal(val)}")
            elif op == "$exists":
                if val:
                    clauses.append(f"{extract} IS NOT NULL")
                else:
                    clauses.append(f"{extract} IS NULL")
            else:
                return None
        elif isinstance(spec, bool):
            clauses.append(f"{extract} = '{str(spec).lower()}'")
        elif isinstance(spec, (int, float)):
            clauses.append(f"({extract})::numeric = {spec}")
        elif isinstance(spec, str):
            clauses.append(f"{extract} = {_pg_string_literal(spec)}")
        else:
            return None
    return " AND ".join(clauses)


# ---- adapter ----------------------------------------------------------------


class PostgresDB(Database):
    """PostgreSQL database adapter backed by asyncpg + JSONB.

    The adapter is the recommended production backend for jvspatial. See
    the module docstring for the why; see :func:`create_database` for the
    full set of configuration knobs.
    """

    # PostgreSQL supports full ACID transactions backed by a held pool
    # connection. See ``begin_transaction`` and ``PostgresTransaction`` below.
    supports_transactions: bool = True
    supports_native_graph_paging: bool = True
    supports_native_projected_reads: bool = True
    supports_native_graph_binding_summary: bool = True

    def can_pushdown_numeric_sort(
        self, query: Dict[str, Any], sort: List[Tuple[str, int]]
    ) -> bool:
        """Report complete compiler coverage without fetching or granting data."""
        return (
            bool(sort)
            and translate_query(query) is not None
            and translate_sort(sort) is not None
        )

    def __init__(
        self,
        dsn: Optional[str] = None,
        *,
        min_size: Optional[int] = None,
        max_size: Optional[int] = None,
        pooler_mode: str = "session",
        command_timeout: Optional[float] = None,
        schema_name: str = "public",
        gin_index: Optional[str] = None,
        index_creation: Optional[str] = None,
        index_catalog_table: Optional[str] = None,
        fallback_scan_limit: Optional[int] = None,
    ) -> None:
        """Initialize the Postgres adapter.

        Args:
            dsn: ``postgresql://<user>:<password>@<host>:<port>/<dbname>`` connection string.
                Reads ``JVSPATIAL_POSTGRES_DSN`` env when omitted.
            min_size: Minimum connections held in the pool. Auto-tuned by
                serverless mode when omitted (Lambda: 0, long-running: 2).
                Also read from ``JVSPATIAL_POSTGRES_MIN_POOL_SIZE``.
            max_size: Maximum connections in the pool. Auto-tuned by
                serverless mode when omitted (Lambda: 3, long-running: 10).
                Also read from ``JVSPATIAL_POSTGRES_MAX_POOL_SIZE``.
            pooler_mode: ``"session"`` (default; best performance, requires
                direct or session-pooled connection) or ``"transaction"``
                (compatible with PgBouncer / RDS Proxy in transaction-pool
                mode — disables statement cache, uses simple-query protocol).
            command_timeout: Per-statement timeout in seconds. Also read from
                ``JVSPATIAL_POSTGRES_COMMAND_TIMEOUT``; default 60.
            schema_name: Postgres schema to host the collection tables in.
                Defaults to ``public``. Must be an existing schema.
            gin_index: ``"full"`` (default) creates the whole-document
                ``GIN (data jsonb_path_ops)`` index on each new collection;
                ``"off"`` skips it. Also read from ``JVSPATIAL_PG_GIN_INDEX``.
                The GIN only serves containment-shaped predicates (``$all``);
                typed ``find()`` equality / range / sort use functional
                B-trees, so large deployments should turn it off.
            index_creation: ``"auto"`` (compatible default), ``"constraints"``,
                or ``"managed"``.
                Also read from ``JVSPATIAL_POSTGRES_INDEX_CREATION``. Constraints
                mode provisions only unique declarations and fixed collection
                baseline indexes. It skips ordinary, sort-companion, whole-data
                GIN, binary-text keyset and vector indexes, retaining existing
                indexes. Managed mode verifies pre-provisioned storage without
                persistent schema/index DDL. Use a separate explicitly configured
                adapter to provision performance indexes.
            index_catalog_table: Unqualified applied-index catalog table in
                ``schema_name``. Reads ``JVSPATIAL_POSTGRES_INDEX_CATALOG_TABLE``
                when omitted; defaults to ``jvspatial_index_catalog``. Managed
                verification requires ``fingerprint``, ``index_name`` and
                ``definition_hash`` text columns maintained by the host.

        Raises:
            ImportError: ``asyncpg`` is not installed.
            ValueError: ``pooler_mode`` is not ``"session"`` or ``"transaction"``,
                or ``gin_index``, ``index_creation`` or ``index_catalog_table``
                is invalid.
        """
        if asyncpg is None:  # pragma: no cover
            raise ImportError(
                "asyncpg is required for the Postgres backend. "
                "Install it with: pip install jvspatial[postgres]"
            )
        if pooler_mode not in ("session", "transaction"):
            raise ValueError(
                f"pooler_mode must be 'session' or 'transaction', got {pooler_mode!r}"
            )

        from jvspatial.env import env
        from jvspatial.runtime.serverless import is_serverless_mode

        self.dsn = dsn or env(
            "JVSPATIAL_POSTGRES_DSN",
            default="postgresql://postgres:postgres@localhost:5432/jvdb",  # pragma: allowlist secret
        )

        # Auto-tune pool size by deployment mode.
        serverless = is_serverless_mode()
        env_min = env("JVSPATIAL_POSTGRES_MIN_POOL_SIZE", parse=int)
        env_max = env("JVSPATIAL_POSTGRES_MAX_POOL_SIZE", parse=int)
        default_min = 0 if serverless else 2
        default_max = 3 if serverless else 10
        self.min_size = min_size if min_size is not None else (env_min or default_min)
        self.max_size = max_size if max_size is not None else (env_max or default_max)

        self.pooler_mode = pooler_mode
        self.command_timeout = (
            command_timeout
            if command_timeout is not None
            else (env("JVSPATIAL_POSTGRES_COMMAND_TIMEOUT", parse=float) or 60.0)
        )
        from .database import _validate_scan_limit

        self.fallback_scan_limit = _validate_scan_limit(fallback_scan_limit)
        self.schema_name = schema_name
        self._binding_projection: Optional[BindingProjection] = None
        self.gin_index = (
            (gin_index or env("JVSPATIAL_PG_GIN_INDEX", default="full")).strip().lower()
        )
        if self.gin_index not in ("full", "off"):
            raise ValueError(
                f"gin_index must be 'full' or 'off', got {self.gin_index!r}"
            )
        self._gin_off_warned = False
        self._managed_verified_indexes: Set[str] = set()
        self.index_creation = (
            (
                index_creation
                if index_creation is not None
                else env("JVSPATIAL_POSTGRES_INDEX_CREATION", default="auto")
            )
            .strip()
            .lower()
        )
        if self.index_creation not in ("auto", "constraints", "managed"):
            raise ValueError("index_creation must be auto, constraints or managed")
        self.index_catalog_table = _safe_collection(
            index_catalog_table
            if index_catalog_table is not None
            else env(
                "JVSPATIAL_POSTGRES_INDEX_CATALOG_TABLE",
                default="jvspatial_index_catalog",
            )
        )

        self._pool: Optional["Pool"] = None
        self._pool_lock = asyncio.Lock()
        # The loop ``_pool`` (and ``_pool_lock``) belong to. asyncpg pools
        # and asyncio primitives bind to the loop they were created on, so
        # a pool carried into a second loop is unusable.
        self._pool_loop: Optional[asyncio.AbstractEventLoop] = None

        # Collections we've already created the table + base indexes for.
        # Avoids running CREATE TABLE IF NOT EXISTS on the hot path.
        self._collections_bootstrapped: Set[str] = set()
        self._collection_bootstrap_locks: Dict[str, asyncio.Lock] = {}

        # Vector columns configured per collection. Map collection ->
        # {field_name: dim}. Populated by :meth:`enable_vector_column`;
        # read by save / bulk_save / translator to route embeddings to
        # the dedicated column.
        self._vector_columns: Dict[str, Dict[str, int]] = {}

    # ---- pool lifecycle ----------------------------------------------------

    def _discard_pool_from_dead_loop(self) -> None:
        """Drop a pool that belongs to a different event loop.

        Hosts that bootstrap inside one ``asyncio.run()`` and then serve
        from a second loop (the CLI-then-ASGI-server pattern) would
        otherwise reuse a pool bound to the first, now-closed loop, and
        every query fails with ``cannot perform operation: another
        operation is in progress``. The stale pool's connections are
        abandoned rather than closed — ``close()`` would have to await on
        the dead loop — and Postgres reaps them when the sockets drop.
        """
        if self._pool is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - callers are async
            return
        if self._pool_loop is running:
            return

        logger.debug(
            "PostgresDB: event loop changed; rebuilding pool (was %r, now %r)",
            self._pool_loop,
            running,
        )
        self._pool = None
        # ``asyncio.Lock`` binds to its loop too, so it has to go as well.
        self._pool_lock = asyncio.Lock()
        self._collections_bootstrapped.clear()
        self._collection_bootstrap_locks.clear()

    async def _ensure_pool(self) -> "Pool":
        """Lazily create the asyncpg pool. Idempotent + concurrency-safe."""
        self._discard_pool_from_dead_loop()
        if self._pool is not None:
            return self._pool
        async with self._pool_lock:
            if self._pool is not None:  # re-check under lock
                return self._pool

            create_kwargs: Dict[str, Any] = {
                "dsn": self.dsn,
                "min_size": self.min_size,
                "max_size": self.max_size,
                "command_timeout": self.command_timeout,
            }
            if self.pooler_mode == "transaction":
                # Required for PgBouncer / RDS Proxy transaction-pool mode:
                # disable asyncpg's prepared-statement cache and bind
                # parameters via the simple-query protocol.
                create_kwargs["statement_cache_size"] = 0

            logger.debug(
                "PostgresDB: creating pool (min=%d max=%d mode=%s)",
                self.min_size,
                self.max_size,
                self.pooler_mode,
            )
            self._pool = await asyncpg.create_pool(**create_kwargs)
            self._pool_loop = asyncio.get_running_loop()
            return self._pool

    async def close(self) -> None:
        """Close the connection pool. Safe to call multiple times."""
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
            self._pool_loop = None
            self._collections_bootstrapped.clear()
            self._collection_bootstrap_locks.clear()

    # ---- tenant scope (C6) -------------------------------------------------

    @contextlib.asynccontextmanager
    async def tenant(self, tenant_id: str) -> AsyncIterator[None]:
        """Scope all PG ops in this block to a specific tenant.

        Inside the block, every connection checked out from the pool
        opens an explicit transaction and runs ``SET LOCAL app.tenant_id``
        before any user query. RLS policies installed via
        :meth:`enable_rls` then filter rows where ``tenant_id`` does not
        match the GUC — DB-enforced isolation that survives malicious
        query crafting.

        The context manager is async-task safe via :class:`contextvars`:
        nested tenant scopes shadow correctly, sibling tasks have
        independent scopes.

        Usage::

            async with db.tenant("acme-42"):
                user = await db.get("user", "u1")  # only returns acme-42 rows

        Args:
            tenant_id: Opaque string identifying the tenant. Must be
                non-empty (empty / None disables tenant scope — use
                ``enable_rls(... required=False)`` for that explicitly).
        """
        if not tenant_id:
            raise ValueError("PostgresDB.tenant: tenant_id must be non-empty")
        token = _active_tenant.set(str(tenant_id))
        try:
            yield
        finally:
            _active_tenant.reset(token)

    @contextlib.asynccontextmanager
    async def _acquire_conn(self) -> AsyncIterator[Any]:
        """Acquire a pool connection, applying tenant scope if active.

        When :meth:`tenant` is in effect for the current async task, the
        connection is opened with a fresh transaction and ``SET LOCAL
        app.tenant_id`` is issued before the caller sees it. Without a
        tenant scope, a plain pool checkout is returned (no transaction
        overhead).

        Use this in every PG operation that touches user data so the
        tenant filter applies uniformly. Operations that explicitly
        manage their own transaction (e.g. :meth:`find_one_and_update`)
        set the GUC themselves inside their transaction.
        """
        pool = await self._ensure_pool()
        tenant_id = _active_tenant.get()
        from .database import _record_io_metric

        waiting = time.monotonic()
        async with pool.acquire() as conn:
            _record_io_metric("pool_wait_ms", (time.monotonic() - waiting) * 1000)
            # Query logger deliberately never reads query text or parameters.
            # Asyncpg invokes sync loggers with call_soon; capture the current
            # mutable observation holder now so late callbacks retain ownership.
            from .database import _io_metrics

            io_metrics = _io_metrics.get()

            def observe_query(record):
                if io_metrics is not None:
                    io_metrics["driver_statements"] = (
                        io_metrics.get("driver_statements", 0) + 1
                    )
                    io_metrics["driver_duration_ms"] = (
                        io_metrics.get("driver_duration_ms", 0) + record.elapsed * 1000
                    )

            if io_metrics is not None:
                conn.add_query_logger(observe_query)
            try:
                if tenant_id is None:
                    yield conn
                    return
                # SET LOCAL requires a transaction; wrap the user's work in
                # one and commit on success.
                async with conn.transaction():
                    await conn.execute(
                        "SELECT set_config('app.tenant_id', $1, true)",
                        tenant_id,
                    )
                    yield conn
            finally:
                if io_metrics is not None:
                    conn.remove_query_logger(observe_query)

    # ---- RLS install (C6) --------------------------------------------------

    async def enable_rls(
        self,
        collection: str,
        *,
        tenant_required: bool = True,
    ) -> None:
        """Enable row-level security on ``collection`` keyed by ``tenant_id``.

        Installs a policy that admits a row iff its ``tenant_id`` matches
        the current value of the ``app.tenant_id`` GUC. The GUC is set
        per-request by :meth:`tenant`; with no tenant scope in effect
        and ``tenant_required=True`` (the default), no rows are visible
        — a safer default than allowing accidental cross-tenant reads.

        Args:
            collection: Table to protect.
            tenant_required: When ``True`` (default), the policy rejects
                rows whose ``tenant_id`` does not match the GUC; calls
                made without ``tenant(...)`` see nothing. When ``False``,
                the policy admits rows with ``tenant_id IS NULL`` as a
                "global" partition — useful for migration from a
                single-tenant deployment.

        Re-enabling RLS drops and recreates the named policy using the
        requested tenant_required setting. The policy can be removed (along with RLS)
        via ``ALTER TABLE ... DISABLE ROW LEVEL SECURITY`` from a DB
        admin session.

        Note: the policy uses ``current_setting('app.tenant_id', true)``
        — the second argument suppresses the error when the GUC is
        unset, returning empty string. The policy then compares to NULL
        / empty as appropriate.
        """
        if self.index_creation == "managed":
            from .indexes import ManagedSchemaError

            raise ManagedSchemaError(
                "Tenant policy changes require schema provisioning"
            )
        await self._bootstrap_collection(collection)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)
        pool = await self._ensure_pool()

        if tenant_required:
            policy_expr = (
                "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
            )
        else:
            policy_expr = (
                "tenant_id IS NULL OR "
                "tenant_id = NULLIF(current_setting('app.tenant_id', true), '')"
            )

        policy_name = _postgres_index_name(col, "tenant_isolation")
        # ALTER + CREATE POLICY both error if duplicated; check + drop +
        # recreate so re-runs are idempotent. ``DROP POLICY IF EXISTS``
        # is supported on PG 9.5+.
        async with pool.acquire() as conn:
            await conn.execute(f"ALTER TABLE {schema}.{col} ENABLE ROW LEVEL SECURITY")
            # FORCE applies the policy to the table owner too. Without
            # this, the owner role bypasses RLS and gets cross-tenant
            # access — the exact footgun multi-tenant SaaS must avoid.
            # Production users running with a dedicated app role (not
            # owner) can drop the FORCE; the safer default protects the
            # common case where the app connects as the owning role.
            await conn.execute(f"ALTER TABLE {schema}.{col} FORCE ROW LEVEL SECURITY")
            await conn.execute(f"DROP POLICY IF EXISTS {policy_name} ON {schema}.{col}")
            await conn.execute(
                f"CREATE POLICY {policy_name} ON {schema}.{col} "
                f"USING ({policy_expr}) WITH CHECK ({policy_expr})"
            )

    # ---- schema bootstrap --------------------------------------------------

    async def _bootstrap_collection(
        self,
        collection: str,
        *,
        connection: Optional[Any] = None,
        pending: Optional[Set[str]] = None,
    ) -> None:
        """Create the table + base indexes for ``collection`` if missing.

        Idempotent + cached. Safe to call from any code path before a CRUD
        op; the cost on the warm path after first call is one set membership
        check.
        """
        if collection in self._collections_bootstrapped or (
            pending is not None and collection in pending
        ):
            return
        lock = self._collection_bootstrap_locks.setdefault(collection, asyncio.Lock())
        async with lock:
            if collection in self._collections_bootstrapped or (
                pending is not None and collection in pending
            ):
                return
            if connection is None:
                await self._create_collection_schema(collection)
                self._collections_bootstrapped.add(collection)
            else:
                await self._create_collection_schema_on_connection(
                    collection, connection
                )
                if pending is not None:
                    pending.add(collection)

    async def _create_collection_schema(self, collection: str) -> None:
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            await self._create_collection_schema_on_connection(collection, conn)

    async def _create_collection_schema_on_connection(
        self, collection: str, conn: Any
    ) -> None:
        """Create a collection using a caller-owned connection.

        Transactions use this path to avoid checking out a second pool
        connection while already holding one. The DDL remains part of the
        caller's transaction and is only cached globally after commit.
        """
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)
        if self.index_creation == "managed":
            from .indexes import ManagedSchemaError

            if not await conn.fetchval(
                "SELECT to_regclass($1)", f"{self.schema_name}.{collection}"
            ):
                raise ManagedSchemaError("Managed collection is not provisioned")
            return
        gin_name = _postgres_index_name(col, "data_gin")
        entity_name = _postgres_index_name(col, "entity_idx")
        tenant_name = _postgres_index_name(col, "tenant_idx")
        gin_sql = (
            f"CREATE INDEX IF NOT EXISTS {gin_name} "
            f"ON {schema}.{col} USING GIN (data jsonb_path_ops);"
            if self.gin_index == "full" and self.index_creation == "auto"
            else ""
        )
        # An asyncio lock only coordinates callers sharing this instance.
        # PostgreSQL must also serialize first use across workers and
        # independently constructed PostgresDB instances. Keep the advisory
        # lock and DDL in a transaction so the lock lasts through creation.
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
                schema,
                col,
            )
            await conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {schema}.{col} (
                    id         TEXT PRIMARY KEY,
                    entity     TEXT NOT NULL,
                    tenant_id  TEXT,
                    data       JSONB NOT NULL,
                    _v         INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                );
                {gin_sql}
                CREATE INDEX IF NOT EXISTS {entity_name}
                    ON {schema}.{col} (entity);
                CREATE INDEX IF NOT EXISTS {tenant_name}
                    ON {schema}.{col} (tenant_id)
                    WHERE tenant_id IS NOT NULL;
                """
            )

    # ---- payload helpers ---------------------------------------------------

    @staticmethod
    def _split_payload(data: Dict[str, Any]) -> Tuple[str, str, Optional[str], str]:
        """Extract (id, entity, tenant_id, data_json) from a record dict.

        ``tenant_id`` is optional and reads from ``data["tenant_id"]`` when
        present — multi-tenant callers set it via ``Object``-level field
        declaration; single-tenant callers leave it NULL.

        Raises:
            ValueError: ``data`` lacks an ``id`` field.
        """
        if "id" not in data:
            raise ValueError("PostgresDB.save requires data with an 'id' field")
        rec_id = str(data["id"])
        entity = str(data.get("entity") or "")
        tenant_id = data.get("tenant_id")
        tenant = str(tenant_id) if tenant_id is not None else None
        # asyncpg accepts a Python str for jsonb columns (it round-trips
        # via the JSONB codec); using json.dumps here keeps the serialization
        # cost explicit and lets callers see the exact bytes on the wire.
        data_json = json.dumps(data)
        return rec_id, entity, tenant, data_json

    @staticmethod
    def _encode_vector(value: Any) -> str:
        """Encode a Python list / tuple as a pgvector literal string.

        pgvector accepts ``'[1.0, 2.0, 3.0]'``-style text input; we use
        the string form so we don't take a hard dependency on the
        ``pgvector`` Python codec (callers who install ``jvspatial[pgvector]``
        get the codec automatically; everyone else can still set vectors
        via the text path).

        Raises:
            TypeError: ``value`` is not a list/tuple of numbers.
        """
        if not isinstance(value, (list, tuple)):
            raise TypeError(
                f"vector value must be a list/tuple of numbers, got {type(value).__name__}"
            )
        try:
            floats = [float(v) for v in value]
        except (TypeError, ValueError) as exc:
            raise TypeError(f"vector value contains non-numeric entry: {exc}") from exc
        # JSON-array style matches pgvector's input parser.
        return "[" + ",".join(repr(f) for f in floats) + "]"

    @staticmethod
    def _record_from_row(row: Any) -> Dict[str, Any]:
        """Restore the original record dict from a Postgres row.

        We store the full record in the ``data`` JSONB column. The other
        columns (``id``, ``entity``, ``tenant_id``, ``_v``) are denormalized
        copies for indexing — readers always see the JSONB blob.
        """
        if row is None:
            return None  # type: ignore[return-value]
        data = row["data"]
        if isinstance(data, str):
            from .database import _record_io_metric

            # O(1) size evidence for JSON decoding; never stringify a record
            # or expose its contents merely to measure it. This is characters,
            # not wire bytes (which can differ for non-ASCII data).
            _record_io_metric("decoded_chars", len(data))
        # asyncpg returns jsonb as already-decoded Python types when the
        # default codec is in use; if a caller plugged in a non-decoding
        # codec, fall back to json.loads.
        if isinstance(data, (bytes, bytearray, memoryview)):
            data = json.loads(bytes(data).decode("utf-8"))
        elif isinstance(data, str):
            data = json.loads(data)
        return data  # type: ignore[no-any-return]

    # ---- CRUD --------------------------------------------------------------

    async def save(self, collection: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """Upsert a record. Returns the saved record dict.

        Uses ``INSERT ... ON CONFLICT (id) DO UPDATE`` so save is idempotent
        and atomic per-row.
        """
        await self._bootstrap_collection(collection)
        rec_id, entity, tenant, data_json = self._split_payload(data)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)

        # Extract any vector-typed fields configured for this collection.
        vector_cols = self._vector_columns.get(collection, {})
        vec_updates: Dict[str, str] = {}
        for fname in vector_cols:
            if fname in data and data[fname] is not None:
                vec_updates[fname] = self._encode_vector(data[fname])

        async with self._acquire_conn() as conn:
            await conn.execute(
                f"""
                INSERT INTO {schema}.{col} (id, entity, tenant_id, data, updated_at)
                VALUES ($1, $2, $3, $4::jsonb, NOW())
                ON CONFLICT (id) DO UPDATE SET
                    entity     = EXCLUDED.entity,
                    tenant_id  = EXCLUDED.tenant_id,
                    data       = EXCLUDED.data,
                    updated_at = NOW()
                """,
                rec_id,
                entity,
                tenant,
                data_json,
            )
            # Second round trip when vector columns are configured. Keeps
            # the hot non-vector path single-statement; pays one extra
            # query only when embeddings are part of the record.
            if vec_updates:
                set_clauses: List[str] = []
                bind: List[Any] = []
                for i, (fname, vec) in enumerate(vec_updates.items(), start=1):
                    set_clauses.append(f"{fname} = ${i}::vector")
                    bind.append(vec)
                bind.append(rec_id)
                await conn.execute(
                    f"UPDATE {schema}.{col} SET {', '.join(set_clauses)} "
                    f"WHERE id = ${len(bind)}",
                    *bind,
                )
        return data

    async def insert_if_absent(
        self,
        collection: str,
        data: Dict[str, Any],
        *,
        conflict_target: str = "id",
    ) -> InsertIfAbsentResult:
        """Insert only when ``id`` is absent; never ``ON CONFLICT DO UPDATE``.

        Uses ``INSERT ... ON CONFLICT (id) DO NOTHING RETURNING data``. When
        no row is returned, ``SELECT`` loads the existing stored record.
        Honors tenant scoping via :meth:`_acquire_conn`.
        """
        self._validate_insert_if_absent(data, conflict_target)
        await self._bootstrap_collection(collection)
        rec_id, entity, tenant, data_json = self._split_payload(data)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)

        async with self._acquire_conn() as conn:
            row = await conn.fetchrow(
                f"""
                INSERT INTO {schema}.{col} (id, entity, tenant_id, data, updated_at)
                VALUES ($1, $2, $3, $4::jsonb, NOW())
                ON CONFLICT (id) DO NOTHING
                RETURNING data
                """,
                rec_id,
                entity,
                tenant,
                data_json,
            )
            if row is not None:
                return InsertIfAbsentResult(
                    record=self._record_from_row(row), created=True
                )
            existing = await conn.fetchrow(
                f"SELECT data FROM {schema}.{col} WHERE id = $1", rec_id
            )
            if existing is None:
                raise DatabaseError(
                    "insert_if_absent conflicted but no row with "
                    f"id={rec_id!r} exists in collection {collection!r}"
                )
            return InsertIfAbsentResult(
                record=self._record_from_row(existing), created=False
            )

    async def strip_node_edges(
        self,
        collection: str = "node",
        *,
        batch_size: int = 5000,
        dry_run: bool = False,
    ) -> int:
        """Remove the legacy ``edges`` array from node rows.

        One keyset pass over the primary key, stripping ``edges`` from each
        batch with ``UPDATE … SET data = data - 'edges'`` — idempotent and safe
        to run while the application serves traffic (saves never write the
        array back). Tables with ``FORCE ROW LEVEL SECURITY`` must be
        migrated by a role that bypasses RLS.

        Afterwards run ``VACUUM (ANALYZE) <collection>`` and
        ``REINDEX INDEX CONCURRENTLY <collection>_data_gin`` to reclaim the
        space; neither is run automatically.

        Returns:
            Rows stripped, or — with ``dry_run`` — rows that still carry
            the array.
        """
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1, got {batch_size}")
        await self._bootstrap_collection(collection)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            if dry_run:
                return int(
                    await conn.fetchval(
                        f"SELECT COUNT(*) FROM {schema}.{col} WHERE data ? 'edges'"
                    )
                )
            stripped = 0
            last_id = ""
            while True:
                rows = await conn.fetch(
                    f"SELECT id FROM {schema}.{col} WHERE id > $1 ORDER BY id LIMIT $2",
                    last_id,
                    batch_size,
                )
                if not rows:
                    return stripped
                ids = [r["id"] for r in rows]
                last_id = ids[-1]
                status = await conn.execute(
                    f"UPDATE {schema}.{col} SET data = data - 'edges', "
                    f"updated_at = NOW() "
                    f"WHERE id = ANY($1::text[]) AND data ? 'edges'",
                    ids,
                )
                stripped += int(status.rsplit(" ", 1)[1])

    async def get(self, collection: str, id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single record by id."""
        await self._bootstrap_collection(collection)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)
        async with self._acquire_conn() as conn:
            row = await conn.fetchrow(
                f"SELECT data FROM {schema}.{col} WHERE id = $1", str(id)
            )
        return self._record_from_row(row) if row is not None else None

    async def delete(self, collection: str, id: str) -> None:
        """Delete a record by id. Silent if not present."""
        await self._bootstrap_collection(collection)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)
        async with self._acquire_conn() as conn:
            await conn.execute(f"DELETE FROM {schema}.{col} WHERE id = $1", str(id))

    async def find(
        self,
        collection: str,
        query: Dict[str, Any],
        *,
        limit: Optional[int] = None,
        sort: Optional[List[Tuple[str, int]]] = None,
    ) -> List[Dict[str, Any]]:
        """Find records matching ``query``.

        Pushes the full Mongo-style query down to JSONB SQL via
        :func:`translate_query`. When the translator cannot express some
        portion (``$where`` / ``$text`` / unknown operator), falls back to
        loading the collection and applying :class:`QueryEngine.match`
        in-Python — same safety net SQLite uses.
        """
        if limit == 0:
            return []
        await self._bootstrap_collection(collection)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)

        # Peel off any $near operator so we can translate the rest of the
        # query normally and then append ORDER BY <field> <=> <vec>.
        filtered_query, vec_field, vec_literal, vec_limit, vec_ops = (
            self._pop_vector_clause(collection, query)
            if query
            else (query, None, None, None, None)
        )

        translated = translate_query(filtered_query) if filtered_query else ("", [])
        if translated is None:
            records = []
            candidates = self._fallback_records(collection, query, sort=sort)
            try:
                async for record in candidates:
                    if QueryEngine.match(record, query):
                        records.append(record)
                        if (
                            limit is not None
                            and len(records) >= limit
                            and (not sort or translate_sort(sort) is not None)
                        ):
                            break
            finally:
                await candidates.aclose()
            return finalize_find_results(records, sort=sort, limit=limit)

        where_sql, params = translated
        sort_sql = translate_sort(sort) if vec_field is None else None
        if (
            self.gin_index == "off"
            and not self._gin_off_warned
            and _uses_containment_ops(query)
        ):
            self._gin_off_warned = True
            logger.warning(
                "PostgresDB: $all / $elemMatch query on %s.%s with gin_index='off' "
                "— no whole-document GIN serves it; add a targeted index if it is "
                "hot (logged once per adapter)",
                schema,
                col,
            )

        clauses: List[str] = []
        if where_sql:
            clauses.append(where_sql)
        where_clause = f" WHERE {' AND '.join(clauses)}" if clauses else ""

        # Vector ORDER BY wins over the user-supplied sort when both are
        # present — the only sensible composition for hybrid retrieval.
        if vec_field is not None:
            params = list(params) + [vec_literal]
            order_clause = f" ORDER BY {vec_field} {vec_ops} ${len(params)}::vector"
        elif sort_sql:
            order_clause = f" ORDER BY {sort_sql}"
        else:
            order_clause = ""

        # The sort pushdown may have failed (``translate_sort`` returns None
        # for an unsafe field path). The ordering then has to happen in
        # memory — which means the LIMIT must NOT be pushed down: the
        # database would return an arbitrary N rows and we would order that
        # arbitrary subset instead of the true top N. SQLite
        # (``sqlite.py``) and DynamoDB withhold it for the same reason.
        sort_in_memory = bool(sort) and sort_sql is None and vec_field is None

        effective_limit = limit
        if vec_limit is not None and (limit is None or vec_limit < limit):
            effective_limit = vec_limit
        limit_clause = ""
        if effective_limit is not None and not sort_in_memory:
            params = list(params) + [int(effective_limit)]
            limit_clause = f" LIMIT ${len(params)}"

        sql = (
            f"SELECT data FROM {schema}.{col}{where_clause}{order_clause}{limit_clause}"
        )
        async with self._acquire_conn() as conn:
            rows = await conn.fetch(sql, *params)
        records = [self._record_from_row(r) for r in rows]

        # Vector queries keep their distance ordering: re-sorting by the
        # user's ``sort`` here would discard the ORDER BY the comment above
        # says wins.
        if sort_in_memory:
            records = finalize_find_results(records, sort=sort, limit=limit)
        return records

    async def create_binary_text_keyset_indexes(self, collection, **kwargs):
        """Prepare indexes for explicit Python-compatible text keyset reads."""
        from ._binary_text_keyset import create_indexes

        await create_indexes(self, collection, **kwargs)

    async def find_binary_text_keyset(self, collection, query, **kwargs):
        """Return a bounded ordered page, or None if ordering is unsupported."""
        from ._binary_text_keyset import read_page

        return await read_page(self, collection, query, **kwargs)

    async def install_graph_binding_projection(
        self,
        *,
        partition_path: str,
        record_entity: str,
        edge_entity: str,
        parent_id: str,
        facts: Tuple[LiteralBindingFact, ...],
    ) -> None:
        """Backfill one exact binding partition under a source write fence.

        Run explicitly during maintenance. The resulting projection is used
        on this adapter instance for matching requests. Unmatched, invalidated
        and tenant-filtered reads retain the native query.
        """
        if self.index_creation == "managed":
            from .indexes import ManagedSchemaError

            raise ManagedSchemaError(
                "Projection installation requires a reviewed maintenance plan"
            )
        from ._binding_projection_postgres import BindingProjection, install

        projection = BindingProjection(
            partition_path, record_entity, edge_entity, parent_id, facts
        )
        await install(self, projection)
        self._binding_projection = projection

    async def attach_graph_binding_projection(
        self,
        *,
        partition_path: str,
        record_entity: str,
        edge_entity: str,
        parent_id: str,
        facts: Tuple[LiteralBindingFact, ...],
    ) -> bool:
        """Configure a worker to use existing projection facts without running DDL."""
        from ._binding_projection_postgres import BindingProjection, available

        projection = BindingProjection(
            partition_path, record_entity, edge_entity, parent_id, facts
        )
        if not await available(self):
            return False
        self._binding_projection = projection
        return True

    async def invalidate_graph_binding_projection(self) -> bool:
        """Unpublish projected facts across workers without source-table DDL."""
        from ._binding_projection_postgres import invalidate

        changed = await invalidate(self)
        self._binding_projection = None
        return changed

    async def summarize_graph_bindings(
        self,
        query: Dict[str, Any],
        *,
        record_entity: str,
        edge_entity: str,
        parent_id: str,
        facts: Tuple[LiteralBindingFact, ...],
        max_records: int = 100000,
        max_edges: int = 400000,
    ) -> Optional[GraphBindingSummary]:
        """Return storage binding facts; no application policy is supplied."""
        from ._graph_binding_postgres import summarize

        projection = self._binding_projection
        if (
            projection is not None
            and record_entity == projection.record_entity
            and edge_entity == projection.edge_entity
            and parent_id == projection.parent_id
            and facts == projection.facts
            and type(max_records) is int
            and max_records > 0
            and type(max_edges) is int
            and max_edges > 0
        ):
            excluded_ids = projection.excluded_ids(query)
            if excluded_ids is not None:
                from ._binding_projection_postgres import read

                result = await read(
                    self,
                    projection,
                    max_records=max_records,
                    max_edges=max_edges,
                    excluded_ids=excluded_ids,
                )
                if result is not None:
                    return result

        return await summarize(
            self,
            query,
            record_entity=record_entity,
            edge_entity=edge_entity,
            parent_id=parent_id,
            facts=facts,
            max_records=max_records,
            max_edges=max_edges,
        )

    def _native_projection_sql(
        self,
        collection: str,
        query: Dict[str, Any],
        names: List[str],
        *,
        limit: Optional[int],
        sort: Optional[List[Tuple[str, int]]],
    ) -> Optional[Tuple[str, List[Any]]]:
        """SQL for a flat projection, or None when the caller must fall back.

        An empty statement means the limit is zero and no query should run.
        Pooled and transactional reads share this so both keep one snapshot.
        """
        translated = translate_query(query)
        ordering = translate_sort(sort)
        if (
            translated is None
            or (sort and ordering is None)
            or any(
                not _SAFE_IDENT_RE.fullmatch(part)
                for name in names
                for part in name.split(".")
            )
        ):
            return None
        if limit == 0:
            return "", []
        col, schema = _safe_collection(collection), _safe_collection(self.schema_name)
        pieces = []
        for name in names:
            path = ",".join(name.split("."))
            value = f"(data #> '{{{path}}}')"
            # Identifier validation above makes both literals safe; SQL NULL
            # denotes missing while JSON null must remain in the projection.
            pieces.append(
                f"CASE WHEN {value} IS NOT NULL THEN jsonb_build_object('{name}', {value}) ELSE '{{}}'::jsonb END"
            )
        where, params = translated
        sql = f"SELECT ({' || '.join(pieces)}) AS data FROM {schema}.{col}"
        if where:
            sql += " WHERE " + where
        if ordering:
            sql += " ORDER BY " + ordering
        if limit is not None:
            params = list(params) + [int(limit)]
            sql += f" LIMIT ${len(params)}"
        return sql, list(params)

    async def find_projected(
        self,
        collection: str,
        query: Dict[str, Any],
        *,
        fields: List[str],
        limit: Optional[int] = None,
        sort: Optional[List[Tuple[str, int]]] = None,
    ) -> List[Dict[str, Any]]:
        """Project supported JSON paths in SQL without transferring full payloads."""
        from .database import projection_fields

        names = projection_fields(fields)
        planned = self._native_projection_sql(
            collection, query, names, limit=limit, sort=sort
        )
        if planned is None:
            return await super().find_projected(
                collection, query, fields=names, limit=limit, sort=sort
            )
        sql, params = planned
        if not sql:
            return []
        await self._bootstrap_collection(collection)
        async with self._acquire_conn() as connection:
            rows = await connection.fetch(sql, *params)
        return [self._record_from_row(row) for row in rows]

    async def _fallback_records(self, collection, query, *, sort=None):
        from .database import DatabaseError, _pushdown_conjuncts, _query_execution

        pushed = _pushdown_conjuncts(query, translate_query)
        where, params = translate_query(pushed) or ("", [])
        col, schema = _safe_collection(collection), _safe_collection(self.schema_name)
        sql = f"SELECT data FROM {schema}.{col}"
        if where:
            sql += f" WHERE {where}"
        ordering = translate_sort(sort)
        if ordering:
            sql += f" ORDER BY {ordering}"
        plan = {
            "execution_mode": "residual_scan",
            "partial_pushdown": bool(pushed),
            "scanned_rows": 0,
        }
        _query_execution.set(plan)
        async with self._acquire_conn() as conn:
            async with conn.transaction():
                async for row in conn.cursor(sql, *params, prefetch=128):
                    if (
                        self.fallback_scan_limit is not None
                        and plan["scanned_rows"] >= self.fallback_scan_limit
                    ):
                        raise DatabaseError(
                            "PostgreSQL fallback scan exceeded fallback_scan_limit"
                        )
                    plan["scanned_rows"] += 1
                    from .database import _record_decoded_bytes

                    _record_decoded_bytes(row["data"])
                    yield self._record_from_row(row)

    async def count_incident_edges(
        self, collection: str, node_ids: List[str]
    ) -> Dict[str, int]:
        """Count incident edges per requested node, counting self-loops once."""
        counts = dict.fromkeys(node_ids, 0)
        if not counts:
            return counts
        await self._bootstrap_collection(collection)
        col, schema = _safe_collection(collection), _safe_collection(self.schema_name)
        source, target = "(data->>'source')", "(data->>'target')"
        sql = f"""SELECT nid, COUNT(*) AS n FROM (
            SELECT {source} AS nid FROM {schema}.{col} WHERE {source}=ANY($1::text[])
            UNION ALL
            SELECT {target} AS nid FROM {schema}.{col} WHERE {target}=ANY($1::text[]) AND {target} IS DISTINCT FROM {source}
        ) AS endpoints GROUP BY nid"""
        async with self._acquire_conn() as conn:
            rows = await conn.fetch(sql, list(counts))
        counts.update({row["nid"]: int(row["n"]) for row in rows})
        return counts

    async def _find_ids_with_connection(
        self,
        connection: Any,
        collection: str,
        query: Dict[str, Any],
        *,
        limit: Optional[int],
        sort: Optional[List[Tuple[str, int]]],
        offset: int,
    ) -> Optional[List[str]]:
        """Shared native ID projection for pooled and transactional reads.

        ``None`` signals that the caller must use its own transaction-safe
        fallback for an unsupported filter or sort.
        """
        from .database import _keyset_sort_fields

        if offset < 0 or (limit is not None and limit < 0):
            raise ValueError("offset and limit must be nonnegative")
        if limit == 0:
            return []
        translated = translate_query(query)
        ordering = translate_sort(_keyset_sort_fields(sort))
        if translated is None or ordering is None:
            return None
        where, values = translated
        params = list(values)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)
        sql = f"SELECT id FROM {schema}.{col}"
        if where:
            sql += f" WHERE {where}"
        sql += f" ORDER BY {ordering}"
        if limit is not None:
            params.append(limit)
            sql += f" LIMIT ${len(params)}"
        params.append(offset)
        sql += f" OFFSET ${len(params)}"
        rows = await connection.fetch(sql, *params)
        return [row["id"] for row in rows]

    async def _count_with_connection(
        self, connection: Any, collection: str, query: Dict[str, Any]
    ) -> Optional[int]:
        """Shared native COUNT; ``None`` signals an in-memory fallback."""
        translated = translate_query(query) if query else ("", [])
        if translated is None:
            return None
        where_sql, params = translated
        clause = f" WHERE {where_sql}" if where_sql else ""
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)
        row = await connection.fetchrow(
            f"SELECT COUNT(*) AS n FROM {schema}.{col}{clause}", *params
        )
        return int(row["n"]) if row else 0

    async def _find_many_with_connection(
        self, connection: Any, collection: str, ids: List[str]
    ) -> Dict[str, Dict[str, Any]]:
        """Shared held-connection implementation for set ID lookups."""
        if not ids:
            return {}
        unique_ids = list(dict.fromkeys(str(value) for value in ids))
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)
        rows = await connection.fetch(
            f"SELECT id, data FROM {schema}.{col} WHERE id = ANY($1::text[])",
            unique_ids,
        )
        return {row["id"]: self._record_from_row(row) for row in rows}

    async def find_ids(
        self,
        collection: str,
        query: Dict[str, Any],
        *,
        limit: Optional[int] = None,
        sort: Optional[List[Tuple[str, int]]] = None,
        offset: int = 0,
    ) -> List[str]:
        """Project physical IDs, with filtering/sorting/offset in PostgreSQL."""
        if limit == 0:
            return []
        await self._bootstrap_collection(collection)
        async with self._acquire_conn() as conn:
            ids = await self._find_ids_with_connection(
                conn,
                collection,
                query,
                limit=limit,
                sort=sort,
                offset=offset,
            )
        if ids is not None:
            return ids
        return await super().find_ids(
            collection, query, limit=limit, sort=sort, offset=offset
        )

    async def count(
        self, collection: str, query: Optional[Dict[str, Any]] = None
    ) -> int:
        """Count records matching ``query``.

        Empty query → SQL ``COUNT(*)`` (single round trip).
        Translatable query → ``SELECT COUNT(*) ... WHERE <translated>``.
        Untranslatable → streams candidates after safe partial pushdown.
        """
        q = query or {}
        await self._bootstrap_collection(collection)

        if not q:
            async with self._acquire_conn() as conn:
                result = await self._count_with_connection(conn, collection, q)
            return result if result is not None else 0

        if translate_query(q) is None:
            total = 0
            candidates = self._fallback_records(collection, q)
            try:
                async for record in candidates:
                    total += bool(QueryEngine.match(record, q))
            finally:
                await candidates.aclose()
            return total
        async with self._acquire_conn() as conn:
            result = await self._count_with_connection(conn, collection, q)
        return result or 0

    async def find_many(
        self, collection: str, ids: List[str]
    ) -> Dict[str, Dict[str, Any]]:
        """Bulk-fetch by id with a single ``WHERE id = ANY($1)`` round trip."""
        if not ids:
            return {}
        await self._bootstrap_collection(collection)
        async with self._acquire_conn() as conn:
            return await self._find_many_with_connection(conn, collection, ids)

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
        with_edges: bool = False,
    ) -> Tuple[str, List[Any]]:
        """Build the single-hop neighbour query shared by find / count.

        Two shapes, both one round trip:

        * **join** — ``edge ⋈ node`` driven by the ``source`` / ``target``
          index. Used for one edge type in one direction (duplicate-free under
          the ``(source, target, entity)`` unique index, so ``LIMIT`` stops
          after N rows whatever the node's degree) and whenever edge rows are
          requested.
        * **semi-join** — ``node WHERE id IN (<far endpoints>)``. Used for
          several / no edge types or ``direction="both"``, where one neighbour
          can be reached through several edges and must appear once.

        Raises:
            ValueError: ``direction`` not in ``{"out", "in", "both"}``.
            NotImplementedError: ``edge_query`` / ``node_query`` / ``sort``
                cannot be translated — callers fall back to the Python path
                rather than drop the filter.
        """
        if direction not in ("out", "in", "both"):
            raise ValueError(
                f"direction must be 'out', 'in' or 'both', got {direction!r}"
            )
        edge_col = _safe_collection(edge_collection)
        node_col = _safe_collection(node_collection)
        schema = _safe_collection(self.schema_name)
        params: List[Any] = [str(start_id)]

        def bind(value: Any) -> str:
            params.append(value)
            return f"${len(params)}"

        def fragment(query: Optional[Dict[str, Any]], table: str) -> str:
            if not query:
                return ""
            translated = translate_query(query, table=table)
            if translated is None:
                raise NotImplementedError(
                    f"find_connected_nodes: {table}-side filter does not "
                    f"translate to SQL: {query!r}"
                )
            sql, sub_params = translated
            if not sql:
                return ""
            shifted = _shift_placeholders(sql, shift=len(params))
            params.extend(sub_params)
            return f" AND ({shifted})"

        edge_pred = ""
        if edge_entities is not None:
            edge_pred += f" AND e.entity = ANY({bind(list(edge_entities))}::text[])"
        edge_pred += fragment(edge_query, "e")
        node_pred = ""
        if node_entities is not None:
            node_pred += f" AND n.entity = ANY({bind(list(node_entities))}::text[])"
        node_pred += fragment(node_query, "n")

        # (near endpoint = start_id, far endpoint = neighbour) per branch.
        ends = {
            "out": [("source", "target")],
            "in": [("target", "source")],
            "both": [("source", "target"), ("target", "source")],
        }[direction]
        join_form = with_edges or (
            direction != "both"
            and edge_entities is not None
            and len(edge_entities) == 1
        )
        if join_form:
            edge_col_sql = ", e.data AS edge" if with_edges else ""
            inner = " UNION ALL ".join(
                f"SELECT n.id AS id, n.data AS data{edge_col_sql} "
                f"FROM {schema}.{edge_col} e "
                f"JOIN {schema}.{node_col} n ON n.id = (e.data #>> '{{{far}}}') "
                f"WHERE (e.data #>> '{{{near}}}') = $1{edge_pred}{node_pred}"
                for near, far in ends
            )
        else:
            far_ids = " UNION ALL ".join(
                f"SELECT (e.data #>> '{{{far}}}') FROM {schema}.{edge_col} e "
                f"WHERE (e.data #>> '{{{near}}}') = $1{edge_pred}"
                for near, far in ends
            )
            inner = (
                f"SELECT n.id AS id, n.data AS data FROM {schema}.{node_col} n "
                f"WHERE n.id IN ({far_ids}){node_pred}"
            )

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
        limit_sql = f" LIMIT {bind(int(limit))}" if limit is not None else ""
        columns = "sub.data, sub.edge" if with_edges else "sub.data"
        return f"SELECT {columns} FROM ({inner}) sub{order_sql}{limit_sql}", params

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
        with_edges: bool = False,
    ) -> List[Dict[str, Any]]:
        """Single-hop neighbours of ``start_id`` in one round trip.

        Every filter is pushed into SQL: ``edge_entities`` / ``node_entities``
        become ``entity = ANY(...)``, ``edge_query`` / ``node_query`` (record
        paths, same dialect as :meth:`find`) are translated against the edge /
        node side of the join, and ``sort`` / ``limit`` apply to neighbours.
        ``edge_entity`` is the pre-0.0.18 single-type spelling.

        Returns node records — or, with ``with_edges=True``, one
        ``{"node": ..., "edge": ...}`` dict per connecting edge.

        Raises:
            NotImplementedError: a filter or the sort cannot be translated;
                fall back to the Python traversal path.
        """
        if edge_entities is None and edge_entity is not None:
            edge_entities = [edge_entity]
        await self._bootstrap_collection(edge_collection)
        await self._bootstrap_collection(node_collection)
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
            with_edges=with_edges,
        )
        async with self._acquire_conn() as conn:
            rows = await conn.fetch(sql, *params)
        if with_edges:
            return [
                {
                    "node": self._record_from_row(r),
                    "edge": self._record_from_row({"data": r["edge"]}),
                }
                for r in rows
            ]
        return [self._record_from_row(r) for r in rows]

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
        """``COUNT`` of the neighbours :meth:`find_connected_nodes` would return."""
        await self._bootstrap_collection(edge_collection)
        await self._bootstrap_collection(node_collection)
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
        async with self._acquire_conn() as conn:
            return int(await conn.fetchval(sql, *params))

    async def find_connected_nodes_bulk(
        self,
        node_collection: str,
        edge_collection: str,
        start_ids: Sequence[str],
        *,
        direction: str = "out",
        edge_entities: Optional[Sequence[str]] = None,
        node_entities: Optional[Sequence[str]] = None,
        edge_query: Optional[Dict[str, Any]] = None,
        node_query: Optional[Dict[str, Any]] = None,
        limit_per_source: Optional[int] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Neighbours of many sources in one round trip, capped per source.

        ``ROW_NUMBER() OVER (PARTITION BY source ORDER BY neighbour id)`` keeps
        at most ``limit_per_source`` distinct neighbours per start id.
        ``direction`` is ``"out"`` or ``"in"``.

        Raises:
            NotImplementedError: a filter cannot be translated.
        """
        if direction not in ("out", "in"):
            raise ValueError(f"direction must be 'out' or 'in', got {direction!r}")
        out: Dict[str, List[Dict[str, Any]]] = {str(s): [] for s in start_ids}
        if not out:
            return out
        await self._bootstrap_collection(edge_collection)
        await self._bootstrap_collection(node_collection)
        edge_col = _safe_collection(edge_collection)
        node_col = _safe_collection(node_collection)
        schema = _safe_collection(self.schema_name)
        near, far = ("source", "target") if direction == "out" else ("target", "source")
        params: List[Any] = [list(out)]
        preds = ""
        for entities, table in ((edge_entities, "e"), (node_entities, "n")):
            if entities is not None:
                params.append(list(entities))
                preds += f" AND {table}.entity = ANY(${len(params)}::text[])"
        for query, table in ((edge_query, "e"), (node_query, "n")):
            if not query:
                continue
            translated = translate_query(query, table=table)
            if translated is None:
                raise NotImplementedError(
                    f"find_connected_nodes_bulk: filter does not translate: {query!r}"
                )
            sql, sub_params = translated
            if sql:
                preds += f" AND ({_shift_placeholders(sql, shift=len(params))})"
                params.extend(sub_params)
        cap = ""
        if limit_per_source is not None:
            params.append(int(limit_per_source))
            cap = f" WHERE r.rn <= ${len(params)}"
        sql = (
            f"WITH pairs AS ("
            f"SELECT DISTINCT (e.data #>> '{{{near}}}') AS src, n.id AS nid "
            f"FROM {schema}.{edge_col} e "
            f"JOIN {schema}.{node_col} n ON n.id = (e.data #>> '{{{far}}}') "
            f"WHERE (e.data #>> '{{{near}}}') = ANY($1::text[]){preds}"
            f"), ranked AS ("
            f"SELECT src, nid, ROW_NUMBER() OVER (PARTITION BY src ORDER BY nid) AS rn "
            f"FROM pairs) "
            f"SELECT r.src AS src, n.data AS data FROM ranked r "
            f"JOIN {schema}.{node_col} n ON n.id = r.nid{cap} ORDER BY r.src, r.rn"
        )
        async with self._acquire_conn() as conn:
            rows = await conn.fetch(sql, *params)
        for row in rows:
            out[row["src"]].append(self._record_from_row(row))
        return out

    async def bulk_save_detailed(
        self, collection: str, records: List[Dict[str, Any]]
    ) -> BulkSaveResult:
        """Bulk upsert via ``COPY FROM STDIN`` into a temp table + merge.

        This is the fastest write path Postgres exposes:

        1. Create a session-temp table with the same shape as the target
           (skipped if it already exists for this transaction).
        2. ``COPY`` all rows into it (binary protocol, ~10x of ``executemany``).
        3. ``INSERT INTO target ... SELECT FROM temp ... ON CONFLICT DO UPDATE``
           — single transactional merge.

        On error during the COPY, all rows fail together (the merge step
        never runs). For partial-success semantics in that case we fall back
        to per-record saves so callers can still inspect ``failed_ids``.
        """
        if not records:
            return BulkSaveResult(attempted=0, saved=0, failed_ids=[])
        for idx, r in enumerate(records):
            if "id" not in r:
                raise ValueError(f"bulk_save: record at index {idx} has no 'id' field")

        await self._bootstrap_collection(collection)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)

        # Build the row tuples once.
        final_records = {str(r["id"]): r for r in records}
        rows: List[Tuple[str, str, Optional[str], str]] = [
            self._split_payload(r) for r in final_records.values()
        ]

        attempted = len(records)
        try:
            # Tenant-scoped like every other write (RLS ``WITH CHECK``).
            async with self._acquire_conn() as conn:
                async with conn.transaction():
                    await conn.execute(
                        f"""
                        CREATE TEMP TABLE IF NOT EXISTS _jvs_bulk_{col} (
                            id        TEXT,
                            entity    TEXT,
                            tenant_id TEXT,
                            data      JSONB
                        ) ON COMMIT DROP
                        """
                    )
                    await conn.copy_records_to_table(
                        f"_jvs_bulk_{col}",
                        records=rows,
                        columns=("id", "entity", "tenant_id", "data"),
                    )
                    await conn.execute(
                        f"""
                        INSERT INTO {schema}.{col} (id, entity, tenant_id, data, updated_at)
                        SELECT id, entity, tenant_id, data, NOW() FROM _jvs_bulk_{col}
                        ON CONFLICT (id) DO UPDATE SET
                            entity     = EXCLUDED.entity,
                            tenant_id  = EXCLUDED.tenant_id,
                            data       = EXCLUDED.data,
                            updated_at = NOW()
                        """
                    )
                    # Mirror save()'s configured physical vector updates in
                    # this transaction; JSONB alone does not populate them.
                    for field_name in self._vector_columns.get(collection, {}):
                        updates = [
                            (self._encode_vector(record[field_name]), str(record["id"]))
                            for record in final_records.values()
                            if field_name in record and record[field_name] is not None
                        ]
                        if updates:
                            await conn.executemany(
                                f"UPDATE {schema}.{col} SET {field_name} = $1::vector WHERE id = $2",
                                updates,
                            )
            return BulkSaveResult(attempted=attempted, saved=attempted, failed_ids=[])
        except Exception as exc:
            # The fast path failed — fall back to per-record saves so callers
            # can still see which IDs survived.
            logger.warning(
                "PostgresDB.bulk_save fast path failed (%s); falling back to per-record",
                exc,
            )
            saved = 0
            failed_ids: List[str] = []
            for r in records:
                try:
                    await self.save(collection, dict(r))
                    saved += 1
                except Exception as inner:
                    logger.warning(
                        "PostgresDB.bulk_save: record id=%r failed: %s",
                        r.get("id"),
                        inner,
                    )
                    failed_ids.append(str(r.get("id", "")))
            return BulkSaveResult(
                attempted=attempted, saved=saved, failed_ids=failed_ids
            )

    # ---- index management --------------------------------------------------

    def _describe_index(self, collection, field_or_fields, *, unique=False, **kwargs):
        from .indexes import IndexSpec

        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)

        # Normalize input shape.
        if isinstance(field_or_fields, str):
            fields: List[Tuple[str, int]] = [(field_or_fields, 1)]
        else:
            fields = list(field_or_fields)
        for field_path, _direction in fields:
            for seg in field_path.split("."):
                if not _SAFE_IDENT_RE.match(seg):
                    raise ValueError(
                        f"PostgresDB.create_index rejects field path {field_path!r}: "
                        f"segment {seg!r} must be a safe identifier"
                    )
        field_names = "_".join(f.replace(".", "_") for f, _ in fields)

        entity = kwargs.get("entity")
        if entity is not None and not _SAFE_IDENT_RE.match(str(entity)):
            logger.warning(
                "PostgresDB.create_index: entity %r is not a safe identifier; "
                "index left unscoped",
                entity,
            )
            entity = None
        fulltext = bool(kwargs.get("fulltext"))
        partial_by_entity = bool(entity) and (
            fulltext or bool(kwargs.get("partial_by_entity"))
        )
        entity_leading = (
            bool(entity)
            and not partial_by_entity
            and bool(kwargs.get("entity_leading", True))
            and all(f != "entity" for f, _ in fields)
        )

        where_parts: List[str] = []
        if kwargs.get("where"):
            raise ValueError(
                "Raw index predicates are unsupported; use a partial filter expression"
            )
        else:
            # Translate Mongo-style ``index_partial_filter_expression``
            # (the cross-backend kwarg used by ``attribute(index_unique=...,
            # index_partial_filter_expression=...)``) into a PG WHERE
            # clause. The Mongo form scopes a unique index to a subset of
            # rows (e.g. only Agent-discriminator nodes). Without this
            # translation the index becomes globally unique across the
            # whole collection, which collides the moment any other Node
            # class writes the same field value (real-world breakage
            # surfaced when embedded jvagent's ``Agent.name`` unique
            # constraint applied to every Node in the host's ``node``
            # collection).
            # ``get_indexes()`` emits the partial filter under several
            # name variants depending on the declaration site
            # (``attribute(...)``, ``@compound_index(...)``, the raw
            # MongoDB key). Accept all three so the translator fires
            # regardless of which annotation generated the index_def.
            pfe = (
                kwargs.get("index_partial_filter_expression")
                or kwargs.get("partial_filter_expression")
                or kwargs.get("partialFilterExpression")
            )
            if pfe:
                translated = _translate_partial_filter_expression(pfe)
                if translated is None:
                    raise ValueError(
                        "PostgresDB.create_index: cannot translate "
                        f"index_partial_filter_expression {pfe!r} to a "
                        "PG WHERE clause. Use a supported filter shape "
                        "(equality / $gt / $exists on safe field paths "
                        "with scalar values)."
                    )
                where_parts.append(translated)
        if partial_by_entity:
            where_parts.append(f"entity = {_pg_string_literal(str(entity))}")
        where_clause = f" WHERE {' AND '.join(where_parts)}" if where_parts else ""

        # pg_index bits: DESC=1, NULLS FIRST=2. An existing canonical
        # name can have the wrong ordering after an annotation changes.
        want_indoption: List[int] = []
        if fulltext:
            expr = tsvector_expression([f for f, _ in fields])
            if expr is None:  # pragma: no cover - paths validated above
                raise ValueError(f"unsafe full-text fields: {fields!r}")
            keys = [expr]
            method = "gin"
            suffix = "fts"
        else:
            keys = ["entity"] if entity_leading else []
            want_indoption = [0] * len(keys)
            for field_path, direction in fields:
                extract = _pg_field_extract(field_path)
                keys.append(
                    f"{extract} {'ASC' if direction == 1 else 'DESC NULLS LAST'}"
                )
                want_indoption.append(0 if direction == 1 else 1)
            method = kwargs.get("method", "btree")
            suffix = "uniq" if unique else "idx"
        if method not in ("btree", "hash", "gin", "gist", "brin"):
            raise ValueError(f"Unsupported index method: {method!r}")

        if partial_by_entity:
            scope = f"{str(entity).lower()}_"
        elif entity_leading:
            scope = "entity_"
        else:
            scope = ""
        index_name = _postgres_index_name(f"{col}_{scope}{field_names}", suffix)
        body = f"ON {schema}.{col} USING {method} ({', '.join(keys)}){where_clause}"

        spec = IndexSpec(
            logical_id=index_name,
            owner="jvspatial",
            schema=self.schema_name,
            table=collection,
            keys=tuple(keys),
            method=method,
            predicate=" AND ".join(where_parts),
            unique=bool(unique and not fulltext),
            required=bool(unique and not fulltext),
        )
        return {
            "col": col,
            "schema": schema,
            "index_name": index_name,
            "body": body,
            "fields": fields,
            "scope": scope,
            "fulltext": fulltext,
            "method": method,
            "want_indoption": want_indoption,
            "where_clause": where_clause,
            "entity_leading": entity_leading,
            "field_names": field_names,
            "spec": spec,
        }

    def index_spec(
        self, collection, field_or_fields, *, unique=False, keyset=False, **kwargs
    ):
        """Compile a physical declaration without connecting or performing DDL.

        ``keyset`` selects the exact JSONB ordering used by native pagination,
        including its deterministic ID tie-breaker. It is an explicit separate
        requirement, never an automatically provisioned companion.
        """
        from dataclasses import replace

        description = self._describe_index(
            collection, field_or_fields, unique=unique, **kwargs
        )
        spec = description["spec"]
        if keyset:
            from ._postgres_translate import translate_sort
            from .database import _keyset_sort_fields

            if unique or spec.method != "btree":
                raise ValueError(
                    "Keyset specifications require nonunique btree declarations"
                )
            keys = tuple(
                translate_sort([field])
                for field in _keyset_sort_fields(description["fields"])
            )
            if description["entity_leading"]:
                keys = ("entity",) + keys
            spec = replace(spec, keys=keys)
        return spec

    def binary_text_keyset_specs(self, collection, *, field, scope_field, entity):
        """Describe the three bounded Python-compatible text paging indexes."""
        from ._binary_text_keyset import _expressions
        from .indexes import IndexSpec

        _safe_collection(collection)
        if not _SAFE_IDENT_RE.fullmatch(entity):
            raise ValueError("Invalid entity discriminator")
        title, scope, malformed = _expressions(field, scope_field)
        specs = []
        for direction in ("ASC", "DESC"):
            specs.append(
                IndexSpec(
                    "text-page:" + direction,
                    "jvspatial.pagination",
                    collection,
                    (
                        scope,
                        f"{title} {direction} NULLS LAST",
                        f'id COLLATE "C" {direction}',
                    ),
                    schema=self.schema_name,
                    predicate=f"entity='{entity}' AND NOT {malformed}",
                )
            )
        specs.append(
            IndexSpec(
                "text-page:malformed",
                "jvspatial.pagination",
                collection,
                (scope,),
                schema=self.schema_name,
                predicate=f"entity='{entity}' AND {malformed}",
            )
        )
        return specs

    async def verify_index_spec(self, spec):
        """Check a required index against its applied definition, once per adapter."""
        from .indexes import ManagedSchemaError, definition_digest

        schema = _safe_collection(self.schema_name)
        catalog_table = _safe_collection(self.index_catalog_table)
        catalog_relation = f'"{schema}"."{catalog_table}"'
        if spec.fingerprint in self._managed_verified_indexes:
            return
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            if not await conn.fetchval("SELECT to_regclass($1)", catalog_relation):
                raise ManagedSchemaError("Managed index catalog is not provisioned")
            row = await conn.fetchrow(
                f"SELECT c.definition_hash, pg_get_indexdef(i.indexrelid) AS definition, "
                f"i.indisvalid, i.indisready FROM {catalog_relation} c "
                "JOIN pg_namespace n ON n.nspname=$1 JOIN pg_class r ON r.relnamespace=n.oid AND r.relname=c.index_name "
                "JOIN pg_index i ON i.indexrelid=r.oid WHERE c.fingerprint=$2",
                schema,
                spec.fingerprint,
            )
            if (
                not row
                or not row["indisvalid"]
                or not row["indisready"]
                or definition_digest(row["definition"]) != row["definition_hash"]
            ):
                raise ManagedSchemaError("Required managed index is missing or changed")
        self._managed_verified_indexes.add(spec.fingerprint)

    async def create_index(
        self,
        collection: str,
        field_or_fields: Union[str, List[Tuple[str, int]]],
        unique: bool = False,
        **kwargs: Any,
    ) -> None:
        """Create a functional index on JSONB field paths or top-level columns.

        Field paths use dot notation (``"context.user.id"``) and index
        ``(data #>> '{context,user,id}')``; ``entity`` / ``id`` /
        ``tenant_id`` index the real columns the query translator compares
        against. A descending key is ``DESC NULLS LAST`` — the order
        ``find(sort=...)`` emits — so sort + limit can walk the index.
        ``unique=True`` adds ``CREATE UNIQUE INDEX``.

        Keyword options:

        * ``entity`` — the entity a per-class index serves (passed by
          ``GraphContext.ensure_indexes``). The real ``entity`` column then
          leads the key (``entity_leading=True``, default): every typed
          ``find()`` filters on it, in a table shared by every class. Such an
          index is named ``<col>_entity_<fields>_idx`` so sibling classes
          declaring the same fields share it. ``partial_by_entity=True``
          instead restricts it to ``WHERE entity = '<entity>'``
          (``<col>_<entity>_<fields>_idx``; smaller, one per class).
          ``drop_legacy=True`` also drops the unscoped pre-0.0.18
          ``<col>_<fields>_idx`` / ``_uniq`` index it replaces.
          Generated names stay within PostgreSQL's 63-byte identifier limit;
          overlong compound names retain a stable digest and index suffix.
        * ``fulltext=True`` — a GIN index over ``to_tsvector('simple', ...)``
          of the fields in order (``<col>_<entity>_<fields>_fts``, scoped to
          ``entity`` when given), matching
          ``{"$text": {"$search": ..., "$fields": [<same fields>]}}``.
        * ``index_partial_filter_expression`` — partial index predicate in
          the supported Mongo-style dialect. Raw ``where=`` SQL is rejected.
        * ``method`` — ``btree`` (default), ``hash``, ``gin``, ``gist``, ``brin``.

        An existing index of the same name defined by the pre-0.0.18 rules
        (JSONB paths for top-level columns, ``DESC`` without ``NULLS LAST``)
        or a B-tree with different stored key ordering is rebuilt under a
        temporary name and swapped in. Nullable JSONB sort companions remain
        separately named by their ordering signature.

        In ``index_creation="constraints"`` mode non-unique declarations are
        validated but do not run DDL. Unique indexes retain their enforcement
        and repair behavior, without additional performance sort companions.
        """
        description = self._describe_index(
            collection, field_or_fields, unique=unique, **kwargs
        )
        if self.index_creation == "managed":
            if unique:
                await self.verify_index_spec(description["spec"])
            return
        (
            col,
            schema,
            index_name,
            body,
            fields,
            scope,
            fulltext,
            method,
            want_indoption,
        ) = (
            description[key]
            for key in (
                "col",
                "schema",
                "index_name",
                "body",
                "fields",
                "scope",
                "fulltext",
                "method",
                "want_indoption",
            )
        )
        unique_sql = "UNIQUE " if unique and not fulltext else ""
        where_clause = description["where_clause"]
        entity_leading = description["entity_leading"]
        field_names = description["field_names"]

        # Managed deployments provision performance indexes deliberately. Keep
        # unique enforcement live; skipping ensure_indexes at the graph layer
        # would also skip newly declared uniqueness constraints.
        if self.index_creation == "constraints" and not (unique and not fulltext):
            return
        await self._bootstrap_collection(collection)

        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            # Serialize same-name index creation/repair across cold workers.
            # Transactional DDL also restores the original index on failure.
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
                    schema,
                    f"index:{index_name}",
                )
                if self.index_creation == "auto" and not fulltext and method == "btree":
                    from .database import _keyset_sort_fields

                    sort_keys = translate_sort(_keyset_sort_fields(fields))
                    if sort_keys is None:
                        raise ValueError("Invalid sort index fields")
                    if entity_leading:
                        sort_keys = f"entity, {sort_keys}"
                    sort_signature = hashlib.sha256(sort_keys.encode()).hexdigest()[:8]
                    sort_name = _postgres_index_name(
                        index_name, f"sort_{sort_signature}"
                    )
                    await conn.execute(
                        f"CREATE INDEX IF NOT EXISTS {sort_name} ON {schema}.{col} ({sort_keys}){where_clause}"
                    )
                existing = await conn.fetchval(
                    "SELECT indexdef FROM pg_indexes WHERE schemaname = $1 AND indexname = $2",
                    schema,
                    index_name,
                )
                stale = existing is not None and bool(
                    _STALE_INDEX_DEF_RE.search(existing)
                )
                if existing is not None and not stale and method == "btree":
                    stored = await conn.fetchval(
                        "SELECT i.indoption::int2[] FROM pg_index i "
                        "JOIN pg_class c ON c.oid = i.indexrelid "
                        "JOIN pg_namespace n ON n.oid = c.relnamespace "
                        "WHERE n.nspname = $1 AND c.relname = $2",
                        self.schema_name,
                        index_name,
                    )
                    if stored is not None and list(stored) != want_indoption:
                        stale = True
                if stale:
                    # Build the corrected index first so a unique constraint is
                    # never absent, then swap it in under the canonical name.
                    temp = _postgres_index_name(index_name, "rebuild")
                    await conn.execute(f"DROP INDEX IF EXISTS {schema}.{temp}")
                    await conn.execute(f"CREATE {unique_sql}INDEX {temp} {body}")
                    await conn.execute(f"DROP INDEX {schema}.{index_name}")
                    await conn.execute(
                        f"ALTER INDEX {schema}.{temp} RENAME TO {index_name}"
                    )
                else:
                    await conn.execute(
                        f"CREATE {unique_sql}INDEX IF NOT EXISTS {index_name} {body}"
                    )
                if kwargs.get("drop_legacy") and scope:
                    legacy_suffix = "uniq" if unique else "idx"
                    legacy = _postgres_index_name(f"{col}_{field_names}", legacy_suffix)
                    await conn.execute(f"DROP INDEX IF EXISTS {schema}.{legacy}")

    # ---- atomic compound ops (C4) ------------------------------------------

    async def find_one_and_delete(
        self, collection: str, query: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Atomically find + delete the first matching record.

        Uses ``DELETE ... RETURNING data`` so the lookup and remove happen
        in a single round trip with no read-modify-write race.

        For queries that cannot be expressed in pushdown SQL (``$where`` /
        ``$text``), falls back to the base-class read-modify-write path
        — same safety net the SQLite adapter relies on.
        """
        await self._bootstrap_collection(collection)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)

        from .database import _normalize_id_query

        q = _normalize_id_query(query)
        translated = translate_query(q) if q else ("", [])
        if translated is None:
            return await super().find_one_and_delete(collection, query)

        where_sql, params = translated
        clause = f" WHERE {where_sql}" if where_sql else ""
        # ctid-based scope lets us delete exactly one row even when the
        # predicate would match more — matches MongoDB find_one_and_delete
        # semantics.
        sql = (
            f"DELETE FROM {schema}.{col} "
            f"WHERE ctid = (SELECT ctid FROM {schema}.{col}{clause} LIMIT 1) "
            f"RETURNING data"
        )
        async with self._acquire_conn() as conn:
            row = await conn.fetchrow(sql, *params)
        return self._record_from_row(row) if row is not None else None

    async def find_one_and_update(
        self,
        collection: str,
        query: Dict[str, Any],
        update: Dict[str, Any],
        upsert: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Atomically find + update the first matching record.

        We model the operation as ``SELECT ... FOR UPDATE`` over a single
        row scoped by ``ctid``, then apply the Mongo-style update in
        Python and write back with ``save()``. The ``FOR UPDATE`` lock is
        held until the surrounding transaction commits, so concurrent
        writers serialize on the same row — same safety guarantee as the
        MongoDB-native ``findOneAndUpdate``.

        For queries the translator can't express, falls back to the
        base-class implementation.
        """
        await self._bootstrap_collection(collection)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)

        from .database import _normalize_id_query

        q = _normalize_id_query(query)
        translated = translate_query(q) if q else ("", [])
        if translated is None:
            return await super().find_one_and_update(
                collection, query, update, upsert=upsert
            )

        where_sql, params = translated
        clause = f" WHERE {where_sql}" if where_sql else ""

        # ``_acquire_conn`` applies the tenant scope; under it this
        # transaction is a savepoint inside the tenant-scoped one.
        async with self._acquire_conn() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    f"SELECT ctid, data FROM {schema}.{col}{clause} "
                    f"LIMIT 1 FOR UPDATE",
                    *params,
                )
                if row is None:
                    if not upsert:
                        return None
                    doc: Dict[str, Any] = {}
                    doc_id = query.get("_id", query.get("id"))
                    if doc_id is not None:
                        doc["_id"] = doc_id
                        doc["id"] = str(doc_id)
                    QueryEngine.apply_update(doc, update, apply_set_on_insert=True)
                else:
                    doc = self._record_from_row(row)
                    QueryEngine.apply_update(doc, update, apply_set_on_insert=False)

                record_id = doc.get("id", doc.get("_id"))
                if record_id is not None:
                    doc["id"] = str(record_id)

                # Inline save (we own the transaction).
                rec_id, entity, tenant, data_json = self._split_payload(doc)
                await conn.execute(
                    f"""
                    INSERT INTO {schema}.{col} (id, entity, tenant_id, data, updated_at)
                    VALUES ($1, $2, $3, $4::jsonb, NOW())
                    ON CONFLICT (id) DO UPDATE SET
                        entity     = EXCLUDED.entity,
                        tenant_id  = EXCLUDED.tenant_id,
                        data       = EXCLUDED.data,
                        updated_at = NOW()
                    """,
                    rec_id,
                    entity,
                    tenant,
                    data_json,
                )
                return doc

    def _pop_vector_clause(
        self, collection: str, query: Dict[str, Any]
    ) -> Tuple[
        Dict[str, Any], Optional[str], Optional[str], Optional[int], Optional[str]
    ]:
        """Peel a ``$near`` clause out of ``query`` if one targets a vector column.

        Returns ``(filtered_query, field_name, vector_literal, limit, ops)``.
        When the query has no ``$near`` on a configured vector column the
        first tuple is the unchanged query and the rest are ``None``.

        The ``ops`` string is the distance operator (`<=>` cosine,
        `<->` L2, `<#>` inner product) — picked from the column's index
        configuration. v1 defaults to `<=>` (cosine).
        """
        vector_cols = self._vector_columns.get(collection)
        if not vector_cols or not query:
            return query, None, None, None, None
        filtered = dict(query)
        for fname in vector_cols:
            if fname not in filtered:
                continue
            cond = filtered[fname]
            if not isinstance(cond, dict) or "$near" in cond is False:
                continue
            if "$near" not in cond:
                continue
            vec_value = cond["$near"]
            try:
                vec_literal = self._encode_vector(vec_value)
            except TypeError:
                # Bad vector — leave the clause alone so the
                # default translator can fail loudly.
                continue
            limit_val = cond.get("$limit")
            limit = int(limit_val) if isinstance(limit_val, int) else None
            # Strip the vector ops from the field condition so the
            # general translator doesn't try to push it down. If there
            # are other operators on the same field they remain.
            rest = {k: v for k, v in cond.items() if k not in ("$near", "$limit")}
            if rest:
                filtered[fname] = rest
            else:
                filtered.pop(fname, None)
            # v1 always cosine — index ops choice baked in at
            # enable_vector_column() time.
            return filtered, fname, vec_literal, limit, "<=>"
        return query, None, None, None, None

    # ---- pgvector integration (C7) -----------------------------------------

    async def enable_vector_column(
        self,
        collection: str,
        field_name: str,
        *,
        dim: int,
        index: str = "hnsw",
        ops: str = "vector_cosine_ops",
        m: int = 16,
        ef_construction: int = 64,
    ) -> None:
        """Add a pgvector column + ANN index to ``collection``.

        The column is added to the table (separate from the JSONB ``data``
        blob) so vector ops use proper numeric storage and a native ANN
        index. Vector values flow in via ``save`` / ``bulk_save`` —
        callers put the embedding in ``data[field_name]`` and the adapter
        copies it to the dedicated column.

        Idempotent: re-enabling a vector column with the same dim is a
        no-op. Changing ``dim`` requires manually dropping and recreating
        the column (we refuse to silently destroy data).

        Args:
            collection: Target table.
            field_name: Vector attribute name (also the column name). Must
                be a safe identifier.
            dim: Vector dimension. Common: 384 (MiniLM), 768 (MPNet/BGE),
                1024 (BGE-large), 1536 (OpenAI ada-002), 3072 (OpenAI
                text-embedding-3-large).
            index: ``"hnsw"`` (default, best recall/latency) or
                ``"ivfflat"`` (lower memory, slightly worse recall).
            ops: Distance operator class. ``vector_cosine_ops`` (default;
                pair with ``<=>``), ``vector_l2_ops`` (pair with ``<->``),
                or ``vector_ip_ops`` (pair with ``<#>`` for inner product).
            m: HNSW parameter — max connections per node. Higher = better
                recall, more memory. Default 16 is the pgvector default.
            ef_construction: HNSW build-time accuracy. Higher = slower
                build, better recall. Default 64 is the pgvector default.

        Raises:
            ImportError: pgvector codec isn't installed.
            ValueError: Unsafe identifier, bad ``dim``, or unsupported
                index / ops choice.
        """
        if dim <= 0 or dim > 16000:
            raise ValueError(f"vector dim out of range: {dim}")
        if not _SAFE_IDENT_RE.match(field_name):
            raise ValueError(f"unsafe vector field name: {field_name!r}")
        if index not in ("hnsw", "ivfflat"):
            raise ValueError(f"unsupported vector index method: {index!r}")
        if ops not in ("vector_cosine_ops", "vector_l2_ops", "vector_ip_ops"):
            raise ValueError(f"unsupported vector ops: {ops!r}")

        await self._bootstrap_collection(collection)
        col = _safe_collection(collection)
        schema = _safe_collection(self.schema_name)
        index_name = _postgres_index_name(f"{col}_{field_name}_{index}", "idx")

        async with self._pool_lock:
            pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            if self.index_creation == "managed":
                from .indexes import ManagedSchemaError

                actual = await conn.fetchval(
                    "SELECT format_type(a.atttypid,a.atttypmod) FROM pg_attribute a WHERE a.attrelid=to_regclass($1) AND a.attname=$2 AND NOT a.attisdropped",
                    f"{self.schema_name}.{collection}",
                    field_name,
                )
                if actual != f"vector({dim})":
                    raise ManagedSchemaError("Managed vector column is not provisioned")
                self._vector_columns.setdefault(collection, {})[field_name] = dim
                return
            # Install extension if not present (no-op when already installed).
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
            # Add the column. ``ADD COLUMN IF NOT EXISTS`` is PG 9.6+; we
            # rely on it. asyncpg surfaces a DuplicateColumnError if the
            # column exists with a different type — let it propagate so
            # callers see the real conflict.
            await conn.execute(
                f"ALTER TABLE {schema}.{col} "
                f"ADD COLUMN IF NOT EXISTS {field_name} vector({dim})"
            )
            # Index params for HNSW are passed via WITH (...). IVFFlat
            # needs a lists= parameter; skip it for v1 (HNSW is the
            # recommended default).
            if index == "hnsw":
                params_clause = f" WITH (m = {m}, ef_construction = {ef_construction})"
            else:
                params_clause = ""
            if self.index_creation == "auto":
                await conn.execute(
                    f"CREATE INDEX IF NOT EXISTS {index_name} ON {schema}.{col} "
                    f"USING {index} ({field_name} {ops}){params_clause}"
                )
        # Remember the column for save-path extraction. Mapping is
        # collection -> { field_name: dim }.
        self._vector_columns.setdefault(collection, {})[field_name] = dim

    # ---- cursor pagination (F1) --------------------------------------------

    async def find_iter(
        self,
        collection: str,
        query: Dict[str, Any],
        *,
        sort: Optional[List[Tuple[str, int]]] = None,
        batch_size: int = 100,
        cursor: Optional[bytes] = None,
    ) -> "AsyncGenerator[Dict[str, Any], None]":
        """Native keyset pagination via JSONB predicate composition.

        Each page acquires/releases its pool connection before yielding.
        Every sort value and its direction participate in continuation;
        this live iterator does not own a snapshot transaction.

        Args / yields: see :meth:`Database.find_iter` on the base class.
        """
        # Ordinary resumable iteration does not own a snapshot transaction.
        # Acquire/release inside find() per page so a paused consumer cannot
        # monopolize a connection, and share composite-cursor semantics.
        iterator = super().find_iter(
            collection, query, sort=sort, batch_size=batch_size, cursor=cursor
        )
        try:
            async for rec in iterator:
                yield rec
        finally:
            close = getattr(iterator, "aclose", None)
            if callable(close):
                await close()

    # ---- walker traversal (C5) ---------------------------------------------

    async def traverse(
        self,
        edge_collection: str,
        start_id: str,
        *,
        direction: str = "out",
        max_depth: int = 1,
        edge_filter: Optional[Dict[str, Any]] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Breadth-first walk from ``start_id`` through ``edge_collection``.

        Postgres implements this with a single recursive CTE, collapsing
        what would be N round trips on document backends (one ``find``
        per hop) into one query. The CTE walks edges where
        ``data->>'source'`` (or ``target``, depending on direction) matches
        the current node, expanding to the opposite endpoint at each step.

        Edges are assumed to follow the jvspatial convention: ``data``
        JSONB contains ``"source"`` and ``"target"`` string fields with
        endpoint node IDs.

        Args:
            edge_collection: Collection holding the edge records.
            start_id: Node id to start the walk from.
            direction: ``"out"`` follows ``source -> target``, ``"in"``
                follows ``target -> source``, ``"both"`` walks either
                way at each step.
            max_depth: Maximum hops from ``start_id``. ``1`` returns
                direct neighbors only.
            edge_filter: Optional Mongo-style query applied to the edge
                ``data`` at every hop. Reuses the translator; if any
                portion can't be pushed down the call raises
                ``NotImplementedError`` (callers can fall back to a
                per-hop walk).
            limit: Optional cap on the number of returned hops (post-dedup).

        Returns:
            One dict per discovered (node, edge, depth) triple::

                {"node_id": "...", "edge_id": "...", "depth": N, "parent_id": "..."}

            Results are deduplicated by ``node_id`` keeping the shortest
            depth. ``parent_id`` references the node we arrived from.
            The starting node itself is NOT included.

        Raises:
            ValueError: ``direction`` not in ``{"out", "in", "both"}``;
                ``max_depth`` < 1.
            NotImplementedError: ``edge_filter`` cannot be pushed down to
                SQL — caller should fall back to per-hop iteration.
        """
        if direction not in ("out", "in", "both"):
            raise ValueError(
                f"direction must be 'out', 'in', or 'both', got {direction!r}"
            )
        if max_depth < 1:
            raise ValueError(f"max_depth must be >= 1, got {max_depth}")

        await self._bootstrap_collection(edge_collection)
        col = _safe_collection(edge_collection)
        schema = _safe_collection(self.schema_name)

        # Translate the optional edge filter into a SQL fragment we can
        # AND into both the seed and recursive arms.
        edge_filter_sql = ""
        edge_filter_params: List[Any] = []
        if edge_filter:
            translated = translate_query(edge_filter)
            if translated is None:
                raise NotImplementedError(
                    "PostgresDB.traverse: edge_filter contains operators "
                    "that don't push down to SQL; fall back to per-hop walk"
                )
            edge_filter_sql, edge_filter_params = translated

        # ParamBuilder isn't ideal here because we splice the same params
        # into two arms of the CTE; we keep the raw positional binding.
        # Layout: $1 = start_id, $2 = max_depth, then edge_filter params,
        # then optional $N for the LIMIT.
        params: List[Any] = [str(start_id), int(max_depth)]
        # Shift edge filter placeholders so they refer to params after our
        # first two ($1 / $2). asyncpg requires monotonic $1..$N — we
        # rewrite the translated fragment to bump each placeholder by 2.
        if edge_filter_sql:
            shifted = _shift_placeholders(edge_filter_sql, shift=len(params))
            edge_filter_clause = f" AND ({shifted})"
            params.extend(edge_filter_params)
        else:
            edge_filter_clause = ""

        # Build direction-aware join predicates.
        if direction == "out":
            seed_pred = "(data ->> 'source') = $1"
            seed_next = "data ->> 'target'"
            recur_pred = "(e.data ->> 'source') = walk.node_id"
            recur_next = "e.data ->> 'target'"
        elif direction == "in":
            seed_pred = "(data ->> 'target') = $1"
            seed_next = "data ->> 'source'"
            recur_pred = "(e.data ->> 'target') = walk.node_id"
            recur_next = "e.data ->> 'source'"
        else:  # both
            seed_pred = "((data ->> 'source') = $1 OR (data ->> 'target') = $1)"
            seed_next = (
                "CASE WHEN (data ->> 'source') = $1 "
                "THEN (data ->> 'target') ELSE (data ->> 'source') END"
            )
            recur_pred = (
                "((e.data ->> 'source') = walk.node_id "
                "OR (e.data ->> 'target') = walk.node_id)"
            )
            recur_next = (
                "CASE WHEN (e.data ->> 'source') = walk.node_id "
                "THEN (e.data ->> 'target') ELSE (e.data ->> 'source') END"
            )

        limit_clause = ""
        if limit is not None:
            params.append(int(limit))
            limit_clause = f" LIMIT ${len(params)}"

        sql = f"""
        WITH RECURSIVE walk(node_id, parent_id, edge_id, depth) AS (
            SELECT
                {seed_next} AS node_id,
                $1 AS parent_id,
                id AS edge_id,
                1 AS depth
            FROM {schema}.{col}
            WHERE {seed_pred}{edge_filter_clause}
            UNION ALL
            SELECT
                {recur_next} AS node_id,
                walk.node_id AS parent_id,
                e.id AS edge_id,
                walk.depth + 1 AS depth
            FROM walk
            JOIN {schema}.{col} e ON {recur_pred}
            WHERE walk.depth < $2{edge_filter_clause}
        )
        SELECT DISTINCT ON (node_id) node_id, parent_id, edge_id, depth
        FROM walk
        WHERE node_id IS NOT NULL
        ORDER BY node_id, depth ASC{limit_clause}
        """

        async with self._acquire_conn() as conn:
            rows = await conn.fetch(sql, *params)
        return [
            {
                "node_id": row["node_id"],
                "parent_id": row["parent_id"],
                "edge_id": row["edge_id"],
                "depth": int(row["depth"]),
            }
            for row in rows
        ]

    # ---- transactions ------------------------------------------------------

    async def begin_transaction(self) -> "PostgresTransaction":
        """Open a transactional context backed by an asyncpg connection.

        Returns a :class:`PostgresTransaction` that holds a dedicated
        connection out of the pool for the duration of the transaction.
        The connection is released on commit/rollback. Callers normally
        use :func:`jvspatial.db.transaction.transaction_context` rather
        than calling this directly.
        """
        pool = await self._ensure_pool()
        conn = await pool.acquire()
        txn = conn.transaction()
        try:
            await txn.start()
            tenant_id = _active_tenant.get()
            if tenant_id is not None:
                await conn.execute(
                    "SELECT set_config('app.tenant_id', $1, true)", tenant_id
                )
            return PostgresTransaction(self, conn, txn)
        except BaseException:
            try:
                if getattr(txn, "is_active", False):
                    await txn.rollback()
            finally:
                await pool.release(conn)
            raise

    async def commit_transaction(self, transaction: "PostgresTransaction") -> None:
        """Commit ``transaction`` and release its connection back to the pool."""
        await transaction.commit()

    async def rollback_transaction(self, transaction: "PostgresTransaction") -> None:
        """Roll back ``transaction`` and release its connection back to the pool."""
        await transaction.rollback()

    # ---- index management --------------------------------------------------

    async def drop_deprecated_indexes(self, deprecated: Dict[str, List[str]]) -> None:
        """Drop indexes named in ``deprecated`` (collection -> list of names)."""
        if not deprecated:
            return
        pool = await self._ensure_pool()
        schema = _safe_collection(self.schema_name)
        async with pool.acquire() as conn:
            for collection, names in deprecated.items():
                _ = _safe_collection(collection)  # validate even though unused below
                for name in names:
                    if not _SAFE_IDENT_RE.match(name):
                        # Names that fail the PG identifier check (e.g.
                        # Mongo-style ``context.session_id_1`` with dots)
                        # cannot exist as PG indexes — there is nothing
                        # to drop. Log at DEBUG so cross-backend
                        # migrations that share a deprecated-index
                        # registry don't spam WARNING on every boot.
                        logger.debug(
                            "PostgresDB.drop_deprecated_indexes: skipping "
                            "name %r (not a valid PG identifier)",
                            name,
                        )
                        continue
                    try:
                        await conn.execute(f"DROP INDEX IF EXISTS {schema}.{name}")
                    except Exception as exc:  # pragma: no cover - defensive
                        logger.warning(
                            "PostgresDB.drop_deprecated_indexes: %s failed: %s",
                            name,
                            exc,
                        )


# ---- transaction handle -----------------------------------------------------


class PostgresTransaction(Transaction):
    """Active asyncpg transaction handle.

    Holds a pooled connection + the asyncpg ``Transaction`` object for the
    duration of the transaction. Operations routed through this handle
    bypass the pool and use the held connection so they share the same
    transactional scope. Callers normally interact with this via
    :func:`jvspatial.db.transaction.transaction_context`.

    Lifecycle:
        * created by :meth:`PostgresDB.begin_transaction`
        * released to the pool by :meth:`commit` or :meth:`rollback`
        * idempotent: a second commit / rollback is a no-op

    Args:
        db: Owning :class:`PostgresDB` adapter.
        connection: asyncpg ``Connection`` checked out from the pool.
        transaction: asyncpg ``Transaction`` object already started.
    """

    def __init__(self, db: "PostgresDB", connection: Any, transaction: Any) -> None:
        import uuid

        super().__init__(str(uuid.uuid4()))
        self._db = db
        self._connection = connection
        self._transaction = transaction
        self.is_active = True
        self.is_committed = False
        self.is_rolled_back = False
        self._operation_lock = _TaskReentrantLock()
        self._bootstrapped_collections: Set[str] = set()
        self._closing = False
        # Freeze the tenant used when the held transaction was opened. Later
        # ambient tenant changes cannot select a different logical lock scope.
        self._lock_scope = (db.schema_name, current_tenant())

    def _ensure_active(self) -> None:
        if self._closing or not self.is_active or self._connection is None:
            raise DatabaseError("PostgreSQL transaction is no longer active")

    @_serialized_transaction_operation
    async def lock_record(
        self, collection: str, record_id: str, *, shared: bool = False
    ) -> Optional[Dict[str, Any]]:
        """Read and lock one exact ID on the held, tenant-scoped connection."""
        if not isinstance(record_id, str) or not record_id or type(shared) is not bool:
            raise ValueError("A record ID and boolean shared mode are required")
        col = _safe_collection(collection)
        schema = _safe_collection(self._db.schema_name)
        await self._db._bootstrap_collection(
            collection,
            connection=self._connection,
            pending=self._bootstrapped_collections,
        )
        mode = "SHARE" if shared else "UPDATE"
        row = await self._connection.fetchrow(
            f"SELECT data FROM {schema}.{col} WHERE id=$1 FOR {mode}", record_id
        )
        return self._db._record_from_row(row) if row is not None else None

    @_serialized_transaction_operation
    async def advisory_lock(
        self, namespace: str, key: str, *, shared: bool = False
    ) -> None:
        """Order cooperating logical-key users across connections and workers.

        PostgreSQL scopes advisory locks to the database; schema and the opening
        tenant are included in the bound namespace. Hash collisions can only
        cause additional contention. Locks disappear on commit or rollback.
        """
        if (
            not isinstance(namespace, str)
            or not namespace
            or not isinstance(key, str)
            or not key
            or type(shared) is not bool
        ):
            raise ValueError("A namespace, key and boolean shared mode are required")
        function = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
        scope = json.dumps([*self._lock_scope, namespace], separators=(",", ":"))
        await self._connection.execute(
            f"SELECT {function}(hashtext($1), hashtext($2))", scope, key
        )

    @_serialized_transaction_operation
    async def save(self, collection: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """Upsert ``data`` into ``collection`` within this transaction."""
        col = _safe_collection(collection)
        schema = _safe_collection(self._db.schema_name)
        await self._db._bootstrap_collection(
            collection,
            connection=self._connection,
            pending=self._bootstrapped_collections,
        )
        rec_id, entity, tenant, data_json = self._db._split_payload(data)
        await self._connection.execute(
            f"""
            INSERT INTO {schema}.{col} (id, entity, tenant_id, data, updated_at)
            VALUES ($1, $2, $3, $4::jsonb, NOW())
            ON CONFLICT (id) DO UPDATE SET
                entity     = EXCLUDED.entity,
                tenant_id  = EXCLUDED.tenant_id,
                data       = EXCLUDED.data,
                updated_at = NOW()
            """,
            rec_id,
            entity,
            tenant,
            data_json,
        )
        return data

    @_serialized_transaction_operation
    async def insert_if_absent(
        self,
        collection: str,
        data: Dict[str, Any],
        *,
        conflict_target: str = "id",
    ) -> InsertIfAbsentResult:
        """Insert-if-absent within this transaction (same SQL as PostgresDB)."""
        self._db._validate_insert_if_absent(data, conflict_target)
        col = _safe_collection(collection)
        schema = _safe_collection(self._db.schema_name)
        await self._db._bootstrap_collection(
            collection,
            connection=self._connection,
            pending=self._bootstrapped_collections,
        )
        rec_id, entity, tenant, data_json = self._db._split_payload(data)
        row = await self._connection.fetchrow(
            f"""
            INSERT INTO {schema}.{col} (id, entity, tenant_id, data, updated_at)
            VALUES ($1, $2, $3, $4::jsonb, NOW())
            ON CONFLICT (id) DO NOTHING
            RETURNING data
            """,
            rec_id,
            entity,
            tenant,
            data_json,
        )
        if row is not None:
            return InsertIfAbsentResult(
                record=self._db._record_from_row(row), created=True
            )
        existing = await self._connection.fetchrow(
            f"SELECT data FROM {schema}.{col} WHERE id = $1", rec_id
        )
        if existing is None:
            raise DatabaseError(
                "insert_if_absent conflicted but no row with "
                f"id={rec_id!r} exists in collection {collection!r}"
            )
        return InsertIfAbsentResult(
            record=self._db._record_from_row(existing), created=False
        )

    @_serialized_transaction_operation
    async def get(self, collection: str, id: str) -> Optional[Dict[str, Any]]:
        """Fetch a single record by ``id`` from ``collection`` in this transaction."""
        col = _safe_collection(collection)
        schema = _safe_collection(self._db.schema_name)
        await self._db._bootstrap_collection(
            collection,
            connection=self._connection,
            pending=self._bootstrapped_collections,
        )
        row = await self._connection.fetchrow(
            f"SELECT data FROM {schema}.{col} WHERE id = $1", str(id)
        )
        return self._db._record_from_row(row) if row is not None else None

    @_serialized_transaction_operation
    async def delete(self, collection: str, id: str) -> bool:
        """Delete record ``id`` from ``collection`` in this transaction."""
        col = _safe_collection(collection)
        schema = _safe_collection(self._db.schema_name)
        await self._db._bootstrap_collection(
            collection,
            connection=self._connection,
            pending=self._bootstrapped_collections,
        )
        result = await self._connection.execute(
            f"DELETE FROM {schema}.{col} WHERE id = $1", str(id)
        )
        # asyncpg returns "DELETE <n>"; >0 means a row was removed.
        try:
            n = int(result.rsplit(" ", 1)[1])
        except (ValueError, IndexError):
            n = 0
        return n > 0

    @_serialized_transaction_operation
    async def find(
        self,
        collection: str,
        query: Dict[str, Any],
        *,
        limit: Optional[int] = None,
        sort: Optional[List[Tuple[str, int]]] = None,
    ) -> List[Dict[str, Any]]:
        """Run ``query`` against ``collection`` within this transaction."""
        if limit == 0:
            return []
        col = _safe_collection(collection)
        schema = _safe_collection(self._db.schema_name)
        await self._db._bootstrap_collection(
            collection,
            connection=self._connection,
            pending=self._bootstrapped_collections,
        )
        translated = translate_query(query) if query else ("", [])
        if translated is None:
            records = []
            sort_sql = translate_sort(sort)
            order_clause = f" ORDER BY {sort_sql}" if sort_sql else ""
            cursor = self._connection.cursor(
                f"SELECT data FROM {schema}.{col}{order_clause}"
            )
            async for row in cursor:
                record = self._db._record_from_row(row)
                if not QueryEngine.match(record, query):
                    continue
                records.append(record)
                if (
                    limit is not None
                    and len(records) >= limit
                    and (not sort or sort_sql)
                ):
                    break
            return finalize_find_results(records, sort=sort, limit=limit)
        where_sql, params = translated
        sort_sql = translate_sort(sort)
        clauses = [where_sql] if where_sql else []
        where_clause = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        order_clause = f" ORDER BY {sort_sql}" if sort_sql else ""
        # Withhold the LIMIT when the sort has to happen in memory, so we
        # order the full match set rather than an arbitrary N rows. Mirrors
        # ``PostgresDB.find``.
        sort_in_memory = bool(sort) and sort_sql is None
        limit_clause = ""
        if limit is not None and not sort_in_memory:
            params = list(params) + [int(limit)]
            limit_clause = f" LIMIT ${len(params)}"
        rows = await self._connection.fetch(
            f"SELECT data FROM {schema}.{col}{where_clause}{order_clause}{limit_clause}",
            *params,
        )
        records = [self._db._record_from_row(r) for r in rows]
        if sort_in_memory:
            records = finalize_find_results(records, sort=sort, limit=limit)
        return records

    @_serialized_transaction_operation
    async def find_projected(
        self,
        collection: str,
        query: Dict[str, Any],
        *,
        fields: List[str],
        limit: Optional[int] = None,
        sort: Optional[List[Tuple[str, int]]] = None,
    ) -> List[Dict[str, Any]]:
        """Project on this transaction's connection, not a pooled read."""
        from .database import projection_fields

        names = projection_fields(fields)
        planned = self._db._native_projection_sql(
            collection, query, names, limit=limit, sort=sort
        )
        if planned is None:
            return await super().find_projected(
                collection, query, fields=names, limit=limit, sort=sort
            )
        sql, params = planned
        if not sql:
            return []
        await self._db._bootstrap_collection(
            collection,
            connection=self._connection,
            pending=self._bootstrapped_collections,
        )
        rows = await self._connection.fetch(sql, *params)
        return [self._db._record_from_row(row) for row in rows]

    @_serialized_transaction_operation
    async def find_one(
        self, collection: str, query: Dict[str, Any]
    ) -> Optional[Dict[str, Any]]:
        """Return one match using this transaction's connection and snapshot."""
        rows = await self.find(collection, query, limit=1)
        return rows[0] if rows else None

    @_serialized_transaction_operation
    async def find_ids(
        self,
        collection: str,
        query: Dict[str, Any],
        *,
        limit: Optional[int] = None,
        sort: Optional[List[Tuple[str, int]]] = None,
        offset: int = 0,
    ) -> List[str]:
        """Project IDs for paging without leaving the transaction."""
        if offset < 0 or (limit is not None and limit < 0):
            raise ValueError("offset and limit must be nonnegative")
        if limit == 0:
            return []
        await self._db._bootstrap_collection(
            collection,
            connection=self._connection,
            pending=self._bootstrapped_collections,
        )
        ids = await self._db._find_ids_with_connection(
            self._connection,
            collection,
            query,
            limit=limit,
            sort=sort,
            offset=offset,
        )
        if ids is None:
            return await super().find_ids(
                collection, query, limit=limit, sort=sort, offset=offset
            )
        return ids

    @_serialized_transaction_operation
    async def count(
        self, collection: str, query: Optional[Dict[str, Any]] = None
    ) -> int:
        """Count rows in the same PostgreSQL transaction snapshot."""
        q = query or {}
        await self._db._bootstrap_collection(
            collection,
            connection=self._connection,
            pending=self._bootstrapped_collections,
        )
        result = await self._db._count_with_connection(self._connection, collection, q)
        if result is not None:
            return result

        # Unsupported operators retain QueryEngine semantics without
        # materializing the collection in memory.
        total = 0
        col = _safe_collection(collection)
        schema = _safe_collection(self._db.schema_name)
        cursor = self._connection.cursor(f"SELECT data FROM {schema}.{col}")
        async for row in cursor:
            record = self._db._record_from_row(row)
            total += bool(QueryEngine.match(record, q))
        return total

    @_serialized_transaction_operation
    async def find_many(
        self, collection: str, ids: List[str]
    ) -> Dict[str, Dict[str, Any]]:
        """Fetch a set of IDs in one query on the held connection."""
        if not ids:
            return {}
        await self._db._bootstrap_collection(
            collection,
            connection=self._connection,
            pending=self._bootstrapped_collections,
        )
        return await self._db._find_many_with_connection(
            self._connection, collection, ids
        )

    @_serialized_transaction_operation
    async def find_one_and_update(
        self,
        collection: str,
        query: Dict[str, Any],
        update: Dict[str, Any],
        upsert: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Atomically find + update the first match on this transaction's connection.

        Uses ``SELECT ... FOR UPDATE`` on the held connection so the row lock
        participates in the outer transaction. Callers that also
        ``insert_if_absent`` on the same handle get one atomic unit of work
        on commit/rollback. Does not open a nested pool transaction.
        """
        from .database import _normalize_id_query

        await self._db._bootstrap_collection(
            collection,
            connection=self._connection,
            pending=self._bootstrapped_collections,
        )
        col = _safe_collection(collection)
        schema = _safe_collection(self._db.schema_name)

        q = _normalize_id_query(query)
        translated = translate_query(q) if q else ("", [])
        if translated is None:
            # Fall back to in-transaction find + match (still on held conn).
            candidates = await self.find(collection, q, limit=None)
            matched = next(
                (r for r in candidates if QueryEngine.match(r, q)),
                None,
            )
            if matched is None:
                if not upsert:
                    return None
                doc: Dict[str, Any] = {}
                doc_id = query.get("_id", query.get("id"))
                if doc_id is not None:
                    doc["_id"] = doc_id
                    doc["id"] = str(doc_id)
                QueryEngine.apply_update(doc, update, apply_set_on_insert=True)
            else:
                doc = dict(matched)
                QueryEngine.apply_update(doc, update, apply_set_on_insert=False)
            record_id = doc.get("id", doc.get("_id"))
            if record_id is not None:
                doc["id"] = str(record_id)
            await self.save(collection, doc)
            return doc

        where_sql, params = translated
        clause = f" WHERE {where_sql}" if where_sql else ""
        row = await self._connection.fetchrow(
            f"SELECT ctid, data FROM {schema}.{col}{clause} " f"LIMIT 1 FOR UPDATE",
            *params,
        )
        if row is None:
            if not upsert:
                return None
            doc = {}
            doc_id = query.get("_id", query.get("id"))
            if doc_id is not None:
                doc["_id"] = doc_id
                doc["id"] = str(doc_id)
            QueryEngine.apply_update(doc, update, apply_set_on_insert=True)
        else:
            doc = self._db._record_from_row(row)
            QueryEngine.apply_update(doc, update, apply_set_on_insert=False)

        record_id = doc.get("id", doc.get("_id"))
        if record_id is not None:
            doc["id"] = str(record_id)

        rec_id, entity, tenant, data_json = self._db._split_payload(doc)
        await self._connection.execute(
            f"""
            INSERT INTO {schema}.{col} (id, entity, tenant_id, data, updated_at)
            VALUES ($1, $2, $3, $4::jsonb, NOW())
            ON CONFLICT (id) DO UPDATE SET
                entity     = EXCLUDED.entity,
                tenant_id  = EXCLUDED.tenant_id,
                data       = EXCLUDED.data,
                updated_at = NOW()
            """,
            rec_id,
            entity,
            tenant,
            data_json,
        )
        return doc

    async def commit(self) -> None:
        """Commit the wrapped asyncpg transaction. Idempotent."""
        if not self.is_active or self.is_committed or self.is_rolled_back:
            return
        self._closing = True
        async with self._operation_lock:
            if not self.is_active or self.is_committed or self.is_rolled_back:
                return
            try:
                await self._transaction.commit()
                self.is_committed = True
                self._db._collections_bootstrapped.update(
                    self._bootstrapped_collections
                )
            finally:
                self.is_active = False
                await self._release()

    async def rollback(self) -> None:
        """Roll back the wrapped asyncpg transaction. Idempotent."""
        if not self.is_active or self.is_committed or self.is_rolled_back:
            return
        self._closing = True
        async with self._operation_lock:
            if not self.is_active or self.is_committed or self.is_rolled_back:
                return
            try:
                await self._transaction.rollback()
                self.is_rolled_back = True
            finally:
                self.is_active = False
                await self._release()

    async def _release(self) -> None:
        if self._connection is None:
            return
        pool = self._db._pool
        if pool is not None:
            try:
                await pool.release(self._connection)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("PostgresTransaction release failed: %s", exc)
        self._connection = None
