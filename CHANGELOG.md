# Changelog

All notable changes to jvspatial will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed

- Enforce PostgreSQL policy on cached read paths, isolate nested records, invalidate transaction caches on completion, respect entity types on batch reads, and preserve expiry across cache layers. Default contexts honor cache configuration and Redis diagnostics redact connection credentials.
- Make OAuth refresh-token consumption single-winner across workers and preserve the rotation boundary after an interrupted request.
- Write PostgreSQL JSONB and configured vector columns atomically, protect managed schemas during index cleanup, and apply complete DynamoDB residual predicates to counts.
- Make JSON conditional insertions atomic across workers, retain locks across concurrent lookups, protect live temporary files during cleanup, and avoid serializing established root reads.
- Enforce the configured upload size while reading, return missing-file status before streaming, honor explicit S3 configuration and provide a portable latest-version identifier.
- Unify scheduler registration, isolate each service's timers, and make the compatibility middleware serve FastAPI requests.
- Preserve top-level record IDs in entity query filters and bind creation to the explicit graph context. Unify database exception handling and repair the public traversal exception imports.
- Refresh graph viewer dependencies and add CI coverage for the UI lockfile.

### Documentation

- Refresh the JSON graph quick start, walker, storage and caching guides. Clarify PostgreSQL tenant scope, supported transactions and application-level permissions. Correct stale imports and local reference links.

## [0.2.10] - 2026-11-13

### Added

- Add public `IndexSpec` / `ManagedSchemaError` and opt-in strict managed
  PostgreSQL mode. Persistent schema/index creation is reserved for host
  provisioning; uniqueness verification remains mandatory. Existing adapter
  defaults are preserved.
- Managed PostgreSQL catalogs are host-configurable through `index_catalog_table`
  or `JVSPATIAL_POSTGRES_INDEX_CATALOG_TABLE`, defaulting to the neutral
  `jvspatial_index_catalog` relation.
- PostgreSQL `index_creation="constraints"` / `JVSPATIAL_POSTGRES_INDEX_CREATION`
  controls automatic performance-index DDL (including binary-text keyset
  indexes) independently of unique constraints. Existing indexes remain intact
  and explicit maintenance adapters can provision reviewed indexes using the
  compatible `auto` mode.
- Walker traversal sessions emit class, step count and pause state with the host
  provider, without automatic node identities or report contents.
- Authentication emits a content-free `auth.authenticate` span around the
  existing authentication boundary; failures set ERROR status and error type only.
- Observed database operations emit content-free OpenTelemetry spans using the
  host provider. PostgreSQL observations expose driver statement counts and
  execution time on the shared acquisition path; connection callbacks are
  removed before pool release.

### Fixed

- Database, traversal and HTTP trace errors record exception type/status without exception messages
  or stack events that could contain query parameters.

## [0.2.9] - 2026-11-10

### Changed

- Reuse compiled endpoint route patterns during request matching.

## [0.2.8] - 2026-11-09

### Added

- Opt-in PostgreSQL binding projections for a configured exact partition.
  An explicit maintenance transaction backfills facts and publishes them
  with source triggers. Unsupported or invalidated requests use the native
  summary. Host authorization remains separate.

## [0.2.7] - 2026-11-08

### Fixed

- Reduce PostgreSQL graph binding summary latency by aggregating one bounded
  record-to-edge join. Exact results still require validated record and edge
  facts within the caller’s limits.

## [0.2.6] - 2026-11-07

### Added

- Optional PostgreSQL binary text keyset reads and matching indexes preserve
  Python text and ID ordering, with missing values last in either direction.
  Unsupported predicates and out-of-contract text values signal a portable
  fallback. The caller remains responsible for authorizing returned records.

## [0.2.5] - 2026-11-06

### Added

- Transaction-scoped record and advisory locks on PostgreSQL. Shared locks
  admit concurrent peers while exclusive participants and record writes wait;
  locking existing records no longer requires a no-op write. Other adapters
  explicitly refuse these optional ordering guarantees.

- Pure `Database.can_pushdown_numeric_sort` compiler coverage allows callers
  to discover existing numeric ordering support without relying on adapter
  classes. It does not execute a query or certify data types/access.

## [0.2.4] - 2026-11-01

### Added

- Optional `Database.summarize_graph_bindings()` and immutable literal-fact/result
  types support bounded native PostgreSQL binding aggregates. They retain
  malformed facts, extra parents and incomplete-budget status explicitly;
  current application authorization remains the host's responsibility.

- `Database.find_projected()` returns flat dotted-path/value maps with native
  PostgreSQL projection and a portable fallback. Filtering and sorting precede
  limiting/projection; missing values remain distinct from explicit null.
  Transactions retain their own connection and wrappers never cache partial
  maps as complete entities.

### Fixed

- PostgreSQL graph-transaction reads, counts, id pages, and projections stay on
  the held connection. Mongo transaction reads stay on the session snapshot.
  A transaction does not reuse another database handle's identity map.
- Walker construction discovers declared methods without evaluating unrelated
  descriptors or repeatedly resolving builtin private-state factories. Runtime
  method replacement and per-instance event/traversal state remain independent.
- Compound identity indexes preserve root `id` and `entity` paths instead of
  indexing nonexistent `context.id` or `context.entity` attributes.

## [0.2.3] - 2026-10-29

### CI

- Keep the MongoDB integration lane on a compatible runner kernel and cap
  pytest below 9.2 while pytest-benchmark uses the removed private node ID API.
  Run shallow-deletion PostgreSQL cases in their own CI database.

### Fixed

- `Node.delete(cascade=False)` now inspects only the node's incoming and
  outgoing edges. It no longer walks the entire reachable graph before
  removing those edges and the node; shared neighbours, cycles, and their
  metadata remain intact. Cascade deletion behavior is unchanged.

## [0.2.2] - 2026-10-13

### Fixed

- Transaction reads now expose `find_one`, `count`, `find_ids`, `find_many`,
  `find_iter` and incident-edge counts through the shared transaction contract.
  PostgreSQL uses its held connection for native reads; MongoDB fallbacks retain
  their session. Unsupported backends still advertise no native transactions.
- PostgreSQL transaction operations serialize access to their connection,
  reject use after completion, retain tenant scope, and bootstrap new collections
  within the same transaction without acquiring a second connection. Collection
  bootstrap caches are promoted only after commit.
- Graph transactions no longer reuse entities bound to an outer context or
  populate shared process caches with uncommitted data. Parent-cache invalidation
  remains in place after commit and rollback.

- Graph transaction activation now fails closed when a deployment returns no
  transaction handle. Shared transaction contexts roll back on cancellation,
  and MongoDB commit/rollback await asynchronous session cleanup.

### Changed

- Successful database observations produce no log records, including slow calls
  and DEBUG-enabled runs. Failures emit structured ERROR records; operation and
  slow-call metrics remain available. Successful calls also skip log-payload
  construction and message formatting.
- Updated transaction, paging, observability and backend support documentation;
  corrected stale specification and roadmap claims and refreshed the docs index.

## [0.2.1] - 2026-10-12

### Fixed

- Routine database operation timings now log at DEBUG instead of INFO, reducing
  noise in application logs. Slow operations and failures remain visible at
  WARNING; metrics and structured fields are unchanged.

## [0.2.0] - 2026-10-11

### Added

- Added a tag-triggered TestPyPI workflow for publishing release candidates independently of stable PyPI releases.

- Optional rich graph-context format 2 via `ProjectionContextConfig`,
  `ProjectionField`, `ProjectionEvidence`, and `ProjectionRelation`: per-type
  detail profiles, recorded same-record provenance, qualified relationship rules,
  explicit missing/null/truncated states, and authorized coverage metadata.
  Legacy format 1 defaults are preserved; enrichment adds no database operations
  versus equivalent selected fields. Includes a rooted operational example and
  paired capture/rendering performance probes.

- Read-only `GraphContext.project_graph` context for language-model inference,
  with relationship, hierarchy, and ontology views; application-declared type
  meanings; deterministic evidence paths; and payload-based text/Mermaid rendering.
- Public `ProjectionRequest`, `ProjectionScope`, `ProjectionAccess`,
  `ProjectionSemantics`, and immutable `GraphProjection` capture APIs. Explicit
  scope and field allowlists, batch access decisions, candidate/frontier/detail/
  byte/time budgets, completeness markers, and fresh authorized expansion requests
  preserve visibility and distinguish captured results from historical snapshots.
- Database projection-node batching and incident-edge keyset paging, with native
  paging on SQLite/PostgreSQL/MongoDB and disclosed compatibility scans elsewhere.
  Cache wrappers bypass stale record caches for projection reads. Host diagnostics
  report work without placing inaccessible cardinalities in model context.
- A runnable dummy supply-chain graph, realistic cross-backend tests, and a
  reproducible projection/renderer/CRUD scaling recorder.
- Added opt-in SQL residual scan limits, ID-only paging, optional pager/graph exact counts, and generic BFS priority prefixes.
- Added native DynamoDB scan pages with query-bound continuation and an opt-in PyMongo Async driver (`driver="pymongo"`; PyMongo >=4.13).

### Fixed

- Restored descending single-field index declarations through GraphContext,
  repaired existing PostgreSQL B-tree key ordering with serialized transactional
  index creation across workers, and retained canonical
  MongoDB/DynamoDB single-field names and schemas alongside SQL sort companions.
- Local node `$exists` criteria now match the in-memory null/absence contract.
- Isolated default contexts in GraphContext tests and replaced incomplete PNG
  fixtures with real content; CI requires libmagic and exercises content-based
  MIME rejection for disguised unknown binaries.

- Repeated cancellation during file/S3 stream opening, reading, or closing waits for the worker before releasing the reader.

- Source-tree example imports work under both the `pytest` console entry point
  and `python -m pytest`, including graph projection tests and benchmarks in CI.
- PostgreSQL benchmark fixtures create and clean their isolated schemas before
  graph seeding, allowing the live benchmark lane to run on a fresh database.
- Composite and descending iterators now retain every sort key and ID, including null/missing runs. PostgreSQL sort values retain numeric types and iteration releases its connection before consumer yields.
- DynamoDB always evaluates residual predicates, including across pages and limits. Exhausted unprocessed batch reads raise instead of appearing absent; batch writes report accurate failed IDs.
- Cache wrappers forward native iterators and invalidate unsuccessful or uncertain bulk writes.
- Local/S3 file streams yield incremental chunks with backpressure and close readers on cancellation or early close.
- SQLite ID filters/sorts use the physical primary key. SQL annotated indexes gain companion indexes matching nullable compound sort expressions and directions.

### Changed

- `find_one` requests one match. JSON scans read in bounded batches, count incrementally and iterate once in ID order. SQL residual scans preserve safe conjunct pushdown and count without retaining full results.
- `GraphContext.save_batch` uses bounded per-collection native detailed writes with normal context-save preparation and input-order results. Backend exceptions now propagate after cache invalidation; confirmed partial successes remain reportable. Override entity `save()` hooks explicitly when needed; context operations do not invoke them.
- Graph expansion bounds transferred incident documents and batches frontier node reads/degrees. Context monitoring retains at most 1000 samples per category; percentiles cover that window, while operation counts, means, byte totals and cache counters remain lifetime totals. Iterator logs add active duration separate from consumer time.
- Query benchmarks exclude seeding/connection setup, require executed PostgreSQL coverage in CI, and skip incompatible baseline methodologies.

## [0.1.1] - 2026-10-03

### Fixed

- PostgreSQL compound, base, vector, and tenant-policy names now fit its 63-byte identifier limit. Long names keep deterministic digests and their suffix, so indexes are created instead of silently skipped at startup.
- Concurrent first use of a PostgreSQL collection now serializes schema bootstrap across database instances and workers, avoiding races while creating the shared table and base indexes.

## [0.1.0] - 2026-09-27

### Security

- OAuth RS256 signing keys can be encrypted at rest with `JVSPATIAL_OAUTH_KEY_ENCRYPTION_KEY`. Existing plaintext keys rewrap on first load; encrypted keys fail closed when the key is missing or wrong. Production OAuth hosts must configure and retain the key.

- In-memory `$regex` queries now have a per-candidate execution timeout, preventing short catastrophic-backtracking patterns from monopolizing the server. Raw FastAPI route auth detection now requires an enforcing security dependency; dependency names no longer bypass framework auth.
- Webhook idempotency now atomically reserves a key before invoking the handler and persists the response for replay. In-flight or uncertain outcomes return 409; persistence failures return 503 and require reconciliation before retry.
- JWT validation now rejects user lookup failures and uses current database roles and permissions. Logout invalidates the access token and its bound refresh token; token revocation failures are surfaced. Public registration never grants admin access. Auth entry points have per-IP rate limits, generic account-state errors, and a 12-character password minimum.
- Signed GET webhooks require HMAC. Webhook routes default to POST, API-key scopes match path segments, expired cached keys are rejected, and idempotency lookup errors fail closed. Webhook handlers finish within the request; durable asynchronous work must use an external queue.
- JsonDB record paths and local storage version IDs are confined to their roots. SQL index field paths are validated and raw `where=` predicates are rejected. Graph deletion, walker errors, DynamoDB bulk writes, and deferred operations now report failures instead of success.
- **BREAKING:** Direct file reads require authentication by default when auth is enabled. Set `JVSPATIAL_FILES_PUBLIC_READ=true` only when intentional.
- **BREAKING:** `JVSPATIAL_ENVIRONMENT=production` unpublishes `/docs`, `/redoc`, and `/openapi.json` by default. Set `JVSPATIAL_DOCS_DISABLED=false` for an explicit override.
- **BREAKING:** Deferred invoke requires a secret even on loopback. Set `JVSPATIAL_DEFERRED_INVOKE_ALLOW_LOOPBACK=true` only for Lambda Web Adapter self-invoke.
- **BREAKING:** The in-process scheduler requires a running server event loop and runs coroutine jobs on that loop. Jobs started outside an event loop must use a configured external scheduler.
- Hosts with their own trusted auth limiter or test suites can explicitly set `rate_limit.auth_entrypoint_rate_limit_enabled=False`; the 5/60s cap remains on by default. Declared private helper methods can be replaced on entity instances, while undeclared underscore attributes remain rejected.
- Authenticated mounted ASGI apps and raw FastAPI routes without jvspatial endpoint metadata remain reachable. Metadata lookup errors still deny access, and `/status`, `/logs`, and `/graph` retain enforced admin roles.

### Changed

- `AGENTS.md` is now the canonical agent guide. Its former `CLAUDE.md` content has been consolidated there; `CLAUDE.md` is removed.
- The deprecated `generate_id_async` alias remains available in 0.1.0; its removal target is 0.2.0.

### Fixed

- PostgreSQL `$exists` treats JSON `null` like the in-memory query engine, fixing queries for absent or null nested values.
- File-backed SQLite closes the old `aiosqlite` connection when rebinding across event loops, preventing a leaked worker thread from keeping the process alive.
- Graph transactions isolate their request identity map and invalidate touched parent cache entries after commit or rollback. Index setup is cached per database instance so a second store receives its own indexes.
- Tests restore mocked walker metadata, bind their own graph context, and enter the test client's lifespan before traversing Root, removing order-dependent suite failures.

## [0.0.22] - 2026-09-26

### Added

- **`graph_transaction`.** Opens the backend transaction, binds a
  `GraphContext` to that handle, and makes it the task-local default so
  `Node.create` / `Node.connect` participate. Success commits; any
  exception rolls back. Stores without begin/commit/rollback raise
  `TransactionUnavailable`. `async_transaction_context` is now an alias —
  the old helper opened a transaction but kept writing through the pool.

## [0.0.21] - 2026-09-19

### Added

- **`PostgresTransaction.find_one_and_update`.** Public compare-and-set on the
  held asyncpg connection (`SELECT … FOR UPDATE` + upsert) so CAS and
  `insert_if_absent` share one transaction handle. Enables atomic work-kernel
  transition + outbox units without private `_connection` access.

## [0.0.20] - 2026-09-18

### Added

- **`Database.insert_if_absent` / `Object.create_if_absent`.** Atomic
  insert-if-absent on primary key `id` across SQLite (`INSERT OR IGNORE`),
  Postgres (`ON CONFLICT DO NOTHING RETURNING`), MongoDB (`insert_one` +
  `DuplicateKeyError`), JsonDB (path lock), and DynamoDB
  (`attribute_not_exists(id)`). Returns `InsertIfAbsentResult(record, created)`
  / `(entity, created)` without calling through upsert `save()`. Wrappers
  (`CachingDatabase`, `ObservableDatabase`) forward correctly.
  `DeferredSaveMixin.flush()` runs only when `created=True`.

## [0.0.19] - 2026-09-14

### Removed

- **Persist-mode node adjacency.** The edge collection is the only source of
  truth on every backend (including JsonDB and DynamoDB). Deleted:
  `Database.edge_ids_mode`, `resolve_edge_ids_mode`, `JVSPATIAL_NODE_EDGE_IDS`,
  `GraphContext.persists_edge_ids`, `atomic_add_edge_id` /
  `atomic_remove_edge_id`, `PostgresDB.save_with_edge_merge`,
  `Node.edge_ids`, and `Node.export(include_edges=…)`. `connect()` /
  `disconnect()` / `save()` never rewrite or row-lock a node for adjacency.
  Legacy `edges` arrays are still ignored on read, dropped on the next
  `save()`, and reclaimable with `jvspatial migrate strip-node-edges`
  (`strip_node_edges()` on Postgres / MongoDB / JsonDB).

## [0.0.18] - 2026-09-13

### Added

- **Hub-node scale recorder** (`tests/benchmarks/test_hub_node_bench.py`,
  `tests/benchmarks/hub_bench_report.py`). Seeds a Postgres hub with 1k / 10k /
  100k edges and records p50/p95 latency, DB round trips and on-disk sizes
  for `connect()`, `save()`, neighbour listings, the `len(nodes())` count
  pattern and 32-way concurrent `connect()`. Opt-in via `-m bench`
  (`bench_slow` for 100k). Baseline and per-change results:
  `docs/bench/2026-09-hub-node-baseline.md`.
- **Node adjacency mode API** (`jvspatial/db/database.py`,
  `jvspatial/core/context.py`): `Database.edge_ids_mode` capability flag,
  `resolve_edge_ids_mode(db)`, `GraphContext.persists_edge_ids()`,
  `Node.edges(limit=...)`, `strip_node_edges()` on `PostgresDB` / `MongoDB`,
  and the `jvspatial migrate strip-node-edges` CLI (dry run by default,
  `--apply` to write).
- **Neighbour counts and pages in the database** (`jvspatial/core/entities/node.py`):
  `Node.count_nodes(...)` (one `COUNT` round trip — use it instead of
  `len(await n.nodes(...))`), `Node.nodes_page(sort=..., cursor=..., limit=...)`
  (keyset-paginated neighbours, cursor encoding shared with
  `GraphContext.find_page` via `jvspatial.core.pager`), and
  `nodes_bulk(limit_per_source=...)` (one windowed query on Postgres).
  `count_neighbors` now delegates to `count_nodes`.
- **`$text` full-text search** (`jvspatial/db/_postgres_translate.py`,
  `jvspatial/db/query.py`): `{"$text": {"$search": "...", "$fields": [...]}}`
  becomes `to_tsvector('simple', …) @@ plainto_tsquery('simple', …)` on
  Postgres, backed by a GIN index declared with `@fulltext_index([...])` or
  `attribute(fulltext=True)`; other backends evaluate the same semantics in
  memory. Previously `$text` fell back to a full scan and raised in memory.
- **`jvspatial.db.escape_regex()`** for building literal `$regex` patterns
  from user input (`$regex` is never index-backed).
- **`find_edges_between(limit=...)`** pushes the limit to the database.
- **`JVSPATIAL_POSTGRES_COMMAND_TIMEOUT`** sets `PostgresDB`'s per-statement
  timeout (default 60 s); the postgres guide gains a pool-sizing rule of thumb
  and transaction-pooler notes for tenant scoping.
- **`gin_index="off"` / `JVSPATIAL_PG_GIN_INDEX=off`** skips the
  whole-document `GIN (data jsonb_path_ops)` on new Postgres collections.
- **`expand_node` keyset paging** (`jvspatial/core/graph_expansion.py`):
  `after=` / `pagination.next_after` (and the `after` query parameter on the
  graph expand endpoint) page incident edges by edge id in O(page). The
  integer `cursor` offset keeps working.

### Changed

- **Postgres, MongoDB and SQLite no longer persist node adjacency on node
  rows** (`edge_ids_mode="derive"`). The indexed edge collection is the only
  source of truth: `connect()`, `disconnect()` and `save()` never rewrite or
  row-lock a node, so their cost no longer grows with the node's degree and
  concurrent connects to one hub no longer serialise. `Node.edges()`,
  `connection_count()`, cascade delete, `expand_node` and `subgraph_bfs` read
  the edge collection; `Node.edge_ids` stays an empty in-memory list. Legacy
  `edges` arrays on existing rows are ignored on read and dropped on the next
  save — run `jvspatial migrate strip-node-edges --dsn … --apply` (safe
  online) to reclaim the space at once. JsonDB and DynamoDB keep `"persist"`.
  Opt out with `JVSPATIAL_NODE_EDGE_IDS=persist` or
  `db.edge_ids_mode = "persist"`.
- **`Node.nodes()` pushes every filter shape to the database.** The list
  form (`edge=[E], node=["Leaf"]`), strings, subclass-inclusive node classes,
  `{Name: criteria}` dicts and property kwargs all become one
  `find_connected_nodes` round trip on Postgres, MongoDB and SQLite, with
  `limit` pushed down; `direction="both"` included. Previously only the class
  form took the join and everything else loaded every incident edge and
  hydrated every neighbour before slicing in Python. Backends without the
  pushdown keep the Python path, now filtering in the database `find`.
- **Postgres per-class indexes are `entity`-leading** (`PostgresDB.create_index`,
  `GraphContext.ensure_indexes`). Indexes declared with
  `attribute(indexed=True)` / `@compound_index` become `(entity, <fields>)`
  (`<col>_entity_<fields>_idx`, shared by classes declaring the same fields),
  or `WHERE entity = '<Class>'` with `index_partial_by_entity=True` /
  `partial_by_entity=True`; the unscoped pre-0.0.18 index of the same fields
  is dropped once its replacement exists. Descending keys are now
  `DESC NULLS LAST` so sorted + limited finds walk the index, and `entity` /
  `id` / `tenant_id` are indexed as the real columns the translator compares
  (the edge `(source, target, entity)` unique index previously indexed
  `data->entity`, which no query used). Indexes built by the old rules are
  rebuilt in place on the next `ensure_indexes`.
- **`expand_node` / `subgraph_bfs` source incident edges from the edge
  collection** in every mode (one query per node instead of one `get` per
  edge id); `total_edge_count` is a count of incident edges, and neighbours
  are fetched with a single `find_many`.

### Fixed

- **List-form edge filters were dropped by `Node.nodes()`**
  (`jvspatial/core/entities/node.py`). `nodes(edge=[E])`, `edge=["E"]` and
  `edge=[{"E": {...}}]` returned neighbours reached through *any* edge type,
  and `direction="both"` capped at 10 000 edges. Edge types and criteria are
  now always applied.
- **Several Postgres paths ignored `PostgresDB.tenant(...)`**
  (`jvspatial/db/postgres.py`). `traverse`, `find_one_and_update`,
  `find_one_and_delete` and `bulk_save_detailed` took a raw pool connection
  without the `app.tenant_id` GUC, so under `enable_rls` they saw nothing
  (atomic ops returned `None`, `traverse` returned no hops) and the COPY path
  failed the policy's `WITH CHECK` before falling back to per-record saves.
  They now run on the tenant-scoped connection like every other operation.
- **`observe=True` / caching wrappers turned `bulk_save_detailed` into one
  round trip per record** (`jvspatial/db/_observable.py`,
  `jvspatial/db/_cache.py`). Both wrappers subclass `Database`, whose default
  `bulk_save_detailed` is a serial `save` loop; it shadowed `__getattr__`
  forwarding, so a wrapped Postgres `COPY` (or Mongo `bulk_write`) never ran.
  Both now forward to the backend (the cache also refreshes saved ids).
- **`ObservableDatabase` advertised graph pushdowns its backend lacks**
  (`jvspatial/db/_observable.py`). `find_connected_nodes` / `traverse` were
  plain methods, so `getattr(db, "find_connected_nodes", None)` looked
  callable over JsonDB and the call then raised. They now exist on the
  wrapper only when the wrapped adapter implements them.
- **`$pull` was ignored by `QueryEngine.apply_update`** (`jvspatial/db/query.py`).
  Backends that apply updates in Python — Postgres `find_one_and_update`,
  and the JsonDB / SQLite / DynamoDB defaults — silently skipped it, so on
  Postgres in persist mode `disconnect()`, edge deletion and cascade delete
  left stale edge ids on node rows (and `connection_count()` over-reported).

- **`JVSPATIAL_WEBHOOK_API_KEY_REQUIRE_HTTPS` was allowlist-rejected**
  (`jvspatial/env_adapter.py`). The key was never in `ALLOWED_ENV_KEYS`, so
  startup warned that it was ignored and
  `server_config_overrides_from_env()` never mapped it onto
  `WebhookConfig.webhook_api_key_require_https`. Local HTTP callback tunnels
  (ngrok → plain `http://127.0.0.1`) could not disable the query-param HTTPS
  gate via env alone. Also maps `JVSPATIAL_WEBHOOK_HTTPS_REQUIRED` into
  `WebhookConfig.webhook_https_required` for the same ServerConfig path.

### Changed

- **`uvicorn` is capped below 1.0** (`pyproject.toml`). It was floor-only
  (`>=0.23.0`), and jvspatial is the package that actually drives it —
  `api/server_run.py` calls `uvicorn.run` with a config dict, so a major
  release is free to rename or drop the kwargs passed there. In practice the
  open spec let a resolver move an existing environment from 0.44 to 0.52
  between two installs of the same commit, silently. The cap keeps resolution
  inside a range that has been tested without pinning consumers to an exact
  version.

## [0.0.17] - 2026-08-05

### Fixed

- **`DatabaseConfig` ignored values passed by field name** (`jvspatial/api/config_groups.py`).
  Its aliased fields (`dynamodb_*`, `postgres_*`) carry a `validation_alias`, and a
  pydantic v2 model accepts an aliased field *only* by its alias unless it opts into
  `populate_by_name` — which `AuthConfig` does and `DatabaseConfig` did not. So every
  such value passed by field name was silently discarded: both
  `server_config_overrides_from_env()`, which keys its database group by field name,
  and embedding hosts constructing a `DatabaseConfig` directly. Nothing raised,
  because the adapters then read the same settings from env themselves — the
  configuration object was simply never the source of truth it appeared to be.
  DynamoDB was affected the whole time; Postgres inherited it in 0.0.16. Coverage:
  `tests/api/test_database_config_population.py`.

## [0.0.16] - 2026-08-04

### Added

- **Postgres is selectable from `Server`** (`jvspatial/api/components/database_configurator.py`).
  `initialize_graph_context()` now builds a `PostgresDB` prime database for
  `db_type="postgres"` (alias `"postgresql"`) instead of raising
  `ValueError: Unsupported database type: postgres`. The backend and
  `create_database("postgres", ...)` already worked; only the `Server` path
  was missing, so every API-layer deployment — and anything built on it — was
  locked out of a documented backend.

- **`ServerConfig.database` carries Postgres settings** (`jvspatial/api/config_groups.py`,
  `jvspatial/env_adapter.py`) — `postgres_dsn`, `postgres_min_pool_size`,
  `postgres_max_pool_size`, `postgres_pooler_mode`, populated from the
  already-allowlisted `JVSPATIAL_POSTGRES_*` env keys. Connection settings now
  flow through the config object like every other backend's rather than being
  readable only by the driver. Unset values still defer to `PostgresDB`'s own
  defaults. Coverage: `tests/test_env_adapter_postgres.py`,
  `tests/api/components/test_database_configurator.py`.

- **`resolve_sort_value(record, field)`** (`jvspatial/db/database.py`) — the
  dotted-path resolution `finalize_find_results` uses, exported so adapters and
  cursor logic resolve a sort field the same way. Added to the module's
  `__all__`.

- **Deferred-task exception hierarchy** (`jvspatial/exceptions.py`) —
  `DeferredTaskError` → `TaskDispatchError` → `TaskSchedulerNotConfiguredError`,
  replacing the bare `RuntimeError`s raised by strict dispatch. A strict caller
  can now tell "retrying may succeed" (`TaskDispatchError`) from "this
  deployment will never dispatch" (`TaskSchedulerNotConfiguredError`).
  `DeferredTaskError` also derives from `RuntimeError`, so handlers written
  against the previous behavior keep working.

### Fixed

- **`PostgresDB` pool is event-loop aware** (`jvspatial/db/postgres.py`). The
  `asyncpg` pool and its lock bind to the loop that created them, but
  `_ensure_pool()` memoized both for the lifetime of the instance. A host that
  bootstrapped in one `asyncio.run()` and then served from a second loop hit
  `cannot perform operation: another operation is in progress` /
  `ConnectionDoesNotExistError` on its first query. The pool and lock are now
  rebuilt when the running loop changes. Coverage:
  `tests/db/test_postgres_unit.py::TestPoolLoopAffinity`.

- **Partial-index repair log is INFO, not WARNING** (`jvspatial/db/sqlite.py`).
  Dropping a non-partial index so it can be recreated with `WHERE` is expected
  one-shot migration noise; log at info. Also satisfy ruff SIM110 in
  `_index_needs_partial_repair` and mypy narrowing for `$eq` string literals in
  `_sqlite_translate.py`.

- **SQLite connect-time repair of global ``session_id`` unique indexes**
  (`jvspatial/db/sqlite.py`). Opening a SQLite DB now drops UNIQUE indexes on
  ``json_extract(data, '$.context.session_id')`` that lack a ``WHERE`` clause,
  so a process that never re-ran ``ensure_indexes(Conversation)`` after the
  partial-filter fix still stops wiping Interaction rows. Partial unique
  ``create_index`` failures now raise instead of logging a warning.
  Coverage: `tests/db/test_sqlite_partial_index.py`.

- **SQLite partial unique indexes** (`jvspatial/db/sqlite.py`, `_sqlite_translate.py`).
  `SQLiteDB.create_index` ignored Mongo-style `partialFilterExpression` /
  `partial_filter_expression` kwargs and created **global** unique indexes on
  shared `node` collections. That made `INSERT OR REPLACE` wipe `Interaction`
  rows when they shared `context.session_id` with a `Conversation` (orchestrator
  history empty on SQLite, fine on JsonDB). SQLite now translates the same
  small dialect as Postgres into a `WHERE` clause, raises if a unique partial
  filter cannot be translated, and drops/recreates a pre-existing non-partial
  index of the same name so a restart self-heals. Coverage in
  `tests/db/test_sqlite_partial_index.py` and translator unit tests.

- **`SQLiteDB.find` treated `sort=[]` as an untranslatable sort**
  (`jvspatial/db/sqlite.py`). An empty list failed the `sort is None` guard, so
  it took the fallback branch: the whole collection was loaded and `limit`
  applied in memory instead of being pushed into SQL. Results were correct, the
  work was not. A falsy `sort` is now normalized to `None`.
- **`ObjectPager` re-sorted each page with a key that disagreed with the
  database slice** (`jvspatial/core/pager.py`; `paginate_by_field` inherited
  it). The in-Python safety-net sort used
  `item.get("context", {}).get(order_by, 0)`, so a record missing `order_by`
  was ordered as `0` — among the real values — while the DB-side
  `sort` + `limit` that produced the slice had placed it in the trailing
  missing-value run. Records could therefore appear on two pages or on none.
  A blanket `contextlib.suppress(KeyError, TypeError)` also left a page
  silently unsorted on mixed-type keys. The re-sort now routes through
  `finalize_find_results`, making it a genuine no-op whenever the backend
  honored the sort.
- **`GraphContext.find_page` broke on dotted sort fields and could not reach
  records missing the sort value** (`jvspatial/core/context.py`). Two defects:
  the cursor payload was minted with a flat `last.get(primary_field)`, so a
  `sort=[("context.started_at", -1)]` page always encoded `sort: None` and the
  next page's keyset filter compared against `None` — raising
  `TypeError: '>' not supported between instances of 'int' and 'NoneType'` from
  `QueryEngine` on JsonDB. And with records missing the sort field now sorting
  last, the keyset filter `{field: {"$lt": value}}` could never match them, so
  iteration silently stopped at the last record that had a value. The cursor now
  uses `resolve_sort_value`, the filter carries a `{field: None}` branch to reach
  the trailing run, and a cursor minted inside that run walks it by `id`.
- **Postgres applied `LIMIT` in SQL even when the sort could not be pushed
  down** (`jvspatial/db/postgres.py`, both `PostgresDB.find` and
  `PostgresTransaction.find`). `translate_sort` returns `None` for a field path
  it cannot safely interpolate (e.g. `context.my-field`), leaving the ordering
  to `finalize_find_results` — but the `LIMIT` was still pushed, so the database
  returned an arbitrary N rows and the in-memory sort ordered that arbitrary
  subset. `find(sort=..., limit=10)` returned "the top 10 of an arbitrary 10"
  instead of the true top 10. The `LIMIT` is now withheld whenever the sort
  falls back to memory, matching `SQLiteDB.find` and `DynamoDB.find`. Vector
  (`$near`) queries additionally no longer have their distance ordering
  overwritten by an in-memory re-sort on the user's `sort`.

- **In-memory `find` sort ignored dotted field paths** (`jvspatial/db/database.py`).
  `_find_sort_key` resolved `sort` fields with a flat `record.get(field)`, so a
  spec like `sort=[("context.started_at", -1)]` produced `None` for every row and
  left the result in arbitrary order. The SQLite and Postgres pushdowns
  (`translate_sort`) and Mongo's native sort already resolved dotted paths, so
  the same query ordered correctly on those backends and silently did not on
  JsonDB/DynamoDB — and on SQLite/Postgres whenever the query fell back to the
  in-memory path. Dotted paths now resolve in memory too; a non-dict segment
  along the path yields `None` rather than raising.
- **Descending in-memory sorts placed records missing the sort field first**
  (`jvspatial/db/database.py`). `finalize_find_results` sorts with
  `reverse=True`, which flipped `_find_sort_key`'s `None` flag along with the
  values. Both SQL translators emit `NULLS LAST` for descending and Mongo sorts
  missing values last, so a "newest N" `sort` + `limit` fetch returned real rows
  on SQLite/Postgres/Mongo and a window of records missing the field on the
  in-memory path. Missing values now sort last in both directions everywhere.
  The comment in `_sqlite_translate.translate_sort` asserting the in-memory path
  already matched has been corrected.


- **Strict deferred scheduling only caught the no-op-scheduler case**
  (`jvspatial/serverless/`). `dispatch_deferred_task(..., strict=True)` raised
  when serverless mode resolved a logging no-op, but every *provider* failure
  still logged and returned a synthetic reference — so a caller with its own
  failure handling (retry, error signalled upstream, dedup claim released) was
  told the task was queued when it had been dropped. `strict` now raises on:
  an unset `AWS_LAMBDA_FUNCTION_NAME`; a Lambda `invoke` that raises **or**
  answers a non-2xx `StatusCode` / carries a `FunctionError` (an async invoke
  returns 202 on acceptance, so boto3 not raising was never proof of
  dispatch); an unconfigured SQS client or queue; a failed SQS `send_message`;
  a `NoopOrSyncScheduler` with no executor — the scheduler every
  *non*-serverless caller gets, which silently dropped strict tasks; and an
  EventBridge scheduling failure for a task deferred beyond Lambda's 900s
  timeout, where the fallback immediate invoke cannot honor `run_at`.
- **Non-strict dispatch failed differently per transport**
  (`jvspatial/serverless/tasks/aws_sqs.py`). SQS `send_message` errors
  propagated while the Lambda transport swallowed them, so identical
  application code had opposite failure semantics depending on
  `JVSPATIAL_AWS_DEFERRED_TRANSPORT`. `strict` is now the single switch on
  every transport: `False` is fire-and-forget, `True` raises.
- **The one-time no-op diagnostic never fired for strict callers**
  (`jvspatial/serverless/factory.py`). The strict raise preceded
  `_note_noop_in_serverless`, so a deployment whose callers are all strict
  never got the startup error explaining *why* nothing dispatches. The
  diagnostic is now emitted first.

### Changed


- **`TaskScheduler.schedule` takes a `strict` argument**
  (`jvspatial/serverless/tasks/base.py`). `TaskScheduler` is a public/stable
  extension point and `config.task_scheduler` is duck-typed, so
  `dispatch_deferred_task` introspects `schedule()` and omits `strict` for
  third-party implementations that predate it — those keep serving non-strict
  dispatches unchanged. A `strict=True` dispatch through such a scheduler
  raises `TaskSchedulerNotConfiguredError` (it cannot honor the guarantee)
  rather than `TypeError`.

### Documentation


- **`find` sort contract moved to SPEC §4.1** (beside the `Database` method
  table it governs, rather than under §4.2 capability flags) and extended: the
  `limit`-must-not-outlive-the-sort-pushdown rule, plus a **Known divergences**
  table covering MongoDB's ascending sorts (native `cursor.sort()` places
  missing values first — documented, not normalized), array-index path segments,
  and heterogeneous value types.
- **Corrected stale NULL-ordering docstrings** in
  `jvspatial/db/_sqlite_translate.py` (module docstring and `translate_sort`)
  and `jvspatial/db/_postgres_translate.py` (`translate_sort`). All three still
  claimed "NULLs sort last for ascending, first for descending, mirroring
  `finalize_find_results`" — the opposite of what the code emits and of the
  contract.
- **`Database.find`** now documents the ordering contract adapter authors must
  satisfy; **`Database.find_iter`** no longer claims a composite
  `(sort_value, id)` cursor — the default implementation tracks `id` only, so a
  non-`id` sort drops records that sort late but carry a lower `id`.

## [0.0.15] - 2026-07-31

### Fixed

- **Deferred-invoke LWA self-invoke 401** (`jvspatial/api/deferred_invoke_route.py`).
  Fail-closed when `JVSPATIAL_DEFERRED_INVOKE_SECRET` is unset rejected
  Lambda Web Adapter pass-through from `127.0.0.1`, so serverless WhatsApp
  (and other deferred tasks) never ran after scheduling. Loopback peers are
  now always authorized; non-loopback callers still require the secret (or
  get 401 when it is unset). Coverage in
  `tests/api/test_deferred_invoke_fail_closed_audit.py`.

## [0.0.11] - 2026-07-02

### Fixed

- **Single-hop `find_connected_nodes` fast path dropped valid neighbors** (`jvspatial/core/entities/node.py`). Two regressions introduced with the 0.0.10 fast path, both invisible to the existing suite because `JsonDB` exposes no `find_connected_nodes` (so tests fell back to the slow edge scan):
  - _Limit-before-filter:_ `limit` was pushed into the DB scan **before** the Python node-type filter, so `node(node=T)` / `nodes(node=T, limit=n)` could return nothing when a non-matching neighbor sorted first, even though matching neighbors existed. `limit` is now applied to the DB scan only when there is no node filter; otherwise it is applied after filtering.
  - _Subtype resolution under an entity-name collision:_ rows were deserialized with the base `Node` class, so when two `Node` subclasses persisted in one database shared an entity name (e.g. an app `User` and an embedded-agent `User`), `find_subclass_by_name` returned the first global match and `isinstance`-based filtering silently dropped the valid neighbor. The fast path now hydrates using the caller's requested concrete type as the resolution hint.
- Regression coverage: `tests/core/test_connected_nodes_fast_path.py` installs a `find_connected_nodes` shim so the fast path is exercised (the stock `JsonDB` never did).

## [0.0.10] - 2026-07-02

### Added

- **`Node.neighborhood(depth)`** — multi-hop neighbor fetch; uses backend `traverse` (Postgres CTE) when available, Python BFS fallback otherwise (`jvspatial/core/entities/node.py`).
- **Walker performance knobs** (opt-in, defaults preserve prior behavior): `frontier_batch_size`, `prefetch_neighbors`, `prefetch_depth`, `speculative_prefetch` (`jvspatial/core/entities/walker.py`).
- **Postgres `save_with_edge_merge`** — single-statement edge-list union on node save (`jvspatial/db/postgres.py`).
- **Postgres benchmarks** — `tests/benchmarks/test_postgres_benchmarks.py` (skipped when DSN unreachable); CI Postgres service in `.github/workflows/benchmarks.yml`.
- **`JVSPATIAL_FAST_DESERIALIZE`** — opt-in `model_construct` hydration path in `GraphContext._deserialize_entity`.

### Documentation

- Performance features documented in `docs/md/{benchmarks,node-operations,optimization,graph-traversal,graph-context,observability,caching,environment-configuration,infinite-walk-protection}.md`, `jvspatial/db/README.md`, and `SPEC.md` §6.6–6.7.

### Fixed

- **`save_batch` on nodes** now routes through `GraphContext.save()` so edge-merge semantics apply (`jvspatial/core/context.py`).
- **Postgres `atomic_add_edge_id` / `atomic_remove_edge_id`** use native `find_one_and_update` fast path (alongside existing Mongo path).

### Changed

- **`ObservableDatabase`** instruments `traverse`, `find_connected_nodes`, and `find_iter` for `db_op_counter` (`jvspatial/db/_observable.py`).
- **`GraphContext.get_batch`** chunks large id lists (500 per round trip).

## [0.0.9] - 2026-06-14

### Security

- **Lifted the Starlette upper version cap (`<1.0.0`) so installs resolve to a patched release.** Starlette 0.52.x carries PYSEC-2026-161 (fixed in 1.0.1); the old `<1.0.0` cap pinned consumers to the vulnerable line. Dependency is now `starlette>=0.46.0`. jvspatial's lifecycle hooks use its own `LifecycleManager` (FastAPI lifespan), not the `Router(on_startup/on_shutdown)` API removed in Starlette 1.0, and route introspection is version-agnostic (see the `iter_api_routes` fix below). Verified against Starlette 1.3.1.
- **Redis cache no longer unpickles untrusted blobs in the default JSON mode** (`jvspatial/cache/redis.py`). Previously, an unprefixed value in `json` serialization mode fell through to `pickle.loads`, so anyone able to write to the Redis keyspace could achieve remote code execution even with the "safe" default. JSON mode now refuses non-JSON values (treated as a cache miss → recompute). Legacy pickle entries are readable only when explicitly opted in via `allow_legacy_pickle=True` / `JVSPATIAL_REDIS_ALLOW_LEGACY_PICKLE=true` on a trusted keyspace. Explicit `pickle` mode is unchanged.

### Fixed

- **Starlette ≥ 0.52 compatibility: included routes became invisible to auth/OpenAPI introspection.** Newer Starlette wraps `app.include_router(...)` results in an `_IncludedRouter` object instead of flattening `APIRoute`s into `app.routes`. jvspatial's auth resolver only inspected top-level `APIRoute`s, so included routes (e.g. file-storage endpoints) were treated as unregistered and denied by default (spurious 401s); OpenAPI security/padlocks were also dropped. Added `jvspatial/api/_route_utils.py::iter_api_routes` and routed all route-table introspection through it (auth resolver, OpenAPI security wiring, dynamic-walker registration, duplicate-route detection). Works across old and new Starlette.
- **Docs: authentication examples used a flat `auth_enabled=True` kwarg** that `ServerConfig` silently ignores (auth stayed disabled). Corrected README and `docs/md/{authentication,api-keys,migration}.md` to the nested `auth=dict(...)` form.
- Layered cache fell back to `print()` for Redis-unavailable warnings; now uses `logging.warning` (`jvspatial/cache/layered.py`).

### Packaging

- Removed `setup.py`; `pyproject.toml` is now the single source of build metadata. Version resolves dynamically from `jvspatial/version.py` via `[tool.setuptools.dynamic]`. Fixes a metadata conflict where the wheel published `Requires-Python: >=3.8` while the project targets `>=3.9`.
- Added the `cache` extra (`redis[hiredis]`) so `pip install jvspatial[cache]` works; it backs `jvspatial.cache.redis`.
- Completed the `all` extra to cover every runtime-optional backend/feature (lambda, postgres, pgvector, otel, cache, scheduler).
- Removed the redundant top-level `requirements*.txt` files; dependencies live solely in `pyproject.toml` extras.

### Phase F — Cursor pagination (2026-05-26)

#### Added

- **`Database.find_iter` async iterator** (`jvspatial/db/database.py`): constant-memory pagination across all backends. Yields records one at a time; fetches in pages of `batch_size` (default 100). Default base-class implementation uses keyset pagination on `id` (always-unique, lexically sortable per SPEC §1.1) so every backend gets correct constant-memory iteration with no override required. Opaque `cursor` bytes (`base64(json(payload))`) for resume across processes; helpers `encode_cursor()` / `decode_cursor()` exposed on the module.
- **PostgreSQL native `find_iter`** (`jvspatial/db/postgres.py`): single pool connection held for the iteration; one SQL `SELECT ... WHERE id > $last_id ORDER BY id LIMIT $batch_size` per page; composes with the user query so GIN / functional indexes still apply. `sort` argument composes as `ORDER BY <field>, id ASC` for stable keyset tiebreaking. Falls back to base default when the query / sort can't push down.
- **`Object.find_iter()` surface** (`jvspatial/core/entities/object.py`): `async for obj in User.find_iter({"context.active": True}, batch_size=500): ...`. Mirrors `find()` signature + adds `batch_size`, `cursor`. Hydrates Pydantic instances; skips records that fail deserialization (matching `find()` semantics).
- **Test coverage** (`tests/db/test_cursor_pagination.py`): 12 tests covering cursor encoding round-trip + invalid input, default `find_iter` (JsonDB) — yields all / preserves order / unique ids / batch-size independent of total / filter applied / resume via cursor / empty collection / Object hydration. (3 PG live-DB tests preserved but currently skipped pending a known pytest-asyncio + asyncpg.pool teardown interaction; PG `find_iter` itself is verified by standalone smoke + production usage.)
- **Documentation**: `docs/md/cursor-pagination.md` — adoption guide with batch-size tuning, checkpoint pattern with `encode_cursor`, per-backend implementation table, consistency notes under concurrent writes.

### Phase E — Schema migrations (2026-05-26)

#### Added

- **Schema migration framework** (`jvspatial/core/migrations.py`): `Object.__schema_version__: ClassVar[int] = 1` discriminator; per-class `@migration(cls, from_version, to_version)` decorator; `_Registry` with MRO-walking chain resolution; `apply_migrations(record, cls) -> (record, changed)` runner. Legacy records without `_v` treat as version 1. Refuses downgrades and missing chain steps with explicit `MigrationError` diagnostics. Duplicate `(cls, from, to)` registrations fail fast. Closes ROADMAP §2.1.
- **Load-path migration hook**: `GraphContext._deserialize_entity` invokes `apply_migrations` before hydration. `GraphContext(auto_persist_migrations=True)` writes the upgraded record back on read so subsequent reads skip the work (default `False` — load doesn't write).
- **`jvspatial migrate` CLI** (`jvspatial/cli.py`): scans a collection, applies migrations to records below the current class schema version. Flags: `--collection`, `--entity NAME`, `--import-module M` (repeatable, loads `@migration` decorators), `--dry-run` (default) vs `--apply`, `-v`. Wired as `jvspatial = "jvspatial.cli:main"` in `[project.scripts]`.
- **Test coverage** (`tests/core/test_migrations.py`): 19 tests covering registry mechanics (registration / chain resolution / duplicate rejection / downgrade refusal / missing-step diagnostic / MRO walking / subclass override), `apply_migrations` semantics (legacy records / no-op / multi-step / step-returns-non-dict guard), `GraphContext` load-path integration (in-memory migrate / auto_persist write-back / missing-migration logs-not-raises), and CLI (dry-run + apply paths).
- **Documentation**: `docs/md/schema-migrations.md` — adoption guide covering single-step / multi-step / parent-MRO migrations, persistence policy, CLI usage, failure modes, and testing patterns.

### Phase D — Production hardening (2026-05-26)

#### Added

- **Walker trail persistence** (`jvspatial/core/entities/walker_components/trail_store.py`): pluggable `TrailStore` protocol with two adapters — `InMemoryTrailStore` (default, preserves legacy semantics) and `DBTrailStore` (persists every step to any registered `Database`). `WalkerTrail` accepts an optional `store` + `walker_id`; when set, every recorded step mirrors to the store (fire-and-forget via `record_step`, awaitable via `arecord_step`). New classmethod `Walker.restore(walker_id, store=...)` rehydrates a walker from a persisted trail for cold-start resume (Lambda + deferred-invoke). Closes ROADMAP §2.5.
- **Shared session store for multi-worker auth** (`jvspatial/api/auth/_session_store.py`): `SessionStore` protocol with `InProcessSessionStore` (dict-backed, default) and `RedisSessionStore` (wraps `jvspatial.cache.redis.RedisCache` with namespace prefix + TTL). `AuthenticationService` accepts `session_store=` constructor kwarg; the blacklist cache is now routed through the store so revocations propagate across Gunicorn workers / Lambda instances within TTL. `create_session_store()` factory accepts `None` / `"memory"` / `"redis"` / a Redis URL / a pre-built cache backend. Closes ROADMAP §2.3.
- **OpenTelemetry tracing** (`jvspatial/observability/tracing.py`): `get_tracer()`, `db_span()`, `walker_span()`, `http_span()`, and `inject_traceparent_into()` helpers. Spans honor OTel semantic conventions (`db.system` / `db.operation` / `db.collection.name`, `walker.class` / `walker.id` / `walker.entry_node`, `http.method` / `http.route`). All helpers are safe to call with no OTel installed — they return no-op spans, keeping the library callable in zero-observability deployments.
- **Graph invariant validator** (`jvspatial/core/validate.py`): `validate_graph(*, context, check_orphans, check_root_cycles, check_dangling_edges)` returns a `ValidationReport` with orphan node ids, root-cycle node ids, and dangling edge ids. Bidirectional edges count as reachable for orphan detection and as not-a-cycle for cycle detection. Read-only; safe for periodic audits.
- **Test coverage**: 53 new Phase D tests (`tests/core/test_trail_store.py`, `tests/api/test_session_store.py`, `tests/observability/test_tracing.py`, `tests/core/test_validate.py`) — all green. Tracing tests cover both the no-OTel and OTel-with-in-memory-exporter paths.

### Phase C — PostgreSQL backend (2026-05-26)

#### Added

- **`PostgresDB` adapter** (`jvspatial/db/postgres.py`): the new recommended production backend. Built on `asyncpg` + JSONB. Connection pool auto-tunes by `is_serverless_mode()` (Lambda: min=0/max=3; long-running: min=2/max=10). Optional `pooler_mode="transaction"` for PgBouncer / RDS Proxy compatibility. Schema per collection: `(id PK, entity, tenant_id, data JSONB, _v, created_at, updated_at)` with default GIN on `data` + entity / tenant_id partial indexes. Atomic `find_one_and_update` / `find_one_and_delete` via `UPDATE ... RETURNING` + `FOR UPDATE`. Bulk writes via `COPY FROM STDIN` (5–20× motor on common workloads). Per-collection schema bootstrap is idempotent + cached.
- **PostgreSQL JSONB query translator** (`jvspatial/db/_postgres_translate.py`): near-100% Mongo-operator pushdown. Native support for `$eq`, `$ne`, `$gt/gte/lt/lte`, `$in/$nin`, `$exists`, `$regex` (with `$options="i"`), `$mod`, `$size`, `$type`, `$elemMatch`, `$all`, `$not`, `$and`, `$or`, `$nor`. Only `$where` and `$text` fall back to in-Python evaluation (security + Mongo-specific). Field-path validator `_SAFE_SEGMENT_RE`; all values bound as positional parameters.
- **`PostgresTransaction`**: holds a dedicated pool connection for the duration of a transaction. Wraps asyncpg's native `connection.transaction()`. Supports save / get / delete / find inside the transactional scope.
- **Walker BFS via recursive CTE** (`PostgresDB.traverse`): single SQL statement replaces N round trips. Direction `"out"` / `"in"` / `"both"`, configurable `max_depth`, optional `edge_filter` (Mongo-style, must push down). Returns `{node_id, parent_id, edge_id, depth}` tuples deduplicated by shortest depth.
- **Multi-tenant RLS** (`PostgresDB.enable_rls` + `PostgresDB.tenant`): per-tenant data isolation enforced in the database. `enable_rls(collection)` installs a policy gated on `current_setting('app.tenant_id', true)` (configurable to admit `tenant_id IS NULL` global rows). `tenant(tid)` async context wraps each request in a transaction and sets the GUC via `set_config()`. Uses `contextvars` so sibling async tasks have independent scopes and nested scopes shadow correctly. Tables are forced (`FORCE ROW LEVEL SECURITY`) so RLS applies to the table owner too — production deployments must connect as a non-superuser, non-BYPASSRLS role.
- **pgvector integration** (`PostgresDB.enable_vector_column` + `$near` operator): declare a `vector(N)` column with HNSW (default) or IVFFlat index. Embeddings flow through the normal `save()` / `bulk_save_detailed()` path — the adapter mirrors the field into the dedicated column. New `$near` query operator translates to `ORDER BY <field> <=> $vec LIMIT N` in the same SQL statement as JSONB metadata filters, enabling hybrid KG + metadata + vector queries in one round trip. Configurable distance ops (`vector_cosine_ops` default, `vector_l2_ops`, `vector_ip_ops`). Vector encoding accepts list / tuple of numbers; rejects non-numeric input with `TypeError`.
- **Public re-export**: `from jvspatial.db import PostgresDB`; factory registration as `create_database("postgres", ...)` and `create_database("postgresql", ...)` alias.
- Optional install groups in `pyproject.toml`: `[postgres]` (`asyncpg>=0.29.0`) and `[pgvector]` (`asyncpg>=0.29.0` + `pgvector>=0.2.5`).
- **Test coverage**: 76 unit tests (`tests/db/test_postgres_translate.py`, `tests/db/test_postgres_unit.py`) covering translator operator pushdown, pool auto-tuning, identifier validation, placeholder shifting, vector encoding, tenant contextvar semantics, vector-clause peeling. 25 integration tests (`tests/db/test_postgres_integration.py`) against a live PG 16 + pgvector container, covering CRUD, operator pushdown end-to-end, atomic compound ops, walker traverse (one / two hop, in / out / both, depth metadata), RLS tenant isolation (with dedicated non-superuser test role), pgvector round-trip + ANN ranking + hybrid JSONB+vector queries. Integration tests skip gracefully when no live PG is reachable.
- **Documentation**: `docs/md/postgres-guide.md` (adoption + schema + pool tuning + transactions + bulk writes + env vars), `docs/md/multi-tenant-rls.md` (RLS pattern + critical non-superuser requirement + insertion semantics + testing patterns), `docs/md/vector-store.md` (pgvector + index options + hybrid queries + graph+vector composition), `docs/md/neon-deployment.md` (pooler endpoint + branching for preview environments + scale-to-zero), `docs/md/aurora-serverless-deployment.md` (capacity tuning + RDS Proxy + IAM auth + cost notes).

### Phase A — Strip & hot-path remediation (2026-05-26)

#### Performance

- `Object` per-instance validation overhead reduced significantly. The previously-O(MRO) `_get_class_hierarchy_fields()` is now a per-subclass frozenset cache populated by `AttributeMixin.__pydantic_init_subclass__`. Hot-path measurements on a 10-field `Sample(Node)` subclass:
  - `_get_class_hierarchy_fields()`: **2.03 → 0.28 µs/call** (~7×)
  - `Sample()` instantiation: **15.72 → 8.78 µs/inst** (~1.8×)
  - `obj.name = "y"` assignment: **7.13 → 0.65 µs/set** (~11×, near pure-Pydantic baseline of 0.19 µs)
- `get_protected_attrs` / `get_transient_attrs` now read from per-class `__protected_attrs_cache__` / `__transient_attrs_cache__` frozensets populated at class-definition time. Fall back to MRO walk for classes that did not go through `AttributeMixin`.
- `JsonDB` now uses `orjson` when available (optional fast-path; gracefully falls back to stdlib `json`). Combined with dropping `indent=2` on every write, this delivers ~1.6× speedup on `find(1000)` scans and removes a 37× serialization-cost ratio versus the previous indented stdlib path. JsonDB remains a development-only backend; the perf win is for tight dev-loop iteration.

#### Removed

- **BREAKING (API):** `JsonDBTransaction` class and its `best_effort=True` buffered-commit mode. Rationale: JsonDB is a dev-only backend and the buffered-transaction layer offered weaker-than-ACID guarantees that the audit deemed misleading (writes could be lost on mid-commit crash; not atomic against external readers). Callers needing transactions should use MongoDB and check `Database.supports_transactions`. The base `Transaction` ABC and `MongoDBTransaction` remain unchanged.
- `tests/db/test_transaction_semantics.py` (entirely; covered the removed surface).
- `aiofiles` is no longer a required runtime dependency. JsonDB falls back to `asyncio.to_thread`; the aiofiles import branch was removed. Install footprint shrinks by one dep for every consumer.
- `setuptools_scm[toml]` removed from `[build-system].requires`. The project reads its version from `jvspatial/version.py` via `setup.py`, so setuptools_scm was unused.
- **BREAKING:** Python 3.8 support dropped. `requires-python = ">=3.9"`; the `Programming Language :: Python :: 3.8` classifier is gone; `[tool.black].target-version` no longer lists `py38`. CI did not actually test 3.8 (ROADMAP §2.8); the declaration was aspirational and several internal modules use 3.9+ typing idioms.

#### Changed

- `Node.__init_subclass__` and `Edge.__init_subclass__` now delegate `@on_visit` hook collection to a shared helper `jvspatial.core.entities._visit_hooks.register_visit_hooks(cls, label=…)`. The two implementations were ~50 lines of duplicate logic; both shrunk to ~3 lines apiece. Behavior unchanged.
- `JsonDB._async_write_json` and `_sync_write_record` now emit compact JSON. The `indent=2` pretty-print was a dev affordance whose cost dominated write throughput.

#### Added

- `Object.__hierarchy_fields__: ClassVar[frozenset[str]]` — per-class cached frozenset of valid field names across the MRO. Read by the hot `__setattr__` path.
- `AttributeMixin.__pydantic_init_subclass__` — populates the per-class hot-path caches after Pydantic has finalized `model_fields`.
- `jvspatial.core.entities._visit_hooks` (internal) — shared visit-hook registration helper used by Node and Edge.

### Added

- `JVSPATIAL_DOCS_DISABLED` env var (truthy `1`/`true`/`yes`/`on`) — when set, `AppBuilder.create_app` constructs FastAPI with `docs_url=None`, `redoc_url=None`, `openapi_url=None`, and `swagger_ui_oauth2_redirect_url=None` so the documentation surface is fully unpublished (404 with no spec leak). Recommended for production.
- `Walker.__entity_name__` / `Walker._entity_name()` — parallel to `Object._entity_name()` so walker IDs and the persisted `entity` discriminator honor the per-subclass override. (Audit §1.1, §1.2, §1.9.)
- `TraversalProtection.start_if_needed()` — idempotent initializer for `Walker.run()`. Pause/resume cycles no longer reset step / visit / wall-clock counters. (Audit §2.2.)
- `WalkerTrail(max_length=N)` — wires the previously-undocumented bound. `0` (default) means unlimited; positive integers cap the in-memory trail. Threaded through `Walker(max_trail_length=...)` and `JVSPATIAL_WALKER_MAX_TRAIL_LENGTH`. (Audit §2.3 / SPEC §6.4.)
- `tests/core/test_entity_name_walker_and_save.py`, `tests/core/test_walker_protection_audit_fixes.py`, `tests/storage/test_versioning_path_sanitizer_audit.py`, `tests/api/test_webhook_hmac_audit_fix.py` — 28 new regression cases pinning Wave 1 audit fixes.
- Public `invalidate_api_key_cache(api_key)` and `invalidate_api_key_cache_hash(cache_key)` helpers in `jvspatial.api.integrations.webhooks.webhook_auth`. `APIKeyService.revoke_key` now invokes the latter so revocations are effective immediately rather than after the 5-minute TTL. (Audit §4.5.)
- `tests/db/test_default_compound_ops_id_normalization.py`, `tests/core/test_pager_audit_fixes.py` — 11 new regression cases pinning Wave 2 audit fixes.
- `jvspatial.db.database.BulkSaveResult` dataclass and `Database.bulk_save_detailed()` method. Reports `attempted` / `saved` / `failed_ids` per call so partial-success backends (JsonDB, DynamoDB) can no longer silently drop records. `bulk_save` is preserved as a thin int-returning wrapper for back-compat. (Audit §5.6-§5.7.)
- `MongoDB.is_transactional()` async probe. Uses the `hello` admin command to detect replica-set / sharded topology and caches the result. Use this instead of the static `supports_transactions` flag when the caller intends to actually open a transaction. (Audit §5.9.)
- `CORSConfig.cors_allow_wildcard` opt-out. When `cors_origins` contains a wildcard and this is `False` (default), a startup WARNING is emitted. SPEC §15.4 promised this; the audit found it missing. (Audit §4.12.)
- `JVSPATIAL_STRICT_ENV_ALLOWLIST` env var. Truthy values turn unknown-`JVSPATIAL_*` key detection from a per-key WARNING into a startup `ValueError` so typos fail-fast. (Audit §7.1 / SPEC §10.2.)
- `ALLOWED_ENV_KEYS` frozenset and `enforce_env_allowlist()` / `discover_unknown_jvspatial_env_keys()` helpers in `jvspatial.env_adapter`. Called from `validate_server_config_requirements()` at server startup.
- New top-level / field-level `QueryEngine` operators: `$nor` (top-level logical), `$mod`, `$all`, `$type`, `$not` (field-level). Previously advertised by `QueryBuilder` but silently returned no matches. (Audit §5.2.)
- `tests/api/test_env_allowlist_audit.py`, `tests/api/test_cors_wildcard_and_error_detail_audit.py`, `tests/db/test_query_operator_parity_audit.py`, `tests/db/test_bulk_save_detailed_audit.py` — 22 new regression cases pinning Wave 3 audit fixes.
- `jvspatial.utils.stability.emit_experimental_once(name, message)` — public hook for opt-in surfaces that need to emit the experimental warning without going through the `@experimental` decorator (replaces private `_emit_once` calls). (Audit §7.7.)
- `tests/db/test_sqlite_cross_loop_audit.py`, `tests/utils/test_wave4_polish_audit.py` — 10 new regression cases pinning Wave 4 audit fixes.
- `jvspatial.core.entities.TraversalSkipped` and `TraversalPaused` exception classes. `Walker.skip()` now raises `TraversalSkipped` (caught via `except TraversalSkipped`); previously relied on substring-matching `"Node skipped"` in the message. (Audit §2.9 / SPEC §6.5.)
- `PathSanitizer` rejects Windows-reserved filenames (`CON`, `PRN`, `AUX`, `NUL`, `COM1-9`, `LPT1-9`) regardless of host OS. `CON.txt` is rejected; `CONFIG.json` passes. (Audit §4.18 / SPEC §15.1.)
- `tests/storage/test_windows_reserved_audit.py`, `tests/core/test_wave5_walker_audit.py`, `tests/api/test_deferred_invoke_fail_closed_audit.py`, `tests/db/test_sqlite_id_coercion_audit.py` — 23 new regression cases pinning Wave 5 audit fixes.

### Fixed

- **BREAKING (behavioral):** `Walker.run()` now raises `InfiniteLoopError` / `WalkerTimeoutError` / `WalkerExecutionError` when protection limits trip, as SPEC §6.3 has always promised. Earlier behavior silently swallowed `ProtectionViolation` into `walker.report` and returned. Callers that relied on the swallow contract must wrap `spawn()` / `run()` in `try`/`except`. (Audit §2.1.)
- `GraphContext.save_object` no longer rewrites entity IDs when `__entity_name__` differs from `cls.__name__`. Earlier the ID-validation check compared against `cls.__name__` and regenerated through `cls.__name__` — any entity using the override had its ID silently corrupted on every save. (Audit §1.3, §1.4.)
- `GraphContext.find_edges_between` honors `__entity_name__` so override-using edges are findable. Earlier filtered `entity == edge_class.__name__`. (Audit §1.5.)
- `Node._node_query` keys edge lookups by the persisted `entity` field (not the non-existent `name` column) and honors `__entity_name__`; `Node.count_neighbors` fast-path regex uses `_entity_name()`; `Node._matches_node_filter` compares against `_entity_name()`. (Audit §1.6-§1.8.)
- `AuthenticationService._verify_refresh_token` SHA-256 fallback now uses `hmac.compare_digest` instead of `==`. Removes a timing oracle on refresh-token and password-reset-token hash comparison. (Audit §4.1 / SPEC §15.2.)
- `LocalFileInterface.{create_version, get_version, list_versions, delete_version, get_latest_version}` route `file_path` through a new `_sanitized_version_base` helper. Earlier these computed `self.root_dir / f"{file_path}.versions"` without sanitization — a caller-supplied `../../etc/passwd` escaped the storage root entirely. (Audit §4.2 / SPEC §15.1.)
- `verify_hmac_signature` no longer slices `expected_signature[len(prefix):]`. The earlier slice truncated 7 chars off a 64-char SHA-256 digest so `hmac.compare_digest` always returned False — webhook HMAC verification rejected every request. (Audit §4.3 / SPEC §15.2.)
- Webhook walker `inject_walker_webhook_payload.enhanced_init` is now sync. Python ignores `async def __init__`; the earlier form returned a coroutine that was never awaited and leaked on every webhook walker construction. (Audit §3.1.)
- `webhook_wrapper` now awaits `endpoint_func(**kwargs)` in the async branch. Both arms of the `if/else` were identical, so coroutines from async endpoints leaked unawaited. (Audit §3.2.)
- `FileStorageService.handle_delete_file` now awaits `self.file_interface.delete_file(file_path)`. The missing `await` left `success` as the coroutine object and skipped the delete. (Audit §3.3.)
- `generate_graph_dot` and `generate_graph_mermaid` now wrap `Path.write_text` in `asyncio.to_thread` so disk I/O does not block the event loop inside their async bodies. (Audit §3.4-§3.5.)
- `WalkerQueue.prepend` / `append` / `add_next` / `insert_after` / `insert_before` now respect `max_size` and emit a one-shot WARNING on first drop. Earlier the front-of-queue and middle-insert paths bypassed the cap, providing a silent protection bypass. (Audit §2.4-§2.5.)
- `DynamoDB.{find, count, batch_get, batch_write}` now route every `aioboto3` wire call through `_run_with_throttle_retry`. Earlier the helper was only applied to `save`/`get`/`delete`; `ProvisionedThroughputExceededException` and `ThrottlingException` from scan / query / batch ops surfaced to callers as immediate failures despite the documented backoff. (Audit §5.1 / SPEC §4.3.)
- Security headers middleware now emits a relaxed Content-Security-Policy on `/docs`, `/redoc`, `/openapi.json` (and sub-paths) that permits `cdn.jsdelivr.net` so FastAPI's bundled Swagger UI / ReDoc pages render. The previous strict default blocked the CDN-hosted JS/CSS and the docs loaded blank. Application routes keep the strict default policy.
- **BREAKING (behavioral):** `ObjectPager.get_page` no longer returns cached results. The in-memory `_cache` attribute is removed entirely; every call hits the database. Stale-after-write semantics are eliminated. Callers that relied on caching should use the backend-level read-through cache via `create_database(cache_get_size=...)`. (Audit §8.2.)
- `ObjectPager.get_page(after_id=..., order_by=...)` now raises `ValueError`. Keyset pagination via `after_id` only tracks `id`; combining it with a custom sort key silently skipped or duplicated rows on writes between pages. Use offset pagination if you need a custom sort. (Audit §8.1.)
- Default `Database.find_one_and_update` and `Database.find_one_and_delete` now normalize `{"_id": x}` queries to `{"id": x}` when only `_id` is present, so Mongo-style queries no longer silent-miss on JsonDB / SQLite / DynamoDB (which persist records keyed by `id` only). MongoDB native override is unaffected. (Audit §5.3 / SPEC §4.1.)
- JsonDB no longer blocks the event loop. Every `Path.exists()` / `Path.glob()` call inside `async` methods (`_async_read_json`, `count`, `find_many`, `find`) is now wrapped in `asyncio.to_thread`. (Audit §3.6 / SPEC §3.3.)
- `Node.__init_subclass__`, `Edge.__init_subclass__`, and `Walker.__init_subclass__` now call `super().__init_subclass__(**kwargs)` so `AttributeMixin.__init_subclass__` runs and `protected` / `transient` / `private` attribute registration completes for their subclasses. (Audit §6.1-§6.3 / SPEC §2.5.)
- `SessionManager` mutations now hold an `asyncio.Lock` so concurrent create/invalidate/cleanup cannot raise `RuntimeError: dictionary changed size during iteration`. `max_sessions_per_user` enforcement is no longer racy — over-cap creation evicts the oldest session by `last_accessed`. (Audit §4.8.)
- `_API_KEY_CACHE` (webhook layer) now holds a lock around reads, eviction, and miss-population. Removes a `KeyError` window when a size-cap cleanup races a reader. (Audit §4.7.)
- `APIKeyService(context=None)` now defaults to the **prime** database instead of `get_default_context()`. Auth state is required to live on the prime DB (SPEC §9 / CLAUDE.md §1). (Audit §4.4.)
- `APIKeyService.revoke_key` now invokes the new webhook cache-invalidation hook so a revoked key stops authenticating immediately rather than after the 5-minute TTL. (Audit §4.5.)
- `JVSPATIAL_EXPOSE_ERROR_DETAILS=true` is now ignored when the runtime is signalled as production (`JVSPATIAL_ENVIRONMENT` or `ENVIRONMENT` set to `prod`/`production`). Emits a once-per-process WARNING explaining the suppression. Generic 500 message is returned. (Audit §4.10 / SPEC §15.5.)
- `MongoDB.begin_transaction` now short-circuits to `None` on standalone deployments instead of attempting `start_session` / `start_transaction` every call. Topology is probed once via `is_transactional()` and cached. (Audit §5.9 / SPEC §4.2.)
- `QueryEngine.match` and `QueryEngine._match_value` now raise `QueryError` on unsupported operators rather than silently returning False. Optimizer markers (`$hint`, `$select`) injected into queries are skipped explicitly instead of treated as unknown operators. (Audit §5.2 / SPEC §5.1.)
- Bool parsing consolidated across `jvspatial.env`, `jvspatial.env_adapter`, `jvspatial.runtime.serverless`, and `jvspatial.api.components.app_builder`. All three of the latter delegate to `env.parse_bool`. `JVSPATIAL_DEBUG=on` and `SERVERLESS_MODE=on` now agree on truthiness. (Audit §7.2-§7.3.)
- Unknown `JVSPATIAL_*` env keys now warn at startup (or raise in strict mode). Closes a SPEC §10.2 gap that allowed typos to silently no-op. (Audit §7.1.)
- `SQLiteDB` instances now silently rebind their `aiosqlite` connection when reused across event loops for file-backed paths. The previous opaque "Future attached to a different loop" error from inside `aiosqlite` is replaced with transparent recovery. `:memory:` databases keep the existing connection (rebinding would silently truncate the dataset). (Audit §5.10 / SPEC §4.3.)
- Security headers middleware derives the CSP-relaxation prefixes from `ServerConfig.docs_url` / `redoc_url` / `openapi_url` at install time. Callers customizing the docs URL (e.g. `docs_url=/api/docs`) keep Swagger UI rendering under the relaxed CSP. (Audit §7.13.)
- JWT debug log no longer includes the secret length (narrowing a brute-force search space). Logs `secret_configured=bool(...)` instead. (Audit §4.11 / SPEC §15.5.)
- `validate_token` warning logs `db_type=` instead of `db_path=` so the on-disk filesystem layout does not leak to log sinks. (Audit §4.13 / SPEC §15.5.)
- `LoggingNoopTaskScheduler.schedule` downgraded from per-call WARNING to DEBUG so misconfigured serverless deployments do not flood CloudWatch — the once-per-process startup error from `serverless.factory._note_noop_in_serverless` is sufficient. (Audit §7.14.)
- **BREAKING (behavioral):** the internal deferred-invoke route fails closed when `JVSPATIAL_DEFERRED_INVOKE_SECRET` is unset. Previous "no secret = allow everything" semantics exposed the endpoint to any caller on misconfigured deployments. Set the secret to enable the route, or set `JVSPATIAL_DEFERRED_INVOKE_DISABLED=true` to skip registering it entirely. (Audit §4.16 / SPEC §15.2.)
- **BREAKING (behavioral):** `Walker(type_code=...)` raises `ValueError` when given a value other than `"w"`. The SPEC §1.1 ID-format invariant (`w.EntityName.<hex>`) cannot be corrupted by a stray kwarg. (Audit §2.10.)
- Walker `skip()` raises `TraversalSkipped` rather than `JVSpatialError("Node skipped")`. Callers that catch the generic exception or match on the substring will need to update — `except TraversalSkipped:` is the new contract. (Audit §2.9.)
- `SQLiteDB.save` coerces `record["id"]` to `str` so int / `uuid.UUID` ids round-trip correctly through SQLite's TEXT column. The persisted record now also stores the stringified id. (Audit §5.20.)
- `runtime/serverless._parse_bool` logs a WARNING on unrecognized `SERVERLESS_MODE` values (still maps to False for back-compat). Silent garbage-to-False mapping hid typos. (Audit §7.3.)
- `.env.example` CORS section corrected: `Default: *` and `JVSPATIAL_CORS_ORIGINS=*` example replaced with the actual default localhost whitelist, plus a note that wildcards trigger a startup WARNING. (Audit §7.5.)
- `JsonDB._list_collection_json_files` drops the dead `not p.name.endswith('.jvtmp')` filter; tmp files are named `<id>.json.<pid>.<hex>.jvtmp` and never match the `*.json` glob. (Audit §5.16.)

### Deprecated

- `jvspatial.core.utils.generate_id_async` — deprecated alias for `generate_id`. ID generation is pure computation (SPEC §3.2); the async signature was a vestige. Removal target updated to 0.2.0 in the 0.1.0 release. (Audit §3.11.)

### Removed

- `jvspatial.db.transaction.JSONTransaction` — unused dead code superseded by `JsonDBTransaction`. (Audit §5.14.)

## [0.0.7] - 2026-05-08

### Security

- **BREAKING**: JWT secret must be set explicitly when authentication is enabled. The server now fails fast with a clear error if `JVSPATIAL_JWT_SECRET_KEY` is not set or uses a placeholder value. Set via environment or `Server(auth=dict(jwt_secret="..."))`.
- Add security headers middleware (X-Content-Type-Options, X-Frame-Options, X-XSS-Protection) applied to all responses by default. Configurable via `Server(security=dict(security_headers_enabled=True))`.
- AuthConfig `jwt_secret` default changed from `"your-secret-key"` to empty string; explicit setting required when auth is enabled.
- Remove duplicate `/auth/register` from auth exempt paths.
- Add weekly `pip-audit` workflow (`.github/workflows/security.yml`).

### Added

- **IO durability:** `JsonDB` writes now go through an atomic `temp + fsync + rename + fsync(dir)` helper (`jvspatial/db/_atomic.py`); a process crash, kernel panic, or power loss can never leave a partial record on disk. Orphan `*.jvtmp` files left by prior crashed processes are reaped on startup (skipped under serverless mode).
- **Per-path locking:** `JsonDB` uses a bounded-LRU `PathLockManager` (`jvspatial/db/_path_locks.py`) so concurrent writes to different files run in parallel while same-file writes serialize. Cross-thread safe.
- **Atomic version metadata** in `LocalFileInterface.create_version()` and `save_file()` via the same helper.
- **Native `Database.count()`** with filter pushdown across all backends. SQLite gains a Mongo→SQL query translator (`jvspatial/db/_sqlite_translate.py`) that pushes `$eq`/`$ne`/`$gt`/`$gte`/`$lt`/`$lte`/`$in`/`$nin`/`$exists`, top-level AND, and `$and`/`$or` (recursive) into `WHERE … json_extract()` clauses with `LIMIT`/`ORDER BY` pushdown. MongoDB gains native `count_documents`/`estimated_document_count`. DynamoDB gains `Select="COUNT"`. JsonDB gains a dirent-only fast path for empty queries.
- **Bulk APIs:** `Database.find_many(ids)` and `Database.bulk_save(records)` with native overrides on every backend (Mongo `$in` + `bulk_write`, SQLite single-transaction `IN`/`executemany`, DynamoDB `BatchGetItem`/`BatchWriteItem`, JsonDB parallel reads/writes).
- **Capability flags:** `Database.supports_transactions` (False default; True on MongoDB) so callers can branch without sniffing adapter classes.
- **Read-through cache wrapper:** opt-in via `create_database(cache_get_size=N, cache_get_ttl=S)`. LRU + TTL, invalidates on save/delete, refreshes on `bulk_save`/`find_one_and_update`, skipped under serverless.
- **Observability layer:** opt-in via `create_database(observe=True, slow_query_ms=N, metrics=...)`. Emits a structured log line per DB op (`backend`/`op`/`collection`/`duration_ms`/`success`/`result_count`) with WARNING-elevation at the slow-query threshold, plus four metrics (`jvspatial.db.op.duration_seconds`, `.count`, `.slow_count`, `.result_count`).
- **`MetricsRecorder` Protocol** with `NullMetricsRecorder` default. Optional **OpenTelemetry adapter** under `pip install jvspatial[otel]` (`jvspatial/observability/otel.py`).
- **Shared retry helper** (`jvspatial/utils/retry.py`): async `retry_async()` and `@retry()` decorator with exponential backoff + full jitter, configurable retryable predicate, optional `on_retry` hook. Used by MongoDB connection-error recovery, DynamoDB throttle errors, S3 SlowDown/5xx errors.
- **S3 multipart uploads** at ≥ 8 MiB (configurable via constructor or `JVSPATIAL_S3_MULTIPART_THRESHOLD` env). Uses boto3's `TransferManager` for splitting, parallel parts, and resume-on-failure.
- **DynamoDB throttle retry:** `save`/`get`/`delete` auto-retry on `ProvisionedThroughputExceededException`, `ThrottlingException`, `RequestLimitExceeded`, `TooManyRequestsException`, `TransactionConflictException`.
- **DeferredSave auto-flush:** new `max_pending_saves` class attr (default `None`/disabled) bounds in-memory dirty state for callers who forget to flush.
- **`@experimental` and `@deprecated` decorators** (`jvspatial/utils/{stability,deprecation}.py`) with once-per-process warnings, async support, serverless suppression. `JsonDBTransaction(best_effort=True)` is now wired to emit the experimental warning.
- **PEP 561 typing:** `jvspatial/py.typed` marker shipped via `pyproject.toml` package data so mypy/pyright treat jvspatial as typed.
- **Benchmark suite:** `tests/benchmarks/` with 13 benches across JsonDB / SQLite / DeferredSave guarding the new IO wins. New `.github/workflows/benchmarks.yml` posts a regression-comparison comment on every PR (vs. the latest `bench-baseline` artifact published from `main`).
- **Community-readiness scaffolding:** `CONTRIBUTING.md` (root), `CODE_OF_CONDUCT.md` (Contributor Covenant 2.1 by reference), `RELEASING.md` aligned with the `version.py`-driven publish workflow.
- **Stability contract:** `docs/md/stability.md` declaring public/internal/experimental tiers and the deprecation policy.
- **Observability + benchmarks docs:** `docs/md/observability.md`, `docs/md/benchmarks.md`.
- **Dependabot:** `.github/dependabot.yml` for `pip` and `github-actions` ecosystems, weekly with grouped minor/patch bumps.
- `Database.drop_deprecated_indexes()` optional hook (default no-op) for named-index cleanup; MongoDB implementation drops listed names. Documented in [Custom Database guide](docs/md/custom-database-guide.md) and [optimization](docs/md/optimization.md#declarative-database-indexing) (index creation timing, partial indexes, MongoDB conflict handling).
- `SecurityConfig` with `security_headers_enabled` option.
- [Production Deployment Guide](docs/md/production-deployment.md) with security checklist.

### Changed

- **BREAKING (limited):** `JsonDBTransaction(db).save/get/delete/find()` now raises `NotImplementedError` by default instead of silently no-op'ing. Pass `best_effort=True` to opt into the buffered-commit semantics, or check `Database.supports_transactions` and fall back to non-transactional writes. Audited known adopters — none use this surface, so no coordinated change required.
- **`QueryEngine` optimization cache** is now bounded by an LRU (default 1024 entries, configurable via `QueryEngine(cache_size=...)`). Was unbounded.
- **MongoDB retries** now go through the shared retry helper (`utils/retry.py`); behavior preserved (one retry on connection-error with reset).
- CI coverage gate raised from 55 → 60% to reflect the new tested code.
- Security headers are applied automatically (enabled by default).
- `pyproject.toml` adds `[otel]` extra and a `benchmark` pytest marker; default `pytest` invocation now skips `tests/benchmarks/` (run with `pytest tests/benchmarks --benchmark-only`).

## [0.0.5] - Previous

See git history for changes before this release.
