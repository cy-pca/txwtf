"""Tests for the cluster node registry (Part I — clustering, observability).

Covers the durable ``ClusterNode`` DB rows plus the optional Redis TTL
heartbeat overlay: register/upsert, heartbeat, list with derived liveness,
deregister, and the ``ClusterHeartbeat`` background task lifecycle. The Redis
paths use a real Redis when ``TXWTF_REDIS_URL`` is set, otherwise an in-process
``fakeredis`` server, and are skipped if neither is available.
"""

import asyncio
import os
import tempfile

import pytest
import pytest_asyncio

from txwtf.core.db import get_engine, init_db
from txwtf.core import cluster_registry
from txwtf.core.cluster_registry import ClusterHeartbeat

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def engine():
    """A fresh file-backed SQLite engine with the schema created."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    url = f"sqlite+aiosqlite:///{path}"
    eng = get_engine(url)
    await init_db(eng)
    try:
        yield eng
    finally:
        await eng.dispose()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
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
    keys = await client.keys(f"{cluster_registry.HEARTBEAT_KEY_PREFIX}*")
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


# ---------------------------------------------------------------------------
# DB registry (no Redis)
# ---------------------------------------------------------------------------


class TestRegistryDB:
    @pytest.mark.asyncio
    async def test_register_creates_row(self, engine):
        await cluster_registry.register_node(
            engine, "node-a", region="us", version="v1", role_flags="web"
        )
        nodes = await cluster_registry.list_nodes(engine)
        assert len(nodes) == 1
        n = nodes[0]
        assert n["node_id"] == "node-a"
        assert n["region"] == "us"
        assert n["version"] == "v1"
        assert n["role_flags"] == "web"
        assert n["status"] == "online"
        # No Redis + a fresh heartbeat -> considered live via DB fallback.
        assert n["live"] is True

    @pytest.mark.asyncio
    async def test_register_is_idempotent_upsert(self, engine):
        await cluster_registry.register_node(engine, "node-a", version="v1")
        await cluster_registry.register_node(
            engine, "node-a", version="v2", is_leader=True
        )
        nodes = await cluster_registry.list_nodes(engine)
        assert len(nodes) == 1
        assert nodes[0]["version"] == "v2"
        assert nodes[0]["is_leader"] is True

    @pytest.mark.asyncio
    async def test_heartbeat_updates_leader_and_status(self, engine):
        await cluster_registry.register_node(engine, "node-a")
        await cluster_registry.heartbeat(
            engine, None, "node-a", is_leader=True, status="online"
        )
        nodes = await cluster_registry.list_nodes(engine)
        assert nodes[0]["is_leader"] is True
        assert nodes[0]["last_heartbeat"] is not None

    @pytest.mark.asyncio
    async def test_mark_status_and_deregister(self, engine):
        await cluster_registry.register_node(engine, "node-a")
        await cluster_registry.mark_status(engine, "node-a", "draining")
        nodes = await cluster_registry.list_nodes(engine)
        assert nodes[0]["status"] == "draining"

        await cluster_registry.deregister(engine, None, "node-a")
        nodes = await cluster_registry.list_nodes(engine)
        assert nodes[0]["status"] == "offline"

    @pytest.mark.asyncio
    async def test_stale_node_not_live_without_redis(self, engine):
        await cluster_registry.register_node(engine, "node-a")
        # With a zero staleness window, the just-written heartbeat is stale.
        nodes = await cluster_registry.list_nodes(
            engine, redis_client=None, stale_after_seconds=0
        )
        assert nodes[0]["live"] is False


# ---------------------------------------------------------------------------
# Redis heartbeat overlay
# ---------------------------------------------------------------------------


class TestRegistryRedis:
    @pytest.mark.asyncio
    async def test_heartbeat_sets_redis_key(self, engine, redis_client):
        await cluster_registry.register_node(engine, "node-a")
        await cluster_registry.heartbeat(engine, redis_client, "node-a", ttl_seconds=30)
        val = await redis_client.get(f"{cluster_registry.HEARTBEAT_KEY_PREFIX}node-a")
        assert val is not None

    @pytest.mark.asyncio
    async def test_list_live_reflects_redis_presence(self, engine, redis_client):
        # Two DB rows; only node-a has a live Redis heartbeat.
        await cluster_registry.register_node(engine, "node-a")
        await cluster_registry.register_node(engine, "node-b")
        await cluster_registry.heartbeat(engine, redis_client, "node-a", ttl_seconds=30)
        nodes = {
            n["node_id"]: n
            for n in await cluster_registry.list_nodes(
                engine, redis_client=redis_client
            )
        }
        assert nodes["node-a"]["live"] is True
        assert nodes["node-b"]["live"] is False

    @pytest.mark.asyncio
    async def test_deregister_removes_redis_key(self, engine, redis_client):
        await cluster_registry.register_node(engine, "node-a")
        await cluster_registry.heartbeat(engine, redis_client, "node-a", ttl_seconds=30)
        await cluster_registry.deregister(engine, redis_client, "node-a")
        val = await redis_client.get(f"{cluster_registry.HEARTBEAT_KEY_PREFIX}node-a")
        assert val is None


# ---------------------------------------------------------------------------
# ClusterHeartbeat task lifecycle
# ---------------------------------------------------------------------------


class _FakeLease:
    def __init__(self, is_leader):
        self.is_leader = is_leader


class TestClusterHeartbeat:
    @pytest.mark.asyncio
    async def test_start_registers_then_stop_marks_offline(self, engine):
        hb = ClusterHeartbeat(
            engine,
            "node-hb",
            redis_client=None,
            version="v1",
            leader_lease=_FakeLease(True),
            ttl_seconds=30,
            interval_seconds=1,
        )
        await hb.start()
        nodes = await cluster_registry.list_nodes(engine)
        assert nodes[0]["node_id"] == "node-hb"
        assert nodes[0]["status"] == "online"
        assert nodes[0]["is_leader"] is True

        await hb.stop()
        nodes = await cluster_registry.list_nodes(engine)
        assert nodes[0]["status"] == "offline"

    @pytest.mark.asyncio
    async def test_loop_heartbeats(self, engine):
        hb = ClusterHeartbeat(
            engine,
            "node-hb",
            redis_client=None,
            leader_lease=_FakeLease(False),
            ttl_seconds=3,
            interval_seconds=1,
        )
        await hb.start()
        # Allow at least one loop tick.
        await asyncio.sleep(1.3)
        nodes = await cluster_registry.list_nodes(engine)
        assert nodes[0]["last_heartbeat"] is not None
        await hb.stop()
