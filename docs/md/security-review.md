# jvspatial — Security Code Review

## 2026-12-10 review remediation

- PostgreSQL reads bypass the entity, request-identity and database record caches. Every lookup reaches the adapter so policy and role changes take effect. See [multi-tenant RLS](multi-tenant-rls.md).
- OAuth refresh grants must persist a unique successor for the predecessor before returning a token response. Revocation seals the same slot. Tests cover concurrent consumption, interrupted rotation and credentials persisted before the change. See [refresh storage](../../jvspatial/api/auth/oauth/refresh_store.py).
- Multipart file handlers enforce the configured byte limit during reads. The storage factory applies the same limit to providers. Redis diagnostics omit credentials, paths and query parameters. See [file storage](file-storage-usage.md) and [caching](caching.md).
- The graph viewer lockfile was refreshed. The dependency workflow now audits the UI dependency tree on UI changes and on the existing weekly schedule, and builds the embedded viewer. See the [security workflow](../../.github/workflows/security.yml).

## 2026-11-06 transaction ordering primitives

Record locks retain the held connection's RLS/tenant scope, parameterize IDs and
never update the locked document. Logical locks bind namespace/key values and
freeze schema/tenant at transaction opening; collisions add contention only.
Shared peers coexist while exclusive participants wait through completion.
Unsupported adapters refuse. These are coordination primitives, not authority:
hosts must prove writer participation, current access and consistent lock order.
Regression coverage exercises actual PostgreSQL shared/exclusive ordering,
missing records, closed handles, bound SQL and unsupported adapters.

## 2026-11-05 content-free performance observations

Authentication timing wraps the existing authentication method without changing
method order, constant-time comparisons, token validation or RBAC. It records no
headers, request objects, tokens or exception content. Observed database spans
also suppress exception messages/events; generic error type/status and numeric
I/O counters remain. Asyncpg query callbacks never read SQL text/arguments and
are removed before pool release, including cancellation. The application owns
SDK/exporter configuration. Authentication and database privacy/cancellation
regressions exercise these boundaries; no credential policy changes.

## 2026-10-11 stalled-worktree integration review

Generic `application/octet-stream` results from libmagic remain authoritative:
filename extensions and upload hints cannot override them. The proposed unknown
binary fallback was not incorporated. Complete PNG fixtures and deterministic
unknown binary fixtures exercise real content detection; tests also drive
content-result precedence explicitly. CI installs libmagic/python-magic and
asserts the content detector is active before running the suite. The existing
optional-dependency fallback remains unchanged and is separately exercised by
explicit tests; an extension-only fallback is not equivalent security evidence.

Single-field descending indexes retain safe path validation, bounded PostgreSQL
names and nullable JSONB sort companions. Rebuilds create the replacement before
swapping the canonical index; unique enforcement remains present throughout.
Transaction-scoped advisory locks serialize same-name DDL across workers and
roll back a failed repair. A live concurrent migration test checks both cold
workers complete and the repaired index still rejects duplicate values.
Local node `$exists` tests preserve the existing null-as-absent contract rather
than importing the incompatible presence-semantics proposal. No authentication,
secret comparison, upload policy or walker protection defaults are changed.

## 2026-10-11 rich graph context review

Detail profiles are host declarations, never grants. Effective fields intersect
scope, request, profile and current record policy before extraction. Same-record
provenance copies only already selected, authorized, untruncated auxiliary values;
unavailable bindings expose a generic unresolved status, not hidden paths.
Relation selectors likewise inspect only captured authorized facts, require an
exact edge discriminator, and preserve regex timeouts. Missing or clipped inputs
cannot resolve a declaration, including predicates on absence. Only definitions
referenced by emitted edges reach the payload; overlapping rules remain ambiguous.

Configuration and selectors are detached and revalidated before the first await.
Field/type/rule counts, declaration bytes, detail caps and the final canonical
byte cap bound new metadata. Byte pruning removes dangling endpoints, paths and
relation definitions. Format 1 golden captures remain unchanged. The rich
regressions in `tests/core/test_graph_projection_context.py` cover revocation,
field denial, schema separation, policy failures, cancellation, wrappers and
four live backends. Model trials, prompt policy, source verification and physical
scan limits remain host responsibilities; no auth or secret defaults change.

## I/O and query hardening — 2026-10-10

Residual SQL pushdown retains the complete predicate for verification and never
extracts pieces of OR/NOT expressions. Scan-budget exhaustion raises; it does
not silently return a partial result. In-memory regex continues through
QueryEngine's bounded matcher. Native PostgreSQL reads and grouped counts use
the tenant-scoped connection accessor. SQL index paths remain validated and
raw predicates remain rejected. Tests: `test_bounded_query_execution.py`,
`test_cursor_pagination.py`, PostgreSQL integration/RLS and query parity tests.

Local streaming offloads the existing confined-path resolver and retains it;
JSON reads/writes retain existing confinement, path locks and atomic durability.
Stream cancellation waits for the active worker read before closing its handle.
Cache writes promote only confirmed outcomes; ambiguous partial outcomes are
invalidated. Tests: streaming backpressure/cancellation, I/O audit regressions,
transaction identity/cache, atomic writes and storage-path security regressions.
No authentication, secret-comparison or walker-protection defaults are changed.


**Date:** 2026-05-02
**Reviewer:** Claude Code (primary) + Explore agent (parallel scan)
**Branch:** `dev`
**Scope:** Full codebase — `jvspatial/` package, authentication, storage, API middleware, database backends, webhooks, scheduler, serverless
**Prior reviews:** 2026-05-01 (13 findings, all remediated) → 2026-05-02 reassessment (7 findings, all remediated)

## 2026-10-10 graph projection boundary review

The new read-only projection API requires explicit trusted host scope and field
allowlists. Batch access decisions apply before node expansion and edge exposure;
missing grants deny access, and request predicates cannot probe fields denied by
the scope or per-record policy. Closed edge endpoints prevent inaccessible nodes
from becoming hidden path bridges. Fresh projection-node batches bypass stale
record caches, and later expansion requires current authorization again.

Candidate, queue, depth, nested-value, canonical-byte, and cooperative time limits
protect extraction; native paging limits transferred records without claiming
bounded physical database scans or raw-record size. Text encodes data as JSON,
and Mermaid uses generated IDs and escaped labels. Hosts must keep stored content
in a model data context. Candidate diagnostics remain host-only because they can
reveal inaccessible cardinalities. Stop status and timing can still reflect work
on denied candidates; hosts control their exposure. Captures are best-effort data representations,
not permission caches, atomic revisions, or model-generated conclusions.

Regression evidence is in `tests/core/test_graph_projection.py`, including the
dummy graph's private supplier/region, denied predicate fields, scope crossings,
cache freshness, policy failures, revocation between captures, byte/work limits,
and renderer escaping. No auth or secret-comparison defaults are changed.

## 2026-09-27 combined gap and security review

The consumer release pass found two cross-backend consistency defects: PostgreSQL `$exists: false` excluded explicit JSON `null`, and a graph transaction left pre-commit entities in the parent cache. The query translator now matches in-memory null semantics; the transaction isolates its identity map and evicts touched parent entries after its outcome. Index setup is cached per database instance so a second store cannot silently miss a unique index. PostgreSQL integration and transaction cache regressions cover these paths in `tests/db/test_postgres_integration.py` and `tests/core/test_graph_transaction.py`.

The full framework suite also exposed an `aiosqlite` worker thread left alive after file-backed SQLite rebinding across event loops. Rebinding now closes the prior connection, and `tests/db/test_sqlite_cross_loop_audit.py` verifies the old thread stops.

The pre-merge consumer assessment also identified plaintext OAuth RSA private keys in the persisted `OAuthSigningKey` row. The keystore now encrypts new keys when `JVSPATIAL_OAUTH_KEY_ENCRYPTION_KEY` is configured, rewraps existing plaintext rows on first load, and fails closed for a missing or incorrect key on encrypted rows. Tests cover encryption, migration, and wrong-key failure in `tests/api/auth/oauth/test_oauth_keys.py`. Production hosts must provide and safeguard the key; managed KMS/HSM custody and routine rotation remain operational work.

The September review found 37 additional items. The May conclusion below describes the May review only. The numbered entries here correspond to the combined backlog; the code and regression tests in this PR are the remediation evidence.

The pre-merge 0.1.0 review also found a short catastrophic-backtracking `$regex` pattern, a name-based FastAPI authentication bypass, and an idempotency path that had no durable claim and could silently fall back to memory. The fixes and regressions are in `jvspatial/db/query.py`, `jvspatial/api/components/endpoint_auth_resolver.py`, `jvspatial/api/integrations/webhooks/{utils,middleware,models}.py`, and `tests/security/test_combined_review_regressions.py`. Operational handling of uncertain webhook outcomes is described in [security-operational-notes.md](security-operational-notes.md).

| # | Remediation | Evidence |
|---|---|---|
| 1 | User lookup errors reject JWTs | `jvspatial/api/auth/service.py:1031`; `tests/security/test_combined_review_regressions.py` |
| 2 | Current user roles and permissions replace JWT claims; role updates revoke tokens | `jvspatial/api/auth/service.py:1083`, `jvspatial/api/auth/service.py:1530` |
| 3 | Revocation writes the active session store and surfaces write errors | `jvspatial/api/auth/service.py:1220`, `jvspatial/api/auth/service.py:1270`; `jvspatial/api/auth/_session_store.py:82` |
| 4 | Logout deactivates the refresh token bound to the access JTI | `jvspatial/api/auth/service.py:974` |
| 5 | Password reset marks the token used before the password write and distinguishes later revocation failure | `jvspatial/api/auth/service.py:1425` |
| 6 | Config lookup errors deny requests; admin-only routes retain required roles even without metadata | `jvspatial/api/components/auth_middleware.py:153`; `jvspatial/api/components/endpoint_auth_resolver.py:356` |
| 7 | Signed GET webhooks require HMAC; webhook decorator defaults to POST | `jvspatial/api/integrations/webhooks/middleware.py:348`; `jvspatial/api/decorators/route.py:169` |
| 8 | Local version IDs and paths are confined to the root | `jvspatial/storage/interfaces/local.py:192` |
| 9 | JsonDB collection and record paths are confined to `base_path` | `jvspatial/db/jsondb.py:138` |
| 10 | API-key allowlists match exact paths or complete wildcard segments | `jvspatial/api/components/auth_middleware.py:468` |
| 11 | Public registration always assigns the default role | `jvspatial/api/auth/service.py:775` |
| 12 | Handled 500 responses use generic details | `jvspatial/api/components/error_handler.py:616`; `graph_visualization.py`; `storage/service.py` |
| 13 | Proxy manager calls are awaited and URLs use returned codes | `jvspatial/api/integrations/storage/service.py:110` |
| 14 | Node and edge filters use `_entity_name()` | `jvspatial/core/entities/node_query.py:50` |
| 15 | Cascade deletion raises on edge or child failure | `jvspatial/core/entities/node.py:1527` |
| 16 | Traversal errors raise after reporting | `jvspatial/core/entities/walker.py:900` |
| 17 | Blacklist lookup fails closed by default | `jvspatial/api/auth/service.py:144` |
| 18 | File reads are private by default with auth enabled | `jvspatial/api/integrations/storage/service.py:311` |
| 19 | Auth entry points have per-IP rate limits; account-state errors are generic | `jvspatial/api/server_configurator.py:95`; `auth_configurator.py` |
| 20 | Cached webhook API keys are checked for active state and expiry | `jvspatial/api/integrations/webhooks/webhook_auth.py:186` |
| 21 | Deferred invoke requires a secret on loopback unless explicitly exempted for LWA | `jvspatial/api/deferred_invoke_route.py:58` |
| 22 | Refresh-token hashing follows the strict hashing default | `jvspatial/api/auth/service.py:339` |
| 23 | SQL index paths are validated; raw `where=` is rejected | `jvspatial/db/sqlite.py:343`; `postgres.py:1421` |
| 24 | Production docs are unpublished by default | `jvspatial/api/components/app_builder.py:61` |
| 25 | New passwords require at least 12 characters | `jvspatial/api/auth/models.py:20`; `service.py` |
| 26 | Webhook handlers and idempotency storage complete within the request | `jvspatial/api/integrations/webhooks/middleware.py:215` |
| 27 | DynamoDB bulk writes raise on unprocessed items | `jvspatial/db/dynamodb.py:838` |
| 28 | Atomic increment validates fields before writing and returns false for missing fields | `jvspatial/core/context.py:1114` |
| 29 | Root lock is created per event loop | `jvspatial/core/entities/root.py:19` |
| 30 | Exported `retry` awaits and retries coroutines | `jvspatial/utils/decorators.py:150` |
| 31 | Admin bootstrap aborts on unreadable user rows | `jvspatial/api/auth/service.py:847` |
| 32 | Webhook idempotency database errors return 503 | `jvspatial/api/integrations/webhooks/utils.py:392` |
| 33 | Trail append tasks are retained and failures logged; async traversal awaits append | `jvspatial/core/entities/walker_components/walker_trail.py:70`; `walker.py` |
| 34 | Scheduler coroutines run on the server event loop | `jvspatial/api/integrations/scheduler/scheduler.py:608` |
| 35 | Regex patterns and values are bounded before evaluation | `jvspatial/db/query.py:512` |
| 36 | Underscore attributes must be declared on the class hierarchy; declared private helpers can be replaced | `jvspatial/core/entities/object.py:157` |
| 37 | Incorrect DeferredSaveMixin MRO raises at class creation | `jvspatial/core/mixins/deferred_save.py:157` |

Security-sensitive changes to auth and secrets are entries 1–7, 10–11, 17, 19–22, 25, and 31–32. Each has a code location above. Deployment decisions for shared revocation storage, session and rate-limit stores, schema migrations, and database transactions remain in `ROADMAP.md` §2.

---

## Executive Summary

At the close of the May 2026 review, all 20 findings across two cycles (13 from 2026-05-01, 7 from 2026-05-02 reassessment) had been implemented and verified. The September 2026 combined review above identified additional findings and records their remediation.

The codebase is in production-ready security condition with mature, defense-in-depth design across authentication, storage, webhooks, walker protection, and configuration validation.

---

## Remediated Findings (2026-05-02 Reassessment — All Fixed)

### N1. ✅ FIXED — Deferred invoke endpoint uses non-constant-time secret comparison

**File:** `jvspatial/api/deferred_invoke_route.py`

Replaced `==` comparison with `hmac.compare_digest()`:

```python
return hmac.compare_digest(hdr, secret) or hmac.compare_digest(bearer, secret)
```

### N2. ✅ FIXED — TokenCleanupService unconditionally ignores caller-provided context

**File:** `jvspatial/api/auth/cleanup.py`

Constructor now honors the caller-passed `context` when not `None`. Falls back to prime database only when no context is provided.

### N3. ✅ FIXED — X-Forwarded-Proto header trusted for webhook HTTPS enforcement

**File:** `jvspatial/api/integrations/webhooks/webhook_auth.py`

Added `trust_x_forwarded_proto` config gate (default `False`) per webhook endpoint. Forwarded headers are only honored when explicitly enabled behind a trusted reverse proxy.

### N4. ✅ FIXED — SHA-256 used as password hashing fallback when bcrypt is unavailable

**File:** `jvspatial/api/auth/service.py`

Changed `JVSPATIAL_AUTH_STRICT_HASHING` default from `False` to `True` in both `_hash_password` and `_hash_refresh_token`. Installations without bcrypt now raise `RuntimeError` by default instead of silently degrading to SHA-256.

### N5. ✅ FIXED — Legacy password hash verification uses non-constant-time comparison

**File:** `jvspatial/api/auth/service.py`

Replaced `==` with `hmac.compare_digest(password_hash_check, stored_hash)` in the legacy SHA-256 password verification path.

### N6. ✅ FIXED — Heuristic endpoint auth resolution via substring matching on dependency names

**File:** `jvspatial/api/components/endpoint_auth_resolver.py`

Tightened heuristic detection from generic substring `"auth"` to specific known security class/function names: `httpbearer`, `httpbasic`, `httpdigest`, `oauth2passwordbearer`, `apikey`, `security`, `bearer`.

### N7. ✅ FIXED — Walker `neighbors()` returns unbounded results

**File:** `jvspatial/core/entities/node.py`

Added default `limit=1000` to `neighbors()`. Explicit `limit=None` required for unbounded queries, with a warning log when unbounded queries execute.

---

## Verified Remediations (2026-05-01 — All Confirmed Fixed)

| # | Original Finding | Verification |
|---|-----------------|-------------|
| 1 | Auth bypass via `request.state.user` without `test_mode` guard | `auth_middleware.py:99-109` — `test_mode` guard present; non-test-mode pre-set user triggers warning + re-auth |
| 2 | JWT token blacklist fail-open on database errors | `service.py` — `blacklist_fail_closed` param + `JVSPATIAL_AUTH_BLACKLIST_FAIL_CLOSED` env var; both blacklist methods respect the flag |
| 3 | O(n) refresh token validation | `models.py` — `RefreshToken.token_lookup` field; `service.py` — O(1) query by `token_lookup` + `is_active` |
| 4 | O(n) password reset token validation | `models.py` — `PasswordResetToken.token_lookup` field; `service.py` — O(1) query by `token_lookup` + `used_at` |
| 5 | UserResponse constructed from JWT on DB error | `service.py:validate_token` — `got_db_error` only set for `DatabaseError` instances; generic exceptions excluded |
| 6 | CORS wildcards `["*"]` for methods and headers | `config_groups.py:76-81` — explicit method and header lists |
| 7 | No Content-Security-Policy header | `manager.py:45-47` — `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'` |
| 8 | Missing Strict-Transport-Security header | `config_groups.py:56-59` + `manager.py` — `hsts_enabled` flag with conditional header |
| 9 | No CSRF protection documentation | `enhanced.py` — CSRF warning in `SessionManager` docstring |
| 10 | API key SHA-256 rationale undocumented | `api_key_service.py:35-57` — detailed design rationale in `_hash_key()` docstring |
| 11 | No password complexity guidance | `models.py` — `UserCreate` docstring notes application-layer responsibility |
| 12 | ReDoS in route path matching | `rate_limit.py:135-137` — 1024-char path length guard |
| 13 | Deprecated X-XSS-Protection header | Replaced with `Content-Security-Policy` header |

---

## Recurring Architectural Observations (Documented, Not Vulnerabilities)

These patterns appear across the codebase and are worth noting for operators:

| Pattern | Files Affected | Impact |
|---------|---------------|--------|
| Process-local in-memory state | `rate_limit_backend.py`, `webhook_auth.py` (API key cache), `enhanced.py` (RateLimiter, BruteForceProtection, SessionManager) | Counters/caches are per-worker; limits multiply by worker count. Redis backends available for rate limiting; others are documented. |
| CORS default origins are dev values | `config_groups.py:66-74` | Harmless in server deployments (no browser runs on the server) but would benefit from a production config warning. |
| `RateLimitConfig` name collision | `config_groups.py:238` (Pydantic) vs `rate_limit.py:21` (dataclass) | Developer ergonomics; not a runtime issue. |

---

## What's Done Well

1. **Password storage:** bcrypt with configurable rounds (12 default, 10 serverless), argon2 alternative, transparent hash migration on login. Strict hashing enforced by default.

2. **API key security:** SHA-256 hashed with O(1) lookup, constant-time comparison via `hmac.compare_digest`, plaintext shown only once, IP allowlisting and endpoint restrictions. Design rationale documented.

3. **Token lookup architecture:** Two-tier approach — deterministic SHA-256 `token_lookup` for O(1) DB queries, bcrypt `token_hash` for verification. Applied to refresh tokens, password reset tokens, and API keys.

4. **Path traversal prevention** (`path_sanitizer.py`): Five-stage validation — 11 dangerous regex patterns, normalization with re-check, hidden file blocking (with allowlist), symlink resolution, base directory confinement.

5. **File upload validation** (`validator.py`): Content-based MIME detection via `python-magic`, ~25 allowed MIME types, 14 blocked types, 19 blocked extensions. Internal markers bypass safely via metadata validation.

6. **Security headers:** `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Content-Security-Policy: default-src 'self'; frame-ancestors 'none'`, optional `Strict-Transport-Security`.

7. **Walker protection:** Step limits (10,000), per-node visit limits (100), execution timeouts (300s), O(1) violation checks. Configurable with enabled/disabled toggle. Default limit on `neighbors()`.

8. **Email enumeration prevention:** Password reset always returns `True`.

9. **No dangerous Python functions:** Zero `exec`, `eval`, `os.system`, `subprocess`, `__import__`.

10. **Config validation:** Refuses to start with insecure JWT secrets, missing S3 credentials, missing EventBridge IAM ARNs, missing Redis URL.

11. **Token lifecycle:** Blacklisting on logout, refresh token rotation, `revoke_all_user_tokens` on password change, scheduled cleanup (with context-aware scoping).

12. **Webhook security:** API key auth (header/query/path), HTTPS enforcement for query params (with configurable forwarded-proto trust), HMAC signature verification with `hmac.compare_digest`, idempotency deduplication, payload size limits, validation timeout with 503 fallback.

13. **Serverless hardening:** Reduced bcrypt rounds (10), `/tmp` path resolution, scheduler disabled with warnings.

14. **Rate limiting:** Pluggable backend (Memory + Redis implementations), per-endpoint config, auth-aware client identification, proper 429 responses with rate limit headers. 1024-char path length guard.

15. **RBAC:** Clean role→permission resolution with wildcard support, union of role-derived + direct permissions, admin-only enforcement on `/status`, `/logs`, and `/graph` subtrees.

16. **Constant-time operations:** All secret/key/token/hash comparisons use `hmac.compare_digest()` — deferred invoke secret, API key verification, legacy password hash verification, webhook HMAC signatures.

---

## Architecture Notes

### Middleware stack order
```
SecurityHeaders → CORS → Webhook → RateLimit → Auth → Endpoint
```

### Token hashing design
| Token Type | DB Lookup (O(1)) | Verification |
|-----------|-----------------|-------------|
| API Key | `key_hash` (SHA-256) | `hmac.compare_digest` |
| Refresh Token | `token_lookup` (SHA-256) | bcrypt via `token_hash` |
| Password Reset | `token_lookup` (SHA-256) | bcrypt via `token_hash` |
| Password (user) | N/A (lookup by email) | bcrypt / argon2 / SHA-256 legacy |

---

## Configuration Options (added during remediation)

| Setting | Default | Description |
|---------|---------|-------------|
| `JVSPATIAL_AUTH_BLACKLIST_FAIL_CLOSED` | `false` | Treat DB errors as "token is blacklisted" |
| `JVSPATIAL_AUTH_STRICT_HASHING` | `true` | Raise error if bcrypt/argon2 unavailable |
| `SecurityConfig.hsts_enabled` | `false` | Add `Strict-Transport-Security` header |
| `AuthenticationService(blacklist_fail_closed=)` | `None` (env) | Programmatic override for blacklist fail mode |
| Webhook `trust_x_forwarded_proto` | `false` | Honor X-Forwarded-Proto for HTTPS enforcement |

---

## Review Methodology

Two independent review passes were conducted:

**Pass 1 — Manual line-by-line review** of all files in:
- Authentication (`service.py`, `enhanced.py`, `api_key_service.py`, `rbac.py`, `models.py`, `config.py`, `cleanup.py`)
- Auth middleware (`auth_middleware.py`, `endpoint_auth_resolver.py`, `path_matcher.py`)
- API security (`rate_limit.py`, `rate_limit_backend.py`, `manager.py`, `config_groups.py`)
- Storage security (`path_sanitizer.py`, `validator.py`, `internal_markers.py`)
- Webhook security (`webhook_auth.py`, `middleware.py`, `models.py`, `utils.py`)
- Core entities (`protection.py`, `node.py`)

**Pass 2 — Automated agent scan** of the full `jvspatial/` package, covering all of the above plus scheduler (`scheduler.py`, `models.py`, `decorators.py`), serverless (`serverless.py`, `deferred_invoke.py`, `lwa.py`), database backends, deploy scripts, and additional utilities.

All findings were cross-referenced between passes and verified against current code state. Both remediation cycles were validated against the full test suite (100% passing).

---

## Conclusion

All 20 issues in the May 2026 review were remediated at that time. See the September 2026 combined review above for later findings and fixes. Deployment readiness still depends on the operator's shared-store and infrastructure choices documented in `ROADMAP.md` §2.

### Numeric ordering compiler coverage

`Database.can_pushdown_numeric_sort` is a pure predicate/compiler check. It
executes no query, changes no SQL behavior, and certifies neither stored value
types nor application authority. The default refuses and wrappers delegate
without caching. Hosts must retain current audience and homogeneous numeric/null
proofs; unsupported predicates or ordering cannot become a partial native LIMIT.

### Managed catalog and authentication tracing follow-up

Managed index verification validates the schema and configurable catalog table
with the adapter's identifier allowlist before SQL interpolation. Catalog rows
are trusted host maintenance receipts, not tenant inputs; runtime needs read
access only. Authentication exceptions now set ERROR span status and exception
type without status descriptions, exception messages, stack events or credentials.
Regression tests cover unsafe identifiers and content-free error spans.
