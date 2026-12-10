"""Tests for the read-through cache wrapper, CachingDatabase."""

import asyncio
import tempfile
import time
from typing import Iterator
from unittest.mock import patch

import pytest

from jvspatial.db._cache import CachingDatabase
from jvspatial.db.factory import create_database
from jvspatial.db.jsondb import JsonDB


@pytest.fixture
def jsondb() -> Iterator[JsonDB]:
    with tempfile.TemporaryDirectory() as tmp:
        yield JsonDB(base_path=tmp)


# ----- basic correctness ---------------------------------------------


class TestPositiveCache:
    async def test_get_caches_first_call(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8, ttl_seconds=60)
        await jsondb.save("node", {"id": "x", "v": 1})

        first = await cached.get("node", "x")
        second = await cached.get("node", "x")

        assert first == second == {"id": "x", "v": 1}
        stats = cached.cache_stats()
        assert stats["misses"] == 1
        assert stats["hits"] == 1

    async def test_returned_dict_is_a_copy(self, jsondb):
        """Mutating a returned dict must not poison the cache."""
        cached = CachingDatabase(jsondb, max_entries=8)
        await jsondb.save("node", {"id": "x", "v": 1})
        first = await cached.get("node", "x")
        first["v"] = 9999
        second = await cached.get("node", "x")
        assert second["v"] == 1


class TestNegativeCache:
    async def test_missing_id_negative_cached(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8, ttl_seconds=60)
        # Two consecutive misses -> only one underlying call.
        with patch.object(jsondb, "get", wraps=jsondb.get) as wrapped:
            assert await cached.get("node", "ghost") is None
            assert await cached.get("node", "ghost") is None
        assert wrapped.call_count == 1
        stats = cached.cache_stats()
        assert stats["misses"] == 1
        assert stats["hits"] == 1


# ----- invalidation ---------------------------------------------------


class TestInvalidation:
    async def test_save_refreshes_cached_entry(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8)
        await cached.save("node", {"id": "x", "v": 1})
        # Update via cached path -- cache should now reflect the new state.
        await cached.save("node", {"id": "x", "v": 2})
        result = await cached.get("node", "x")
        assert result["v"] == 2
        # Second get is a hit.
        await cached.get("node", "x")
        assert cached.cache_stats()["hits"] >= 1

    async def test_delete_invalidates(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8)
        await jsondb.save("node", {"id": "x", "v": 1})
        await cached.get("node", "x")  # populate cache
        await cached.delete("node", "x")
        # Next get must hit the backend, not the stale cache.
        result = await cached.get("node", "x")
        assert result is None
        # Stats record the invalidation.
        assert cached.cache_stats()["invalidations"] == 1

    async def test_find_one_and_delete_invalidates(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8)
        # Save with both id + _id so the {"_id": "x"} query matches under
        # JsonDB (which doesn't auto-mirror id<->_id at find time).
        await jsondb.save("node", {"id": "x", "_id": "x", "v": 1})
        await cached.get("node", "x")  # populate
        deleted = await cached.find_one_and_delete("node", {"_id": "x"})
        assert deleted is not None
        assert await cached.get("node", "x") is None

    async def test_find_one_and_update_refreshes(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8)
        await jsondb.save("node", {"id": "x", "v": 1, "_id": "x"})
        await cached.get("node", "x")  # populate
        updated = await cached.find_one_and_update(
            "node", {"_id": "x"}, {"$set": {"v": 99}}
        )
        assert updated["v"] == 99
        # Reads come from the freshly-cached value.
        result = await cached.get("node", "x")
        assert result["v"] == 99


# ----- TTL ------------------------------------------------------------


class TestTTL:
    async def test_ttl_expiry_forces_refresh(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8, ttl_seconds=0.05)
        await jsondb.save("node", {"id": "x", "v": 1})
        await cached.get("node", "x")  # cache populated

        # Mutate the underlying record OUT OF BAND so the cached value
        # is now stale. This is exactly the case TTL is meant to catch.
        await jsondb.save("node", {"id": "x", "v": 2})

        # Within TTL: still see stale cached value.
        result = await cached.get("node", "x")
        assert result["v"] == 1

        # After TTL: re-fetch sees the fresh value.
        await asyncio.sleep(0.08)
        result = await cached.get("node", "x")
        assert result["v"] == 2


# ----- LRU bound ------------------------------------------------------


class TestLRUBound:
    async def test_evicts_oldest_when_at_capacity(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=3, ttl_seconds=60)
        for i in range(5):
            await jsondb.save("node", {"id": f"r{i}", "v": i})
            await cached.get("node", f"r{i}")
        # Cache holds at most 3 entries.
        assert cached.cache_stats()["size"] == 3
        assert cached.cache_stats()["evictions"] == 2


# ----- Disabled / serverless -----------------------------------------


class TestDisabled:
    async def test_max_entries_zero_disables_caching(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=0)
        await jsondb.save("node", {"id": "x", "v": 1})
        # Two reads -> two underlying calls, no caching.
        with patch.object(jsondb, "get", wraps=jsondb.get) as wrapped:
            await cached.get("node", "x")
            await cached.get("node", "x")
        assert wrapped.call_count == 2

    async def test_serverless_mode_disables_caching(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8)
        await jsondb.save("node", {"id": "x", "v": 1})
        with patch("jvspatial.db._cache.is_serverless_mode", return_value=True):
            with patch.object(jsondb, "get", wraps=jsondb.get) as wrapped:
                await cached.get("node", "x")
                await cached.get("node", "x")
            assert wrapped.call_count == 2


# ----- Wiring ---------------------------------------------------------


class TestFactoryWiring:
    async def test_create_database_wraps_when_cache_size_set(self, tmp_path):
        db = create_database(
            "json",
            base_path=str(tmp_path),
            cache_get_size=16,
            cache_get_ttl=30.0,
        )
        assert isinstance(db, CachingDatabase)
        assert db._max_entries == 16
        assert db._ttl == 30.0

    async def test_create_database_no_wrap_by_default(self, tmp_path):
        db = create_database("json", base_path=str(tmp_path))
        assert not isinstance(db, CachingDatabase)


# ----- Pass-through ---------------------------------------------------


class TestPassThrough:
    async def test_supports_transactions_mirrors_inner(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8)
        assert cached.supports_transactions == jsondb.supports_transactions

    async def test_attribute_access_falls_through(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8)
        # base_path is a JsonDB attribute, not on Database.
        assert cached.base_path == jsondb.base_path

    async def test_count_passes_through(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8)
        await jsondb.save("node", {"id": "a", "v": 1})
        await jsondb.save("node", {"id": "b", "v": 2})
        assert await cached.count("node") == 2
        assert await cached.count("node", {"v": 1}) == 1

    async def test_find_passes_through_uncached(self, jsondb):
        cached = CachingDatabase(jsondb, max_entries=8)
        await jsondb.save("node", {"id": "a", "v": 1})
        await jsondb.save("node", {"id": "b", "v": 2})
        results = await cached.find("node", {})
        assert len(results) == 2
        # Crucially, find() doesn't populate the cache.
        assert cached.cache_stats()["size"] == 0


async def test_nested_cache_records_are_detached(jsondb):
    db = CachingDatabase(jsondb)
    saved = await db.save("node", {"id": "x", "context": {"values": [1]}})
    saved["context"]["values"].append(2)
    batch = await db.find_many("node", ["x"])
    assert batch["x"]["context"]["values"] == [1]
    batch["x"]["context"]["values"].append(3)
    assert (await db.get("node", "x"))["context"]["values"] == [1]


@pytest.mark.parametrize("batch", [False, True])
async def test_read_started_before_save_does_not_replace_new_value(jsondb, batch):
    db = CachingDatabase(jsondb)
    await jsondb.save("node", {"id": "x", "version": 1})
    entered, resume = asyncio.Event(), asyncio.Event()
    method = "find_many" if batch else "get"
    fetch = getattr(jsondb, method)

    async def delayed(*args):
        result = await fetch(*args)
        entered.set()
        await resume.wait()
        return result

    with patch.object(jsondb, method, delayed):
        read = asyncio.create_task(getattr(db, method)("node", ["x"] if batch else "x"))
        await entered.wait()
        await db.save("node", {"id": "x", "version": 2})
        resume.set()
        await read
    assert (await db.get("node", "x"))["version"] == 2


async def test_transaction_completion_expires_hits_and_misses(jsondb):
    from unittest.mock import AsyncMock

    db = CachingDatabase(jsondb)
    handle = AsyncMock()
    with patch.object(
        jsondb, "begin_transaction", AsyncMock(return_value=handle), create=True
    ):
        txn = await db.begin_transaction()
        await db.save("node", {"id": "x", "version": 1})
        assert await db.get("node", "y") is None
        await jsondb.save("node", {"id": "x", "version": 2})
        await jsondb.save("node", {"id": "y"})
        await txn.commit()
    assert (await db.get("node", "x"))["version"] == 2
    assert await db.get("node", "y") == {"id": "y"}


@pytest.mark.parametrize("finish", ["commit_transaction", "rollback_transaction"])
async def test_ambiguous_adapter_completion_expires_cache(jsondb, finish):
    from unittest.mock import AsyncMock

    db = CachingDatabase(jsondb)
    await db.save("object", {"id": "x", "value": 1})
    handle = object()
    with (
        patch.object(
            jsondb, "begin_transaction", AsyncMock(return_value=handle), create=True
        ),
        patch.object(
            jsondb,
            finish,
            AsyncMock(side_effect=RuntimeError("completion unknown")),
            create=True,
        ) as end,
    ):
        txn = await db.begin_transaction()
        await jsondb.save("object", {"id": "x", "value": 2})
        with pytest.raises(RuntimeError, match="completion unknown"):
            await getattr(db, finish)(txn)
        end.assert_awaited_once_with(handle)
    assert (await db.get("object", "x"))["value"] == 2
