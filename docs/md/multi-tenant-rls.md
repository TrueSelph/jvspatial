# Multi-tenant Row-Level Security (Postgres)

PostgreSQL enforces row-level security (RLS) on SQL executed by a role subject to the policy. The application authenticates the caller and chooses an authorized tenant. A response served from an application cache never reaches PostgreSQL.

## How it works

1. Each row carries a `tenant_id` column (auto-added by the table schema).
2. `enable_rls(collection)` installs an RLS policy:
   ```sql
   tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
   ```
3. Each request enters a `db.tenant(...)` async context, which opens a
   transaction and runs `SELECT set_config('app.tenant_id', '<tid>', true)`
   before any query.
4. Postgres applies the policy at the storage layer — queries see only rows
   matching the GUC. Inserts (via `WITH CHECK`) are likewise restricted.

## Adoption

```python
from jvspatial import create_database

db = create_database("postgres", dsn="postgresql://app:pw@host/dbname")

# Run with a provisioning role before serving requests.
await db.enable_rls("project")
```

Enable the policy on each physical collection containing tenant data. Entity models normally share collections such as `object`, `node` and `edge`. Reapplying `enable_rls` replaces its named policy. Managed mode requires a separate provisioning adapter.

## Per-request scoping

Wrap each request's database work in `db.tenant(...)`:

```python
async def list_projects(db, authorized_tenant_id):
    async with db.tenant(authorized_tenant_id):
        return await db.find("project", {})
```

Derive `authorized_tenant_id` from the authenticated caller's verified membership. PostgreSQL reads bypass the database read-through cache, GraphContext entity cache and request identity map, including inside graph transactions. Each lookup therefore uses the current connection, role and tenant policy. Application-managed result caches remain the host’s responsibility.

The tenant scope uses `contextvars`, so:

- Nested scopes shadow correctly:
  ```python
  async with db.tenant("acme"):           # outer
      async with db.tenant("admin-tool"): # inner — admin work on a different tenant
          await do_admin_work()
  ```
- Sibling async tasks have independent scopes:
  ```python
  await asyncio.gather(
      serve(request_a),  # may set tenant("acme")
      serve(request_b),  # may set tenant("beta")
  )  # no cross-contamination
  ```

## Critical: do NOT connect as a superuser

PostgreSQL **superusers and roles with `BYPASSRLS` bypass RLS entirely**, even
when `FORCE ROW LEVEL SECURITY` is set on the table. RLS is a no-op for those
roles by design.

For production:

```sql
CREATE ROLE app_user
    WITH LOGIN PASSWORD 'redacted'
    NOSUPERUSER NOBYPASSRLS;
GRANT USAGE ON SCHEMA public TO app_user;
GRANT ALL ON ALL TABLES IN SCHEMA public TO app_user;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO app_user;
```

Then point jvspatial at the unprivileged role:

```
postgresql://app_user:pw@host/dbname
```

The schema-bootstrap step (CREATE TABLE / CREATE INDEX / CREATE EXTENSION)
*can* run as a privileged role at deploy time; the **runtime app** must
authenticate as the unprivileged role.

Verify the privileges of the actual runtime role. The adapter accepts the credentials supplied by the host.

## `tenant_required=False` (single-tenant migration)

If you're migrating an existing single-tenant application incrementally, pass
`tenant_required=False`:

```python
await db.enable_rls("user", tenant_required=False)
```

The policy becomes:

```sql
tenant_id IS NULL
OR tenant_id = NULLIF(current_setting('app.tenant_id', true), '')
```

Rows with `tenant_id = NULL` form a "global" partition visible to every
session. Use this only during migration — flip back to `tenant_required=True`
once all rows are tenant-tagged.

## Insertion behavior

When a record omits `tenant_id`, inserts, updates and bulk saves use the
tenant setting on the connection that writes the row. A transaction handle
uses its opening tenant for its entire lifetime. For example,

```python
async with db.tenant("acme"):
    await db.save("project", {"id": "p.1", "context": {"name": "Project 1"}})
# Row stored with tenant_id='acme'.
```

If a caller does pass `tenant_id` explicitly, the `WITH CHECK` policy enforces
that it matches the active scope — saving a record with a different tenant_id
than the current scope raises a Postgres `new row violates row-level security
policy` error.

## Testing your tenant boundary

The integration tests provision a separate runtime role and exercise tenant visibility against PostgreSQL. See [the PostgreSQL integration tests](../../tests/db/test_postgres_integration.py).

## Performance

Each scoped connection checkout opens a transaction and sets the tenant before executing the operation. Measure this cost on representative queries with the runtime role and tenant policy active.

## When to use vs not

Use RLS for tenant isolation in multi-tenant SaaS — the safety guarantee is
strong and the overhead is small.

Don't use RLS for:

- **Authorization beyond tenant boundaries** (e.g. user-level ACL inside a
  tenant): use application-layer access checks. RLS is row-level, not action-
  level.
- **Fine-grained sharing** (record visible to multiple tenants): RLS expects
  a 1:N tenant-to-row relationship. Cross-tenant sharing belongs in
  application code.
- **Backends other than Postgres**: RLS is Postgres-only. The other jvspatial
  backends require application-layer tenant filtering.

## See also

- [postgres-guide.md](postgres-guide.md)
- [PostgreSQL RLS documentation](https://www.postgresql.org/docs/current/ddl-rowsecurity.html)
