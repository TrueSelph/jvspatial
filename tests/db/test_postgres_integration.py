"""Integration tests for the Postgres backend.

Requires a live PostgreSQL 14+ instance with the ``vector`` extension
available (PG 15+ recommended). The tests connect via
``JVSPATIAL_POSTGRES_TEST_DSN`` if set; otherwise default to a localhost
container that matches the dev setup
(``postgresql://jvspatial:jvspatial@localhost:5432/jvspatial``).

Each test class isolates itself in a fresh ``tests_<uuid>`` schema so
parallel runs don't collide and a single dropped schema cleans up
everything.

CI usage::

    docker run --rm -d --name pgvector-test -p 5432:5432 \\
        -e POSTGRES_PASSWORD=jvspatial \\
        -e POSTGRES_USER=jvspatial \\
        -e POSTGRES_DB=jvspatial \\
        pgvector/pgvector:pg16
    JVSPATIAL_POSTGRES_TEST_DSN=postgresql://... pytest tests/db/test_postgres_integration.py

Skip when no DSN is reachable so the suite remains runnable on developer
machines without Docker.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import TYPE_CHECKING, Any, AsyncIterator, Dict, Optional

import pytest

from jvspatial.core.entities import Edge, Node

try:
    import asyncpg
except ImportError:  # pragma: no cover - dependency gated below
    asyncpg = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from jvspatial.db.postgres import PostgresDB


pytestmark = pytest.mark.asyncio


# ---- DSN resolution --------------------------------------------------------


def _resolve_dsn() -> Optional[str]:
    """Pick the DSN: env override, otherwise the local dev container."""
    dsn = os.getenv("JVSPATIAL_POSTGRES_TEST_DSN")
    if dsn:
        return dsn
    return "postgresql://jvspatial:jvspatial@localhost:5432/jvspatial"


_DSN = _resolve_dsn()


# ---- isolated schema fixture ----------------------------------------------


@pytest.fixture
async def pg_db() -> AsyncIterator["PostgresDB"]:
    """Per-test PostgresDB scoped to a throwaway schema.

    Probes the DSN on every test (skips on failure) rather than relying
    on a session-scoped probe — pytest-asyncio's per-loop semantics make
    session-scoped async probes fragile.
    """
    if asyncpg is None or _DSN is None:
        pytest.skip("asyncpg not installed or no DSN")
    try:
        conn = await asyncio.wait_for(asyncpg.connect(dsn=_DSN), timeout=2.0)
    except Exception:
        pytest.skip(
            "Postgres not reachable. Start the dev container or set "
            "JVSPATIAL_POSTGRES_TEST_DSN."
        )

    from jvspatial.db.postgres import PostgresDB

    schema = f"jvs_test_{uuid.uuid4().hex[:12]}"
    try:
        await conn.execute(f'CREATE SCHEMA "{schema}"')
    finally:
        await conn.close()

    db = PostgresDB(dsn=_DSN, schema_name=schema)
    try:
        yield db
    finally:
        try:
            await db.close()
        except RuntimeError:
            # Event loop already closing — best effort.
            pass
        try:
            cleanup = await asyncpg.connect(dsn=_DSN)
            try:
                await cleanup.execute(f'DROP SCHEMA "{schema}" CASCADE')
            finally:
                await cleanup.close()
        except Exception:
            # Cleanup is best-effort; the schema is namespaced by uuid
            # so a leak just leaves a junk schema behind.
            pass


# ---- CRUD ------------------------------------------------------------------


class TestPostgresCRUD:
    async def test_save_then_get(self, pg_db: "PostgresDB") -> None:
        rec = {"id": "n.x.1", "entity": "x", "context": {"name": "alpha"}}
        await pg_db.save("node", rec)
        loaded = await pg_db.get("node", "n.x.1")
        assert loaded is not None
        assert loaded["context"]["name"] == "alpha"

    async def test_save_is_upsert(self, pg_db: "PostgresDB") -> None:
        rec: Dict[str, Any] = {"id": "n.x.upsert", "entity": "x", "context": {"v": 1}}
        await pg_db.save("node", rec)
        rec["context"]["v"] = 2
        await pg_db.save("node", rec)
        loaded = await pg_db.get("node", "n.x.upsert")
        assert loaded["context"]["v"] == 2

    async def test_insert_if_absent_creates_then_preserves(
        self, pg_db: "PostgresDB"
    ) -> None:
        from jvspatial.db.database import InsertIfAbsentResult

        first = {"id": "n.x.iia", "entity": "x", "context": {"v": 1}}
        r1 = await pg_db.insert_if_absent("node", first)
        assert isinstance(r1, InsertIfAbsentResult)
        assert r1.created is True
        assert r1.record["context"]["v"] == 1

        r2 = await pg_db.insert_if_absent(
            "node", {"id": "n.x.iia", "entity": "x", "context": {"v": 99}}
        )
        assert r2.created is False
        assert r2.record["context"]["v"] == 1
        loaded = await pg_db.get("node", "n.x.iia")
        assert loaded is not None
        assert loaded["context"]["v"] == 1

    async def test_insert_if_absent_concurrent_same_id(
        self, pg_db: "PostgresDB"
    ) -> None:
        rec_id = "n.x.iia.conc"
        results = await asyncio.gather(
            *[
                pg_db.insert_if_absent(
                    "node",
                    {"id": rec_id, "entity": "x", "context": {"n": i}},
                )
                for i in range(12)
            ]
        )
        assert sum(1 for r in results if r.created) == 1
        winner = next(r.record for r in results if r.created)
        for r in results:
            assert r.record == winner

    async def test_delete_removes(self, pg_db: "PostgresDB") -> None:
        await pg_db.save("node", {"id": "n.x.del", "entity": "x", "context": {}})
        await pg_db.delete("node", "n.x.del")
        assert await pg_db.get("node", "n.x.del") is None

    async def test_save_requires_id(self, pg_db: "PostgresDB") -> None:
        with pytest.raises(ValueError):
            await pg_db.save("node", {"entity": "x"})

    async def test_find_returns_matching(self, pg_db: "PostgresDB") -> None:
        for i in range(5):
            await pg_db.save(
                "node",
                {
                    "id": f"n.x.{i}",
                    "entity": "x",
                    "context": {"tag": "even" if i % 2 == 0 else "odd"},
                },
            )
        out = await pg_db.find("node", {"context.tag": "even"})
        ids = sorted(r["id"] for r in out)
        assert ids == ["n.x.0", "n.x.2", "n.x.4"]

    async def test_exists_treats_json_null_as_absent(self, pg_db: "PostgresDB") -> None:
        for suffix, context in (
            ("missing", {}),
            ("null", {"nested": {"value": None}}),
            ("set", {"nested": {"value": "present"}}),
        ):
            await pg_db.save(
                "node", {"id": f"n.x.{suffix}", "entity": "x", "context": context}
            )
        absent = await pg_db.find("node", {"context.nested.value": {"$exists": False}})
        present = await pg_db.find("node", {"context.nested.value": {"$exists": True}})
        assert {row["id"] for row in absent} == {"n.x.missing", "n.x.null"}
        assert {row["id"] for row in present} == {"n.x.set"}

    async def test_count_with_filter(self, pg_db: "PostgresDB") -> None:
        for i in range(10):
            await pg_db.save(
                "node",
                {"id": f"n.x.{i}", "entity": "x", "context": {"k": i}},
            )
        assert await pg_db.count("node") == 10
        assert await pg_db.count("node", {"context.k": {"$gte": 5}}) == 5

    async def test_find_many_bulk(self, pg_db: "PostgresDB") -> None:
        for i in range(3):
            await pg_db.save("node", {"id": f"n.x.{i}", "entity": "x", "context": {}})
        out = await pg_db.find_many("node", ["n.x.0", "n.x.2", "n.x.99"])
        assert set(out.keys()) == {"n.x.0", "n.x.2"}

    async def test_bulk_save_fast_path(self, pg_db: "PostgresDB") -> None:
        records = [
            {"id": f"n.b.{i}", "entity": "b", "context": {"i": i}} for i in range(50)
        ]
        result = await pg_db.bulk_save_detailed("node", records)
        assert result.attempted == 50
        assert result.saved == 50
        assert result.failed_ids == []
        assert await pg_db.count("node") == 50


# ---- Operator pushdown -----------------------------------------------------


class TestPostgresOperators:
    async def test_regex_native(self, pg_db: "PostgresDB") -> None:
        for n in ("alice", "bob", "carol", "alex"):
            await pg_db.save(
                "node",
                {"id": f"n.{n}", "entity": "u", "context": {"name": n}},
            )
        out = await pg_db.find("node", {"context.name": {"$regex": "^al"}})
        names = sorted(r["context"]["name"] for r in out)
        assert names == ["alex", "alice"]

    async def test_elem_match_native(self, pg_db: "PostgresDB") -> None:
        await pg_db.save(
            "node",
            {
                "id": "n.match",
                "entity": "n",
                "context": {
                    "entries": [
                        {"status": "open", "count": 3},
                        {"status": "open", "count": 12},
                        {"status": "closed", "count": 7},
                    ]
                },
            },
        )
        await pg_db.save(
            "node",
            {
                "id": "n.nomatch",
                "entity": "n",
                "context": {"entries": [{"status": "closed", "count": 99}]},
            },
        )
        out = await pg_db.find(
            "node",
            {
                "context.entries": {
                    "$elemMatch": {"status": "open", "count": {"$gt": 10}}
                }
            },
        )
        assert [r["id"] for r in out] == ["n.match"]

    async def test_size_native(self, pg_db: "PostgresDB") -> None:
        await pg_db.save(
            "node", {"id": "n.a", "entity": "n", "context": {"tags": ["x", "y"]}}
        )
        await pg_db.save(
            "node",
            {"id": "n.b", "entity": "n", "context": {"tags": ["x", "y", "z"]}},
        )
        out = await pg_db.find("node", {"context.tags": {"$size": 3}})
        assert [r["id"] for r in out] == ["n.b"]

    async def test_sort_pushdown(self, pg_db: "PostgresDB") -> None:
        for score in (5, 2, 8, 1, 7):
            await pg_db.save(
                "node",
                {"id": f"n.{score}", "entity": "n", "context": {"score": score}},
            )
        out = await pg_db.find("node", {}, sort=[("context.score", 1)])
        assert [r["id"] for r in out] == ["n.1", "n.2", "n.5", "n.7", "n.8"]

    async def test_untranslatable_sort_with_limit_returns_true_top_n(
        self, pg_db: "PostgresDB"
    ) -> None:
        """LIMIT must not be pushed when the sort falls back to memory.

        ``my-score`` has a hyphen, so ``translate_sort`` refuses it and the
        ordering happens in Python. Pushing the LIMIT would order an
        arbitrary N rows instead of the true top N.
        """
        for score in (5, 2, 8, 1, 7):
            await pg_db.save(
                "node",
                {
                    "id": f"n.{score}",
                    "entity": "n",
                    "context": {"my-score": score},
                },
            )
        out = await pg_db.find("node", {}, sort=[("context.my-score", -1)], limit=2)
        assert [r["id"] for r in out] == ["n.8", "n.7"]

    async def test_sort_places_missing_values_last(self, pg_db: "PostgresDB") -> None:
        """NULLS LAST in both directions — SPEC §4.1 find sort contract."""
        for score in (5, 2):
            await pg_db.save(
                "node",
                {"id": f"n.{score}", "entity": "n", "context": {"score": score}},
            )
        await pg_db.save("node", {"id": "n.hole", "entity": "n", "context": {}})

        asc = await pg_db.find("node", {}, sort=[("context.score", 1)])
        desc = await pg_db.find("node", {}, sort=[("context.score", -1)])
        assert asc[-1]["id"] == "n.hole"
        assert desc[-1]["id"] == "n.hole"


# ---- Atomic find_one_and_update --------------------------------------------


class TestPostgresAtomicOps:
    async def test_find_one_and_update_inc(self, pg_db: "PostgresDB") -> None:
        await pg_db.save(
            "node",
            {"id": "n.counter", "entity": "c", "context": {"hits": 0}},
        )
        result = await pg_db.find_one_and_update(
            "node",
            {"_id": "n.counter"},
            {"$inc": {"context.hits": 1}},
        )
        assert result is not None
        assert result["context"]["hits"] == 1
        loaded = await pg_db.get("node", "n.counter")
        assert loaded["context"]["hits"] == 1

    async def test_find_one_and_delete_returns_doc(self, pg_db: "PostgresDB") -> None:
        await pg_db.save("node", {"id": "n.gone", "entity": "x", "context": {"v": 42}})
        out = await pg_db.find_one_and_delete("node", {"_id": "n.gone"})
        assert out is not None
        assert out["context"]["v"] == 42
        assert await pg_db.get("node", "n.gone") is None

    async def test_find_one_and_update_upsert(self, pg_db: "PostgresDB") -> None:
        await pg_db.find_one_and_update(
            "node",
            {"_id": "n.upsert"},
            {"$set": {"context.created": True}},
            upsert=True,
        )
        loaded = await pg_db.get("node", "n.upsert")
        assert loaded is not None
        assert loaded["context"]["created"] is True


class TestPostgresTransactionAtomicOps:
    """CAS + insert_if_absent must share one public transaction handle."""

    async def test_transaction_query_methods_see_uncommitted_state(
        self, pg_db: "PostgresDB"
    ) -> None:
        await pg_db.save(
            "o",
            {"id": "o.QueryPage.a", "entity": "QueryPage", "context": {"n": 1}},
        )
        txn = await pg_db.begin_transaction()
        await txn.save(
            "o",
            {"id": "o.QueryPage.b", "entity": "QueryPage", "context": {"n": 2}},
        )
        try:
            assert await txn.find_one("o", {"id": "o.QueryPage.b"}) == {
                "id": "o.QueryPage.b",
                "entity": "QueryPage",
                "context": {"n": 2},
            }
            assert await txn.count("o", {"entity": "QueryPage"}) == 2
            assert await txn.find_ids(
                "o", {"entity": "QueryPage"}, sort=[("id", 1)], limit=1, offset=1
            ) == ["o.QueryPage.b"]
            assert await txn.find_many("o", ["o.QueryPage.b", "missing"]) == {
                "o.QueryPage.b": {
                    "id": "o.QueryPage.b",
                    "entity": "QueryPage",
                    "context": {"n": 2},
                }
            }
            assert await txn.delete("o", "o.QueryPage.a") is True
            assert await txn.count("o", {"entity": "QueryPage"}) == 1
        finally:
            await pg_db.rollback_transaction(txn)

        assert await pg_db.get("o", "o.QueryPage.b") is None
        assert await pg_db.get("o", "o.QueryPage.a") is not None

    async def test_transaction_bootstrap_is_connection_local_and_rollback_safe(
        self, pg_db: "PostgresDB"
    ) -> None:
        from jvspatial.db.postgres import PostgresDB

        db = PostgresDB(
            dsn=pg_db.dsn,
            schema_name=pg_db.schema_name,
            min_size=1,
            max_size=1,
        )
        try:
            txn = await db.begin_transaction()
            await asyncio.wait_for(
                txn.save(
                    "cold_collection",
                    {"id": "cold.1", "entity": "Cold", "context": {}},
                ),
                timeout=5,
            )
            await txn.rollback()
            assert "cold_collection" not in db._collections_bootstrapped
            assert (
                await asyncio.wait_for(db.find("cold_collection", {}), timeout=5) == []
            )
        finally:
            await db.close()

    async def test_transaction_find_one_and_update_inc(
        self, pg_db: "PostgresDB"
    ) -> None:
        """Lease-style CAS on the transaction handle persists after commit."""
        await pg_db.save(
            "o",
            {
                "id": "o.WorkItem.1",
                "entity": "WorkItem",
                "context": {"status": "queued", "lease_fence": 0},
            },
        )
        txn = await pg_db.begin_transaction()
        try:
            updated = await txn.find_one_and_update(
                "o",
                {
                    "id": "o.WorkItem.1",
                    "context.status": "queued",
                    "context.lease_fence": 0,
                },
                {
                    "$set": {
                        "context.status": "running",
                        "context.lease_fence": 1,
                        "context.lease_token": "tok-a",
                    }
                },
            )
            assert updated is not None
            assert updated["context"]["status"] == "running"
            assert updated["context"]["lease_fence"] == 1
            await pg_db.commit_transaction(txn)
        except Exception:
            await pg_db.rollback_transaction(txn)
            raise

        loaded = await pg_db.get("o", "o.WorkItem.1")
        assert loaded["context"]["status"] == "running"
        assert loaded["context"]["lease_token"] == "tok-a"

    async def test_transaction_cas_and_insert_commit_together(
        self, pg_db: "PostgresDB"
    ) -> None:
        """CAS + outbox insert commit as one unit."""
        await pg_db.save(
            "o",
            {
                "id": "o.WorkItem.2",
                "entity": "WorkItem",
                "context": {"status": "queued", "lease_fence": 0},
            },
        )
        txn = await pg_db.begin_transaction()
        try:
            updated = await txn.find_one_and_update(
                "o",
                {"id": "o.WorkItem.2", "context.status": "queued"},
                {"$set": {"context.status": "running", "context.lease_fence": 1}},
            )
            assert updated is not None
            outbox = await txn.insert_if_absent(
                "o",
                {
                    "id": "o.WorkOutbox.2",
                    "entity": "WorkOutboxEntry",
                    "context": {
                        "work_item_id": "o.WorkItem.2",
                        "topic": "work.transitioned",
                        "status": "pending",
                    },
                },
            )
            assert outbox.created is True
            await pg_db.commit_transaction(txn)
        except Exception:
            await pg_db.rollback_transaction(txn)
            raise

        assert (await pg_db.get("o", "o.WorkItem.2"))["context"]["status"] == "running"
        assert await pg_db.get("o", "o.WorkOutbox.2") is not None

    async def test_transaction_cas_and_insert_rollback_together(
        self, pg_db: "PostgresDB"
    ) -> None:
        """CAS + outbox insert roll back together."""
        await pg_db.save(
            "o",
            {
                "id": "o.WorkItem.3",
                "entity": "WorkItem",
                "context": {"status": "queued", "lease_fence": 0},
            },
        )
        txn = await pg_db.begin_transaction()
        updated = await txn.find_one_and_update(
            "o",
            {"id": "o.WorkItem.3", "context.status": "queued"},
            {"$set": {"context.status": "running", "context.lease_fence": 1}},
        )
        assert updated is not None
        outbox = await txn.insert_if_absent(
            "o",
            {
                "id": "o.WorkOutbox.3",
                "entity": "WorkOutboxEntry",
                "context": {"work_item_id": "o.WorkItem.3", "status": "pending"},
            },
        )
        assert outbox.created is True
        await pg_db.rollback_transaction(txn)

        loaded = await pg_db.get("o", "o.WorkItem.3")
        assert loaded["context"]["status"] == "queued"
        assert loaded["context"]["lease_fence"] == 0
        assert await pg_db.get("o", "o.WorkOutbox.3") is None

    async def test_transaction_stale_cas_returns_none(
        self, pg_db: "PostgresDB"
    ) -> None:
        """Mismatched fence must leave the row unchanged."""
        await pg_db.save(
            "o",
            {
                "id": "o.WorkItem.4",
                "entity": "WorkItem",
                "context": {"status": "running", "lease_fence": 2},
            },
        )
        txn = await pg_db.begin_transaction()
        try:
            updated = await txn.find_one_and_update(
                "o",
                {
                    "id": "o.WorkItem.4",
                    "context.status": "running",
                    "context.lease_fence": 1,
                },
                {"$set": {"context.status": "succeeded"}},
            )
            assert updated is None
            await pg_db.commit_transaction(txn)
        except Exception:
            await pg_db.rollback_transaction(txn)
            raise

        loaded = await pg_db.get("o", "o.WorkItem.4")
        assert loaded["context"]["status"] == "running"
        assert loaded["context"]["lease_fence"] == 2


# ---- Walker traversal via recursive CTE ------------------------------------


async def _seed_graph(pg_db: "PostgresDB") -> None:
    """Build a small test graph: A → B → C, A → D, D → E."""
    nodes = ["A", "B", "C", "D", "E"]
    for n in nodes:
        await pg_db.save("node", {"id": f"n.{n}", "entity": "n", "context": {}})
    edges = [
        ("ab", "n.A", "n.B"),
        ("bc", "n.B", "n.C"),
        ("ad", "n.A", "n.D"),
        ("de", "n.D", "n.E"),
    ]
    for eid, source, target in edges:
        await pg_db.save(
            "edge",
            {
                "id": f"e.{eid}",
                "entity": "e",
                "context": {},
                "source": source,
                "target": target,
            },
        )


class TestPostgresTraverse:
    async def test_traverse_one_hop_out(self, pg_db: "PostgresDB") -> None:
        await _seed_graph(pg_db)
        out = await pg_db.traverse("edge", "n.A", direction="out", max_depth=1)
        ids = sorted(row["node_id"] for row in out)
        assert ids == ["n.B", "n.D"]

    async def test_traverse_two_hops_out(self, pg_db: "PostgresDB") -> None:
        await _seed_graph(pg_db)
        out = await pg_db.traverse("edge", "n.A", direction="out", max_depth=2)
        ids = sorted(row["node_id"] for row in out)
        # B, C, D, E — all reachable within 2 hops.
        assert ids == ["n.B", "n.C", "n.D", "n.E"]

    async def test_traverse_in_direction(self, pg_db: "PostgresDB") -> None:
        await _seed_graph(pg_db)
        # C has only B as inbound; E has only D as inbound.
        out = await pg_db.traverse("edge", "n.E", direction="in", max_depth=2)
        ids = sorted(row["node_id"] for row in out)
        assert ids == ["n.A", "n.D"]

    async def test_traverse_depth_metadata(self, pg_db: "PostgresDB") -> None:
        await _seed_graph(pg_db)
        out = await pg_db.traverse("edge", "n.A", direction="out", max_depth=3)
        depths = {row["node_id"]: row["depth"] for row in out}
        assert depths["n.B"] == 1
        assert depths["n.D"] == 1
        assert depths["n.C"] == 2
        assert depths["n.E"] == 2


# ---- Multi-tenant RLS ------------------------------------------------------


@pytest.fixture
async def pg_db_rls() -> AsyncIterator["PostgresDB"]:
    """PostgresDB connected as a NON-superuser role.

    RLS is bypassed by superusers and roles with ``BYPASSRLS`` — the
    default test container connects as ``jvspatial`` which is a
    superuser. For RLS tests we create a dedicated unprivileged role,
    grant it access to the test schema, and connect the adapter as
    that role.

    Production deployments MUST follow the same pattern: do not run
    the jvspatial app as a Postgres superuser if you rely on RLS for
    tenant isolation. Document this in postgres-guide.md (C9).
    """
    if asyncpg is None or _DSN is None:
        pytest.skip("asyncpg not installed or no DSN")
    try:
        admin = await asyncio.wait_for(asyncpg.connect(dsn=_DSN), timeout=2.0)
    except Exception:
        pytest.skip("Postgres not reachable")

    from urllib.parse import urlparse, urlunparse

    from jvspatial.db.postgres import PostgresDB

    schema = f"jvs_rls_{uuid.uuid4().hex[:12]}"
    role = f"jvs_rls_role_{uuid.uuid4().hex[:8]}"
    role_pw = "test-rls-pw"
    try:
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        await admin.execute(
            f"CREATE ROLE \"{role}\" WITH LOGIN PASSWORD '{role_pw}' "
            f"NOSUPERUSER NOBYPASSRLS"
        )
        await admin.execute(f'GRANT USAGE, CREATE ON SCHEMA "{schema}" TO "{role}"')
        await admin.execute(f'GRANT ALL ON ALL TABLES IN SCHEMA "{schema}" TO "{role}"')
        await admin.execute(
            f'ALTER DEFAULT PRIVILEGES IN SCHEMA "{schema}" '
            f'GRANT ALL ON TABLES TO "{role}"'
        )
    finally:
        await admin.close()

    # Rewrite the DSN to authenticate as the new role.
    parsed = urlparse(_DSN)
    rls_dsn = urlunparse(
        parsed._replace(
            netloc=f"{role}:{role_pw}@{parsed.hostname}:{parsed.port or 5432}"
        )
    )

    db = PostgresDB(dsn=rls_dsn, schema_name=schema)
    try:
        yield db
    finally:
        try:
            await db.close()
        except RuntimeError:
            pass
        try:
            admin = await asyncpg.connect(dsn=_DSN)
            try:
                await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
                await admin.execute(f'DROP ROLE IF EXISTS "{role}"')
            finally:
                await admin.close()
        except Exception:
            pass


class TestPostgresRLS:
    async def test_rls_isolates_tenants(self, pg_db_rls: "PostgresDB") -> None:
        await pg_db_rls.enable_rls("node")

        async with pg_db_rls.tenant("acme"):
            await pg_db_rls.save(
                "node",
                {
                    "id": "n.acme.1",
                    "entity": "n",
                    "tenant_id": "acme",
                    "context": {"name": "acme-row"},
                },
            )

        async with pg_db_rls.tenant("beta"):
            await pg_db_rls.save(
                "node",
                {
                    "id": "n.beta.1",
                    "entity": "n",
                    "tenant_id": "beta",
                    "context": {"name": "beta-row"},
                },
            )

        async with pg_db_rls.tenant("acme"):
            rows = await pg_db_rls.find("node", {})
            ids = [r["id"] for r in rows]
            assert ids == ["n.acme.1"]
            assert await pg_db_rls.get("node", "n.beta.1") is None

        async with pg_db_rls.tenant("beta"):
            rows = await pg_db_rls.find("node", {})
            ids = [r["id"] for r in rows]
            assert ids == ["n.beta.1"]
            assert await pg_db_rls.get("node", "n.acme.1") is None

    async def test_no_tenant_scope_sees_nothing_when_required(
        self, pg_db_rls: "PostgresDB"
    ) -> None:
        await pg_db_rls.enable_rls("node")
        async with pg_db_rls.tenant("acme"):
            await pg_db_rls.save(
                "node",
                {
                    "id": "n.x",
                    "entity": "n",
                    "tenant_id": "acme",
                    "context": {},
                },
            )
        # Without ``tenant(...)`` the GUC is empty; required-mode rejects all.
        assert await pg_db_rls.find("node", {}) == []

    async def test_transaction_sets_and_enforces_tenant_scope(
        self, pg_db_rls: "PostgresDB"
    ) -> None:
        await pg_db_rls.enable_rls("node")
        async with pg_db_rls.tenant("acme"):
            txn = await pg_db_rls.begin_transaction()
            await txn.save(
                "node",
                {
                    "id": "n.txn.acme",
                    "entity": "Node",
                    "tenant_id": "acme",
                    "context": {"name": "acme"},
                },
            )
            await txn.commit()

        async with pg_db_rls.tenant("beta"):
            txn = await pg_db_rls.begin_transaction()
            try:
                assert await txn.get("node", "n.txn.acme") is None
                assert await txn.find("node", {}) == []
            finally:
                await txn.rollback()


# ---- pgvector + hybrid queries --------------------------------------------


class TestPostgresPgvector:
    async def test_enable_vector_column_idempotent(self, pg_db: "PostgresDB") -> None:
        await pg_db.enable_vector_column("doc", "embedding", dim=4)
        # Re-enabling must not raise.
        await pg_db.enable_vector_column("doc", "embedding", dim=4)

    async def test_vector_round_trip(self, pg_db: "PostgresDB") -> None:
        await pg_db.enable_vector_column("doc", "embedding", dim=4)
        await pg_db.save(
            "doc",
            {
                "id": "d.1",
                "entity": "doc",
                "context": {"title": "alpha"},
                "embedding": [1.0, 0.0, 0.0, 0.0],
            },
        )
        # JSONB ``data`` blob preserves the embedding for record_from_row.
        loaded = await pg_db.get("doc", "d.1")
        assert loaded["embedding"] == [1.0, 0.0, 0.0, 0.0]

    async def test_near_ranks_by_cosine_distance(self, pg_db: "PostgresDB") -> None:
        await pg_db.enable_vector_column("doc", "embedding", dim=4)
        await pg_db.save(
            "doc",
            {
                "id": "d.a",
                "entity": "doc",
                "context": {"label": "near"},
                "embedding": [1.0, 0.0, 0.0, 0.0],
            },
        )
        await pg_db.save(
            "doc",
            {
                "id": "d.b",
                "entity": "doc",
                "context": {"label": "mid"},
                "embedding": [0.7, 0.7, 0.0, 0.0],
            },
        )
        await pg_db.save(
            "doc",
            {
                "id": "d.c",
                "entity": "doc",
                "context": {"label": "far"},
                "embedding": [0.0, 0.0, 1.0, 0.0],
            },
        )
        out = await pg_db.find(
            "doc",
            {"embedding": {"$near": [1.0, 0.0, 0.0, 0.0], "$limit": 3}},
        )
        # Cosine distance: d.a closest, then d.b, then d.c.
        assert [r["id"] for r in out] == ["d.a", "d.b", "d.c"]

    async def test_hybrid_jsonb_plus_near(self, pg_db: "PostgresDB") -> None:
        await pg_db.enable_vector_column("doc", "embedding", dim=4)
        for label, eid, vec in [
            ("open", "d.x", [1.0, 0.0, 0.0, 0.0]),
            ("open", "d.y", [0.0, 1.0, 0.0, 0.0]),
            ("closed", "d.z", [1.0, 0.0, 0.0, 0.0]),
        ]:
            await pg_db.save(
                "doc",
                {
                    "id": eid,
                    "entity": "doc",
                    "context": {"status": label},
                    "embedding": vec,
                },
            )
        # Only "open" docs sorted by similarity to [1,0,0,0]. Should
        # return d.x first, then d.y; d.z filtered out by metadata.
        out = await pg_db.find(
            "doc",
            {
                "context.status": "open",
                "embedding": {"$near": [1.0, 0.0, 0.0, 0.0], "$limit": 5},
            },
        )
        assert [r["id"] for r in out] == ["d.x", "d.y"]


class _TxnFolder(Node):
    name: str = ""


class _TxnNote(Node):
    title: str = ""


class _TxnContains(Edge):
    pass


class TestGraphTransaction:
    async def test_node_and_edge_roll_back_together(self, pg_db: "PostgresDB") -> None:
        from jvspatial.core.context import graph_transaction

        with pytest.raises(RuntimeError, match="abort"):
            async with graph_transaction(pg_db):
                folder = await _TxnFolder.create(name="inbox")
                note = await _TxnNote.create(title="hello")
                await folder.connect(note, edge=_TxnContains)
                raise RuntimeError("abort")
        assert await pg_db.find("node", {}) == []
        assert await pg_db.find("edge", {}) == []

    async def test_node_and_edge_commit_together(self, pg_db: "PostgresDB") -> None:
        from jvspatial.core.context import graph_transaction

        async with graph_transaction(pg_db):
            folder = await _TxnFolder.create(name="inbox")
            note = await _TxnNote.create(title="hello")
            await folder.connect(note, edge=_TxnContains)
            folder_id, note_id = folder.id, note.id
        nodes = {row["id"] for row in await pg_db.find("node", {})}
        assert folder_id in nodes
        assert note_id in nodes
        edges = await pg_db.find("edge", {})
        assert len(edges) == 1


async def test_observed_driver_work_is_numeric_and_loggers_are_removed(pg_db):
    from jvspatial.db._observable import ObservableDatabase
    from jvspatial.db.database import _io_metrics

    class Recorder:
        def __init__(self):
            self.values = []

        def record_value(self, name, value, **labels):
            self.values.append((name, value))

        def record_duration(self, *args, **kwargs):
            pass

        def increment_counter(self, *args, **kwargs):
            pass

    recorder = Recorder()
    observed = ObservableDatabase(pg_db, metrics=recorder)
    await observed.save(
        "node", {"id": "observed-record", "entity": "Record", "context": {}}
    )
    recorder.values.clear()
    assert await observed.find("node", {"id": "observed-record"})
    numeric = dict(recorder.values)
    assert numeric["jvspatial.db.query.driver_statements"] >= 1
    assert numeric["jvspatial.db.query.driver_duration_ms"] >= 0
    assert numeric["jvspatial.db.query.pool_wait_ms"] >= 0
    assert numeric["jvspatial.db.query.decoded_chars"] > 0
    token = _io_metrics.set({})
    try:
        with pytest.raises(asyncio.CancelledError):
            async with pg_db._acquire_conn():
                raise asyncio.CancelledError
    finally:
        _io_metrics.reset(token)
    async with pg_db._acquire_conn() as connection:
        assert not connection._con._query_loggers


async def test_entity_and_transaction_reads_consult_postgres(pg_db_rls):
    from unittest.mock import AsyncMock, patch

    from jvspatial.core.context import (
        GraphContext,
        begin_request_identity_map,
        end_request_identity_map,
        graph_transaction,
    )
    from jvspatial.core.entities import Node
    from jvspatial.db._cache import CachingDatabase

    db = CachingDatabase(pg_db_rls)
    ctx = GraphContext(db)
    await pg_db_rls.enable_rls("node")
    for tenant in ("acme", "beta"):
        async with db.tenant(tenant):
            await db.save(
                "node",
                {
                    "id": f"n.Node.{tenant}",
                    "entity": "Node",
                    "tenant_id": tenant,
                    "context": {},
                },
            )
    token = begin_request_identity_map()
    try:
        for tenant in ("acme", "beta"):
            async with db.tenant(tenant):
                rows = await pg_db_rls.find("node", {})
                assert [row["id"] for row in rows] == [f"n.Node.{tenant}"]
                rid = rows[0]["id"]
                with patch.object(
                    pg_db_rls, "get", AsyncMock(wraps=pg_db_rls.get)
                ) as read:
                    assert await db.get("node", rid) == rows[0]
                    assert (await ctx.get(Node, rid)).id == rid
                    assert (await ctx.get(Node, rid)).id == rid
                    assert read.await_count == 3
                async with graph_transaction(db) as txn:
                    handle = txn.database
                    with patch.object(
                        handle, "find_many", AsyncMock(wraps=handle.find_many)
                    ) as batch:
                        assert [n.id for n in await txn.get_batch(Node, [rid])] == [rid]
                        assert [n.id for n in await txn.get_batch(Node, [rid])] == [rid]
                        assert batch.await_count == 2
        assert db.cache_stats()["size"] == 0
    finally:
        end_request_identity_map(token)


async def test_implicit_tenant_comes_from_the_writing_connection(pg_db_rls):
    db = pg_db_rls
    await db.enable_rls("node", tenant_required=True)
    async with db.tenant("acme"):
        await db.save("node", {"id": "plain"})
        assert (await db.bulk_save_detailed("node", [{"id": "bulk"}])).all_saved
        assert (await db.insert_if_absent("node", {"id": "claimed"})).created
        tx = await db.begin_transaction()
        try:
            async with db.tenant("beta"):
                await tx.save("node", {"id": "transaction"})
            await tx.commit()
        finally:
            await tx.rollback()
        assert {r["id"] for r in await db.find("node", {})} == {
            "plain",
            "bulk",
            "claimed",
            "transaction",
        }
    async with db.tenant("beta"):
        assert await db.find("node", {}) == []
