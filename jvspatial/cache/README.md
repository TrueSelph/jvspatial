# jvspatial/cache

Cache backends: memory, Redis, layered. Plus a factory and the abstract base.

> **Read first**: [SPEC §13](../../SPEC.md), [docs/md/caching.md](../../docs/md/caching.md)

---

## Purpose

`cache/` provides pluggable cache backends. GraphContext uses this package to cache entities. Applications can also use the backends directly. The database read-through wrapper in `jvspatial/db/` maintains its own process-local record cache.

## Layout

```
cache/
├── base.py        # CacheBackend ABC
├── factory.py     # create_cache, create_default_cache
├── memory.py      # MemoryCache (LRU)
├── redis.py       # RedisCache (optional)
└── layered.py     # LayeredCache (memory L1 + redis L2)
```

## Public API (from `jvspatial.cache`)

| Name | What it does |
|---|---|
| `CacheBackend` | ABC for cache backends |
| `create_cache(backend, **kwargs)` | Factory entry point |
| `create_default_cache()` | Env-driven default |
| `MemoryCache` | Per-process LRU |
| `RedisCache` | Shared cross-process cache (requires `redis-py`) |
| `LayeredCache` | Memory L1 + Redis L2, promotes hot keys to L1 |

## Invariants

- Memory and layered L1 entries are process-local. Another worker can retain a cached value after a Redis update.
- The DB read-through wrapper stores individual reads locally. Successful writes through that wrapper refresh or invalidate entries. Completing a transaction through the wrapper expires cached reads. Independent adapters can leave them stale.
- The DB wrapper defaults to a 60-second TTL and bypasses cached reads in serverless mode and on PostgreSQL. Entity caches have separate expiry and lifecycle rules. See [caching](../../docs/md/caching.md).

## Modification patterns

- **Adding a backend**: implement `CacheBackend`. Register in `create_cache` factory. Decide eviction semantics up front.
- **Changing invalidation rules**: edit `jvspatial/db/_cache.py` (internal). Add tests that cover save / delete / bulk_save / find_one_and_update.
- **Tuning the read-through wrapper**: pass `cache_get_size=`, `cache_get_ttl=` to `create_database`. Do not import `CachingDatabase` directly.

## Related docs

- [docs/md/caching.md](../../docs/md/caching.md)
- [docs/md/optimization.md](../../docs/md/optimization.md)

## Stability

`CacheBackend`, `create_cache`, `MemoryCache` are stable. `RedisCache` and `LayeredCache` are stable when their optional dependency is installed. Internal wrappers (`jvspatial/db/_cache.py`) are not part of the public surface.
