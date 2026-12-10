"""OAuthRefreshToken store: mint (hashed) -> lookup by token -> revoke."""

import asyncio
import os
import tempfile
import uuid
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio

from jvspatial.api.auth.oauth import refresh_store
from jvspatial.core.context import GraphContext, set_default_context
from jvspatial.db.factory import create_database


@pytest.fixture
def temp_context():
    with tempfile.TemporaryDirectory() as tmpdir:
        database = create_database("json", base_path=f"{tmpdir}/t_{uuid.uuid4().hex}")
        context = GraphContext(database=database)
        set_default_context(context)
        yield context


@pytest.mark.asyncio
async def test_mint_lookup_revoke(temp_context):
    plaintext = await refresh_store.mint_refresh_token(
        token="rt_secret_value",
        user_id="u_1",
        client_id="cli_1",
        scope="mcp",
        resource="https://api.example/mcp",
        expires_at=datetime.now(timezone.utc) + timedelta(days=7),
    )
    assert plaintext == "rt_secret_value"

    found = await refresh_store.find_active("rt_secret_value")
    assert found is not None
    assert found.user_id == "u_1"
    assert found.client_id == "cli_1"
    assert found.is_active is True

    assert await refresh_store.find_active("nope") is None

    await refresh_store.revoke(found)
    assert await refresh_store.find_active("rt_secret_value") is None


@pytest.mark.asyncio
async def test_expired_token_not_active(temp_context):
    await refresh_store.mint_refresh_token(
        token="rt_old",
        user_id="u_1",
        client_id="cli_1",
        scope="mcp",
        resource=None,
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1),
    )
    assert await refresh_store.find_active("rt_old") is None


@pytest_asyncio.fixture(
    params=["json", "sqlite", "postgres", "mongodb"], loop_scope="function"
)
async def rotation_database(request, tmp_path):
    provider = request.param
    name = f"oauth_rotate_{uuid.uuid4().hex}"
    async with AsyncExitStack() as cleanup:
        if provider == "postgres":
            dsn = os.getenv("JVSPATIAL_POSTGRES_TEST_DSN")
            if not dsn:
                pytest.skip("JVSPATIAL_POSTGRES_TEST_DSN is not configured")
            pg = pytest.importorskip("asyncpg")
            conn = await pg.connect(dsn)
            cleanup.push_async_callback(conn.close)
            await conn.execute(f'CREATE SCHEMA "{name}"')
            cleanup.push_async_callback(conn.execute, f'DROP SCHEMA "{name}" CASCADE')
            db = create_database(provider, dsn=dsn, schema_name=name)
            cleanup.push_async_callback(db.close)
        elif provider == "mongodb":
            uri = os.getenv("JVSPATIAL_MONGODB_TEST_URI")
            if not uri:
                pytest.skip("JVSPATIAL_MONGODB_TEST_URI is not configured")
            pytest.importorskip("pymongo")
            db = create_database(provider, uri=uri, db_name=name, driver="pymongo")
            cleanup.push_async_callback(db.close)

            async def drop_database():
                if db._client is not None:
                    await db._client.drop_database(name)

            cleanup.push_async_callback(drop_database)
        elif provider == "sqlite":
            db = create_database(provider, db_path=str(tmp_path / "oauth.db"))
            cleanup.push_async_callback(db.close)
        else:
            db = create_database(provider, base_path=str(tmp_path))
        set_default_context(GraphContext(database=db))
        yield db


async def test_durable_successor_survives_restart_before_grant_finalization(
    rotation_database,
):
    """The single committed record contains the successor and consumes its parent."""
    fields = dict(
        user_id="member",
        client_id="client",
        family_id="family",
        scope="read",
        resource=None,
        expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    await refresh_store.mint_refresh_token(token="first", **fields)
    first = await refresh_store.find_active("first")
    assert first is not None
    await refresh_store.mint_refresh_token(token="second", predecessor=first, **fields)
    set_default_context(GraphContext(database=rotation_database))
    assert await refresh_store.find_active("first") is None
    second = await refresh_store.find_active("second")
    assert second is not None and second.family_id == first.family_id
    await refresh_store.revoke_family(first.family_id, first)
    assert await refresh_store.find_active("second") is None


async def test_parallel_successor_persistence_has_a_single_winner(rotation_database):
    fields = {
        "user_id": "member",
        "client_id": "client",
        "family_id": "family",
        "scope": "read",
        "resource": None,
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=1),
    }
    await refresh_store.mint_refresh_token(token="initial", **fields)
    parent = await refresh_store.find_active("initial")
    assert parent is not None
    results = await asyncio.gather(
        *(
            refresh_store.mint_refresh_token(token=value, predecessor=parent, **fields)
            for value in ("one", "two")
        ),
        return_exceptions=True,
    )
    winners = [r for r in results if isinstance(r, str)]
    assert len(winners) == 1
    assert (
        sum(isinstance(r, refresh_store.RefreshAlreadyConsumed) for r in results) == 1
    )
    assert await refresh_store.find_active(winners[0]) is None
