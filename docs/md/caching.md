# Caching

jvspatial has two independent record caches. Select the cache according to the API you call.

| Read path | Default | Cache scope |
| --- | --- | --- |
| Entity methods such as `Book.get(id)` | `GraphContext` creates a memory cache with a capacity of 1,000 entries. | The context caches entity instances by ID. A request identity map can also reuse an instance within a request. |
| Database methods such as `db.get(collection, id)` | The database read-through cache is off. | Setting `cache_get_size` to a positive integer enables a process-local LRU keyed by collection and ID. It caches individual hits and misses, including those seen by `find_many`. |

## Configuring the entity cache

Pass a backend when constructing the context. Entity methods use the context bound to the current task.

```python
from jvspatial import create_cache, create_database
from jvspatial.core import GraphContext, scoped_default_context

db = create_database("json", base_path="./catalog-data")
ctx = GraphContext(database=db, cache_backend=create_cache("memory", cache_size=128))

with scoped_default_context(ctx):
    book = await Book.get(book_id)  # Book is an application-defined entity.
```

For a context with zero process-cache capacity, pass `create_cache("memory", cache_size=0)`. The request identity map has its own lifecycle. A context constructed without a backend calls `create_default_cache()` and honors the cache environment settings below.

## Cache backends

- **Memory** holds Python values in the current process. A positive `ttl` on an entry expires it on subsequent access. Entries without a TTL live until eviction, deletion or clear.
- **Redis** supports shared JSON-serializable values. Install the `cache` extra. GraphContext stores portable persistence records and hydrates each hit into the reading context. Redis statistics expose only the scheme, host and port. Redis configuration and compatibility settings are covered in [security operational notes](security-operational-notes.md).
- **Layered** checks local memory before Redis and promotes Redis hits into memory. Other processes can retain their own L1 copies after a Redis update. Local writes use the explicit or default Redis TTL. Promotion uses the remaining whole seconds observed with the Redis value. Values with less than one second or without a known expiry are served directly.

```python
from jvspatial import create_cache

cache = create_cache("redis", redis_url=redis_url)
try:
    await cache.set("catalog:summary", {"books": 12}, ttl=60)
    summary = await cache.get("catalog:summary")
finally:
    await cache.close()
```

`jvspatial.cache.create_default_cache()` explicitly selects a backend using `JVSPATIAL_CACHE_BACKEND` and `JVSPATIAL_CACHE_SIZE`. With the default memory selection, setting `JVSPATIAL_REDIS_URL` selects layered caching. A zero size disables local memory storage. `JVSPATIAL_L1_CACHE_SIZE` overrides the general capacity for layered caches.

Entity cache entries for JSON and file-backed SQLite use the absolute path resolved by the adapter as their store identity. MongoDB entries on plain connection URLs use the connection URL and database name. MongoDB URLs containing credentials or connection options use a private namespace per context. MongoDB application reads with per-request grants still require an authorization check on each retrieved record. Use distinct Redis prefixes (`prefix` or `l2_prefix`) or separate Redis deployments when unrelated applications have matching store identifiers, such as local files at the same path on different hosts. Other adapters use a context-private namespace.

## Database read-through cache

```python
db = create_database("json", base_path="./catalog-data", cache_get_size=512, cache_get_ttl=30)
```

The TTL is measured in seconds and defaults to 60. Zero selects LRU-only retention. Database cache hits return detached records. A transaction completed through the caching adapter expires its entries, including cached misses. Independent writers can still leave a stale entry until expiry or invalidation. PostgreSQL entity, request and database reads always reach the adapter so its current policy applies. See [multi-tenant RLS](multi-tenant-rls.md).

## Serverless deployments

The database wrapper bypasses its read-through cache when serverless mode is active. The entity cache follows the lifetime of its context and can survive warm invocations in a reused process. See [serverless mode](serverless-mode.md).
