"""
Tests for TA1 of docs/roadmap/TRAFFIC_ANALYTICS.md: an accurate request log.

- rows are written in batches by ``RequestLogWriter``, whose queue is bounded;
- a row has the client's real address (trusted-proxy rule), its country, the
  request size, and the bearer token's user;
- the rate limiter's 429s are logged;
- WebSocket sessions are logged (method ``WS``);
- the GeoIP database is reopened when its file changes.
"""

import os
import tempfile
import unittest
from unittest import mock

import httpx
from asgi_lifespan import LifespanManager
from sqlmodel import select

from tests.utils import reset_test_database
from txwtf.api import RequestLoggingMiddleware, create_app
from txwtf.core import gen_user, geo
from txwtf.core import ratelimit as rl
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import RequestLog
from txwtf.core.ratelimit import RatePolicy
from txwtf.core.request_log import RequestLogWriter, flush_request_log


class _AppCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()
        self._lifespan = LifespanManager(self._app, startup_timeout=30)
        await self._lifespan.__aenter__()
        self.engine = self._app._engine

    async def asyncTearDown(self):
        await self._lifespan.__aexit__(None, None, None)

    def _client(self, headers=None):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self._lifespan.app),
            base_url="http://test",
            headers=headers or {},
        )

    async def _rows(self, endpoint):
        await self._app._request_log_writer.flush()
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            return list(
                (
                    await session.exec(
                        select(RequestLog).where(RequestLog.endpoint == endpoint)
                    )
                ).all()
            )


class TestWriter(_AppCase):
    async def test_batches_and_bounds(self):
        writer = RequestLogWriter(self.engine, max_queue=3, max_batch=2)
        for i in range(5):
            writer.record(endpoint=f"/batch/{i}", method="GET", status_code=200)
        self.assertEqual(writer.pending, 3)
        self.assertEqual(writer.dropped, 2)
        self.assertEqual(await writer.flush(), 3)
        self.assertEqual(writer.pending, 0)
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            rows = (
                await session.exec(
                    select(RequestLog).where(RequestLog.endpoint.like("/batch/%"))
                )
            ).all()
        self.assertEqual(
            sorted(r.endpoint for r in rows), ["/batch/0", "/batch/1", "/batch/2"]
        )

    async def test_addresses_are_kept_whole_by_default(self):
        writer = RequestLogWriter(self.engine)
        writer.record(endpoint="/trunc/off", remote_addr="2001:db8:1:2::7")
        self.assertEqual(writer._queue[-1]["remote_addr"], "2001:db8:1:2::7")

    async def test_addresses_can_be_truncated(self):
        # TRAFFIC_ANALYTICS.md, Privacy: a /24 for IPv4, a /48 for IPv6.
        writer = RequestLogWriter(self.engine, truncate_addresses=True)
        seen = []

        class Traffic:
            def observe_request(self, fields, refusal, **labels):
                seen.append(fields.get("remote_addr"))

        writer.traffic = Traffic()
        for endpoint, addr in (
            ("/trunc/v4", "203.0.113.77"),
            ("/trunc/v6", "2001:db8:1:2::7"),
            ("/trunc/mapped", "::ffff:198.51.100.9"),
        ):
            writer.record(endpoint=endpoint, method="GET", remote_addr=addr)
        # The counters (distinct clients, places) see the whole address.
        self.assertEqual(
            seen, ["203.0.113.77", "2001:db8:1:2::7", "::ffff:198.51.100.9"]
        )
        await writer.flush()
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            rows = (
                await session.exec(
                    select(RequestLog).where(RequestLog.endpoint.like("/trunc/%"))
                )
            ).all()
        self.assertEqual(
            {r.endpoint: r.remote_addr for r in rows},
            {
                "/trunc/v4": "203.0.113.0/24",
                "/trunc/v6": "2001:db8:1::/48",
                "/trunc/mapped": "198.51.100.0/24",
            },
        )

    async def test_a_row_naming_a_deleted_user_is_kept_unattributed(self):
        """Where foreign keys are enforced (PostgreSQL), a row naming a user
        removed since its request (a guest merged or removed) fails the
        batch; it is written again with user_id cleared, and the rest kept."""
        import tempfile

        from sqlalchemy import event

        from txwtf.core.db import ensure_system_user, get_engine, init_db

        with tempfile.TemporaryDirectory() as d:
            engine = get_engine(f"sqlite+aiosqlite:///{d}/fk.db")

            @event.listens_for(engine.sync_engine, "connect")
            def _fk_on(dbapi_conn, _record):
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

            try:
                await init_db(engine)
                await ensure_system_user(engine)
                writer = RequestLogWriter(engine)
                writer.record(endpoint="/gone", method="GET", user_id=987654)
                writer.record(endpoint="/system", method="GET", user_id=SYSTEM_USER_ID)
                self.assertEqual(await writer.flush(), 2)
                self.assertEqual(writer.dropped, 0)
                async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                    rows = {
                        r.endpoint: r.user_id
                        for r in (await session.exec(select(RequestLog))).all()
                    }
                self.assertEqual(rows, {"/gone": None, "/system": SYSTEM_USER_ID})
            finally:
                await engine.dispose()

    async def test_a_failed_batch_is_dropped_not_retried(self):
        writer = RequestLogWriter(self.engine)
        writer.record(endpoint="/bad", method="GET", status_code=200)
        with mock.patch(
            "txwtf.core.request_log.get_session", side_effect=RuntimeError("db down")
        ):
            self.assertEqual(await writer.flush(), 0)
        self.assertEqual(writer.pending, 0)
        self.assertEqual(writer.dropped, 1)


class TestMiddleware(_AppCase):
    async def test_real_address_country_and_sizes(self):
        body = b'{"username": "nobody-here", "password": "x"}'
        with mock.patch.object(geo, "country_code", return_value="NL"):
            async with self._client({"X-Forwarded-For": "203.0.113.7"}) as ac:
                await ac.post(
                    "/user/login",
                    content=body,
                    headers={"content-type": "application/json"},
                )
        rows = await self._rows("/user/login")
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.method, "POST")
        self.assertEqual(row.remote_addr, "203.0.113.7")
        self.assertEqual(row.geo_country_code, "NL")
        self.assertEqual(row.request_size, len(body))
        self.assertGreater(row.response_size, 0)
        self.assertGreaterEqual(row.status_code, 400)

    async def test_forged_forwarded_for_from_an_untrusted_peer_is_ignored(self):
        transport = httpx.ASGITransport(
            app=self._lifespan.app, client=("198.51.100.9", 4000)
        )
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"X-Forwarded-For": "203.0.113.7"},
        ) as ac:
            await ac.get("/user/info")
        rows = await self._rows("/user/info")
        self.assertEqual(rows[-1].remote_addr, "198.51.100.9")

    async def test_bearer_user_is_recorded(self):
        fake = gen_user()
        async with self._client() as ac:
            await ac.post(
                "/user/register",
                json={
                    "username": fake.username,
                    "password": fake.password,
                    "verify_password": fake.password,
                    "name": fake.name,
                    "email": fake.email,
                },
            )
            login = await ac.post(
                "/user/login",
                json={"username": fake.username, "password": fake.password},
            )
            token = login.json()["token"]
            user_id = login.json()["user"]["id"]
            me = await ac.get("/user/", headers={"Authorization": f"Bearer {token}"})
            self.assertEqual(me.status_code, 200, me.text)
        rows = await self._rows("/user/")
        self.assertEqual(rows[-1].user_id, user_id)


class TestRateLimitRefusals(_AppCase):
    async def asyncSetUp(self):
        rl.reset_state()
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"
        rl.configure_policies(
            {"auth_strict": RatePolicy("auth_strict", limit=1, window_seconds=60)}
        )
        await super().asyncSetUp()

    async def asyncTearDown(self):
        await super().asyncTearDown()
        rl.reset_policies()
        rl.reset_state()
        os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)

    async def test_429_is_logged(self):
        async with self._client({"X-Forwarded-For": "203.0.113.8"}) as ac:
            codes = [
                (
                    await ac.post(
                        "/user/login", json={"username": "nobody", "password": "x"}
                    )
                ).status_code
                for _ in range(3)
            ]
        self.assertIn(429, codes)
        await flush_request_log()
        rows = await self._rows("/user/login")
        refused = [r for r in rows if r.status_code == 429]
        self.assertEqual(len(refused), codes.count(429))
        self.assertEqual(refused[0].remote_addr, "203.0.113.8")


class TestWebSocketRows(unittest.IsolatedAsyncioTestCase):
    """The middleware on its own, around a minimal ASGI app."""

    def _middleware(self, app, writer):
        return RequestLoggingMiddleware(app, engine=None, writer=writer)

    async def _run_ws(self, inner):
        writer = mock.Mock()
        middleware = self._middleware(inner, writer)
        scope = {
            "type": "websocket",
            "path": "/ws/events",
            "headers": [(b"user-agent", b"test")],
            "client": ("127.0.0.1", 1),
        }
        incoming = [
            {"type": "websocket.connect"},
            {"type": "websocket.receive", "text": "hello"},
            {"type": "websocket.disconnect", "code": 1000},
        ]

        async def receive():
            return incoming.pop(0)

        async def send(message):
            pass

        await middleware(scope, receive, send)
        return writer.record.call_args.kwargs

    async def test_accepted_session(self):
        async def app(scope, receive, send):
            await receive()
            await send({"type": "websocket.accept"})
            await receive()
            await send({"type": "websocket.send", "text": "hi there"})
            await receive()

        row = await self._run_ws(app)
        self.assertEqual(row["method"], "WS")
        self.assertEqual(row["status_code"], 101)
        self.assertEqual(row["request_size"], len("hello"))
        self.assertEqual(row["response_size"], len("hi there"))
        self.assertEqual(row["endpoint"], "/ws/events")

    async def test_refused_session(self):
        async def app(scope, receive, send):
            await receive()
            await send({"type": "websocket.close", "code": 4001})

        row = await self._run_ws(app)
        self.assertEqual(row["status_code"], 403)


class TestGeoReload(unittest.TestCase):
    def setUp(self):
        if not geo.GEOIP2_AVAILABLE:
            self.skipTest("geoip2 is not installed")
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.path = os.path.join(self._dir.name, "GeoLite2-City.mmdb")
        self.opened = []

        test = self

        class FakeReader:
            def __init__(self, path):
                test.opened.append(path)

            def close(self):
                pass

        patcher = mock.patch.object(geo.geoip2.database, "Reader", FakeReader)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_appears_later_and_is_reopened_when_it_changes(self):
        service = geo.GeoIPService(self.path)
        service.RELOAD_CHECK_SECONDS = 0
        self.assertFalse(service.is_available(), "no file yet")

        with open(self.path, "wb") as f:
            f.write(b"one")
        service.country_code("8.8.8.8")
        self.assertTrue(service.is_available())
        self.assertEqual(len(self.opened), 1)

        service._country_cache["8.8.8.8"] = ("XX", None)
        os.utime(self.path, (1, 1))
        service._maybe_reload()
        self.assertEqual(len(self.opened), 2)
        self.assertNotIn("8.8.8.8", service._country_cache, "cache cleared on reload")

        service._maybe_reload()
        self.assertEqual(len(self.opened), 2, "unchanged file isn't reopened")


if __name__ == "__main__":
    unittest.main()
