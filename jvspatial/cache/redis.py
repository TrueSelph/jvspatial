"""Redis cache backend implementation with built-in connection pooling and invalidation strategies.

This module provides a Redis-backed cache for distributed deployments,
enabling shared caching across multiple application instances with
integrated connection pooling and cache invalidation strategies.
"""

import json
import logging
import pickle
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from jvspatial.env import env, parse_bool

from .base import CacheBackend, CacheStats

logger = logging.getLogger(__name__)

# Prefix for JSON-encoded values (avoids ambiguous decode with legacy pickle blobs).
_JSON_VALUE_PREFIX = b"JVJSON1"


def _redis_serialization_mode() -> str:
    """Return ``json`` (default) or ``pickle`` from ``JVSPATIAL_REDIS_SERIALIZATION``."""
    raw = env("JVSPATIAL_REDIS_SERIALIZATION", default="json")
    if raw is None:
        return "json"
    s = str(raw).strip().lower()
    return "pickle" if s == "pickle" else "json"


class RedisCache(CacheBackend):
    """Redis-backed cache implementation with built-in connection pooling and invalidation strategies.

    Features:
    - Distributed cache shared across instances
    - Built-in connection pooling for optimal performance
    - Persistence across restarts
    - Automatic TTL expiration
    - Built-in cache invalidation strategies
    - Pub/sub support for cache invalidation

    Best for:
    - Multi-instance deployments
    - Kubernetes/container environments
    - Microservices architecture
    - L2 cache in layered configurations

    Serialization:
    - Default ``JVSPATIAL_REDIS_SERIALIZATION=json`` uses JSON (safe for untrusted Redis).
      Only JSON-serializable values are supported for new writes. Non-JSON blobs are
      treated as a cache miss -- the library never unpickles untrusted bytes in this mode.
    - Legacy pickle-only entries are NOT readable in ``json`` mode unless legacy reads are
      explicitly enabled via ``allow_legacy_pickle=True`` /
      ``JVSPATIAL_REDIS_ALLOW_LEGACY_PICKLE=true`` (only do this when the Redis keyspace is
      fully trusted -- ``pickle.loads`` on attacker-controlled bytes is remote code execution).
    - Set ``JVSPATIAL_REDIS_SERIALIZATION=pickle`` for prior behavior (not recommended if Redis
      may be written to by untrusted parties).
    """

    stores_entity_records = True

    def __init__(
        self,
        redis_url: Optional[str] = None,
        ttl: Optional[int] = None,
        prefix: str = "jvspatial:",
        serialization: Optional[str] = None,
        allow_legacy_pickle: Optional[bool] = None,
        **redis_kwargs,
    ):
        """Initialize Redis cache.

        Args:
            redis_url: Redis connection URL (uses JVSPATIAL_REDIS_URL env if not provided)
            ttl: Default TTL in seconds (uses JVSPATIAL_REDIS_TTL env if not provided)
            prefix: Key prefix for namespacing (default: "jvspatial:")
            serialization: ``json`` or ``pickle``; overrides env when set
            allow_legacy_pickle: when ``True``, unprefixed (legacy pickle) blobs are
                unpickled in ``json`` mode. Defaults to env
                ``JVSPATIAL_REDIS_ALLOW_LEGACY_PICKLE`` else ``False``. Only enable for a
                fully trusted Redis -- ``pickle.loads`` on untrusted bytes is RCE.
            **redis_kwargs: Additional arguments passed to Redis client
        """
        try:
            import redis.asyncio  # type: ignore[import-not-found, import-untyped]  # noqa: F401
        except ImportError:
            raise ImportError(
                "Redis support requires 'redis' package. "
                "Install with: pip install redis[hiredis]"
            )

        self.redis_url = (
            redis_url or env("JVSPATIAL_REDIS_URL") or "redis://localhost:6379"
        )

        self.default_ttl = (
            ttl
            if ttl is not None
            else (env("JVSPATIAL_REDIS_TTL", default=3600, parse=int) or 3600)
        )
        self.prefix = prefix
        self._stats = CacheStats()
        self._client = None
        self._redis_kwargs = redis_kwargs
        if serialization is not None:
            s = str(serialization).strip().lower()
            self._serialization = "pickle" if s == "pickle" else "json"
        else:
            self._serialization = _redis_serialization_mode()
        if allow_legacy_pickle is not None:
            self._allow_legacy_pickle = bool(allow_legacy_pickle)
        else:
            self._allow_legacy_pickle = bool(
                env(
                    "JVSPATIAL_REDIS_ALLOW_LEGACY_PICKLE",
                    default=False,
                    parse=parse_bool,
                )
            )

    async def _get_client(self):
        """Get or create Redis client."""
        if self._client is None:
            import redis.asyncio  # type: ignore[import-not-found, import-untyped]

            self._client = redis.asyncio.from_url(
                self.redis_url,
                encoding="utf-8",
                decode_responses=False,  # We handle serialization ourselves
                **self._redis_kwargs,
            )
        return self._client

    def _make_key(self, key: str) -> str:
        """Create prefixed cache key.

        Args:
            key: Original cache key

        Returns:
            Prefixed key for Redis
        """
        return f"{self.prefix}{key}"

    def _serialize(self, value: Any) -> bytes:
        if self._serialization == "pickle":
            return pickle.dumps(value)
        payload = json.dumps(value, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
        return _JSON_VALUE_PREFIX + payload

    def _deserialize(self, data: bytes) -> Any:
        # Explicit pickle mode: caller opted into pickle for the whole keyspace.
        if self._serialization == "pickle":
            return pickle.loads(data)  # nosec B301 -- opt-in, trusted-keyspace mode
        # JSON mode (default, safe-for-untrusted): only decode our own prefixed blobs.
        if data.startswith(_JSON_VALUE_PREFIX):
            return json.loads(data[len(_JSON_VALUE_PREFIX) :].decode("utf-8"))
        # Unprefixed blob in JSON mode == legacy pickle entry (or attacker-controlled
        # bytes). Refuse to unpickle unless the operator explicitly opted into legacy
        # reads on a trusted keyspace. The raise is caught by get() and recorded as a
        # cache miss, so the value is simply recomputed.
        if self._allow_legacy_pickle:
            logger.warning(
                "Unpickling a legacy (unprefixed) Redis blob; "
                "JVSPATIAL_REDIS_ALLOW_LEGACY_PICKLE is enabled."
            )
            return pickle.loads(data)  # nosec B301 -- explicit legacy opt-in
        raise ValueError(
            "Refusing to unpickle a non-JSON Redis value in json serialization mode "
            "(treated as a cache miss). Set allow_legacy_pickle=True / "
            "JVSPATIAL_REDIS_ALLOW_LEGACY_PICKLE=true only for a fully trusted keyspace."
        )

    async def invalidate_by_pattern(self, pattern: str) -> int:
        """Invalidate keys matching pattern.

        Args:
            pattern: Pattern to match keys against (supports wildcards)

        Returns:
            Number of keys deleted
        """
        try:
            client = await self._get_client()

            redis_pattern = self._make_key(pattern)
            deleted_count = 0
            batch: List[bytes] = []
            batch_size = 500

            async for key in client.scan_iter(match=redis_pattern, count=500):
                batch.append(key)
                if len(batch) >= batch_size:
                    deleted_count += int(await client.unlink(*batch))
                    batch.clear()

            if batch:
                deleted_count += int(await client.unlink(*batch))

            self._stats.invalidations += deleted_count
            return deleted_count

        except Exception as e:
            self._stats.errors += 1
            raise RuntimeError(f"Failed to invalidate by pattern {pattern}: {e}")

    async def invalidate_by_tags(self, tags: List[str]) -> int:
        """Invalidate keys with specific tags.

        Args:
            tags: List of tags to match against

        Returns:
            Number of keys deleted
        """
        try:
            client = await self._get_client()

            keys_to_delete = set()

            for tag in tags:
                # Get all keys for this tag
                tag_key = self._make_key(f"tag:{tag}")
                tagged_keys = await client.smembers(tag_key)

                for key in tagged_keys:
                    keys_to_delete.add(key)

            if keys_to_delete:
                # Delete all tagged keys
                key_list = list(keys_to_delete)
                deleted_count = 0
                for i in range(0, len(key_list), 500):
                    chunk = key_list[i : i + 500]
                    deleted_count += int(await client.unlink(*chunk))
                self._stats.invalidations += deleted_count

                # Clean up tag sets
                for tag in tags:
                    tag_key = self._make_key(f"tag:{tag}")
                    await client.delete(tag_key)

                return deleted_count

            return 0

        except Exception as e:
            self._stats.errors += 1
            raise RuntimeError(f"Failed to invalidate by tags {tags}: {e}")

    async def set_with_tags(
        self, key: str, value: Any, tags: List[str], ttl: Optional[int] = None
    ) -> None:
        """Store a value in the cache with tags for invalidation.

        Args:
            key: Cache key
            value: Value to cache
            tags: List of tags for invalidation
            ttl: Time-to-live in seconds (None for no expiration)
        """
        try:
            client = await self._get_client()
            redis_key = self._make_key(key)

            serialized_value = self._serialize(value)

            # Set the value
            if ttl is None:
                ttl = self.default_ttl

            await client.setex(redis_key, ttl, serialized_value)

            # Add tags
            for tag in tags:
                tag_key = self._make_key(f"tag:{tag}")
                await client.sadd(tag_key, redis_key)
                await client.expire(tag_key, ttl)  # Tag set expires with the key

            self._stats.sets += 1

        except Exception as e:
            self._stats.errors += 1
            raise RuntimeError(f"Failed to set {key} with tags {tags}: {e}")

    async def get(self, key: str) -> Optional[Any]:
        """Retrieve value from Redis cache.

        Args:
            key: Cache key

        Returns:
            Cached value if found, None otherwise
        """
        try:
            client = await self._get_client()
            redis_key = self._make_key(key)
            data = await client.get(redis_key)

            if data:
                await self._stats.record_hit()
                return self._deserialize(data)

            await self._stats.record_miss()
            return None
        except Exception as e:
            logger.warning("Redis get error for key %s: %s", key, e, exc_info=True)
            await self._stats.record_miss()
            return None

    async def _get_for_promotion(self, key: str):
        """Read a snapshot of the value and its safe remaining whole seconds."""
        try:
            client = await self._get_client()
            redis_key = self._make_key(key)
            pipe = client.pipeline(transaction=True)
            pipe.get(redis_key)
            pipe.pttl(redis_key)
            started = time.monotonic()
            data, ttl_ms = await pipe.execute()
            if data is not None:
                value = self._deserialize(data)
                await self._stats.record_hit()
                remaining = int(ttl_ms / 1000 - (time.monotonic() - started))
                return value, max(0, remaining)
        except Exception:
            logger.warning("Redis read for promotion failed", exc_info=True)
        await self._stats.record_miss()
        return None, 0

    async def set(self, key: str, value: Any, ttl: Optional[int] = None) -> None:
        """Store value in Redis cache.

        Args:
            key: Cache key
            value: Value to cache
            ttl: Time-to-live in seconds (uses default if not provided)
        """
        try:
            client = await self._get_client()
            redis_key = self._make_key(key)
            data = self._serialize(value)

            ttl_seconds = ttl or self.default_ttl
            await client.setex(redis_key, ttl_seconds, data)
            await self._stats.record_set()
        except Exception as e:
            logger.warning("Redis set error for key %s: %s", key, e, exc_info=True)

    async def delete(self, key: str) -> None:
        """Delete value from Redis cache.

        Args:
            key: Cache key to delete
        """
        try:
            client = await self._get_client()
            redis_key = self._make_key(key)
            await client.delete(redis_key)
            await self._stats.record_delete()
        except Exception as e:
            logger.warning("Redis delete error for key %s: %s", key, e, exc_info=True)

    async def clear(self) -> None:
        """Clear all entries with this cache's prefix."""
        try:
            client = await self._get_client()
            pattern = f"{self.prefix}*"
            batch: List[bytes] = []
            batch_size = 500

            async for key in client.scan_iter(match=pattern, count=500):
                batch.append(key)
                if len(batch) >= batch_size:
                    await client.unlink(*batch)
                    batch.clear()

            if batch:
                await client.unlink(*batch)

            self._stats.reset()
        except Exception as e:
            logger.warning("Redis clear error: %s", e, exc_info=True)

    async def exists(self, key: str) -> bool:
        """Check if key exists in Redis cache.

        Args:
            key: Cache key to check

        Returns:
            True if key exists, False otherwise
        """
        try:
            client = await self._get_client()
            redis_key = self._make_key(key)
            return bool(await client.exists(redis_key))
        except Exception as e:
            logger.warning("Redis exists error for key %s: %s", key, e, exc_info=True)
            return False

    def get_stats(self) -> Dict[str, Any]:
        """Get cache statistics.

        Returns:
            Dictionary with cache statistics
        """
        stats = self._stats.to_dict()
        stats["backend"] = "redis"
        # A URL may contain credentials, certificate paths and query secrets.
        try:
            endpoint = urlsplit(self.redis_url)
            host = endpoint.hostname or ""
            if ":" in host:
                host = f"[{host}]"
            port = f":{endpoint.port}" if endpoint.port is not None else ""
            stats["redis_url"] = f"{endpoint.scheme}://{host}{port}"
        except ValueError:
            stats["redis_url"] = None
        stats["prefix"] = self.prefix
        stats["serialization"] = self._serialization
        return stats

    async def close(self) -> None:
        """Close Redis connection and cleanup resources."""
        if self._client:
            close = getattr(self._client, "aclose", self._client.close)
            await close()
            self._client = None

    async def ping(self) -> bool:
        """Check Redis connection health.

        Returns:
            True if Redis is accessible, False otherwise
        """
        try:
            client = await self._get_client()
            await client.ping()
            return True
        except Exception:
            return False

    async def invalidate_pattern(self, pattern: str) -> int:
        """Invalidate all keys matching a pattern.

        Args:
            pattern: Redis pattern (e.g., "user:*", "node:123:*")

        Returns:
            Number of keys deleted
        """
        try:
            client = await self._get_client()
            full_pattern = f"{self.prefix}{pattern}"
            deleted = 0
            batch: List[bytes] = []
            batch_size = 500

            async for key in client.scan_iter(match=full_pattern, count=500):
                batch.append(key)
                if len(batch) >= batch_size:
                    deleted += int(await client.unlink(*batch))
                    batch.clear()

            if batch:
                deleted += int(await client.unlink(*batch))

            return deleted
        except Exception as e:
            logger.warning(
                "Redis invalidate_pattern error for %s: %s", pattern, e, exc_info=True
            )
            return 0
