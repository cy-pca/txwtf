"""
Tests for closing open WebSockets when their session stops being usable.

A socket authenticates once, at the handshake. ``SessionWatcher`` keeps it
tied to its ``AuthorizedSession`` afterwards: a revocation announced on the
event bus closes it within moments, and a periodic batched re-check catches
expiry, disabled users and anything the bus missed. Either way the socket is
closed with 4001.

Sockets are held open through the ASGI app on the test's own event loop, as
in ``tests/test_ws_ticket.py``.
"""

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from fastapi import FastAPI
from sqlmodel import select

from tests.test_ws_ticket import (
    JWT_ALGORITHM,
    JWT_SECRET,
    _make_user,
    _new_session,
    _ticket,
)
from txwtf import core as core_mod
from txwtf.api import websocket as ws_mod
from txwtf.api.websocket import (
    WS_CLOSE_UNAUTHORIZED,
    SessionWatcher,
    get_websocket_router,
)
from txwtf.core import (
    authorized_session_deactivate,
    authorized_session_launch,
    authorized_sessions_live,
)
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.events import (
    SESSION_REVOCATION_CHANNEL,
    EventType,
    MemoryBackend,
    emit_sessions_revoked,
    emit_user_event,
    get_event_bus,
    init_event_bus,
    shutdown_event_bus,
)
from txwtf.core.fed_auth import terminate_user_sessions
from txwtf.core.model import AuthorizedSession, User
from txwtf.core.ws_ticket import WsTicketStore

pytestmark = pytest.mark.asyncio(loop_scope="module")

# Long enough that only a revocation announcement can close a socket within
# a test; tests of the periodic check pass a short one.
NO_PERIODIC_CHECK = 3600.0
FAST_PERIODIC_CHECK = 0.05


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def db():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    # The first user registered becomes the instance admin. carol and dave
    # are only for tests that disable a user or end all of a user's sessions.
    users = {
        name: await _make_user(engine, name)
        for name in ("admin", "alice", "bob", "carol", "dave")
    }
    try:
        yield {"engine": engine, **users}
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(loop_scope="module")
async def env(db):
    """The shared database plus a per-test event bus.

    Tests revoke sessions of their own (``_new_session``), since the users'
    default sessions are shared by the whole module.
    """
    await init_event_bus(backend=MemoryBackend())
    try:
        yield db
    finally:
        await shutdown_event_bus()


def _app(engine, interval=NO_PERIODIC_CHECK):
    router = get_websocket_router(
        engine,
        JWT_SECRET,
        JWT_ALGORITHM,
        ticket_store=WsTicketStore(),
        session_check_interval=interval,
    )
    app = FastAPI()
    app.include_router(router)
    return app, router.session_watcher


class LiveSocket:
    """A WebSocket held open through the ASGI app on this loop.

    Unlike ``_connect`` in test_ws_ticket.py, which hangs up after the
    server's first frame, this one stays connected until the server closes
    it or the test calls :meth:`hang_up`.
    """

    def __init__(self, app, path, query=""):
        self._inbox: asyncio.Queue = asyncio.Queue()
        self._outbox: asyncio.Queue = asyncio.Queue()
        self._inbox.put_nowait({"type": "websocket.connect"})
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "http_version": "1.1",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": query.encode(),
            "headers": [],
            "client": ("127.0.0.1", 50000),
            "server": ("testserver", 80),
            "subprotocols": [],
        }
        self.task = asyncio.create_task(app(scope, self._inbox.get, self._outbox.put))

    async def _next(self, timeout=5.0):
        return await asyncio.wait_for(self._outbox.get(), timeout)

    async def open(self):
        """Wait for the handshake; returns the ``connected`` frame."""
        message = await self._next()
        assert message["type"] == "websocket.accept", message
        connected = json.loads((await self._next())["text"])
        assert connected["type"] == "connected", connected
        return connected

    async def frame(self, timeout=5.0):
        message = await self._next(timeout)
        assert message["type"] == "websocket.send", message
        return json.loads(message["text"])

    async def ping(self):
        """Round-trip a ping: only an open socket answers."""
        self._inbox.put_nowait(
            {"type": "websocket.receive", "text": json.dumps({"type": "ping"})}
        )
        return (await self.frame())["type"] == "pong"

    async def close_code(self, timeout=5.0):
        """Wait for the server to close the socket; returns the code."""
        while True:
            message = await self._next(timeout)
            if message["type"] == "websocket.close":
                await asyncio.wait_for(self.task, timeout)
                return message.get("code")

    async def hang_up(self):
        self._inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 5)


async def _listening():
    """Wait until a watcher has subscribed to revocation announcements."""
    backend = get_event_bus().backend
    for _ in range(500):
        if SESSION_REVOCATION_CHANNEL in backend._subscribers:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("no watcher subscribed to revocations")


async def _ticket_socket(app, token, channels):
    ticket = await _ticket(app, token)
    sock = LiveSocket(app, "/ws/events", f"channels={channels}&ticket={ticket}")
    await sock.open()
    return sock


async def _revoke(engine, user_id, session_uuid):
    async with get_session(engine, user_id=user_id) as session:
        await authorized_session_deactivate(session, session_uuid)


async def _update_session_row(engine, session_uuid, **fields):
    """Change a session behind the API's back, which announces nothing."""
    async with get_session(engine) as session:
        row = (
            await session.exec(
                select(AuthorizedSession).where(AuthorizedSession.uuid == session_uuid)
            )
        ).one()
        for name, value in fields.items():
            setattr(row, name, value)
        session.add(row)
        await session.commit()


async def _set_user_enabled(engine, user_id, enabled):
    async with get_session(engine) as session:
        user = (await session.exec(select(User).where(User.id == user_id))).one()
        user.enabled = enabled
        session.add(user)
        await session.commit()


# =============================================================================
# Revocation, announced on the bus
# =============================================================================


class TestRevocationClosesSockets:
    async def test_revoking_closes_a_ticket_socket(self, env):
        alice_id, token, session_uuid = await _new_session(
            env["engine"], env["alice"][0]
        )
        app, watcher = _app(env["engine"])
        sock = await _ticket_socket(app, token, f"events.user.{alice_id}")
        assert watcher.session_uuids() == {session_uuid}
        await _listening()

        await _revoke(env["engine"], alice_id, session_uuid)

        assert await sock.close_code() == WS_CLOSE_UNAUTHORIZED
        # The background task stops with the last socket.
        assert watcher.session_uuids() == set()
        assert watcher._task is None

    async def test_revoking_closes_a_token_socket(self, env):
        alice_id, token, session_uuid = await _new_session(
            env["engine"], env["alice"][0]
        )
        app, _ = _app(env["engine"])
        sock = LiveSocket(
            app, "/ws/events", f"channels=notifications.user.{alice_id}&token={token}"
        )
        assert (await sock.open())["user_id"] == alice_id
        await _listening()

        await _revoke(env["engine"], alice_id, session_uuid)

        assert await sock.close_code() == WS_CLOSE_UNAUTHORIZED

    async def test_only_the_revoked_sessions_sockets_close(self, env):
        engine = env["engine"]
        alice_id, alice_token, revoked_uuid = await _new_session(
            engine, env["alice"][0]
        )
        _, alice_other_token, kept_uuid = await _new_session(engine, alice_id)
        bob_id, bob_token, bob_uuid = env["bob"]
        app, watcher = _app(engine)

        doomed = await _ticket_socket(app, alice_token, f"events.user.{alice_id}")
        doomed_twin = await _ticket_socket(app, alice_token, "events.public")
        alice_other = await _ticket_socket(
            app, alice_other_token, f"events.user.{alice_id}"
        )
        bob = await _ticket_socket(app, bob_token, f"events.user.{bob_id}")
        anonymous = LiveSocket(app, "/ws/events", "channels=events.public")
        await anonymous.open()
        assert watcher.session_uuids() == {revoked_uuid, kept_uuid, bob_uuid}
        await _listening()

        await _revoke(engine, alice_id, revoked_uuid)

        # Every socket on the revoked session closes...
        assert await doomed.close_code() == WS_CLOSE_UNAUTHORIZED
        assert await doomed_twin.close_code() == WS_CLOSE_UNAUTHORIZED
        # ...and nothing else does: alice's other session, bob, anonymous.
        for sock in (alice_other, bob, anonymous):
            assert await sock.ping()
        assert watcher.session_uuids() == {kept_uuid, bob_uuid}

        # Bob's socket still streams bob's events.
        await emit_user_event(EventType.USER_UPDATED, bob_id, {"n": 1})
        event = await bob.frame()
        assert event["event_type"] == EventType.USER_UPDATED.value
        assert event["channel"] == f"events.user.{bob_id}"

        for sock in (alice_other, bob, anonymous):
            await sock.hang_up()
        assert watcher._task is None

    async def test_ending_all_of_a_users_sessions_closes_their_sockets(self, env):
        engine = env["engine"]
        dave_id = env["dave"][0]
        _, first_token, _ = await _new_session(engine, dave_id)
        _, second_token, _ = await _new_session(engine, dave_id)
        app, _ = _app(engine)
        first = await _ticket_socket(app, first_token, f"events.user.{dave_id}")
        second = await _ticket_socket(app, second_token, f"events.user.{dave_id}")
        await _listening()

        # A federated logout, or the peer being suspended.
        async with get_session(engine) as session:
            assert await terminate_user_sessions(session, dave_id) >= 2

        assert await first.close_code() == WS_CLOSE_UNAUTHORIZED
        assert await second.close_code() == WS_CLOSE_UNAUTHORIZED

    async def test_an_announcement_for_a_live_session_closes_nothing(self, env):
        alice_id, token, session_uuid = await _new_session(
            env["engine"], env["alice"][0]
        )
        app, watcher = _app(env["engine"])
        sock = await _ticket_socket(app, token, f"events.user.{alice_id}")
        await _listening()

        checked = asyncio.Event()
        real_check = watcher.check

        async def spy(session_uuids=None):
            marked = await real_check(session_uuids)
            checked.set()
            return marked

        watcher.check = spy
        # Not revoked: the database, not the message, decides.
        await emit_sessions_revoked([session_uuid])
        await asyncio.wait_for(checked.wait(), 5)

        assert await sock.ping()
        await sock.hang_up()


# =============================================================================
# The periodic re-check
# =============================================================================


class TestPeriodicCheck:
    async def test_expiry_mid_connection_closes_the_socket(self, env):
        alice_id, token, session_uuid = await _new_session(
            env["engine"], env["alice"][0]
        )
        app, _ = _app(env["engine"], FAST_PERIODIC_CHECK)
        sock = await _ticket_socket(app, token, f"events.user.{alice_id}")
        assert await sock.ping()

        await _update_session_row(
            env["engine"],
            session_uuid,
            expires_time=datetime.now(timezone.utc) - timedelta(seconds=1),
        )

        assert await sock.close_code() == WS_CLOSE_UNAUTHORIZED

    async def test_a_session_that_runs_out_closes_its_socket(self, env):
        engine = env["engine"]
        alice_id = env["alice"][0]
        async with get_session(engine) as session:
            payload = await authorized_session_launch(
                session,
                alice_id,
                JWT_SECRET,
                JWT_ALGORITHM,
                expire_delta=timedelta(seconds=3),
            )
        app, _ = _app(engine, FAST_PERIODIC_CHECK)
        sock = await _ticket_socket(app, payload["token"], f"events.user.{alice_id}")

        assert await sock.close_code(timeout=15) == WS_CLOSE_UNAUTHORIZED

    async def test_disabling_the_user_closes_the_socket(self, env):
        engine = env["engine"]
        carol_id = env["carol"][0]
        _, token, _ = await _new_session(engine, carol_id)
        app, _ = _app(engine, FAST_PERIODIC_CHECK)
        sock = await _ticket_socket(app, token, f"events.user.{carol_id}")

        await _set_user_enabled(engine, carol_id, False)
        try:
            assert await sock.close_code() == WS_CLOSE_UNAUTHORIZED
        finally:
            await _set_user_enabled(engine, carol_id, True)

    async def test_a_missed_announcement_is_caught(self, env):
        alice_id, token, session_uuid = await _new_session(
            env["engine"], env["alice"][0]
        )
        app, _ = _app(env["engine"], FAST_PERIODIC_CHECK)
        sock = await _ticket_socket(app, token, f"events.user.{alice_id}")

        await _update_session_row(env["engine"], session_uuid, active=False)

        assert await sock.close_code() == WS_CLOSE_UNAUTHORIZED

    async def test_a_failed_check_keeps_sockets_open(self, env, monkeypatch):
        alice_id, token, session_uuid = await _new_session(
            env["engine"], env["alice"][0]
        )
        app, watcher = _app(env["engine"])
        sock = await _ticket_socket(app, token, f"events.user.{alice_id}")
        await _update_session_row(env["engine"], session_uuid, active=False)

        async def database_down(*args, **kwargs):
            raise ConnectionError("database down")

        monkeypatch.setattr(ws_mod, "authorized_sessions_live", database_down)
        assert await watcher.check() == 0
        assert await sock.ping()

        monkeypatch.undo()
        assert await watcher.check() == 1
        assert await sock.close_code() == WS_CLOSE_UNAUTHORIZED

    async def test_interval_must_be_positive(self, env):
        for interval in (0, -1):
            with pytest.raises(ValueError):
                SessionWatcher(env["engine"], JWT_SECRET, interval)


# =============================================================================
# The pieces in txwtf.core
# =============================================================================


class TestSessionsLive:
    async def test_returns_only_usable_sessions(self, env):
        engine = env["engine"]
        alice_id = env["alice"][0]
        _, _, live = await _new_session(engine, alice_id)
        _, _, revoked = await _new_session(engine, alice_id)
        await _revoke(engine, alice_id, revoked)
        async with get_session(engine) as session:
            expired = (
                await authorized_session_launch(
                    session,
                    alice_id,
                    JWT_SECRET,
                    JWT_ALGORITHM,
                    cur_time=datetime.now(timezone.utc) - timedelta(hours=2),
                )
            )["uuid"]
            other_secret = (
                await authorized_session_launch(
                    session,
                    alice_id,
                    "another-instance-secret-0123456789abcdef",
                    JWT_ALGORITHM,
                )
            )["uuid"]

            assert await authorized_sessions_live(
                session,
                [live, revoked, expired, other_secret, "no-such-session"],
                JWT_SECRET,
            ) == {live}
            assert await authorized_sessions_live(session, [], JWT_SECRET) == set()

    async def test_disabled_users_sessions_are_not_live(self, env):
        engine = env["engine"]
        carol_id = env["carol"][0]
        _, _, session_uuid = await _new_session(engine, carol_id)
        await _set_user_enabled(engine, carol_id, False)
        try:
            async with get_session(engine) as session:
                assert (
                    await authorized_sessions_live(session, [session_uuid], JWT_SECRET)
                    == set()
                )
        finally:
            await _set_user_enabled(engine, carol_id, True)

    async def test_checks_in_batches(self, env, monkeypatch):
        monkeypatch.setattr(core_mod, "_SESSIONS_LIVE_BATCH", 2)
        engine = env["engine"]
        uuids = [(await _new_session(engine, env["bob"][0]))[2] for _ in range(5)]
        async with get_session(engine) as session:
            assert await authorized_sessions_live(
                session, uuids + ["missing"], JWT_SECRET
            ) == set(uuids)


class TestRevocationAnnouncements:
    async def _announced(self, action):
        """Run ``action`` and return the uuids announced while it ran."""
        stream = get_event_bus().stream(SESSION_REVOCATION_CHANNEL)
        first = asyncio.ensure_future(stream.__anext__())
        await _listening()
        await action()
        event = await asyncio.wait_for(first, 5)
        await stream.aclose()
        assert event.event_type == EventType.SESSIONS_REVOKED
        return event.data["session_uuids"]

    async def test_deactivating_a_session_announces_it(self, env):
        alice_id, _, session_uuid = await _new_session(env["engine"], env["alice"][0])
        announced = await self._announced(
            lambda: _revoke(env["engine"], alice_id, session_uuid)
        )
        assert announced == [session_uuid]

    async def test_ending_a_users_sessions_announces_them(self, env):
        engine = env["engine"]
        dave_id = env["dave"][0]
        uuids = {(await _new_session(engine, dave_id))[2] for _ in range(2)}

        async def end_all():
            async with get_session(engine) as session:
                await terminate_user_sessions(session, dave_id)

        announced = await self._announced(end_all)
        assert uuids <= set(announced)

    async def test_announcing_never_raises(self, env, monkeypatch, caplog):
        bus = get_event_bus()

        async def broken(event):
            raise ConnectionError("redis down")

        monkeypatch.setattr(bus, "publish", broken)
        await emit_sessions_revoked(["a-session"])
        assert "Could not announce 1 revoked session" in caplog.text

        await shutdown_event_bus()
        await emit_sessions_revoked(["a-session"])
        # The env fixture shuts the bus down again; give it one to stop.
        await init_event_bus(backend=MemoryBackend())

    async def test_announcement_channel_is_out_of_every_sockets_reach(self):
        allowed = ws_mod.get_allowed_channels(
            1,
            {
                "EventsReadAll",
                "EventsReadSystem",
                "EventsReadAdmin",
                "EventsReadUser",
                "NotificationRead",
            },
        )
        channel_tree = SESSION_REVOCATION_CHANNEL.split(".")
        for depth in range(1, len(channel_tree) + 1):
            channel = ".".join(channel_tree[:depth])
            assert ws_mod.filter_channels({channel}, allowed) == set()
