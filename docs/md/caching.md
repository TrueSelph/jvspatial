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

For a context with zero process-cache capacity, pass `create_cache("memory", cache_size=0)`. The request identity map has its own lifecycle. A bare `GraphContext()` calls `create_cache()` with the memory defaults.

## Cache backends

- **Memory** holds Python values in the current process. A positive `ttl` on an entry expires it on subsequent access. Entries without a TTL live until eviction, deletion or clear.
- **Redis** supports shared JSON-serializable values. Install the `cache` extra. The default JSON serializer cannot encode a live Pydantic entity instance. Use Redis directly for serializable application data. Redis configuration and compatibility settings are covered in [security operational notes](security-operational-notes.md).
- **Layered** checks local memory before Redis and promotes Redis hits into memory. Other processes can retain their own L1 copies after a Redis update. Promotion currently loses the remaining Redis TTL. Use direct Redis reads where shared expiry or invalidation matters.

```python
from jvspatial import create_cache

cache = create_cache("redis", redis_url=redis_url)
try:
    await cache.set("catalog:summary", {"books": 12}, ttl=60)
    summary = await cache.get("catalog:summary")
finally:
    await cache.close()
```

`jvspatial.cache.create_default_cache()` explicitly selects a backend using `JVSPATIAL_CACHE_BACKEND` and `JVSPATIAL_CACHE_SIZE`. With the default memory selection, setting `JVSPATIAL_REDIS_URL` selects layered caching. The factory maps a zero size from the environment back to 1,000. Use the explicit memory constructor above to disable storage.

## Database read-through cache

```python
db = create_database("json", base_path="./catalog-data", cache_get_size=512, cache_get_ttl=30)
```

The TTL is measured in seconds and defaults to 60. Zero selects LRU-only retention. Writes made by other adapters, processes or raw transactions can leave a cached record stale. A database cache hit skips the underlying read, including PostgreSQL row-level security. For tenant-authorized reads, use the uncached path described in [multi-tenant RLS](multi-tenant-rls.md).

## Serverless deployments

The database wrapper bypasses its read-through cache when serverless mode is active. The entity cache follows the lifetime of its context and can survive warm invocations in a reused process. See [serverless mode](serverless-mode.md).
