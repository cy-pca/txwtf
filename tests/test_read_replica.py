"""Tests for read-replica routing (Part I — clustering, read/write split).

Verifies the ``get_read_session`` / ``get_read_engine`` plumbing added to the
data layer: reads default to the primary when no replica is configured, route
to a distinct replica engine when one is, and honor the read-your-writes
"stick to primary" window (Redis) and the explicit ``stick_to_primary`` flag.

To prove routing without real replication we point the "replica" at a *second*
database that holds a row the primary does not, then assert which engine a read
observes.
"""

import os
import tempfile

import pytest
import pytest_asyncio
from sqlalchemy import select

from txwtf.core import db as dbmod
from txwtf.core.db import (
    get_engine,
    get_read_engine,
    get_read_session,
    get_session,
    has_recent_write,
    init_db,
    mark_recent_write,
)
from txwtf.core.model import ClusterNode


def _tmp_url():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    return f"sqlite+aiosqlite:///{path}", path


@pytest_asyncio.fixture
async def two_dbs():
    """A primary and a separate 'replica' engine, both with the schema."""
    primary_url, ppath = _tmp_url()
    replica_url, rpath = _tmp_url()
    primary = get_engine(primary_url)
    replica = get_engine(replica_url)
    await init_db(primary)
    await init_db(replica)
    # Marker row lives only in the replica.
    async with dbmod.get_session(replica) as session:
        session.add(ClusterNode(node_id="replica-only"))
        await session.commit()
    dbmod._read_engine_cache.clear()
    try:
        yield primary, replica, primary_url, replica_url
    finally:
        await primary.dispose()
        await replica.dispose()
        await dbmod.dispose_read_engines()
        for p in (ppath, rpath):
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(p + suffix)
                except OSError:
                    pass


async def _make_redis():
    url = os.environ.get("TXWTF_REDIS_URL")
    if url:
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(url, decode_responses=True)
            await client.ping()
            return client
        except Exception:
            pass
    try:
        import fakeredis.aioredis as fakeaioredis

        client = fakeaioredis.FakeRedis(decode_responses=True)
        await client.ping()
        return client
    except Exception:
        return None


@pytest_asyncio.fixture
async def redis_client():
    client = await _make_redis()
    if client is None:
        pytest.skip("No Redis (real or fake) available")
    keys = await client.keys(f"{dbmod.RYOW_KEY_PREFIX}*")
    if keys:
        await client.delete(*keys)
    try:
        yield client
    finally:
        aclose = getattr(client, "aclose", None)
        if aclose is not None:
            await aclose()
        else:
            await client.close()


async def _sees_marker(session) -> bool:
    result = await session.execute(
        select(ClusterNode).where(ClusterNode.node_id == "replica-only")
    )
    return result.scalars().first() is not None


class TestReadEngineSelection:
    @pytest.mark.asyncio
    async def test_defaults_to_primary_without_replica(self, two_dbs):
        primary, _replica, _pu, _ru = two_dbs
        # No read_url -> returns the primary engine object itself.
        assert get_read_engine(primary, read_url="") is primary

    @pytest.mark.asyncio
    async def test_returns_primary_when_replica_equals_primary(self, two_dbs):
        primary, _replica, primary_url, _ru = two_dbs
        assert get_read_engine(primary, read_url=primary_url) is primary

    @pytest.mark.asyncio
    async def test_distinct_replica_engine_is_cached(self, two_dbs):
        primary, _replica, _pu, replica_url = two_dbs
        eng1 = get_read_engine(primary, read_url=replica_url)
        eng2 = get_read_engine(primary, read_url=replica_url)
        assert eng1 is not primary
        assert eng1 is eng2  # cached


class TestReadSessionRouting:
    @pytest.mark.asyncio
    async def test_primary_read_does_not_see_replica_row(self, two_dbs):
        primary, _replica, _pu, _ru = two_dbs
        async with get_session(primary) as session:
            assert await _sees_marker(session) is False

    @pytest.mark.asyncio
    async def test_read_session_routes_to_replica(self, two_dbs):
        primary, _replica, _pu, replica_url = two_dbs
        async with get_read_session(primary, read_url=replica_url) as session:
            assert await _sees_marker(session) is True

    @pytest.mark.asyncio
    async def test_stick_to_primary_flag_forces_primary(self, two_dbs):
        primary, _replica, _pu, replica_url = two_dbs
        async with get_read_session(
            primary, read_url=replica_url, stick_to_primary=True
        ) as session:
            assert await _sees_marker(session) is False


class TestReadYourWrites:
    @pytest.mark.asyncio
    async def test_mark_and_has_recent_write(self, redis_client):
        assert await has_recent_write(redis_client, 42) is False
        await mark_recent_write(redis_client, 42, ttl_seconds=30)
        assert await has_recent_write(redis_client, 42) is True

    @pytest.mark.asyncio
    async def test_recent_write_sticks_read_to_primary(self, two_dbs, redis_client):
        primary, _replica, _pu, replica_url = two_dbs
        await mark_recent_write(redis_client, 7, ttl_seconds=30)
        async with get_read_session(
            primary, user_id=7, read_url=replica_url, redis_client=redis_client
        ) as session:
            # Inside the RYOW window -> served by primary (no marker row).
            assert await _sees_marker(session) is False

    @pytest.mark.asyncio
    async def test_no_recent_write_routes_to_replica(self, two_dbs, redis_client):
        primary, _replica, _pu, replica_url = two_dbs
        async with get_read_session(
            primary, user_id=7, read_url=replica_url, redis_client=redis_client
        ) as session:
            assert await _sees_marker(session) is True
