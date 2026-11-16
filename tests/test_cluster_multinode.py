"""Multi-node clustering integration tests (Part I — Phase 4, item 11).

These exercise the intra-domain clustering guarantees with **two app nodes
sharing a single set of backing services**, modelled in-process against one
shared ``fakeredis`` server (so CI needs no real Redis):

* a message published on node A is delivered to a subscriber on node B
  (Redis event-bus / WebSocket fan-out), and
* a singleton background job runs *exactly once* across the two nodes
  (leader lease), and
* killing / draining the leader node hands leadership to the survivor
  cleanly and the singleton job keeps running exactly once.

If no Redis-like backend is available the whole module is skipped.
"""

import asyncio

import pytest

from txwtf.core.cluster import LeaderLease
from txwtf.core.events import (
    EventBus,
    EventCategory,
    EventType,
    RedisBackend,
    TxEvent,
)

# ---------------------------------------------------------------------------
# Shared in-process "cluster" of backing services (one fakeredis server)
# ---------------------------------------------------------------------------


def _make_server():
    """Return a shared fakeredis server, or None if fakeredis is unavailable."""
    try:
        import fakeredis

        return fakeredis.FakeServer()
    except Exception:
        return None


def _client_for(server):
    """A decode_responses async client bound to the shared server."""
    import fakeredis.aioredis as fakeaioredis

    return fakeaioredis.FakeRedis(server=server, decode_responses=True)


class _SharedRedisBackend(RedisBackend):
    """A :class:`RedisBackend` that talks to an in-process fakeredis server.

    Every node in a test shares the same ``server`` so pub/sub crosses the
    (simulated) node boundary exactly like a real Redis deployment.
    """

    def __init__(self, server):
        super().__init__(url="redis://fake")
        self._server = server

    async def connect(self) -> None:
        import fakeredis.aioredis as fakeaioredis

        self._redis = fakeaioredis.FakeRedis(server=self._server)
        self._pubsub = self._redis.pubsub()
        self._connected = True


@pytest.fixture
def cluster_server():
    server = _make_server()
    if server is None:
        pytest.skip("fakeredis not available")
    return server


# ---------------------------------------------------------------------------
# 1) Cross-node event / WebSocket fan-out
# ---------------------------------------------------------------------------


class TestCrossNodeEventFanout:
    async def test_message_published_on_node_a_delivered_on_node_b(
        self, cluster_server
    ):
        # Node A and node B each run their own EventBus over the shared broker.
        bus_a = EventBus(_SharedRedisBackend(cluster_server))
        bus_b = EventBus(_SharedRedisBackend(cluster_server))
        await bus_a.start()
        await bus_b.start()

        received: list[TxEvent] = []
        ready = asyncio.Event()

        async def on_event(event: TxEvent) -> None:
            received.append(event)
            ready.set()

        # Subscriber lives on node B only.
        await bus_b.subscribe("events.user.42", on_event)
        # Give the node-B listener a moment to subscribe on the broker.
        await asyncio.sleep(0.1)

        try:
            # Publisher lives on node A only.
            event = TxEvent(
                event_type=EventType.USER_LOGIN,
                category=EventCategory.USER,
                data={"user_id": 42, "origin_node": "A"},
                channel="events.user.42",
            )
            await bus_a.publish(event)

            await asyncio.wait_for(ready.wait(), timeout=5.0)
        finally:
            await bus_a.stop()
            await bus_b.stop()

        assert len(received) == 1
        assert received[0].event_type == EventType.USER_LOGIN
        assert received[0].data["user_id"] == 42
        assert received[0].data["origin_node"] == "A"

    async def test_publisher_node_also_receives_own_broadcast(self, cluster_server):
        # A subscriber on the *same* node as the publisher must still get it
        # (fan-out is via the broker, not process-local shortcuts).
        bus_a = EventBus(_SharedRedisBackend(cluster_server))
        bus_b = EventBus(_SharedRedisBackend(cluster_server))
        await bus_a.start()
        await bus_b.start()

        got = asyncio.Event()

        async def on_event(_: TxEvent) -> None:
            got.set()

        await bus_a.subscribe("events.market.btc", on_event)
        await asyncio.sleep(0.1)
        try:
            await bus_b.publish(
                TxEvent(
                    event_type=EventType.MARKET_PRICE_UPDATE,
                    category=EventCategory.MARKET,
                    data={"symbol": "btc"},
                    channel="events.market.btc",
                )
            )
            await asyncio.wait_for(got.wait(), timeout=5.0)
        finally:
            await bus_a.stop()
            await bus_b.stop()


# ---------------------------------------------------------------------------
# 2) Singleton job runs exactly once across the cluster
# ---------------------------------------------------------------------------


def _gate_run(lease: LeaderLease, counter: dict) -> None:
    """Mirror BaseJobManager gating: only the leader executes the job body."""
    if lease.is_leader:
        counter["runs"] += 1


class TestSingletonJobExactlyOnce:
    async def test_only_leader_executes_the_job(self, cluster_server):
        lease_a = LeaderLease(
            "singleton-jobs",
            ttl_seconds=5.0,
            redis_client=_client_for(cluster_server),
            node_id="node-a",
        )
        lease_b = LeaderLease(
            "singleton-jobs",
            ttl_seconds=5.0,
            redis_client=_client_for(cluster_server),
            node_id="node-b",
        )
        await lease_a.start()
        await lease_b.start()
        try:
            # Exactly one node holds leadership.
            assert lease_a.is_leader != lease_b.is_leader

            counter = {"runs": 0}
            # Both nodes "tick" the same singleton job several times; only the
            # leader's ticks do work.
            for _ in range(5):
                _gate_run(lease_a, counter)
                _gate_run(lease_b, counter)

            # 5 scheduler ticks, one leader => exactly 5 executions total,
            # never doubled by the follower node.
            assert counter["runs"] == 5
        finally:
            await lease_a.stop()
            await lease_b.stop()


# ---------------------------------------------------------------------------
# 3) Draining / killing the leader hands off cleanly
# ---------------------------------------------------------------------------


class TestLeaderDrainHandoff:
    async def test_leadership_transfers_when_leader_drains(self, cluster_server):
        lease_a = LeaderLease(
            "singleton-jobs",
            ttl_seconds=5.0,
            redis_client=_client_for(cluster_server),
            node_id="node-a",
        )
        lease_b = LeaderLease(
            "singleton-jobs",
            ttl_seconds=5.0,
            redis_client=_client_for(cluster_server),
            node_id="node-b",
        )
        await lease_a.start()
        await lease_b.start()

        # Identify current leader / follower.
        if lease_a.is_leader:
            leader, follower = lease_a, lease_b
        else:
            leader, follower = lease_b, lease_a
        assert leader.is_leader and not follower.is_leader

        try:
            # The leader node drains (graceful shutdown / SIGTERM): stop()
            # releases the lease.
            await leader.stop()
            assert not leader.is_leader

            # The surviving node takes over on its next tick.
            assert await follower.acquire() is True
            assert follower.is_leader

            # The singleton job now runs exactly once — on the survivor only.
            counter = {"runs": 0}
            for _ in range(3):
                _gate_run(leader, counter)  # drained node: no work
                _gate_run(follower, counter)  # new leader: does the work
            assert counter["runs"] == 3
        finally:
            await follower.stop()
            # leader already stopped
