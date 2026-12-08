"""
Tests for the live traffic push and ws.messages (docs/roadmap/TRAFFIC_ANALYTICS.md,
TA3/TA4):

- ``traffic.live`` on /ws/events is only for accounts holding StatsTrafficView,
  at connect time, by subscribe message and by channel-bound ticket;
- a socket holding it gets ``{"type": "traffic.live", "data": ...}`` with
  ``txwtf.core.traffic.live()``'s figures at once and every
  TRAFFIC_LIVE_PUSH_SECONDS, until it unsubscribes, hangs up or loses the
  permission;
- ``ws.messages{direction, kind}`` counts the messages each way, with
  unknown types as ``other``.
"""

import asyncio
import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from starlette.websockets import WebSocketState

from tests.test_ws_session_revocation import LiveSocket
from tests.test_ws_ticket import (
    JWT_ALGORITHM,
    JWT_SECRET,
    _make_user,
    _ticket,
)
from txwtf.api import websocket as ws_mod
from txwtf.api.websocket import (
    TRAFFIC_LIVE_CHANNEL,
    ConnectionManager,
    get_allowed_channels,
    get_websocket_router,
)
from txwtf.core import (
    add_user_to_group,
    create_group,
    remove_user_from_group,
    traffic,
)
from txwtf.core.codes import PermissionCode
from txwtf.core.db import SYSTEM_USER_ID, get_engine, get_session, init_db
from txwtf.core.events import (
    EventCategory,
    EventType,
    MemoryBackend,
    TxEvent,
    init_event_bus,
    shutdown_event_bus,
)
from txwtf.core.model import TrafficPoint10s
from txwtf.core.ws_ticket import WsTicketStore

pytestmark = pytest.mark.asyncio(loop_scope="module")

# Short enough that a test sees several pushes without waiting long; the
# tests only wait for frames, never for an amount of time.
FAST_PUSH = 0.05


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def db():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    # The first user registered becomes the instance admin (all permissions).
    # alice holds none; bob gets StatsTrafficView through a group of his own.
    users = {name: await _make_user(engine, name) for name in ("admin", "alice", "bob")}
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        group = await create_group(
            session,
            "traffic_viewers",
            "Traffic viewers",
            permissions=[PermissionCode.StatsTrafficView],
        )
        group_id = group.id
    try:
        yield {"engine": engine, "viewers": group_id, **users}
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(loop_scope="module")
async def env(db):
    await init_event_bus(backend=MemoryBackend())
    try:
        yield db
    finally:
        await shutdown_event_bus()


@pytest.fixture
def counters():
    """Traffic counters for the test, detached again afterwards."""
    previous = traffic.get_traffic_counters()
    counters = traffic.TrafficCounters(None, node="test")
    traffic.set_traffic_counters(counters)
    try:
        yield counters
    finally:
        traffic.set_traffic_counters(previous)


def _app(engine):
    app = FastAPI()
    app.include_router(
        get_websocket_router(
            engine, JWT_SECRET, JWT_ALGORITHM, ticket_store=WsTicketStore()
        )
    )
    return app


def _ws_messages(counters):
    """``ws.messages`` counted so far, as {(direction, kind): count}."""
    out = defaultdict(int)
    for (_bucket, series, labels), agg in counters._buckets.items():
        if series == "ws.messages":
            parsed = traffic.parse_labels(labels)
            out[(parsed["direction"], parsed["kind"])] += agg.count
    return dict(out)


async def _socket(app, token, channels):
    ticket = await _ticket(app, token)
    sock = LiveSocket(app, "/ws/events", f"channels={channels}&ticket={ticket}")
    return sock


def _send(sock, message):
    sock._inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(message)})


async def _frame_of(sock, kind, limit=200):
    """The next frame of type ``kind``, skipping live pushes before it."""
    for _ in range(limit):
        frame = await sock.frame()
        if frame["type"] == kind:
            return frame
        assert frame["type"] == TRAFFIC_LIVE_CHANNEL, frame
    raise AssertionError(f"no {kind} frame in {limit}")


async def _close_code(app, token, channels):
    sock = await _socket(app, token, channels)
    return await sock.close_code()


# =============================================================================
# Who may hold the channel
# =============================================================================


class TestChannelGate:
    async def test_allowed_only_with_stats_traffic_view(self):
        assert TRAFFIC_LIVE_CHANNEL in get_allowed_channels(1, {"StatsTrafficView"})
        assert TRAFFIC_LIVE_CHANNEL not in get_allowed_channels(1, set())
        assert TRAFFIC_LIVE_CHANNEL not in get_allowed_channels(
            1, {"EventsReadAll", "StatsApiView"}
        )
        assert TRAFFIC_LIVE_CHANNEL not in get_allowed_channels(None, set())

    async def test_without_the_permission_the_channel_is_refused(self, env):
        app = _app(env["engine"])
        _, alice_token, _ = env["alice"]
        assert await _close_code(app, alice_token, TRAFFIC_LIVE_CHANNEL) == 4003

    async def test_anonymous_sockets_are_refused(self, env):
        app = _app(env["engine"])
        sock = LiveSocket(app, "/ws/events", f"channels={TRAFFIC_LIVE_CHANNEL}")
        assert await sock.close_code() == 4003

    async def test_a_ticket_bound_to_it_does_not_widen_access(self, env):
        app = _app(env["engine"])
        _, alice_token, _ = env["alice"]
        ticket = await _ticket(app, alice_token, [TRAFFIC_LIVE_CHANNEL])
        sock = LiveSocket(
            app,
            "/ws/events",
            f"channels={TRAFFIC_LIVE_CHANNEL}&ticket={ticket}",
        )
        assert await sock.close_code() == 4003

    async def test_subscribing_without_the_permission_is_an_error(self, env):
        app = _app(env["engine"])
        _, alice_token, _ = env["alice"]
        sock = await _socket(app, alice_token, "events.public")
        await sock.open()
        _send(sock, {"type": "subscribe", "channel": TRAFFIC_LIVE_CHANNEL})
        frame = await sock.frame()
        assert frame == {
            "type": "error",
            "message": f"Channel not allowed: {TRAFFIC_LIVE_CHANNEL}",
        }
        # Nothing is pushed: the next frame answers the next message.
        assert await sock.ping()
        await sock.hang_up()


# =============================================================================
# The push
# =============================================================================


class TestPush:
    async def test_connecting_with_the_channel_pushes_the_live_figures(self, env):
        engine = env["engine"]
        # Three requests in a bucket inside the live window (the minute that
        # ended one bucket ago), with a margin of three buckets.
        now = datetime.now(timezone.utc)
        bucket = traffic.floor_time(now, traffic.BUCKET_SECONDS) - timedelta(
            seconds=4 * traffic.BUCKET_SECONDS
        )
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            session.add(
                TrafficPoint10s(
                    series="requests",
                    labels=traffic.canonical_labels(
                        {"group": "push_test", "method": "GET", "status_class": "2xx"}
                    ),
                    bucket_start=bucket,
                    count=3,
                    sum=3.0,
                    min=1.0,
                    max=1.0,
                )
            )
            await session.commit()

        app = _app(engine)
        _, admin_token, _ = env["admin"]
        sock = await _socket(app, admin_token, TRAFFIC_LIVE_CHANNEL)
        connected = await sock.open()
        assert connected["channels"] == [TRAFFIC_LIVE_CHANNEL]

        frame = await sock.frame()
        assert frame["type"] == TRAFFIC_LIVE_CHANNEL
        data = frame["data"]
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            expected = await traffic.live(session)
        assert set(data) == set(expected)
        assert data["window_seconds"] == traffic.LIVE_WINDOW_SECONDS
        assert data["requests"] >= 3
        assert data["requests_by_status_class"].get("2xx", 0) >= 3
        await sock.hang_up()

    async def test_pushes_repeat(self, env, monkeypatch):
        monkeypatch.setattr(ws_mod, "TRAFFIC_LIVE_PUSH_SECONDS", FAST_PUSH)
        app = _app(env["engine"])
        _, admin_token, _ = env["admin"]
        sock = await _socket(app, admin_token, TRAFFIC_LIVE_CHANNEL)
        await sock.open()
        for _ in range(3):
            assert (await sock.frame())["type"] == TRAFFIC_LIVE_CHANNEL
        await sock.hang_up()

    async def test_subscribe_starts_and_unsubscribe_stops_the_push(
        self, env, monkeypatch
    ):
        monkeypatch.setattr(ws_mod, "TRAFFIC_LIVE_PUSH_SECONDS", FAST_PUSH)
        app = _app(env["engine"])
        _, admin_token, _ = env["admin"]
        sock = await _socket(app, admin_token, "events.public")
        await sock.open()

        _send(sock, {"type": "subscribe", "channel": TRAFFIC_LIVE_CHANNEL})
        assert await sock.frame() == {
            "type": "subscribed",
            "channel": TRAFFIC_LIVE_CHANNEL,
        }
        assert (await sock.frame())["type"] == TRAFFIC_LIVE_CHANNEL

        _send(sock, {"type": "unsubscribe", "channel": TRAFFIC_LIVE_CHANNEL})
        await _frame_of(sock, "unsubscribed")
        # The push task is gone: only the ping's answer comes next, however
        # many push intervals pass before it.
        _send(sock, {"type": "ping"})
        assert (await sock.frame())["type"] == "pong"
        await asyncio.sleep(10 * FAST_PUSH)
        _send(sock, {"type": "ping"})
        assert (await sock.frame())["type"] == "pong"
        await sock.hang_up()

    async def test_losing_the_permission_stops_the_push(self, env, monkeypatch):
        monkeypatch.setattr(ws_mod, "TRAFFIC_LIVE_PUSH_SECONDS", FAST_PUSH)
        engine = env["engine"]
        bob_id, bob_token, _ = env["bob"]
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            await add_user_to_group(session, env["viewers"], bob_id)
        app = _app(engine)
        sock = await _socket(app, bob_token, f"events.public,{TRAFFIC_LIVE_CHANNEL}")
        await sock.open()
        assert (await sock.frame())["type"] == TRAFFIC_LIVE_CHANNEL

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            await remove_user_from_group(session, env["viewers"], bob_id)
        frame = await _frame_of(sock, "unsubscribed")
        assert frame == {
            "type": "unsubscribed",
            "channel": TRAFFIC_LIVE_CHANNEL,
            "reason": "permission",
        }
        # The socket stays open for its other channels, with no more pushes.
        _send(sock, {"type": "ping"})
        assert (await sock.frame())["type"] == "pong"
        await asyncio.sleep(10 * FAST_PUSH)
        _send(sock, {"type": "ping"})
        assert (await sock.frame())["type"] == "pong"
        await sock.hang_up()

    async def test_hanging_up_cancels_the_push(self, env, monkeypatch):
        monkeypatch.setattr(ws_mod, "TRAFFIC_LIVE_PUSH_SECONDS", FAST_PUSH)
        app = _app(env["engine"])
        _, admin_token, _ = env["admin"]

        def pushers():
            return [
                t
                for t in asyncio.all_tasks()
                if not t.done() and "push_traffic_live" in t.get_coro().__qualname__
            ]

        sock = await _socket(app, admin_token, TRAFFIC_LIVE_CHANNEL)
        await sock.open()
        assert (await sock.frame())["type"] == TRAFFIC_LIVE_CHANNEL
        assert len(pushers()) == 1
        await sock.hang_up()
        for _ in range(100):
            if not pushers():
                break
            await asyncio.sleep(0)
        assert pushers() == []


# =============================================================================
# ws.messages
# =============================================================================


class TestWsMessages:
    async def test_messages_are_counted_each_way(self, env, counters):
        app = _app(env["engine"])
        _, alice_token, _ = env["alice"]
        sock = await _socket(app, alice_token, "events.public")
        await sock.open()
        _send(sock, {"type": "ping"})
        _send(sock, {"type": "made-up"})
        _send(sock, {"type": ["not", "a", "string"]})
        _send(sock, {"type": "subscribe", "channel": "events.market.prices"})
        _send(sock, {"type": "unsubscribe", "channel": "events.market.prices"})
        assert (await sock.frame())["type"] == "pong"
        assert (await sock.frame())["type"] == "subscribed"
        assert (await sock.frame())["type"] == "unsubscribed"
        await sock.hang_up()

        assert _ws_messages(counters) == {
            ("in", "ping"): 1,
            ("in", "other"): 2,
            ("in", "subscribe"): 1,
            ("in", "unsubscribe"): 1,
            ("out", "connected"): 1,
            ("out", "pong"): 1,
            ("out", "subscribed"): 1,
            ("out", "unsubscribed"): 1,
        }

    async def test_a_message_that_is_not_an_object_is_an_error(self, env, counters):
        app = _app(env["engine"])
        _, alice_token, _ = env["alice"]
        sock = await _socket(app, alice_token, "events.public")
        await sock.open()
        for message in (["ping"], "ping", 7, None):
            _send(sock, message)
            frame = await sock.frame()
            assert frame["type"] == "error", frame
        _send(sock, {"type": "subscribe", "channel": ["events.public"]})
        assert (await sock.frame())["type"] == "error"
        # The handler is still there.
        assert await sock.ping()
        await sock.hang_up()
        assert _ws_messages(counters)[("in", "other")] == 4

    async def test_pushes_are_counted(self, env, counters):
        app = _app(env["engine"])
        _, admin_token, _ = env["admin"]
        sock = await _socket(app, admin_token, TRAFFIC_LIVE_CHANNEL)
        await sock.open()
        assert (await sock.frame())["type"] == TRAFFIC_LIVE_CHANNEL
        await sock.hang_up()
        counted = _ws_messages(counters)
        assert counted[("out", TRAFFIC_LIVE_CHANNEL)] >= 1
        assert counted[("out", "connected")] == 1

    async def test_bus_events_count_as_event(self, counters):
        manager = ConnectionManager()
        websocket = AsyncMock()
        websocket.client_state = WebSocketState.CONNECTED
        await manager.connect(websocket, {"events.public"}, user_id=1)
        event = TxEvent(
            event_type=EventType.USER_REGISTERED,
            category=EventCategory.USER,
            channel="events.public",
            data={},
        )
        assert await manager.send_event(websocket, event)
        assert await manager.send_json(websocket, {"type": "something-new"})
        websocket.client_state = WebSocketState.DISCONNECTED
        assert not await manager.send_json(websocket, {"type": "pong"})
        assert _ws_messages(counters) == {
            ("out", "event"): 1,
            ("out", "other"): 1,
        }

    async def test_nothing_is_counted_without_counters(self):
        previous = traffic.get_traffic_counters()
        traffic.set_traffic_counters(None)
        try:
            ws_mod.count_ws_message("in", "ping")  # must not raise
        finally:
            traffic.set_traffic_counters(previous)
