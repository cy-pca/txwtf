"""Tests for cluster coordination primitives (Part I — clustering).

Two layers of coverage:

* **Single-node fallback** (no Redis) — always runs. Verifies that
  ``DistributedLock`` provides in-process mutual exclusion, that
  ``LeaderLease`` reports itself leader forever, and that ``singleton_task``
  yields a leader lease.

* **Redis-backed** — verifies the real ``SET NX PX`` lock and the
  compare-and-set (Lua) renew/release, plus leader election between two
  contenders. These use a real Redis when ``TXWTF_REDIS_URL`` points at one,
  otherwise fall back to an in-process ``fakeredis`` server, and skip entirely
  if neither is available.
"""

import asyncio
import os
import uuid

import pytest

from txwtf.core import cluster
from txwtf.core.cluster import (
    ClusterCoordinator,
    DistributedLock,
    LeaderLease,
    get_node_id,
    singleton_task,
)

# ---------------------------------------------------------------------------
# Redis client fixture (real -> fakeredis -> skip)
# ---------------------------------------------------------------------------


async def _make_redis():
    """Return a connected async Redis client, or None if none available."""
    url = os.environ.get("TXWTF_REDIS_URL")
    if url:
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(url, decode_responses=True)
            await client.ping()
            return client
        except Exception:
            pass
    # Fallback: in-process fakeredis (supports Lua via lupa).
    try:
        import fakeredis.aioredis as fakeaioredis

        client = fakeaioredis.FakeRedis(decode_responses=True)
        await client.ping()
        return client
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Startup must not hang on an unreachable Redis
# ---------------------------------------------------------------------------


async def test_connect_bounds_unreachable_redis(monkeypatch):
    """connect() must degrade to single-node within the timeout budget rather
    than blocking app startup on an unreachable Redis.

    Regression guard: aioredis.from_url() previously had no connect timeout and
    ping() no read timeout, so a black-holed host hung startup for the OS
    connect timeout (minutes). This simulates that hang deterministically with a
    ping() that never returns and asserts connect() still comes back quickly.
    """
    import redis.asyncio as aioredis

    captured = {}

    class _HangingClient:
        async def ping(self):
            await asyncio.sleep(3600)  # black-holed host: never answers

        async def aclose(self):
            captured["closed"] = True

    def _fake_from_url(url, **kwargs):
        captured.update(kwargs)
        return _HangingClient()

    monkeypatch.setattr(aioredis, "from_url", _fake_from_url)
    # Tight budget so the test is fast; the real defaults are 5s each.
    monkeypatch.setenv("TXWTF_REDIS_CONNECT_TIMEOUT", "0.2")
    monkeypatch.setenv("TXWTF_REDIS_SOCKET_TIMEOUT", "0.2")

    coord = ClusterCoordinator(enabled=True, redis_url="redis://10.255.255.1:6379")

    loop = asyncio.get_event_loop()
    start = loop.time()
    await coord.connect()
    elapsed = loop.time() - start

    # Bounded by connect + socket budget (~0.4s), nowhere near the 3600s hang.
    assert elapsed < 5.0, f"connect() took {elapsed:.1f}s -- not bounded"
    # Degraded to single-node rather than holding a half-open client.
    assert coord.redis is None
    assert coord.enabled is False
    # The socket timeouts were actually passed through to from_url.
    assert captured.get("socket_connect_timeout") == 0.2
    assert captured.get("socket_timeout") == 0.2
    # The unusable client was closed, not leaked.
    assert captured.get("closed") is True


async def test_connect_passes_socket_timeouts_from_env(monkeypatch):
    """The connect/socket timeouts are read from the environment."""
    import redis.asyncio as aioredis

    captured = {}

    class _OKClient:
        async def ping(self):
            return True

    def _fake_from_url(url, **kwargs):
        captured.update(kwargs)
        return _OKClient()

    monkeypatch.setattr(aioredis, "from_url", _fake_from_url)
    monkeypatch.setenv("TXWTF_REDIS_CONNECT_TIMEOUT", "3.5")
    monkeypatch.setenv("TXWTF_REDIS_SOCKET_TIMEOUT", "7")

    coord = ClusterCoordinator(enabled=True, redis_url="redis://localhost:6379")
    await coord.connect()

    assert captured.get("socket_connect_timeout") == 3.5
    assert captured.get("socket_timeout") == 7.0
    assert coord.redis is not None  # ping succeeded -> connected


@pytest.fixture
async def redis_client():
    client = await _make_redis()
    if client is None:
        pytest.skip("No Redis (real or fake) available")
    # Use a unique keyspace prefix per test by flushing lock/leader keys.
    for pattern in ("txwtf:lock:*", "txwtf:leader:*"):
        keys = await client.keys(pattern)
        if keys:
            await client.delete(*keys)
    yield client
    try:
        aclose = getattr(client, "aclose", None)
        if aclose is not None:
            await aclose()
        else:
            await client.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Node identity
# ---------------------------------------------------------------------------


class TestNodeIdentity:
    def test_node_id_stable_within_process(self):
        assert get_node_id() == get_node_id()

    def test_node_id_honors_env(self, monkeypatch):
        # Reset the cached id and set the env override.
        monkeypatch.setattr(cluster, "_NODE_ID", None)
        monkeypatch.setenv("TXWTF_NODE_ID", "pinned-node-7")
        try:
            assert get_node_id() == "pinned-node-7"
        finally:
            monkeypatch.setattr(cluster, "_NODE_ID", None)


# ---------------------------------------------------------------------------
# Single-node fallback (no Redis)
# ---------------------------------------------------------------------------


class TestSingleNodeFallback:
    async def test_lock_local_mutual_exclusion(self):
        name = f"unit-{uuid.uuid4().hex}"
        a = DistributedLock(name, redis_client=None)
        b = DistributedLock(name, redis_client=None)
        assert await a.acquire() is True
        # Second lock on same name cannot acquire while first holds it.
        assert await b.acquire() is False
        assert await a.release() is True
        # Now b can take it.
        assert await b.acquire() is True
        assert await b.release() is True

    async def test_lock_context_manager(self):
        name = f"unit-{uuid.uuid4().hex}"
        async with DistributedLock(name, redis_client=None) as lock:
            assert lock.locked is True
        # Released on exit; a fresh acquire succeeds.
        other = DistributedLock(name, redis_client=None)
        assert await other.acquire() is True
        await other.release()

    async def test_leader_lease_always_leader(self):
        lease = LeaderLease("jobs", redis_client=None)
        assert lease.is_leader is True
        await lease.start()
        assert lease.is_leader is True
        assert await lease.acquire() is True
        await lease.stop()

    async def test_singleton_task_yields_leader(self):
        async with singleton_task("recon", redis_client=None) as lease:
            assert lease.is_leader is True


# ---------------------------------------------------------------------------
# Coordinator lifecycle
# ---------------------------------------------------------------------------


class TestCoordinator:
    async def test_disabled_coordinator_has_no_redis(self):
        coord = ClusterCoordinator(enabled=False)
        await coord.connect()
        assert coord.enabled is False
        assert coord.redis is None
        await coord.close()

    async def test_init_cluster_default_disabled(self, monkeypatch):
        monkeypatch.delenv("TXWTF_CLUSTER_MODE", raising=False)
        coord = await cluster.init_cluster()
        try:
            assert coord.enabled is False
        finally:
            await cluster.shutdown_cluster()


# ---------------------------------------------------------------------------
# Redis-backed lock
# ---------------------------------------------------------------------------


class TestRedisLock:
    async def test_only_one_holder(self, redis_client):
        name = f"rl-{uuid.uuid4().hex}"
        a = DistributedLock(name, ttl_seconds=30, redis_client=redis_client)
        b = DistributedLock(name, ttl_seconds=30, redis_client=redis_client)
        assert await a.acquire() is True
        assert await b.acquire() is False
        # Release by A frees it for B.
        assert await a.release() is True
        assert await b.acquire() is True
        assert await b.release() is True

    async def test_release_is_owner_scoped(self, redis_client):
        name = f"rl-{uuid.uuid4().hex}"
        a = DistributedLock(name, ttl_seconds=30, redis_client=redis_client)
        assert await a.acquire() is True
        # A different lock object (different token) must not be able to release
        # A's lock — CAS delete only removes it if the token matches.
        b = DistributedLock(name, ttl_seconds=30, redis_client=redis_client)
        b._held = True  # pretend it thinks it holds it
        assert await b.release() is False
        # A still holds it.
        assert await b.acquire() is False
        assert await a.release() is True

    async def test_renew_extends_only_owner(self, redis_client):
        name = f"rl-{uuid.uuid4().hex}"
        a = DistributedLock(name, ttl_seconds=30, redis_client=redis_client)
        assert await a.acquire() is True
        assert await a.renew() is True
        ttl = await redis_client.pttl(a._key)
        assert ttl > 0
        await a.release()

    async def test_blocking_acquire_waits_for_release(self, redis_client):
        name = f"rl-{uuid.uuid4().hex}"
        a = DistributedLock(name, ttl_seconds=30, redis_client=redis_client)
        b = DistributedLock(name, ttl_seconds=30, redis_client=redis_client)
        assert await a.acquire() is True

        async def _release_soon():
            await asyncio.sleep(0.3)
            await a.release()

        task = asyncio.create_task(_release_soon())
        got = await b.acquire(blocking=True, timeout=2.0)
        assert got is True
        await task
        await b.release()

    async def test_blocking_acquire_times_out(self, redis_client):
        name = f"rl-{uuid.uuid4().hex}"
        a = DistributedLock(name, ttl_seconds=30, redis_client=redis_client)
        b = DistributedLock(name, ttl_seconds=30, redis_client=redis_client)
        assert await a.acquire() is True
        got = await b.acquire(blocking=True, timeout=0.3)
        assert got is False
        await a.release()


# ---------------------------------------------------------------------------
# Redis-backed leader election
# ---------------------------------------------------------------------------


class TestRedisLeaderElection:
    async def test_exactly_one_leader(self, redis_client):
        name = f"le-{uuid.uuid4().hex}"
        one = LeaderLease(
            name, ttl_seconds=10, redis_client=redis_client, node_id="node-1"
        )
        two = LeaderLease(
            name, ttl_seconds=10, redis_client=redis_client, node_id="node-2"
        )
        r1 = await one.acquire()
        r2 = await two.acquire()
        # Exactly one wins.
        assert r1 != r2
        assert one.is_leader != two.is_leader

    async def test_leadership_transfers_after_release(self, redis_client):
        name = f"le-{uuid.uuid4().hex}"
        one = LeaderLease(
            name, ttl_seconds=10, redis_client=redis_client, node_id="node-1"
        )
        two = LeaderLease(
            name, ttl_seconds=10, redis_client=redis_client, node_id="node-2"
        )
        assert await one.acquire() is True
        assert await two.acquire() is False
        # Leader steps down; the other can now take over.
        await one.stop()
        assert await two.acquire() is True
        await two.stop()

    async def test_renewal_loop_keeps_leadership(self, redis_client):
        name = f"le-{uuid.uuid4().hex}"
        one = LeaderLease(
            name,
            ttl_seconds=2,
            renew_interval=0.3,
            redis_client=redis_client,
            node_id="node-1",
        )
        two = LeaderLease(
            name, ttl_seconds=2, redis_client=redis_client, node_id="node-2"
        )
        await one.start()
        assert one.is_leader is True
        # While node-1 renews in the background, node-2 cannot win.
        await asyncio.sleep(0.8)
        assert await two.acquire() is False
        assert one.is_leader is True
        await one.stop()
