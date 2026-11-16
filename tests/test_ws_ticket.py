"""
Tests for single-use WebSocket tickets (``POST /ws/ticket``, ``?ticket=``).

The store is tested on its own (process-local and on Redis via fakeredis,
including two simulated workers sharing one server), then end to end through
the router: the HTTP endpoint issues a ticket and a real ASGI WebSocket
handshake on the same event loop redeems it.
"""

import asyncio
import json
import logging
from datetime import datetime, timezone

import email_validator
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from txwtf.api import websocket as ws_mod
from txwtf.api.websocket import (
    WS_CLOSE_UNAUTHORIZED,
    CredentialQueryRedactor,
    get_websocket_router,
    redact_credential_query,
)
from txwtf.core import (
    authorized_session_deactivate,
    authorized_session_launch,
    register_user,
)
from txwtf.core import events as events_mod
from txwtf.core import ws_ticket as ticket_mod
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.events import MemoryBackend, init_event_bus, shutdown_event_bus
from txwtf.core.ws_ticket import (
    TICKET_PREFIX,
    WS_TICKET_TTL_SECONDS,
    WsTicketStore,
    WsTicketStoreFull,
)

email_validator.TEST_ENVIRONMENT = True

# One event loop for the module, so the database (and the users in it) can be
# built once rather than per test: registering a user hashes a password.
pytestmark = pytest.mark.asyncio(loop_scope="module")

JWT_SECRET = "ws-ticket-test-secret-0123456789abcdef"
JWT_ALGORITHM = "HS256"
BROWSER_ORIGIN = "https://cyberpcangel.com"


def _fakeredis():
    try:
        import fakeredis
        import fakeredis.aioredis as fakeaioredis
    except ImportError:  # pragma: no cover - dev dependency
        pytest.skip("fakeredis not available")
    return fakeredis, fakeaioredis


class FakeClock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class FailingRedis:
    """A Redis client whose every call fails, as one that went away does."""

    async def set(self, *args, **kwargs):
        raise ConnectionError("redis down")

    async def getdel(self, *args, **kwargs):
        raise ConnectionError("redis down")


# =============================================================================
# The store
# =============================================================================


class TestLocalStore:
    async def test_issue_then_consume_once(self):
        store = WsTicketStore()
        ticket = await store.issue(7, "sess-7", ["events.user.7"])
        assert ticket.startswith(TICKET_PREFIX)
        assert len(ticket) > 40

        grant = await store.consume(ticket)
        assert grant is not None
        assert grant.user_id == 7
        assert grant.session_uuid == "sess-7"
        assert grant.channels == frozenset({"events.user.7"})

        assert await store.consume(ticket) is None

    async def test_unbound_ticket_has_no_channel_scope(self):
        store = WsTicketStore()
        grant = await store.consume(await store.issue(7, "sess-7"))
        assert grant is not None and grant.channels is None

    async def test_tickets_are_unique(self):
        store = WsTicketStore()
        tickets = {await store.issue(1, "s") for _ in range(200)}
        assert len(tickets) == 200

    async def test_expired_ticket_is_refused(self):
        clock = FakeClock()
        store = WsTicketStore(clock=clock)
        ticket = await store.issue(7, "sess-7")
        clock.now += WS_TICKET_TTL_SECONDS
        assert await store.consume(ticket) is None
        # Gone, not merely refused: it does not come back if the clock does.
        clock.now -= WS_TICKET_TTL_SECONDS
        assert await store.consume(ticket) is None

    async def test_ticket_valid_until_just_before_expiry(self):
        clock = FakeClock()
        store = WsTicketStore(clock=clock)
        ticket = await store.issue(7, "sess-7")
        clock.now += WS_TICKET_TTL_SECONDS - 0.5
        assert await store.consume(ticket) is not None

    @pytest.mark.parametrize(
        "value",
        [None, "", "wst_", "not-a-ticket", 12345, "wst_" + "a" * 200, b"wst_abc"],
    )
    async def test_garbage_is_refused(self, value):
        store = WsTicketStore()
        await store.issue(7, "sess-7")
        assert await store.consume(value) is None

    async def test_concurrent_consumes_grant_once(self):
        store = WsTicketStore()
        ticket = await store.issue(7, "sess-7")
        grants = await asyncio.gather(*(store.consume(ticket) for _ in range(25)))
        assert sum(g is not None for g in grants) == 1

    async def test_full_local_map_refuses_then_recovers(self, monkeypatch):
        monkeypatch.setattr(ticket_mod, "MAX_LOCAL_TICKETS", 3)
        clock = FakeClock()
        store = WsTicketStore(clock=clock)
        for _ in range(3):
            await store.issue(1, "s")
        with pytest.raises(WsTicketStoreFull):
            await store.issue(1, "s")
        # Expired tickets are swept on the next issue, freeing the space.
        clock.now += WS_TICKET_TTL_SECONDS + 1
        await store.issue(1, "s")
        assert len(store._local) == 1


class TestRedisStore:
    async def test_redis_keeps_only_a_hash_with_a_ttl(self):
        _, fakeaioredis = _fakeredis()
        client = fakeaioredis.FakeRedis(decode_responses=True)
        store = WsTicketStore(redis=client)
        ticket = await store.issue(7, "sess-7", ["events.user.7"])

        keys = await client.keys("*")
        assert len(keys) == 1
        assert ticket not in keys[0]
        assert ticket not in await client.get(keys[0])
        ttl = await client.ttl(keys[0])
        assert 0 < ttl <= WS_TICKET_TTL_SECONDS
        # Nothing went to the process-local map.
        assert not store._local

        assert (await store.consume(ticket)).user_id == 7
        assert await client.keys("*") == []
        assert await store.consume(ticket) is None

    async def test_redeemed_on_another_worker(self):
        fakeredis, fakeaioredis = _fakeredis()
        server = fakeredis.FakeServer()
        # The event bus's client does not decode responses; the cluster's
        # does. A ticket has to survive either.
        worker_a = WsTicketStore(redis=fakeaioredis.FakeRedis(server=server))
        worker_b = WsTicketStore(
            redis=fakeaioredis.FakeRedis(server=server, decode_responses=True)
        )
        ticket = await worker_a.issue(7, "sess-7", ["events.user.7"])

        grant = await worker_b.consume(ticket)
        assert grant is not None
        assert grant.user_id == 7
        assert grant.channels == frozenset({"events.user.7"})
        assert await worker_a.consume(ticket) is None
        assert await worker_b.consume(ticket) is None

    async def test_race_across_workers_grants_once(self):
        fakeredis, fakeaioredis = _fakeredis()
        server = fakeredis.FakeServer()
        workers = [
            WsTicketStore(redis=fakeaioredis.FakeRedis(server=server)) for _ in range(4)
        ]
        for _ in range(20):
            ticket = await workers[0].issue(7, "sess-7")
            grants = await asyncio.gather(
                *(w.consume(ticket) for w in workers for _ in range(3))
            )
            assert sum(g is not None for g in grants) == 1

    async def test_redis_write_failure_falls_back_to_local(self, caplog):
        store = WsTicketStore(redis=FailingRedis())
        with caplog.at_level(logging.WARNING, logger=ticket_mod.__name__):
            ticket = await store.issue(7, "sess-7")
        assert len(store._local) == 1
        # Redeemed from the local map before Redis is consulted.
        assert (await store.consume(ticket)).user_id == 7
        assert await store.consume(ticket) is None
        assert all(ticket not in r.getMessage() for r in caplog.records)

    async def test_redis_read_failure_refuses(self):
        _, fakeaioredis = _fakeredis()
        healthy = WsTicketStore(redis=fakeaioredis.FakeRedis())
        ticket = await healthy.issue(7, "sess-7")
        broken = WsTicketStore(redis=FailingRedis())
        assert await broken.consume(ticket) is None

    async def test_redis_expiry_is_honoured(self):
        _, fakeaioredis = _fakeredis()
        clock = FakeClock()
        store = WsTicketStore(redis=fakeaioredis.FakeRedis(), clock=clock)
        ticket = await store.issue(7, "sess-7")
        clock.now += WS_TICKET_TTL_SECONDS + 1
        assert await store.consume(ticket) is None


class TestSharedRedisClient:
    async def test_none_without_cluster_or_redis_bus(self, monkeypatch):
        from txwtf.core.cluster import ClusterCoordinator

        monkeypatch.setattr(
            "txwtf.core.cluster.get_cluster", lambda: ClusterCoordinator()
        )
        monkeypatch.setattr(events_mod, "_event_bus", None)
        assert ticket_mod.shared_redis_client() is None

    async def test_prefers_the_cluster_client(self, monkeypatch):
        sentinel = object()

        class Cluster:
            redis = sentinel

        monkeypatch.setattr("txwtf.core.cluster.get_cluster", lambda: Cluster())
        assert ticket_mod.shared_redis_client() is sentinel

    async def test_uses_the_event_bus_redis(self, monkeypatch):
        from txwtf.core.cluster import ClusterCoordinator
        from txwtf.core.events import EventBus, RedisBackend

        monkeypatch.setattr(
            "txwtf.core.cluster.get_cluster", lambda: ClusterCoordinator()
        )
        backend = RedisBackend()
        sentinel = object()
        backend._redis = sentinel
        backend._connected = True
        monkeypatch.setattr(events_mod, "_event_bus", EventBus(backend))
        assert ticket_mod.shared_redis_client() is sentinel
        # A bus that is not connected is not a store.
        backend._connected = False
        assert ticket_mod.shared_redis_client() is None


# =============================================================================
# Log redaction
# =============================================================================


class TestRedaction:
    async def test_redacts_token_and_ticket_values(self):
        line = "/ws/events?channels=events.user.1&token=eyJ.a.b&ticket=wst_xyz"
        out = redact_credential_query(line)
        assert "eyJ.a.b" not in out and "wst_xyz" not in out
        assert "channels=events.user.1" in out
        assert out.count("[redacted]") == 2

    async def test_filter_rewrites_uvicorn_style_args(self):
        record = logging.LogRecord(
            "uvicorn.error",
            logging.INFO,
            __file__,
            1,
            '%s - "WebSocket %s" [accepted]',
            ("127.0.0.1:5000", "/ws/events?ticket=wst_secret&channels=x"),
            None,
        )
        assert CredentialQueryRedactor().filter(record)
        message = record.getMessage()
        assert "wst_secret" not in message
        assert "ticket=[redacted]&channels=x" in message

    async def test_filter_keeps_format_placeholders(self):
        record = logging.LogRecord(
            "uvicorn.error", logging.INFO, __file__, 1, "token=%s", ("x",), None
        )
        CredentialQueryRedactor().filter(record)
        assert record.getMessage() == "token=x"

    async def test_router_installs_the_filter_once(self):
        get_websocket_router(None, JWT_SECRET, JWT_ALGORITHM)
        get_websocket_router(None, JWT_SECRET, JWT_ALGORITHM)
        for name in ("uvicorn.error", "uvicorn.access"):
            filters = logging.getLogger(name).filters
            assert sum(isinstance(f, CredentialQueryRedactor) for f in filters) == 1


# =============================================================================
# End to end through the router
# =============================================================================


class FakeRequest:
    referrer = "localhost"
    user_agent = "test-agent"
    endpoint = "/test"
    remote_addr = "127.0.0.1"
    headers = {}


async def _new_session(engine, user_id):
    """A fresh ``AuthorizedSession``: (user_id, token, session uuid)."""
    async with get_session(engine) as session:
        session_payload = await authorized_session_launch(
            session, user_id, JWT_SECRET, JWT_ALGORITHM
        )
    return user_id, session_payload["token"], session_payload["uuid"]


async def _make_user(engine, username):
    async with get_session(engine) as session:
        password = "TestPass123$!"
        user = await register_user(
            session,
            username,
            password,
            password,
            f"Test {username}",
            f"{username}@test.com",
            FakeRequest(),
            datetime.now(timezone.utc),
        )
        user_id = user.id
    return await _new_session(engine, user_id)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def db():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    # The first user registered becomes the instance admin (and may read
    # every channel), so alice and bob come after it.
    users = {name: await _make_user(engine, name) for name in ("admin", "alice", "bob")}
    try:
        yield {"engine": engine, **users}
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(loop_scope="module")
async def env(db):
    """The shared database plus a per-test event bus.

    Tests that revoke a session revoke one of their own (``_new_session``),
    since the users' default sessions are shared by the whole module.
    """
    await init_event_bus(backend=MemoryBackend())
    ws_mod._token_origins_warned.clear()
    try:
        yield db
    finally:
        await shutdown_event_bus()


def _app(engine, store):
    app = FastAPI()
    app.include_router(
        get_websocket_router(engine, JWT_SECRET, JWT_ALGORITHM, ticket_store=store)
    )
    return app


async def _issue(app, token, json_body=None):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return await client.post("/ws/ticket", headers=headers, json=json_body)


async def _ticket(app, token, channels=None):
    resp = await _issue(app, token, {"channels": channels} if channels else None)
    assert resp.status_code == 200, resp.text
    return resp.json()["ticket"]


class WsResult:
    def __init__(self, messages):
        self.messages = messages
        self.accepted = any(m["type"] == "websocket.accept" for m in messages)
        self.frames = [
            json.loads(m["text"]) for m in messages if m["type"] == "websocket.send"
        ]
        closes = [m for m in messages if m["type"] == "websocket.close"]
        self.close_code = closes[0].get("code") if closes else None

    @property
    def connected(self):
        return self.frames[0] if self.frames else None


async def _connect(app, path, query="", headers=(), then_send=()):
    """Drive one WebSocket handshake through the ASGI app on this loop.

    After the server's first frame the client sends each of ``then_send`` in
    turn (one per server frame), then hangs up.
    """
    inbox: asyncio.Queue = asyncio.Queue()
    inbox.put_nowait({"type": "websocket.connect"})
    script = list(then_send)
    messages = []

    async def receive():
        return await inbox.get()

    async def send(message):
        messages.append(message)
        if message["type"] == "websocket.send":
            if script:
                inbox.put_nowait(
                    {"type": "websocket.receive", "text": json.dumps(script.pop(0))}
                )
            else:
                inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})

    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "ws",
        "http_version": "1.1",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query.encode(),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "subprotocols": [],
    }
    await asyncio.wait_for(app(scope, receive, send), timeout=10)
    return WsResult(messages)


class TestTicketEndpoint:
    async def test_requires_a_session(self, env):
        app = _app(env["engine"], WsTicketStore())
        assert (await _issue(app, None)).status_code in (401, 403)
        assert (await _issue(app, "not-a-jwt")).status_code == 401

    async def test_returns_ticket_and_expiry_uncached(self, env):
        app = _app(env["engine"], WsTicketStore())
        resp = await _issue(app, env["alice"][1])
        assert resp.status_code == 200
        body = resp.json()
        assert set(body) == {"ticket", "expires_in"}
        assert body["ticket"].startswith(TICKET_PREFIX)
        assert body["expires_in"] == WS_TICKET_TTL_SECONDS
        assert resp.headers["cache-control"] == "no-store"

    async def test_revoked_session_cannot_get_a_ticket(self, env):
        user_id, token, session_uuid = await _new_session(
            env["engine"], env["alice"][0]
        )
        async with get_session(env["engine"], user_id=user_id) as session:
            await authorized_session_deactivate(session, session_uuid)
        app = _app(env["engine"], WsTicketStore())
        assert (await _issue(app, token)).status_code == 401

    @pytest.mark.parametrize(
        "channels",
        [
            [],
            ["  "],
            ["x" * 300],
            [f"events.c{i}" for i in range(101)],
            "events.public",
        ],
    )
    async def test_rejects_malformed_channels(self, env, channels):
        app = _app(env["engine"], WsTicketStore())
        resp = await _issue(app, env["alice"][1], {"channels": channels})
        assert resp.status_code == 422

    async def test_store_full_is_503(self, env, monkeypatch):
        monkeypatch.setattr(ticket_mod, "MAX_LOCAL_TICKETS", 1)
        app = _app(env["engine"], WsTicketStore())
        assert (await _issue(app, env["alice"][1])).status_code == 200
        resp = await _issue(app, env["alice"][1])
        assert resp.status_code == 503
        assert resp.headers["retry-after"] == "5"


class TestTicketHandshake:
    async def test_ticket_authenticates_once(self, env):
        alice_id, token, _ = env["alice"]
        app = _app(env["engine"], WsTicketStore())
        ticket = await _ticket(app, token)
        channels = f"events.public,events.user.{alice_id},notifications.user.{alice_id}"

        first = await _connect(
            app, "/ws/events", f"channels={channels}&ticket={ticket}"
        )
        assert first.connected["type"] == "connected"
        assert first.connected["user_id"] == alice_id
        assert set(first.connected["channels"]) == set(channels.split(","))

        again = await _connect(
            app, "/ws/events", f"channels={channels}&ticket={ticket}"
        )
        assert again.accepted
        assert again.close_code == WS_CLOSE_UNAUTHORIZED
        assert again.frames == []

    async def test_expired_ticket(self, env):
        clock = FakeClock()
        app = _app(env["engine"], WsTicketStore(clock=clock))
        ticket = await _ticket(app, env["alice"][1])
        clock.now += WS_TICKET_TTL_SECONDS + 1
        result = await _connect(app, "/ws/events", f"ticket={ticket}")
        assert result.close_code == WS_CLOSE_UNAUTHORIZED

    async def test_unknown_and_empty_tickets(self, env):
        app = _app(env["engine"], WsTicketStore())
        for value in ("wst_nope", ""):
            result = await _connect(app, "/ws/events", f"ticket={value}")
            assert result.close_code == WS_CLOSE_UNAUTHORIZED

    async def test_session_revoked_after_issue(self, env):
        alice_id, token, session_uuid = await _new_session(
            env["engine"], env["alice"][0]
        )
        app = _app(env["engine"], WsTicketStore())
        ticket = await _ticket(app, token)
        async with get_session(env["engine"], user_id=alice_id) as session:
            await authorized_session_deactivate(session, session_uuid)
        result = await _connect(
            app, "/ws/events", f"channels=events.user.{alice_id}&ticket={ticket}"
        )
        assert result.close_code == WS_CLOSE_UNAUTHORIZED
        assert result.frames == []

    async def test_ticket_wins_over_token(self, env):
        app = _app(env["engine"], WsTicketStore())
        result = await _connect(
            app, "/ws/events", f"ticket=wst_bogus&token={env['alice'][1]}"
        )
        assert result.close_code == WS_CLOSE_UNAUTHORIZED

    async def test_other_users_channels_are_not_granted(self, env):
        alice_id, token, _ = env["alice"]
        bob_id = env["bob"][0]
        app = _app(env["engine"], WsTicketStore())

        only_bob = await _connect(
            app,
            "/ws/events",
            f"channels=events.user.{bob_id}&ticket={await _ticket(app, token)}",
        )
        assert only_bob.close_code == 4003
        assert not only_bob.accepted

        mixed = await _connect(
            app,
            "/ws/events",
            f"channels=events.user.{alice_id},events.bank.{bob_id}"
            f"&ticket={await _ticket(app, token)}",
        )
        assert mixed.connected["channels"] == [f"events.user.{alice_id}"]

    async def test_channel_bound_ticket(self, env):
        alice_id, token, _ = env["alice"]
        app = _app(env["engine"], WsTicketStore())
        bound = [f"notifications.user.{alice_id}"]

        # No channels= means the ticket's channels.
        result = await _connect(
            app,
            "/ws/events",
            f"ticket={await _ticket(app, token, bound)}",
            then_send=[
                {"type": "subscribe", "channel": "events.public"},
            ],
        )
        assert result.connected["channels"] == bound
        assert result.connected["user_id"] == alice_id
        # The scope holds for later subscribes too, even to public channels.
        assert result.frames[1] == {
            "type": "error",
            "message": "Channel not allowed: events.public",
        }

        # A channel the user may read, but outside the ticket's scope.
        outside = await _connect(
            app,
            "/ws/events",
            f"channels=events.user.{alice_id}"
            f"&ticket={await _ticket(app, token, bound)}",
        )
        assert outside.close_code == 4003

    async def test_binding_cannot_widen_access(self, env):
        token = env["alice"][1]
        bob_id = env["bob"][0]
        app = _app(env["engine"], WsTicketStore())
        ticket = await _ticket(app, token, [f"events.user.{bob_id}", "events"])
        result = await _connect(app, "/ws/events", f"ticket={ticket}")
        assert result.close_code == 4003

    async def test_user_and_market_routes_take_tickets(self, env):
        alice_id, token, _ = env["alice"]
        app = _app(env["engine"], WsTicketStore())

        user = await _connect(
            app, f"/ws/user/{alice_id}", f"ticket={await _ticket(app, token)}"
        )
        assert user.connected["user_id"] == alice_id
        assert f"events.bank.{alice_id}" in user.connected["channels"]

        other = await _connect(
            app, f"/ws/user/{env['bob'][0]}", f"ticket={await _ticket(app, token)}"
        )
        assert other.close_code == 4003

        market = await _connect(
            app, "/ws/market", f"ticket={await _ticket(app, token)}"
        )
        assert "events.market.trades" in market.connected["channels"]

        reused = await _connect(app, "/ws/market", "ticket=wst_used")
        assert reused.close_code == WS_CLOSE_UNAUTHORIZED

    async def test_two_workers_share_tickets_through_redis(self, env):
        fakeredis, fakeaioredis = _fakeredis()
        server = fakeredis.FakeServer()
        worker_a = _app(
            env["engine"], WsTicketStore(redis=fakeaioredis.FakeRedis(server=server))
        )
        worker_b = _app(
            env["engine"], WsTicketStore(redis=fakeaioredis.FakeRedis(server=server))
        )
        alice_id, token, _ = env["alice"]
        ticket = await _ticket(worker_a, token)
        query = f"channels=events.user.{alice_id}&ticket={ticket}"

        on_b = await _connect(worker_b, "/ws/events", query)
        assert on_b.connected["user_id"] == alice_id
        on_a = await _connect(worker_a, "/ws/events", query)
        assert on_a.close_code == WS_CLOSE_UNAUTHORIZED

    async def test_credentials_never_logged(self, env, caplog):
        alice_id, token, _ = env["alice"]
        app = _app(env["engine"], WsTicketStore())
        with caplog.at_level(logging.DEBUG):
            ticket = await _ticket(app, token)
            await _connect(app, "/ws/events", f"ticket={ticket}")
            await _connect(app, "/ws/events", f"ticket={ticket}")
            await _connect(
                app, "/ws/events", f"token={token}", headers=[("Origin", "x")]
            )
        for record in caplog.records:
            message = record.getMessage()
            assert ticket not in message
            assert token not in message


class TestTokenCompatibility:
    async def test_token_authenticates(self, env):
        # Regression: the token path called decode_jwt with its arguments
        # swapped and looked up a claim the JWT does not have, so every
        # ?token= socket silently came up anonymous.
        alice_id, token, _ = env["alice"]
        app = _app(env["engine"], WsTicketStore())
        result = await _connect(
            app, "/ws/events", f"channels=events.user.{alice_id}&token={token}"
        )
        assert result.connected["user_id"] == alice_id
        assert result.connected["channels"] == [f"events.user.{alice_id}"]

    async def test_bad_or_revoked_token_is_anonymous(self, env):
        alice_id, token, session_uuid = await _new_session(
            env["engine"], env["alice"][0]
        )
        app = _app(env["engine"], WsTicketStore())
        result = await _connect(app, "/ws/events", "token=garbage")
        assert result.connected["user_id"] is None
        assert result.connected["channels"] == ["events.public"]

        async with get_session(env["engine"], user_id=alice_id) as session:
            await authorized_session_deactivate(session, session_uuid)
        result = await _connect(
            app, "/ws/events", f"channels=events.user.{alice_id}&token={token}"
        )
        assert result.close_code == 4003

    async def test_browser_token_use_logs_a_deprecation_once(self, env, caplog):
        token = env["alice"][1]
        app = _app(env["engine"], WsTicketStore())
        with caplog.at_level(logging.WARNING, logger=ws_mod.__name__):
            for _ in range(3):
                await _connect(
                    app,
                    "/ws/events",
                    f"token={token}",
                    headers=[("Origin", BROWSER_ORIGIN)],
                )
            await _connect(app, "/ws/events", f"token={token}")
        warnings = [r for r in caplog.records if "Deprecated" in r.getMessage()]
        assert len(warnings) == 1
        assert BROWSER_ORIGIN in warnings[0].getMessage()
        assert "/ws/ticket" in warnings[0].getMessage()


# =============================================================================
# CORS on the real app
# =============================================================================


class TestTicketCors:
    @pytest_asyncio.fixture(loop_scope="module")
    async def app(self):
        from txwtf.api import create_app

        app = create_app(origins=[BROWSER_ORIGIN])
        try:
            yield app
        finally:
            # Without a lifespan the engine is never attached as app._engine,
            # but the request-logging middleware holds it (and has used it).
            engines = {
                m.kwargs.get("engine")
                for m in app.user_middleware
                if m.kwargs.get("engine") is not None
            }
            for engine in engines:
                await engine.dispose()

    async def test_route_is_mounted(self, app):
        # Checked through the published schema rather than app.routes: newer
        # FastAPI keeps an included router as one nested entry there instead
        # of flattening its routes.
        assert "post" in app.openapi()["paths"]["/ws/ticket"]

    async def test_preflight_from_allowed_origin(self, app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.options(
                "/ws/ticket",
                headers={
                    "Origin": BROWSER_ORIGIN,
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization, content-type",
                },
            )
        assert resp.status_code == 200
        assert resp.headers["access-control-allow-origin"] == BROWSER_ORIGIN
        assert "POST" in resp.headers["access-control-allow-methods"]
        allowed = resp.headers["access-control-allow-headers"].lower()
        assert "authorization" in allowed

    async def test_preflight_from_other_origin_is_refused(self, app):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.options(
                "/ws/ticket",
                headers={
                    "Origin": "https://evil.example",
                    "Access-Control-Request-Method": "POST",
                    "Access-Control-Request-Headers": "authorization",
                },
            )
        assert resp.status_code == 400
        assert "access-control-allow-origin" not in resp.headers

    async def test_errors_are_readable_cross_origin(self, app):
        # A browser client has to be able to read a 401 to know to sign in
        # again, so the refusal carries the CORS header too.
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.post("/ws/ticket", headers={"Origin": BROWSER_ORIGIN})
        assert resp.status_code in (401, 403)
        assert resp.headers["access-control-allow-origin"] == BROWSER_ORIGIN
