# jvspatial — Technical Specification

> **Purpose**: Authoritative technical contract for `jvspatial`. Describes what the library guarantees, what callers must not assume, and where the source of truth for each behavior lives. Cite this document by section number when justifying changes.
>
> **Scope**: Library behavior as of `jvspatial/version.py` → see file. This is a living spec; when behavior changes, this file must change in the same commit.
>
> **Companion documents**:
> - [PRD.md](PRD.md) — *why* the library exists (product context, users, success criteria)
> - [ROADMAP.md](ROADMAP.md) — forward-looking direction and known gaps
> - [AGENTS.md](AGENTS.md) — operational guidance for AI agents maintaining this repo
> - [docs/md/README.md](docs/md/README.md) — index of detailed how-to documentation
> - [LLM-CODING-GUIDE.md](LLM-CODING-GUIDE.md) — usage cookbook (code patterns for callers)

---

## Table of Contents

1. [Identity Model](#1-identity-model)
2. [Entity Hierarchy](#2-entity-hierarchy)
3. [Async Contract](#3-async-contract)
4. [Persistence Layer](#4-persistence-layer)
5. [Query Interface](#5-query-interface)
6. [Walker Traversal Semantics](#6-walker-traversal-semantics)
7. [GraphContext and Dependency Injection](#7-graphcontext-and-dependency-injection)
8. [API Surface](#8-api-surface)
9. [Authentication and Authorization](#9-authentication-and-authorization)
10. [Configuration and Environment](#10-configuration-and-environment)
11. [Serverless Constraints](#11-serverless-constraints)
12. [File Storage](#12-file-storage)
13. [Caching](#13-caching)
14. [Observability](#14-observability)
15. [Security Boundaries](#15-security-boundaries)
16. [Extension Points](#16-extension-points)
17. [Error Taxonomy](#17-error-taxonomy)
18. [Stability Tiers](#18-stability-tiers)

---

## 1. Identity Model

### 1.1 ID format

All persistable entities carry an `id` field with the format:

```
{type_code}.{entity_name}.{hex_id}
```

Where:

- `type_code` ∈ `{n, e, w, o}` (Node, Edge, Walker, Object)
- `entity_name` is the persisted discriminator (see 1.2)
- `hex_id` is the first 24 hex chars of `uuid.uuid4().hex`

**Source of truth**: `jvspatial/core/utils.py:11-22` (`generate_id`).

**Invariants**:
- `id` is `protected=True` — set at construction, cannot be reassigned after `__init__` completes (`jvspatial/core/entities/object.py:46-48`).
- `id` collisions are not detected at insertion; callers depending on uniqueness must coordinate generation. UUID4 collision probability is the only practical guarantee.
- `type_code` is per-class default: `o` for `Object`, `n` for `Node` (`jvspatial/core/entities/node.py:43`), `e` for `Edge` (`jvspatial/core/entities/edge.py:41`), `w` for `Walker` (`jvspatial/core/entities/walker.py:118`).

### 1.2 Entity name discriminator (`__entity_name__`)

The `entity_name` segment of the ID, and the persisted `entity` field, default to `cls.__name__`. Subclasses may override by setting `__entity_name__` as a `ClassVar`:

```python
class App(Node):
    __entity_name__: ClassVar[Optional[str]] = "HostApp"
```

**Source of truth**: `jvspatial/core/entities/object.py:35-44` (`_entity_name` classmethod).

**Resolution rule**: `cls.__dict__.get("__entity_name__") or cls.__name__`. Not inherited from a parent that set it — each subclass decides for itself.

**Use case**: disambiguating unrelated `Object` subtrees that share a Python class name (e.g. host-app `App` vs library-internal `App`) so they remain distinguishable at the storage layer.

**Implications**:
- `find_subclass_by_name` (`jvspatial/core/utils.py:58-89`) honors the override and caches positive hits. Negative hits are not cached (avoids bootstrap poisoning when classes are imported later).
- The persisted `entity` field tracks `_entity_name()` at creation time, not class name. Renaming a class without `__entity_name__` will orphan existing records.

### 1.3 Root singleton

`Root` is the canonical entry node for a graph. Its ID is fixed: `n.Root.root` (`jvspatial/core/entities/root.py`). An established root is read directly. Built-in stores use insert-if-absent at the fixed ID to select one creator across workers. Custom stores without that capability coordinate first creation within the event loop. All graph traversals can originate from `Root` by convention; not enforced.

---

## 2. Entity Hierarchy

```
AttributeMixin + pydantic.BaseModel
       │
   Object ─────── (type_code="o")
   │   │
   │   ├── Node ─────── (type_code="n")  ─── Root (singleton)
   │   │
   │   └── Edge ─────── (type_code="e")
   │
   Walker (AttributeMixin + BaseModel, not Object) ── (type_code="w")
```

### 2.1 Object — base persistable entity

`jvspatial/core/entities/object.py`. Provides:
- `id`, `entity`, `type_code` fields
- CRUD methods: `create()`, `create_if_absent()`, `get()`, `find()`, `save()`, `delete()`, `count()`, `export()`
- Context lookup: `set_context()`, `get_context()` (default via `get_default_context()`)
- Collection mapping via `get_collection_name()` → `{n: node, e: edge, o: object, w: walker}`

**Invariant**: `__setattr__` validates field names against the class hierarchy. Setting an undeclared attribute on an `Object` (post-init) is rejected. Declared private attributes and helpers may be replaced on an instance; a new underscore name is still rejected (`jvspatial/core/entities/object.py:147`). Prevents schema injection through attribute assignment.

### 2.2 Node — graph node

`jvspatial/core/entities/node.py:34+`. Adds:
- Adjacency is **never** stored on the node. `connect()` / `disconnect()` /
  `save()` write only the edge collection (indexed on `source` / `target` by
  `Edge.get_indexes`). Degree and neighbour lookups use `Node.edges()`,
  `Node.connection_count()`, cascade delete, and `expand_node`. A legacy
  top-level `edges` array on a node row is ignored on read and stripped on
  the next `save()`; reclaim space with `jvspatial migrate strip-node-edges`
  (`strip_node_edges()` on `PostgresDB` / `MongoDB` / `JsonDB`).
- `_visitor_ref: weakref` — currently visiting walker, transient
- `_visit_hooks: ClassVar` — populated by `__init_subclass__` from `@on_visit`-decorated methods (line 62+)

**Hooks**: methods decorated with `@on_visit(WalkerType | "string_name")` are registered per-class at class-creation time. String names allow forward references; resolved when the walker visits.

### 2.3 Edge — graph relationship

`jvspatial/core/entities/edge.py:29+`. Top-level persisted fields: `source: str`, `target: str`, `bidirectional: bool = True` (line 42-49).

**Direction**: `await edge.direction` returns `"both"` if `bidirectional`, else `"out"` (line 57-64). Asymmetric edges flow source → target.

### 2.4 Walker — traversal agent

`jvspatial/core/entities/walker.py:83+`. Walkers are **not** `Object` subclasses; they share `AttributeMixin` + `BaseModel`. Walkers are **not persisted to the database** by default — they exist for the lifetime of a traversal.

**Components** (composition, in `walker_components/`):
- `WalkerTrail` — visited node IDs, edge IDs, timestamps, optional per-step metadata
- `TraversalProtection` — enforces step/visit/time/queue limits
- `WalkerQueue` — FIFO queue with `max_queue_size` cap
- `WalkerEventSystem` — in-memory event bus for traversal lifecycle

**Default protection limits** (Walker class attrs):
- `max_steps`: 10 000
- `max_visits_per_node`: 100
- `max_execution_time`: 300 seconds
- `max_queue_size`: 1 000
- `protection_enabled`: True

These are *defaults* — subclasses or callers can override. Disabling protection (`protection_enabled=False`) is allowed but strongly discouraged in untrusted code paths.

### 2.5 Attribute system

`jvspatial/core/annotations` (re-exported as `jvspatial.core.annotations`):

| Flag | Effect |
|---|---|
| `protected=True` | Field cannot be reassigned after `__init__` completes |
| `transient=True` | Field is not persisted to the database |
| `private=True` | Field is hidden from `export()` output (and typically transient) |
| `default` / `default_factory` | Pydantic-style defaults |
| `description` | Documentation surfaced in OpenAPI schemas |

Indexed fields (`@attribute(indexed=True)`) and compound indexes (`@attribute(compound_index=...)`) inform backend index creation (where supported).

PostgreSQL provisioning follows the [index policy](#48-postgresql-index-policy).

Single-field `attribute(index_direction=-1)` declarations reach adapters as
`[(field, -1)]`; ascending declarations retain the bare field string for name
compatibility (`jvspatial/core/context.py:1579`). PostgreSQL repairs a canonical
B-tree whose stored `pg_index.indoption` differs from the requested directions,
retaining bounded names and the order-matching JSONB sort companions
(`jvspatial/db/postgres.py:1780`). Same-name index DDL is serialized across
workers with a transaction-scoped advisory lock, so concurrent creation cannot
collide and a failed repair rolls back (`jvspatial/db/postgres.py:1749`). SQLite retains its equality index and creates
direction-specific nullable sort companions. MongoDB single-key B-trees reuse
the ascending name/spec for annotation-created indexes; direct adapter list
specifications retain their requested direction/name. DynamoDB single-key GSIs reuse the name and ID range key
because ordering is selected at query time.

---

## 3. Async Contract

### 3.1 Async-only I/O

Every operation that touches the database, network, or file system is `async`. This includes — without exception:

- `Entity.create`, `Entity.get`, `Entity.find`, `Entity.find_one`, `Entity.save`, `Entity.delete`, `Entity.count`, `Entity.export`
- `Database.save`, `Database.get`, `Database.find`, `Database.delete`, `Database.count`, `Database.find_one`, `Database.find_many`, `Database.bulk_save`
- All Walker traversal methods (`spawn`, `step`, `walk`, `enqueue`, `pause`, `resume`)
- Storage backends (`upload`, `download`, `list_versions`, …)
- All API server lifecycle hooks (`on_startup`, `on_shutdown`, …)

### 3.2 Sync operations

Sync functions are reserved for **pure computation only**:

- `generate_id()`, `find_subclass_by_name()` — `jvspatial/core/utils.py`
- `get_collection_name()` — `jvspatial/core/entities/object.py:78`
- `is_serverless_mode()`, `detect_serverless_provider()` — `jvspatial/runtime/serverless.py`
- Walker trail read-only queries (`get_trail()`, `has_visited()`, `get_trail_summary()`)
- All `@attribute`-related helpers

Calling sync code from async is always safe. Calling async code from sync without an event loop is a programming error.

### 3.3 Blocking ops to avoid

- **Never** do synchronous file or network I/O inside an async handler — it blocks the event loop.
- **Never** spawn a thread to run an async coroutine — use `asyncio.create_task()` or `asyncio.gather()` instead.
- **Never** forget `await` on a database call — at best you receive a coroutine object; at worst you proceed with stale data.

### 3.4 Deferred saves (optional batching)

When `DeferredSaveMixin` is mixed into an entity *and* `deferred_saves_globally_allowed()` returns `True` (see §11.3), `await entity.save()` marks the entity dirty without writing. Persistence happens on explicit `await entity.flush()` or context exit.

**MRO requirement**: the mixin **must precede** the base class: `class MyEntity(DeferredSaveMixin, Node)` — not the reverse. Wrong MRO silently disables batching.

---

## 4. Persistence Layer

### 4.1 Database abstraction

`jvspatial/db/database.py:48+` — `Database` ABC. All adapters must implement:

| Method | Required | Description |
|---|---|---|
| `save(collection, data)` | Yes | Insert-or-replace by ID; returns saved record |
| `insert_if_absent(collection, data, *, conflict_target="id")` | Yes (built-ins) | Atomic insert-if-absent on primary key `id` only (v1); returns `InsertIfAbsentResult(record, created)`. Never updates. Default ABC raises `NotImplementedError` after validating args. |
| `get(collection, id)` | Yes | Fetch by ID or `None` |
| `delete(collection, id)` | Yes | Idempotent delete by ID |
| `find(collection, query, *, limit, sort)` | Yes | Mongo-style query; returns list. Ordering contract below |
| `count(collection, query=None)` | Default impl | Default counts the result of `find`; adapters should override for efficiency |
| `find_one(collection, query)` | Default impl | Requests `find(limit=1)`; first match or `None` |
| `find_many(collection, ids)` | Default impl | Bulk-fetch by ID; default is N sequential `get`s — adapters override for round-trip efficiency |
| `find_one_and_update` | Default impl | Read-modify-write; **not atomic** except where overridden (MongoDB) |
| `find_one_and_delete` | Default impl | Read-then-delete; **not atomic** except where overridden (MongoDB) |
| `bulk_save` | Default impl | Multi-record save; partial-success semantics vary by adapter |
| `bulk_save_detailed` | Default impl | Structured attempted/saved/failed-ID outcome; built-ins override natively |
| `find_ids` | Default impl | Raw ID-only ordered projection with offset/limit; native SQL/Mongo, fallback elsewhere |
| `find_projected` | Default impl | Flat dotted-path projections after full filtering/order/limit, preserving missing versus explicit null. Native PostgreSQL projection is optional. `jvspatial/db/database.py:661`, `jvspatial/db/postgres.py` |
| `summarize_graph_bindings` | Optional | Immutable `LiteralBindingFact` / `GraphBindingSummary` storage facts; native one-statement PostgreSQL aggregate, unsupported returns `None`. Capped results advertise `complete=False`; host proves current rooted scope and authority. Invalid counts are affected records. `jvspatial/db/database.py:641`, `jvspatial/db/graph_bindings.py`, `jvspatial/db/_graph_binding_postgres.py` |
| `PostgresDB.install_graph_binding_projection` | PostgreSQL only | Explicit maintenance operation for one equality partition per schema. It fences source writes through backfill and trigger publication. The configured adapter instance uses the projection only for an exact shape match, with source-table permissions and maintenance state checked during the read. Truncation and participating writes under stronger isolation invalidate the projection. Tenant-scoped, unsupported and incomplete reads retain the native query. |
| `PostgresDB.attach_graph_binding_projection`, `invalidate_graph_binding_projection` | PostgreSQL only | Configure a worker without DDL, or invalidate the stored projection across workers without touching source tables. An exact conjunction can include up to 4,096 excluded record IDs. |
| `count_incident_edges` | Default impl | Group degrees, counting a self-loop once; native SQL/Mongo, iterator fallback elsewhere |
| `find_iter` | Default impl | Composite keyset iteration; every sort key plus ID, positive batch size |
| `begin_transaction` | Optional | Returns a transaction context manager if `supports_transactions=True` |

#### `find` sort contract

`sort` is a list of `(field, direction)` with `1` ascending and `-1` descending.
An adapter may push the sort into the backend or fall back to
`finalize_find_results` (`jvspatial/db/database.py`); either way it must produce
the same ordering:

- **Dotted paths** (`context.started_at`) resolve into nested documents. A
  non-dict segment along the path resolves to "missing", not an error. Use
  `resolve_sort_value` rather than a flat `record.get(field)` anywhere a sort
  field is read — including cursor payloads.
- **Missing values sort last in both directions** — matching the `NULLS LAST`
  emitted by `_sqlite_translate.translate_sort` and
  `_postgres_translate.translate_sort`. A `sort` + `limit` "newest N" fetch
  therefore never fills its window with records lacking the sort field.
- Sorting is **stable**; compound sorts apply from the last key to the first.
- **`limit` must not be pushed down when the sort is not.** An adapter that
  cannot express the ordering in the backend has to fetch the full match set
  and apply `sort` and `limit` together in memory — otherwise it orders an
  arbitrary N rows instead of returning the true top N.

**Known divergences** — the contract holds for homogeneous scalar leaves; these
cases are documented rather than normalized:

| Case | Behavior |
|---|---|
| MongoDB, ascending | `MongoDB.find` uses native `cursor.sort()`. BSON orders null/missing lowest, so **missing values come first** on ascending sorts. Descending matches the contract. Normalizing would require an aggregation pipeline on every `find`. |
| Array-index segments (`items.0`) | Resolve to "missing" in memory and on SQLite; rejected by the Postgres pushdown (leading digit fails `_safe_field_path`, so it falls back and agrees); resolved natively by MongoDB. |
| Heterogeneous values on one key | The in-memory path raises `TypeError` (Python cannot order `str` against `int`); SQL pushdowns order by storage class instead. Object/array leaves likewise raise in memory and sort as JSON text on SQLite. |

### 4.2 Capability flags

Adapters declare capabilities as class attributes:

- `supports_transactions: bool` — the adapter-level flag is `True` for PostgreSQL and MongoDB and `False` for SQLite, JSON and DynamoDB. MongoDB also requires a successful `await db.is_transactional()` topology probe; its static flag alone is not deployment qualification. Unsupported backends do not offer multi-write atomicity.

Node adjacency always lives in the edge collection (indexed on `source` /
`target` by `Edge.get_indexes`). There is no `edge_ids_mode` toggle and no
`JVSPATIAL_NODE_EDGE_IDS` env key. Legacy node `edges` arrays are stripped
with `jvspatial migrate strip-node-edges` (`strip_node_edges()` on
`PostgresDB` / `MongoDB` / `JsonDB`).

`Database.can_pushdown_numeric_sort(query, sort)` is a pure compiler-coverage
check. PostgreSQL returns true only when both the complete predicate and order
translate; the default returns false, and cache/observability wrappers delegate.
It executes no I/O, proves no record type or authorization, and promises no
index use. Callers must establish homogeneous number/null values for non-ID
sort keys and retain their own current audience, cursor and release checks.
Existing query and ordering behavior is unchanged.

Callers branching on capabilities should test the flag, not the adapter class.

### 4.3 Built-in adapters

| Adapter | File | Transactions | Notes |
|---|---|---|---|
| JSON | `jvspatial/db/jsondb.py` | No | File-per-record, atomic writes (`_atomic.py`), per-file path locks (`_path_locks.py`) |
| SQLite | `jvspatial/db/sqlite.py` | No (single-conn fsync) | `aiosqlite`; Mongo→SQL via `SQLiteTranslator` |
| MongoDB | `jvspatial/db/mongodb.py` | Yes | Motor default; opt-in PyMongo Async; native bulk/cursor/compound ops |
| DynamoDB | `jvspatial/db/dynamodb.py` | No | `aioboto3`; throttle-retry; `BatchGetItem` chunks of 100 |
| PostgreSQL | `jvspatial/db/postgres.py` | Yes | Held-connection ACID transactions, RLS tenant scope and native query paging |

For a file-backed SQLite database reused on a different event loop, the adapter closes the old `aiosqlite` connection and its worker thread before opening a connection on the new loop. An in-memory SQLite database retains its existing connection so its contents are not lost (`jvspatial/db/sqlite.py`).

Built-in adapter errors raised as `jvspatial.db.database.DatabaseError` can
also be caught as `jvspatial.exceptions.DatabaseError`. Provider libraries
may additionally raise their own exception types.

### 4.3.1 Transaction read and cache contract

`Transaction.lock_record(collection, record_id, shared=False)` locks and returns
an existing raw record without updating it. A missing record returns `None` and
does not fence insertion. `Transaction.advisory_lock(namespace, key, shared=False)`
orders cooperating logical-key users, including keys without records. PostgreSQL
uses transaction-scoped SHARE/UPDATE row locks and shared/exclusive advisory
locks on the held connection; commit, rollback and cancellation cleanup release
them. Logical lock namespaces include the opening schema and tenant. Advisory
hash collisions only add contention. Neither method grants access or replaces
application authorization, consistent lock ordering or native RLS. Other adapters
raise `NotImplementedError` rather than silently substituting local locks.
Sources: `jvspatial/db/transaction.py`, `jvspatial/db/postgres.py`.

`Transaction` supplies `find_one`, `count`, `find_ids`, `find_many`, `find_iter`
and `count_incident_edges` alongside CRUD. All fallback reads route through the
transaction handle, not its outer database. PostgreSQL overrides native reads
on its held connection, serializes concurrent operations, rejects completed
handles and keeps tenant scope and collection bootstrap on that connection.
MongoDB inherited reads retain the native session; fallback count/projection/
bulk work may be less efficient than native aggregation. JSON, SQLite and
DynamoDB remain unsupported for native graph transactions. If an adapter cannot
open a handle, `graph_transaction` raises `TransactionUnavailable` without
binding an ordinary context. `transaction_context` rolls back on cancellation;
MongoDB completion awaits native session cleanup for both driver shapes.

`graph_transaction` uses a separate request identity map. It does not read outer
process-cache entities or write transaction-local entities into the shared
cache. Reads from an explicit different context do not reuse a request identity
entry bound to the transaction. Touched parent cache keys are invalidated after
both commit and rollback. Collection DDL cache entries are promoted only after
commit; rollback permits subsequent bootstrap.
Sources: `jvspatial/db/transaction.py`, `jvspatial/db/postgres.py`,
`jvspatial/core/context.py`. See [Transactions](docs/md/transactions.md).

### 4.4 Atomic IO (JSON)

`jvspatial/db/_atomic.py` provides crash-safe writes: temp file → `fsync` → `rename` → `fsync(directory)`. Per-file mutex via `PathLockManager` (`_path_locks.py`) serializes concurrent writes to the same record. Bounded LRU prevents lock-table growth.

JsonDB collection names and record IDs must be single path components. Absolute paths, separators, and `..` are rejected before a record path is used; resolved paths must remain under `base_path` (`jvspatial/db/jsondb.py:138`, `jvspatial/db/jsondb.py:174`).

### 4.5 Multi-database

`jvspatial/db/manager.py` — one "prime" database for core ops (auth, sessions, API keys), plus additional databases for specialized use. Auth state is **always** on the prime database; this cannot be relocated.

### 4.6 Schema migration

No built-in migration framework. Adapters do not enforce schemas. Adding optional fields with defaults is backward-compatible on read. Removing fields breaks existing records that still contain them. Application owners are responsible for migration scripts.

---

### 4.7 Bounded I/O and query execution

- Composite keysets validate sort fields/directions and append ID when absent.
- PostgreSQL also supports explicit binary text keysets through
  `PostgresDB.find_binary_text_keyset` and
  `PostgresDB.create_binary_text_keyset_indexes` (`db/postgres.py`). A read
  takes a collection, entity, exact text scope, text field, direction,
  optional (text or null, ID) cursor, and positive limit. UTF-8 text and IDs
  follow binary order, with missing or null text last. Unsupported predicates,
  non-UTF-8 databases, or scoped text outside the index contract (non-string
  or longer than 1,024 bytes) return `None` for portable fallback. The read
  uses the current tenant connection and returns storage candidates.

  Continuation encodes every field and direction; old ID-only cursors remain
  supported for ID-only sorts. Missing/null are last for SQL/in-memory ordering;
  Mongo retains BSON ascending nulls-first behavior. Scalars should use a
  consistent type. Live pagination can skip/revisit records after sort-key
  updates and does not imply a snapshot. PostgreSQL releases each page's
  connection before yielding. Sources: `jvspatial/db/database.py:284`,
  `jvspatial/db/database.py:595`,
  `jvspatial/db/postgres.py:2036`.
- PostgreSQL preserves numeric JSONB sort values, normalizes JSON null to SQL
  NULL, and uses physical top-level ID/entity/tenant columns. SQL index creation
  retains equality/uniqueness indexes and adds nullable, direction-matching
  sort companions with an ID tiebreaker. Companion indexes increase storage
  and write work. Sources: `jvspatial/db/_postgres_translate.py:647`,
  `jvspatial/db/_sqlite_translate.py:285`,
  `jvspatial/db/sqlite.py:354`,
  `jvspatial/db/postgres.py:1588`.
- SQL residual scans extract only safe conjunctions; OR/NOT are kept intact and
  regex flags stay attached. The full predicate runs before a result counts
  toward a limit. Candidates stream in batches (up to 128 prefetched records);
  unsupported sorting retains all matching records. `fallback_scan_limit`
  accepts a nonnegative integer or None, rejecting excess candidate evaluation
  with `DatabaseError`. It does not bound native indexed scans/server work.
  Filtered fallback counts keep counters instead of result lists. Sources:
  `jvspatial/db/database.py:207`,
  `jvspatial/db/sqlite.py:809`,
  `jvspatial/db/postgres.py:1055`.
- JSON streams candidates with at most 32 concurrent record reads. ID-ordered
  iteration scans once; its path list is O(N), and custom sorting retains
  matches. Filesystem metadata/read work in these async paths is offloaded.
  Sources: `jvspatial/db/jsondb.py:319`,
  `jvspatial/db/jsondb.py:438`.
- `find_ids(..., offset=, limit=, sort=)` returns raw IDs. SQL/Mongo project and
  offset natively; the default fetches a prefix. ObjectPager hydrates only page
  IDs, and `count_total=False` uses lookahead with None totals and no page clamp.
  Separate projection/hydration can observe concurrent deletes. Sources:
  `jvspatial/db/database.py:553`,
  `jvspatial/core/pager.py:95`.
- `save_batch` performs the same preparation as context `save`, groups by
  collection in chunks of 500, and invokes native detailed bulk writes. It
  preserves input order for confirmed successes and invalidates failures or
  uncertain IDs. Backend exceptions propagate; chunks are not atomic across
  collections. Entity `save()` overrides are not invoked by context operations.
  Transaction handles lacking bulk support keep their own per-record saves.
  PostgreSQL writes the JSONB payload and its configured physical vector
  columns in the same row statement for both individual and bulk saves. Full
  replacement clears a vector omitted or set to null. A failed vector conversion
  cannot leave the JSONB replacement committed.
  Sources: `jvspatial/core/context.py:1815`,
  `jvspatial/db/postgres.py:1484`,
  `jvspatial/db/_cache.py:336`.
- DynamoDB checks remaining predicates across query/scan pages, including
  counts. A GSI count uses native COUNT only when the complete filter can
  execute there.
  `scan_page(page_size=1..1000, cursor=)` is explicitly unordered, with a cursor
  bound to collection/query and native LastEvaluatedKey. Empty matched pages may
  still continue. Page size bounds evaluated items before filters. Batch reads
  use at most eight concurrent requests and retry unprocessed keys; exhausted
  keys raise rather than becoming missing results. Source:
  `jvspatial/db/dynamodb.py:684`,
  `jvspatial/db/dynamodb.py:756`.
- Mongo `driver="pymongo"` is opt-in (PyMongo >=4.13); Motor remains default.
  Native cursors close in finally and both drivers retain topology-gated
  transactions. Sources: `jvspatial/db/mongodb.py:111`,
  `jvspatial/db/mongodb.py:681`.
- Graph BFS batches node frontiers, bounds each incident-edge priority tier to
  cap+1 documents, and groups degrees on SQL/Mongo. `priority_node_prefixes=[]`
  chooses ID order, a list of up to 32 nonempty prefixes chooses generic tiers,
  and None retains the legacy policy. `include_counts=False` skips exact counts
  and sets degree/total values to None; defaults remain exact. Database work
  still depends on indexes and selectivity. Sources:
  `jvspatial/core/graph_expansion.py:269`,
  `jvspatial/core/graph_expansion.py:117`.
- Local/S3 streaming reads one chunk per advance, waiting for an in-flight
  worker operation before cancellation closes the handle, including repeated
  cancellation during opening, reading, or closing. Chunk size must be a
  positive integer. Sources: `jvspatial/storage/interfaces/_stream.py:29`,
  `jvspatial/storage/interfaces/local.py:592`,
  `jvspatial/storage/interfaces/s3.py:489`.
- Monitoring retains bounded samples and lifetime aggregates, and execution
  metadata is context-local. Sources:
  `jvspatial/core/context.py:98`,
  `jvspatial/db/_observable.py:118`,
  `jvspatial/db/_observable.py:524`.


### 4.8 PostgreSQL index policy

PostgreSQL `index_creation="constraints"` / `JVSPATIAL_POSTGRES_INDEX_CREATION=constraints`
defers performance index DDL while preserving unique-index provisioning/repair
and fixed collection baseline indexes. Ordinary, sort-companion, whole-data GIN,
binary-text keyset and vector indexes are not created in this mode; existing
indexes are retained.
The compatible default is `auto`, also available as an explicit maintenance
adapter override. This is separate from `JVSPATIAL_AUTO_CREATE_INDEXES`, which
skips annotation-declared unique indexes as well as performance declarations.
The policy does not govern host-issued migration SQL (`jvspatial/db/postgres.py`).

For row-level security, a write with an omitted tenant takes the tenant from
the executing connection. A transaction uses its opening scope. Explicit tenant
values remain subject to the table policy. See [multi-tenant RLS](docs/md/multi-tenant-rls.md).

#### Managed PostgreSQL index boundary

`PostgresDB(index_creation="managed")` separates opening connections from
persistent schema initialization. Model uniqueness is verified and cached; optional
filter, keyset and vector declarations execute no index DDL. Vector column shape
is verified. RLS, binding-projection installation and deprecated-index removal require a maintenance adapter.
`IndexSpec` carries canonical compiler definitions, query coverage and stable
fingerprint names. Hosts own approved catalogs and provisioning. Compatibility
default remains `auto`. Sources: [indexes](jvspatial/db/indexes.py#L1),
[adapter](jvspatial/db/postgres.py#L425),
[keyset helper](jvspatial/db/_binary_text_keyset.py#L27).

The applied catalog is selected by `PostgresDB(index_catalog_table=...)`, falling
back to `JVSPATIAL_POSTGRES_INDEX_CATALOG_TABLE` and then
`jvspatial_index_catalog`. It is an unqualified table in `schema_name`; both names
are validated with the adapter's safe identifier rules. The host provisions this
relation with `fingerprint text PRIMARY KEY`, `index_name text NOT NULL`, and
`definition_hash text NOT NULL` (additional host columns are permitted).
`fingerprint` is `IndexSpec.fingerprint`; `index_name` identifies the physical index
in that schema; `definition_hash` is `definition_digest(pg_get_indexdef(index_oid))`
from `jvspatial.db.indexes`. Only the host's maintenance role writes these receipts;
runtime requires SELECT. Verification checks the receipt, actual index validity
and readiness, and the current definition hash without provisioning the catalog.
Sources: `jvspatial/db/postgres.py` (`PostgresDB.__init__`, `verify_index_spec`).


## 5. Query Interface

### 5.1 Mongo-style operators

`jvspatial/db/query.py` — unified query DSL across adapters. Supported operators:

| Operator | Meaning |
|---|---|
| `$eq`, `$ne` | Equality / inequality |
| `$gt`, `$gte`, `$lt`, `$lte` | Comparison |
| `$in`, `$nin` | Membership |
| `$exists` | In-memory and PostgreSQL: a non-null value is present; missing and explicit JSON `null` count as absent. MongoDB retains native field-presence semantics, where explicit `null` counts as present. |
| `$and`, `$or` | Logical combinators |
| `$regex` | Regex match (string fields). Never index-backed; build patterns from user input with `jvspatial.db.escape_regex`. In-memory matching caps pattern and candidate lengths and applies a 5 ms per-candidate timeout (`jvspatial/db/query.py`). Native database regex execution follows that database's resource limits. |
| `$text` | Top-level `{"$text": {"$search": "words", "$fields": ["context.a", ...]}}`: every search word (case-insensitive, `\w+` tokens, no stemming) occurs in the concatenated fields; without `$fields` every string value is searched |

Local node property criteria apply the same non-null `$exists` rule as the
in-memory matcher, including undeclared fields (`jvspatial/core/entities/node.py:1128`).

### 5.2 Pushdown vs in-memory

- **Postgres**: `translate_query` pushes the whole operator surface into JSONB SQL; `$text` becomes `to_tsvector('simple', …) @@ plainto_tsquery('simple', …)` (requires `$fields`; the GIN from `@fulltext_index` / `attribute(fulltext=True)` serves it when the fields match in order). Per-class indexes are `(entity, <fields>)` (or `WHERE entity = …` with `partial_by_entity`), descending keys `DESC NULLS LAST`, and generated index and tenant-policy names stay within PostgreSQL's 63-byte identifier limit using a stable digest when needed, so typed `find(sort=…, limit=…)` can walk an index; first-use collection table and base-index creation is serialized across database instances using a PostgreSQL transaction-scoped advisory lock; the whole-document GIN is optional (`JVSPATIAL_PG_GIN_INDEX`). Untranslatable queries stream candidates after safe AND-conjunct pushdown, with the full residual predicate checked and an opt-in scan budget (see §4.7).
- **MongoDB**: native pushdown; queries run server-side (`$text` uses the collection's text index; `$fields` is stripped).
- **SQLite**: translated to SQL via `SQLiteTranslator` (subset; complex `$or` chains may fall back).
- **DynamoDB**: limited pushdown via `Select=COUNT` and key conditions; remainder filtered client-side.
- **JSON**: full in-memory evaluation after loading matching collection.

### 5.3 Compiled query cache

`QueryEngine` caches compiled queries (default LRU size 1024, configurable per database via `query_cache_size`). Cache bounds prevent unbounded growth from dynamic query construction.

### 5.4 `Entity.find` field paths

Caller-facing queries on `Entity.find({...})` operate on the persisted document shape. Entity attributes (other than top-level fields like `id`, `entity`, `edges`, `source`, `target`, `bidirectional`) live under a `context` sub-object. Use `"context.field_name"` as the query key for attribute fields.

---

## 6. Walker Traversal Semantics

### 6.1 Lifecycle

1. Instantiate walker: `walker = MyWalker(...)`.
2. Begin: `await walker.spawn(start_node)` or `await walker.walk(start_node)`.
3. Per step: dequeue node, set visitor, run matching `@on_visit` hooks, optionally enqueue more nodes.
4. End: queue empty, `pause()` called, protection limit hit, or `WalkerTimeoutError` raised.

### 6.2 Visit hooks

- `@on_visit(NodeType)` on a Walker method — fires when the walker visits `NodeType` (or its subclass).
- `@on_visit(WalkerType)` on a Node method — fires when `WalkerType` visits *this* node.
- `@on_visit` with no target — fires for every visit.

Hooks are registered at class-creation time in `__init_subclass__` (`node.py:62`, `edge.py:66`).

### 6.3 Protection invariants

When `protection_enabled=True` (default):

- Step counter increments on every visit; exceeding `max_steps` raises `WalkerExecutionError`.
- Per-node visit counter increments on every visit; exceeding `max_visits_per_node` raises `InfiniteLoopError`.
- Wall-clock timer started at `spawn`; exceeding `max_execution_time` raises `WalkerTimeoutError`.
- Enqueue refuses when queue length would exceed `max_queue_size` (silent drop, logged).

Protection is *advisory* for safety, not for security — untrusted user input should not influence walker construction.

Cascade deletion stops and raises on the first edge or dependent-node failure. The parent is deleted only after all required deletions finish (`jvspatial/core/entities/node.py:1527`).
With `cascade=False`, deletion reads only incoming and outgoing edges of the
selected node. It does not expand the reachable graph or delete neighbours;
unrelated edge metadata and shared nodes remain unchanged. Covered across JSON,
SQLite, and PostgreSQL by `tests/core/test_node_shallow_delete.py`.

### 6.4 Trail tracking

`WalkerTrail` records `(node_id, edge_id, timestamp, node_type, queue_length, metadata)` for every visit (when `trail_enabled=True`). `max_trail_length=0` is unlimited; bounded by memory. In serverless deployments, trails do not persist across invocations.

### 6.5 Control flow

- `walker.pause()` — raises `TraversalPaused`; caller catches to suspend.
- `walker.skip()` — raises `TraversalSkipped`; advances to next queued node.
- `walker.resume()` — re-enters traversal from saved state.

### 6.6 Optional performance extensions (`walker.py`)

Defaults preserve §6.1 one-node-per-step semantics:

| Knob | Default | Behavior |
|------|---------|----------|
| `frontier_batch_size` | `1` | Max items dequeued per run-loop iteration |
| `prefetch_neighbors` | `False` | Bulk-fetch neighbors via `nodes_bulk` / `neighborhood` before hooks |
| `prefetch_depth` | `1` | Hops for prefetch (`>1` uses backend `traverse` when available) |
| `speculative_prefetch` | `False` | Warm entity cache for queued nodes while hooks execute |

Enabling prefetch may enqueue neighbors before hook-driven `visit()` calls; visit deduplication still follows protection / trail rules.

### 6.7 `Node.neighborhood` (`node.py`)

`await node.neighborhood(depth=k, direction=..., edge=..., node=..., limit=...)` returns hydrated `Node` instances within `k` hops. Postgres uses `Database.traverse` + `get_batch`; other backends use per-hop `nodes()` BFS.

### 6.8 Neighbour queries (`Node.nodes` / `count_nodes` / `nodes_page`)

`nodes(direction, node=, edge=, limit=, **props)` normalises every filter shape to `(edge_entities, edge_query, node_entities, node_query)` (`_neighbor_filter_spec`, `node.py`):

- a name or list of names → exact entity match; an **edge** class → its exact entity; a **node** class → the class and every loaded subclass (`isinstance` semantics; `Node` itself means any type);
- `{Name: criteria}` items → an `$or` of `{"entity": Name, <criteria>}` branches; property kwargs AND onto the node side;
- bare criteria keys map to `context.<key>` (the attribute `_matches_property_filter` reads); `id`, `entity` (and `source`, `target`, `bidirectional` on edges) are top-level record paths.

When the backend exposes `find_connected_nodes` (Postgres, MongoDB, SQLite) the spec plus `limit` go down in **one** round trip, `direction="both"` included. Each neighbour appears once. Postgres picks a join for one edge type in one direction (duplicate-free under the `(source, target, entity)` unique index, so `LIMIT` streams) and an `id IN (...)` semi-join otherwise. A criterion that does not translate raises `NotImplementedError` in the adapter and `nodes()` takes the Python path — one edge `find` plus a node `find` that still applies every filter; no filter is ever dropped. `count_nodes(...)` is the matching `COUNT` (`count_connected_nodes`; `count_neighbors` is an alias). `nodes_page(sort=, cursor=, limit=)` pages neighbours by keyset with the cursor encoding of `GraphContext.find_page` (`core/pager.py`); the keyset is expressed as a node-side query, so it follows the same pushdown. `nodes_bulk(..., limit_per_source=N)` caps neighbours per source (`ROW_NUMBER() OVER (PARTITION BY source)` on Postgres).

---

### 6.9 Read-only graph projection for language-model context

`GraphContext.project_graph(request, *, scope, access=None, semantics=None, context_config=None)`
captures a graph representation without executing Walker hooks or invoking a
model (`jvspatial/core/context.py:1002`). Public configuration and result types are
`ProjectionRequest`, `ProjectionScope`, `ProjectionAccess`,
`ProjectionSemantics`, and `GraphProjection`
(`jvspatial/core/graph_projection.py:84`, `:136`, `:169`, `:185`, `:221`).
Rich configuration types `ProjectionEvidence`, `ProjectionField`,
`ProjectionContextConfig`, and `ProjectionRelation` are also public
(`jvspatial/core/graph_context_config.py:23`, `:46`, `:68`, `:102`).

- A trusted explicit scope supplies node membership/query restrictions and
  attribute allowlists. Requests may narrow fields and filter exact stored
  discriminators or permitted record attributes. Optional batch access decisions
  deny omitted IDs/fields; rejected intermediate nodes do not expand the frontier.
  Every emitted edge has both endpoints in the result
  (`jvspatial/core/graph_projection.py:703`).
- Extraction follows directed or bidirectional edges with deterministic BFS and
  edge-ID keyset pages. It bounds emitted nodes/edges, candidate records,
  per-node incident candidates, frontier, depth, nested detail, and canonical
  UTF-8 bytes. Candidate limits do not bound physical database scans or the
  largest raw record. Cooperative deadlines yield valid partial captures;
  backend/policy errors fail the operation and cancellation propagates
  (`jvspatial/core/graph_projection.py:1049`).
- `Database.graph_edge_page` provides incident paging and
  `graph_node_batch` fetches raw node records with compatibility defaults
  (`jvspatial/db/database.py:377`, `:373`).
  `supports_native_graph_paging` is true on SQLite, PostgreSQL, and MongoDB.
  JSON and DynamoDB use disclosed compatibility scans; native-only requests
  reject unsupported stores before reads. Wrappers forward adapter paging and
  bypass stale record caches for projection nodes (`jvspatial/db/_cache.py`,
  `jvspatial/db/_observable.py`).
- Relationship, hierarchy, and ontology views share canonical facts and one
  bounded discovery path per node. Hierarchy references preserve shared children
  and cycles. Ontology descriptions are application declarations covering only
  represented types; unknown descriptions remain null. Renderers perform no
  I/O, encode text values as data, and escape Mermaid labels
  (`jvspatial/core/graph_projection.py:221`).
- `meta.complete` describes the permitted traversal within the requested radius,
  not an induced subgraph or global ontology. `detail_complete` and
  `truncated_fields` distinguish clipped attributes. Results label best-effort
  reads, capture/read-finish times, and explicit resource stop reasons. Request
  fingerprints are not graph revisions. Captures are immutable serialized
  results; `expansion_requests()` produces new live queries requiring current
  scope/access. Host-only statistics are excluded from automatic model rendering
  (`jvspatial/core/graph_projection.py:221`).

- Empty rich configuration and no relation rules preserve format 1. A profile
  identity/revision, per-type mapping or rule opts into format 2. Profile fields
  intersect request, scope and per-record grants; configured empty types select
  no detail, unconfigured types retain legacy defaults. Input declarations are
  detached/revalidated before the first await. Unsupported payload versions fail
  rendering (`jvspatial/core/graph_projection.py:1049`, `:703`, `:231`).
- Rich field states distinguish present/null/missing/truncated for selected,
  authorized exact paths only. Hints are descriptive; caps can only tighten
  request caps. Same-record evidence uses already captured, selected, authorized,
  untruncated auxiliary values and adds no DB operations. Missing bindings expose
  generic unresolved status, not hidden paths. Recorded timestamps, verification,
  revision and confidence are copied without certification or coercion
  (`jvspatial/core/graph_projection.py:502`).
- Relation rules match exact stored edge types and bounded predicates over
  captured authorized edge/source/target fields or permitted intrinsic identity.
  Missing/denied/omitted/clipped inputs never match, including absence predicates.
  Matching one rule resolves; several are ambiguous; no match is unresolved.
  Definitions are application declarations, not inferred conclusions. Only
  referenced definitions are published, with no selector predicates; final byte
  pruning preserves endpoint/path/definition closure
  (`jvspatial/core/graph_projection.py:573`, `:605`, `:628`, `:928`).
- Format 2 adds profile identity, per-record fields/evidence, edge relations,
  referenced relation definitions and authorized-field coverage. Coverage reports
  the requested radius and selected field states; decision sufficiency is always
  `not_assessed`. Canonical bytes include all metadata. Counts and lengths of
  declaration models are bounded before capture; default topology/work/time
  limits remain unchanged (`jvspatial/core/graph_projection.py:628`, `:928`,
  `jvspatial/core/graph_context_config.py:68`, `:102`).

See [graph-projection.md](docs/md/graph-projection.md) for defaults, backend limits,
the runnable dummy supply-chain and rich operational cases, and evaluation guidance.

## 7. GraphContext and Dependency Injection

`jvspatial/core/context.py` — `GraphContext` binds a `Database` + optional `Cache` + `PerformanceMonitor` to a scope.

### 7.1 Resolution order

When an entity needs a context, it resolves in this order:
1. Explicitly set via `await entity.set_context(ctx)`.
2. Default context: `get_default_context()` (singleton, lazily initialized from environment).

### 7.2 Scoping

`GraphContext` is request-scoped by convention. The API server installs a per-request context via middleware (`jvspatial/api/components/auth_middleware.py` and lifecycle), so endpoint handlers reach the correct database without manual injection.

`graph_transaction` uses an isolated request identity map while the transaction is open. On commit or rollback it evicts entities touched in the transaction from the parent context cache, so subsequent reads do not return pre-commit data or rolled-back objects (`jvspatial/core/context.py`). Index setup is cached per database instance; ensuring a model's indexes on one database does not suppress them on another.

### 7.3 Performance monitoring

`PerformanceMonitor` (within `GraphContext`) records:
- DB operation counts and latencies
- Hook execution counts and latencies
- Cache hits and misses

Surfaced via `observability/` for export to metrics sinks.

---

## 8. API Surface

### 8.1 Server class

`jvspatial/api/server.py` — composition of four mixins:

| Mixin | File | Concern |
|---|---|---|
| `AppFactoryMixin` | `api/server_app_factory.py` | Build FastAPI app, init DB, set up CORS |
| `RegistrationMixin` | `api/server_registration.py` | Register routes from `@endpoint`-decorated targets |
| `LifecycleMixin` | `api/server_lifecycle.py` | Startup/shutdown hooks, context wiring |
| `RunMixin` | `api/server_run.py` | Uvicorn invocation, host/port resolution |

### 8.2 `@endpoint` decorator

`jvspatial/api/decorators/route.py` — single decorator for both async functions and `Walker` subclasses:

```python
@endpoint("/users/{user_id}", methods=["GET"], auth=True, roles=["admin"])
async def get_user(user_id: str): ...

@endpoint("/walk", methods=["POST"])
class MyWalker(Walker):
    ...
```

**Parameters**:
- `path` — FastAPI path with parameters
- `methods` — HTTP methods list
- `auth: bool` — require authentication (default `False`)
- `roles: list[str]` — RBAC roles
- `webhook: bool` / `webhook_model` — webhook handler mode with signature verification
- `response` — response schema using `ResponseField` + `success_response()`

### 8.3 Deferred registry

Endpoints decorated at import time are collected in a deferred registry (`api/endpoints/registry.py`). The server resolves them at app-build time, after the database context is available. This allows entity-bound endpoints to be declared at module scope.

### 8.4 Built-in endpoints

When `auth_enabled=True`, the server registers `/auth/register`, `/auth/login`, `/auth/logout`, plus token refresh and password reset endpoints. With `auth_enabled=False`, no auth endpoints are registered.

OpenAPI docs at `/docs` and `/redoc` in development unless `JVSPATIAL_DOCS_DISABLED` is truthy. In `JVSPATIAL_ENVIRONMENT=production`, docs are unpublished by default (see §10.5; `jvspatial/api/components/app_builder.py:62`).

---

## 9. Authentication and Authorization

### 9.1 Authentication mechanisms

- **JWT**: `PyJWT`-based. Secret required at startup (`jwt_secret` config or `JVSPATIAL_JWT_SECRET_KEY` env). Server **fails fast** on missing secret.
- **API keys**: SHA-256 hashed at rest, plaintext returned **only once** on creation. Verification uses `hmac.compare_digest` (constant-time).
- **Refresh tokens**: rotate on use; previous tokens invalidated.
- **Password reset**: `token_lookup` field provides O(1) lookup; constant-time comparison.
- **Live user check**: JWT decoding never authenticates without a loaded active user. User lookup errors reject the token; roles and permissions come from the loaded row, not JWT claims (`jvspatial/api/auth/service.py:1031`, `jvspatial/api/auth/service.py:1083`).

### 9.2 Authorization (RBAC)

`jvspatial/api/auth/rbac.py` — roles map to permission unions. Wildcard support (e.g. `users:*`). Admin-only routes enforced on `/status`, `/logs`, and `/graph` subtrees by default. Endpoint-configuration lookup errors deny access; a successful lookup with no jvspatial metadata still requires authentication but has no undeclared role requirement, supporting mounted ASGI apps and raw FastAPI routes (`jvspatial/api/components/auth_middleware.py:153`).

For a raw FastAPI route, the authentication middleware defers to FastAPI only when the route declares an enforcing `SecurityBase` dependency. Dependency names and optional security dependencies do not bypass framework authentication. Admin-only routes and routes with jvspatial endpoint metadata continue through framework authentication and RBAC (`jvspatial/api/components/endpoint_auth_resolver.py`).

### 9.3 Session management

`SessionManager` tracks active sessions per user. **Per-process, in-memory** — true limits in multi-worker deployments are `limit × workers`. Document this when configuring session caps.

### 9.4 Logout blacklist

JWT tokens are blacklisted on logout, and the bound refresh token is deactivated (`jvspatial/api/auth/service.py:978`). Blacklist lookup errors fail closed by default (`jvspatial/api/auth/service.py:493`). Blacklist storage is per-worker in default config. Cross-worker invalidation requires a shared blacklist store (caller-provided).

### 9.5 Webhook authentication

`jvspatial/api/integrations/webhooks/` — required HMAC signatures are checked on every HTTP method. GET signs the raw query string; body-bearing methods sign the raw body (`jvspatial/api/integrations/webhooks/middleware.py`). Comparison is constant-time. For requests with an idempotency header, the middleware atomically claims a deterministic key in the shared database before invoking the handler. A completed retry with identical method, path, and body replays the cached response. Pending claims and key reuse with different request content return 409. Claim or outcome storage failures fail closed; pending claims are retained for reconciliation, even after their TTL (`jvspatial/api/integrations/webhooks/{utils,middleware,models}.py`).

### 9.6 OAuth signing keys

When `JVSPATIAL_OAUTH_KEY_ENCRYPTION_KEY` is set to a valid Fernet key, `OAuthSigningKey.save()` encrypts private PEM before persistence. The signing keystore returns a plaintext copy for signing while the stored row remains encrypted; a legacy plaintext row is rewrapped on first load. An encrypted row fails closed when the key is absent or incorrect. In `JVSPATIAL_ENVIRONMENT=production`, the OAuth keystore refuses to load or create keys without the encryption key. `build_jwks()` publishes only public material. Hosts with production OAuth must provision the encryption key and preserve it across workers and restarts. Key rotation and backup recovery require an operator procedure; this contract does not provide KMS/HSM custody (`jvspatial/api/auth/oauth/{keys,models}.py`).

OAuth refresh rotation uses one conditional successor insertion per
predecessor. The persisted successor makes that predecessor ineligible for
another rotation, even when the follow-up active-flag write is interrupted.
Replay detection can revoke the token family. This also applies to
predecessors issued before the change. Drain earlier issuer workers before relying on this guarantee across a deployment. See
`jvspatial/api/auth/oauth/refresh_store.py`.

---

## 10. Configuration and Environment

### 10.1 ServerConfig

`jvspatial/api/config.py` — Pydantic model. Hierarchical groups:

```
ServerConfig(
    title, description, version, debug, docs_url, redoc_url,
    host, port, serverless_mode, deferred_task_provider,
    scheduler_enabled, scheduler_interval,
    database=DatabaseConfig(...),
    security=SecurityConfig(...),
    cors=CORSConfig(...),
    auth=AuthConfig(...),
    rate_limit=RateLimitConfig(...),
    file_storage=FileStorageConfig(...),
    webhook=WebhookConfig(...),
    proxy=ProxyConfig(...),
    log_level, startup_hooks, shutdown_hooks,
    graph_endpoint_enabled=True,
)
```

Auth entry points have a per-IP 5-request/60-second cap by default, including when global rate limiting is disabled. Hosts with a trusted replacement limiter and test environments can set `RateLimitConfig(auth_entrypoint_rate_limit_enabled=False)` explicitly (`jvspatial/api/config_groups.py:344`, `jvspatial/api/server_configurator.py:173`). The global limiter setting alone does not disable this protection.

Flat keyword arguments (e.g. `Server(db_type=..., jwt_secret=...)`) are mapped to the appropriate group by a model validator (lines 103-128). The flat form is convenient; the hierarchical form is canonical.

### 10.2 Merge order

`Server(...)` arguments merge in this order (later wins):

1. `ServerConfig` defaults
2. Allowlisted `JVSPATIAL_*` environment variables (see `jvspatial/env_adapter.py`)
3. `config=` dict or keyword arguments

Unknown `JVSPATIAL_*` keys are rejected at startup to catch typos and removed settings.

### 10.3 Environment variable allowlist

`jvspatial/env_adapter.py` lists every accepted `JVSPATIAL_*` key with type coercion rules. The canonical reference is [docs/md/environment-keys-reference.md](docs/md/environment-keys-reference.md).

### 10.4 Database environment

`jvspatial/env.py` provides `resolve_db_paths()`, `parse_bool()`, and friends. Database type defaults:
- `JVSPATIAL_DB_TYPE` — backend selector
- `JVSPATIAL_DB_PATH` — backend-specific path or URI

### 10.5 Docs gating

`JVSPATIAL_DOCS_DISABLED` (truthy values: `1`, `true`, `yes`, `on`) disables `/docs`, `/redoc`, `/openapi.json`, and `/docs/oauth2-redirect` at app build time. Its default is true when `JVSPATIAL_ENVIRONMENT=production`; an explicit false value re-enables docs. CSP headers are relaxed only on docs paths to allow the Swagger UI CDN; app routes retain strict CSP (`jvspatial/api/components/app_builder.py:62`).

**Source of truth**: `jvspatial/api/components/app_builder.py`.

---

## 11. Serverless Constraints

### 11.1 Detection precedence

`is_serverless_mode(config=None)` (`jvspatial/runtime/serverless.py:66-87`) resolves in this order:

1. Explicit `config.serverless_mode` if set (not `None`)
2. Same via `get_current_server()` when `config` is omitted
3. `SERVERLESS_MODE` env var (`true`/`1`/`yes`/`enabled`)
4. Auto-detection from platform env vars (Lambda, Azure Functions, Cloud Run, Vercel)

Detection results are memoized via `lru_cache`; tests call `reset_serverless_mode_cache()` between cases.

### 11.2 Mode-dependent behavior

| Behavior | Standard | Serverless |
|---|---|---|
| Deferred saves enabled by env | Yes (`JVSPATIAL_ENABLE_DEFERRED_SAVES`) | **No (forced off)** |
| Default JSON DB path | Working directory | `/tmp` (Lambda-writable) |
| bcrypt rounds | 12 | 10 (faster cold start) |
| Auto-create DB indexes | Yes | No (CloudWatch log cost) |
| JsonDB orphan cleanup | Yes | Skipped |
| Walker trail persistence | In-memory only | In-memory only (lost on cold start) |

In a long-running server, the periodic scheduler maintains one timer per task
ID per service. The legacy and current decorators share a definition registry.
Registration replaces an existing timer with the same ID. In serverless mode
the periodic scheduler skips its background thread.
See [scheduling recurring jobs](docs/md/scheduler.md).

### 11.3 Deferred task dispatch

`jvspatial/serverless/` — `dispatch_deferred_task(task_type, payload)` invokes a registered async handler out-of-band. On AWS, transport is Lambda async-invoke or EventBridge (configurable).

Register handlers with `@deferred_invoke_handler("task.name")`. Handlers **must be idempotent**; the framework provides no exactly-once guarantee.

**Dispatch failure contract** (`strict`, default `False`):

- **`strict=False`** — fire-and-forget on every transport. A dispatch that cannot be handed to the provider is logged and a synthetic reference returned.
- **`strict=True`** — every such path raises instead. `TaskSchedulerNotConfiguredError` when the deployment can never dispatch (no-op scheduler in serverless mode, `AWS_LAMBDA_FUNCTION_NAME` unset, SQS unconfigured, `NoopOrSyncScheduler` without an executor, or a scheduler predating the `strict` parameter); `TaskDispatchError` when the provider was reached and failed (a raised or non-2xx / `FunctionError` Lambda `invoke`, a raised SQS `send_message`, or an EventBridge failure for a task deferred beyond Lambda's 900s timeout). Both derive from `DeferredTaskError` → `RuntimeError`.

`TaskScheduler` is a public/stable extension point and `config.task_scheduler` is duck-typed, so `dispatch_deferred_task` introspects `schedule()` and omits `strict` for implementations that predate it. Such a scheduler still serves non-strict dispatches; a `strict=True` dispatch through it raises `TaskSchedulerNotConfiguredError` rather than a `TypeError`.

### 11.4 Lambda Web Adapter

When LWA is detected, `Server` applies best-effort defaults for `AWS_LWA_PASS_THROUGH_PATH` and `AWS_LWA_INVOKE_MODE`. The LWA extension reads these *before* Python starts, so IaC should still set them explicitly for reliability.

---

## 12. File Storage

`jvspatial/storage/` — abstract `FileStorageInterface` (`interfaces/base.py`) with two built-in implementations:

| Adapter | File | Backing | Versioning |
|---|---|---|---|
| Local | `interfaces/local.py` | Filesystem | Version directory per file |
| S3 | `interfaces/s3.py` | AWS S3 | Native S3 versioning + multipart ≥8 MiB |

### 12.1 Security layer

- `storage/security/path_sanitizer.py` — five-stage validation: regex blocklist (11 patterns), normalization with re-check, hidden-file allowlist, symlink resolution, base-directory confinement.
- `storage/security/validator.py` — content-based MIME via `python-magic`. ~25 allowed types, 14 blocked types, 19 blocked extensions. Internal markers bypassed via metadata validation only (never user-supplied).
- Local version IDs must be one filename component; version files and pointers must resolve inside the storage root (`jvspatial/storage/interfaces/local.py:192`).

### 12.2 Upload and download contract

The mounted upload handler reads multipart file content in bounded chunks and
returns HTTP 413 when the file exceeds `file_storage_max_size` bytes. The
storage provider enforces the configured validation policy on save. Multipart
parsing and any request-body limits at the server or reverse proxy precede
this handler. A download opens its provider stream before committing the HTTP
status. A missing object returns 404 and an empty file returns 200. See
`jvspatial/api/integrations/storage/service.py`.

Local and S3 interfaces expose `get_latest_version_id(path)` for the version
identifier. The legacy `get_latest_version(path)` retains each provider's
historical return type. See [file storage](docs/md/file-storage-usage.md).

### 12.3 S3 specifics

The default multipart threshold is 8 MiB. The part size is the larger of 5 MiB
and half the configured threshold. Transient throttling errors on supported
operations are retried with backoff. An S3 bucket name is required. Explicit
region and credential settings reach the provider. The SDK credential chain
is available when explicit credentials are absent.
See `jvspatial/storage/interfaces/s3.py`.

---

## 13. Caching

`jvspatial/cache/` — pluggable cache layer.

### 13.1 Backends

| Backend | Use case |
|---|---|
| `memory` | Per-process LRU; default for single-instance deployments |
| `redis` | Shared cache across workers/instances |
| `layered` | Memory L1 + Redis L2; promotes hot keys to L1 |

An explicitly bound context creates entities on its own store. Calling `create` on an unbound context uses the caller’s active context when one is installed.

A default `GraphContext` resolves its cache through `create_default_cache()`.
A zero entry capacity disables memory retention. PostgreSQL database and
entity reads, including batch and request-identity lookups, reach the adapter
so RLS evaluates current policy. Redis diagnostics omit credentials and query
parameters. Layered promotion respects the remaining expiry of the L2 record.
See `jvspatial/core/context.py` and `jvspatial/cache/layered.py`.

### 13.2 Wrapping pattern

`jvspatial/db/_cache.py` provides a read-through wrapper for `Database`. Enabled per database via `cache_get_size` parameter in `create_database(...)`. A successful `save` refreshes the entry and a successful `delete` invalidates it.

### 13.3 TTL and invalidation

The database read-through wrapper defaults to a 60-second TTL and caches locally. Zero selects LRU-only retention. The wrapper isolates nested record data from caller mutations, guards in-flight cache fills against intervening writes and invalidates its cache when a transaction opened through it completes. Writes through an independent adapter can leave local cached reads stale until expiry or explicit invalidation. Entity caching has separate backend and expiry settings. See [caching](docs/md/caching.md).

---

## 14. Observability

`jvspatial/observability/` — metrics and tracing surface.

### 14.1 MetricsRecorder protocol

`MetricsRecorder` defines `record_duration`, `increment_counter` and `record_value`. Implementations may push to Prometheus, StatsD, or any sink. The library provides:

- `NullMetricsRecorder` — default; no-op.
- OpenTelemetry adapter (`observability/otel.py`) — optional, requires `[otel]` extra.

### 14.2 Structured DB logging

`create_database(observe=True)` wraps any backend and records metrics for each
wrapped operation. Successful operations produce no log record at any logger
level, including calls reaching `slow_query_ms`; those calls increment a slow
metric. Failures emit ERROR with the existing `{backend, op, collection,
duration_ms, success, result_count}` field schema where applicable. Log filtering
does not disable metrics. Successful calls skip logging payload construction
and message formatting. Residual scans add execution mode, partial-pushdown
status and examined/decoded work; observed PostgreSQL calls add pool wait, and
retry helpers add driver attempts/retry count. Iterator active duration is
separate from total consumer-inclusive duration. These are driver/candidate
metrics, not physical protocol round trips or server rows scanned.
Source: `jvspatial/db/_observable.py`.

Observed non-streaming operations also create content-free database spans using
an application-installed OpenTelemetry provider. Attributes include operation,
backend, collection, success and available result/I/O counts. Exception events,
SQL text and parameters are not recorded; error type and status remain available.
Observed PostgreSQL calls using the shared acquisition helper report
`driver_statements` and `driver_duration_ms` from asyncpg query callbacks in
addition to pool wait. These measure driver executions, not physical protocol
round trips; direct transaction-connection operations outside that helper are
not covered by these two counters. Query logger callbacks are removed before
connections return to the pool. The authentication request boundary emits `auth.authenticate` without headers, tokens or exception content. No SDK or exporter is configured by the library.

`Walker.run()` traces the traversal class, protection step count and paused state
with a recording host provider, without automatically including node/walker IDs
or report values. Database, walker and HTTP helper errors omit exception messages
and stack events. Source: `jvspatial/core/entities/walker.py`,
`jvspatial/observability/tracing.py`.


### 14.3 GraphContext PerformanceMonitor

In-context lifetime operation/error counts, means, byte totals and cache counters. Diagnostic lists retain at most `sample_limit=1000` records per category; percentile latencies cover that retained window. See §4.7 for execution metadata.

---

## 15. Security Boundaries

### 15.1 User-input boundary

User input crosses the trust boundary at:
1. **HTTP request handlers** — validated by Pydantic at the FastAPI layer.
2. **`Entity.update()`** — validates all field names against the class hierarchy; rejects undeclared attributes (`object.py` setter).
3. **File uploads** — content-based MIME validation, not extension-based.
4. **Path inputs** — `path_sanitizer.py` before any filesystem access.
5. **Index definitions** — SQLite and Postgres accept safe field-path segments and translated partial-filter expressions; raw `where=` SQL is rejected (`jvspatial/db/sqlite.py:344`, `jvspatial/db/postgres.py:1421`).

### 15.2 Constant-time comparisons

All secret/key/token/hash comparisons use `hmac.compare_digest`. Affected paths:
- API key verification
- Refresh token comparison
- Password reset token comparison
- Webhook HMAC signature verification
- Deferred-invoke secret comparison
- Legacy bcrypt fallback hash verification

Removing constant-time comparisons in favor of `==` is a security regression.

### 15.3 Security headers

The [security headers middleware](jvspatial/api/middleware/manager.py#L69) sets the following response headers.

- `X-Content-Type-Options: nosniff`
- `X-Frame-Options: DENY`
- `Content-Security-Policy` — strict on app routes; relaxed for configured docs paths and their subpaths (the defaults are `/docs`, `/redoc` and `/openapi.json`).
- `Strict-Transport-Security` (HSTS) when `security.hsts_enabled` is enabled.

### 15.4 CORS defaults

Default CORS is restrictive (no wildcards). Wildcard origins must be set explicitly and trigger a startup warning.

### 15.5 Secret handling

- JWT secret required at startup; empty/weak values rejected.
- S3 credentials required if file storage is enabled.
- API key secrets shown plaintext **only** on creation response; stored hashed.
- 500 error responses sanitize secret-bearing fields.

---

## 16. Extension Points

### 16.1 Custom databases

`register_database_type("name", factory_fn)` (`jvspatial/db/factory.py`) registers a custom adapter. The factory must return a `Database` subclass instance. After registration, callers use `create_database("name", ...)` like a built-in.

### 16.2 Endpoint registration

`@endpoint(...)` collects targets at import time. Either decorate functions or `Walker` subclasses. The framework registers routes at server build.

### 16.3 Hooks

`Server(...)` accepts lifecycle and event hooks:

| Hook | Fires on |
|---|---|
| `on_startup` | App boot, after DB ready |
| `on_shutdown` | App teardown |
| `on_admin_bootstrapped` | First admin user created |
| `on_user_registered` | New user creation |
| `on_enrich_current_user` | Per-request user enrichment |
| `on_password_reset_requested` | Password reset flow |

### 16.4 Deferred task handlers

`@deferred_invoke_handler("task.type")` registers an async handler. Handlers must be idempotent.

### 16.5 Custom storage backends

Implement `FileStorageInterface` (`storage/interfaces/base.py`) and register via the storage manager (`storage/managers/proxy.py`).

### 16.6 Middleware

`server.middleware_manager.add(...)` accepts any Starlette-compatible middleware.

### 16.7 Custom log levels

`jvspatial/logging/` permits adding domain levels (e.g. `AUDIT`, `SECURITY`, `TRACE`) above standard levels. See `docs/md/custom-log-levels.md`.

---

## 17. Error Taxonomy

`jvspatial/exceptions.py` centralizes all exceptions. Hierarchy:

```
JVSpatialError
├── EntityError
│   ├── EntityNotFoundError
│   │   ├── NodeNotFoundError
│   │   ├── EdgeNotFoundError
│   │   └── ObjectNotFoundError
│   └── DuplicateEntityError
├── ValidationError
│   └── FieldValidationError
├── ConfigurationError
│   ├── InvalidConfigurationError
│   └── MissingConfigurationError
├── DatabaseError
│   ├── ConnectionError
│   ├── QueryError
│   ├── TransactionError
│   └── VersionConflictError
├── GraphError
│   ├── InvalidGraphStructureError
│   ├── CircularReferenceError
│   └── EdgeConnectionError
├── WalkerError
│   ├── WalkerExecutionError
│   ├── WalkerTimeoutError
│   └── InfiniteLoopError
├── APIError (via jvspatial.api.exceptions)
│   ├── JVSpatialAPIException
│   ├── EndpointError
│   ├── ParameterError
│   ├── AuthenticationError
│   ├── AuthorizationError
│   ├── RateLimitError
│   ├── InvalidCredentialsError
│   └── RegistrationDisabledError
└── SecurityError
    └── PermissionDeniedError
```

Control-flow exceptions for walkers live in `jvspatial.core.entities`:
- `TraversalPaused` — caller catches to suspend traversal
- `TraversalSkipped` — caller catches to skip current node

### 17.1 Propagation rules

- Database errors propagate to the caller; entity methods may wrap with context.
- Validation errors raise `ValidationError` with `field_errors`. The API layer maps to HTTP 400.
- Authentication errors map to HTTP 401; authorization errors to HTTP 403.
- Non-protection walker errors are reported and raised as `WalkerExecutionError`; protection violations retain their specialized errors (`jvspatial/core/entities/walker.py:902`).

---

## 18. Stability Tiers

`docs/md/stability.md` is the canonical tier reference. Summary:

| Tier | Guarantee |
|---|---|
| **Stable** | Public API. Breaking changes require a major version bump and two-version deprecation grace. |
| **Internal** | May change between minor versions. Documented for callers who need the detail, but not contracted. |
| **Experimental** | May change in any release. Opt-in only. Examples: `JsonDBTransaction(best_effort=True)`, some deferred-save edge cases. |

**Stable** includes (non-exhaustive): `Object`/`Node`/`Edge`/`Walker` public methods, `@endpoint` and `@attribute` decorators, `Database` ABC contract, `Server` constructor.

**Internal** includes: contents of `jvspatial/db/_atomic.py`, `_path_locks.py`, `_cache.py`, `_observable.py`; `jvspatial/api/components/*` implementation details; `jvspatial/storage/managers/*` internals.

**Experimental** includes: anything explicitly flagged in `docs/md/stability.md`.

Deprecations emit warnings via `jvspatial/utils/deprecation.py` (see file). Removal happens no sooner than two minor versions after the deprecation warning lands.

---

## Appendix A — Critical File Map

| Concern | Primary file |
|---|---|
| Identity / `__entity_name__` | `jvspatial/core/entities/object.py:35-44`, `jvspatial/core/utils.py:11-89` |
| Node model | `jvspatial/core/entities/node.py` |
| Edge model | `jvspatial/core/entities/edge.py` |
| Walker model | `jvspatial/core/entities/walker.py`, `walker_components/*` |
| Root singleton | `jvspatial/core/entities/root.py` |
| GraphContext | `jvspatial/core/context.py` |
| Database ABC | `jvspatial/db/database.py:48+` |
| Built-in DB adapters | `jvspatial/db/{jsondb,sqlite,mongodb,dynamodb}.py` |
| Query engine | `jvspatial/db/query.py` |
| Atomic IO | `jvspatial/db/_atomic.py` |
| Path locks | `jvspatial/db/_path_locks.py` |
| DB cache wrapper | `jvspatial/db/_cache.py` |
| DB observability wrapper | `jvspatial/db/_observable.py` |
| Server class | `jvspatial/api/server.py` |
| App builder + CSP/docs gating | `jvspatial/api/components/app_builder.py` |
| `@endpoint` decorator | `jvspatial/api/decorators/route.py` |
| Endpoint registry | `jvspatial/api/endpoints/registry.py` |
| Auth service | `jvspatial/api/auth/service.py` |
| RBAC | `jvspatial/api/auth/rbac.py` |
| API key service | `jvspatial/api/auth/api_key_service.py` |
| Config + env merge | `jvspatial/api/config.py`, `jvspatial/env.py`, `jvspatial/env_adapter.py` |
| Serverless detection | `jvspatial/runtime/serverless.py` |
| Deferred task dispatch | `jvspatial/serverless/deferred_invoke.py`, `serverless/tasks/*` |
| Storage interfaces | `jvspatial/storage/interfaces/{base,local,s3}.py` |
| Storage security | `jvspatial/storage/security/{path_sanitizer,validator}.py` |
| Cache backends | `jvspatial/cache/{base,memory,redis,layered}.py` |
| Observability | `jvspatial/observability/{metrics,otel}.py` |
| Logging service | `jvspatial/logging/{config,service,models}.py` |
| Exceptions | `jvspatial/exceptions.py`, `jvspatial/api/exceptions.py` |
| Version | `jvspatial/version.py` |

---

## Appendix B — Maintenance Checklist for Spec Changes

When code changes alter behavior described in this document:

1. Update the affected section, citing the new `file:line` if structure changed.
2. If the change is breaking, also update [ROADMAP.md](ROADMAP.md) (release notes) and [CHANGELOG.md](CHANGELOG.md).
3. If the change affects stability tier, also update [docs/md/stability.md](docs/md/stability.md).
4. If the change affects a security invariant (§15), also update [docs/md/security-review.md](docs/md/security-review.md).
5. Add a test that exercises the new behavior.
