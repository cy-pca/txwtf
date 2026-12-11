"""The client address recorded for logins, sessions and system logs.

``txwtf.core.remote_addr`` resolves the address with the same rule as the rate
limiter, the request log and the country policy
(``txwtf.core.ratelimit.client_identity``): ``X-Forwarded-For`` counts only
when the immediate peer is a trusted proxy, and the chain is walked
right-to-left to the first address that is not one. From any other peer the
socket address is used.
"""

from contextlib import asynccontextmanager
import os
import unittest
from unittest import mock

from asgi_lifespan import LifespanManager
import httpx
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import gen_user, remote_addr
from txwtf.core.codes import SystemLogEventCode
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.geo import GeoLocation
from txwtf.core.model import AuthorizedSession, SystemLog, User
from tests.utils import reset_test_database

CLIENT = "203.0.113.7"
FORGED = "198.51.100.200"
UNTRUSTED_PEER = "198.51.100.9"
PROXY = "127.0.0.1"
CLIENT6 = "2001:db8:1:2::7"
FORGED6 = "2001:db8:dead::1"
UNTRUSTED_PEER6 = "2001:db8:9::9"
PROXY6 = "::1"

COUNTRIES = {
    CLIENT: "NL",
    FORGED: "KP",
    UNTRUSTED_PEER: "US",
    CLIENT6: "DE",
    FORGED6: "KP",
    UNTRUSTED_PEER6: "US",
}


def _fake_lookup(ip):
    return GeoLocation(country_code=COUNTRIES.get(ip), timezone=None)


class _Request:
    def __init__(self, remote_addr=None, headers=None, client=None):
        if remote_addr is not None:
            self.remote_addr = remote_addr
        self.headers = headers or {}
        self.client = client


class _Client:
    def __init__(self, host):
        self.host = host


class TestRemoteAddr(unittest.TestCase):
    def setUp(self):
        self._env = mock.patch.dict(os.environ)
        self._env.start()
        os.environ.pop("TXWTF_TRUSTED_PROXIES", None)

    def tearDown(self):
        self._env.stop()

    def test_forwarded_for_from_an_untrusted_peer_is_ignored(self):
        request = _Request(UNTRUSTED_PEER, {"X-Forwarded-For": FORGED})
        self.assertEqual(remote_addr(request), UNTRUSTED_PEER)

    def test_real_ip_from_an_untrusted_peer_is_ignored(self):
        request = _Request(UNTRUSTED_PEER, {"X-Real-IP": FORGED})
        self.assertEqual(remote_addr(request), UNTRUSTED_PEER)

    def test_a_proxy_chain_resolves_to_the_client(self):
        request = _Request(PROXY, {"X-Forwarded-For": f"{CLIENT}, 10.0.0.5"})
        self.assertEqual(remote_addr(request), CLIENT)

    def test_a_forged_entry_ahead_of_the_proxy_is_skipped(self):
        # nginx appends the address it saw to whatever the client sent.
        request = _Request(PROXY, {"X-Forwarded-For": f"{FORGED}, {CLIENT}"})
        self.assertEqual(remote_addr(request), CLIENT)

    def test_configured_proxies_replace_the_defaults(self):
        os.environ["TXWTF_TRUSTED_PROXIES"] = "198.51.100.0/24"
        request = _Request(PROXY, {"X-Forwarded-For": CLIENT})
        self.assertEqual(remote_addr(request), PROXY)
        request = _Request(UNTRUSTED_PEER, {"X-Forwarded-For": CLIENT})
        self.assertEqual(remote_addr(request), CLIENT)

    def test_request_without_remote_addr_uses_the_socket_peer(self):
        request = _Request(
            headers={"X-Forwarded-For": FORGED}, client=_Client(UNTRUSTED_PEER)
        )
        self.assertEqual(remote_addr(request), UNTRUSTED_PEER)

    def test_no_address_is_none(self):
        self.assertIsNone(remote_addr(_Request()))
        self.assertIsNone(remote_addr(None))


class TestRemoteAddrIPv6(unittest.TestCase):
    """The same rule over IPv6 peers, chains and dual-stack sockets."""

    def setUp(self):
        self._env = mock.patch.dict(os.environ)
        self._env.start()
        os.environ.pop("TXWTF_TRUSTED_PROXIES", None)

    def tearDown(self):
        self._env.stop()

    def test_forwarded_for_from_an_untrusted_v6_peer_is_ignored(self):
        request = _Request(UNTRUSTED_PEER6, {"X-Forwarded-For": FORGED6})
        self.assertEqual(remote_addr(request), UNTRUSTED_PEER6)

    def test_a_v6_proxy_chain_resolves_to_the_client(self):
        request = _Request(PROXY6, {"X-Forwarded-For": f"{FORGED6}, {CLIENT6}"})
        self.assertEqual(remote_addr(request), CLIENT6)

    def test_ula_hops_are_trusted(self):
        request = _Request(
            "fd00::1",
            {"X-Forwarded-For": f"{FORGED6}, {CLIENT6}, fd00::5"},
        )
        self.assertEqual(remote_addr(request), CLIENT6)

    def test_a_link_local_peer_is_not_a_trusted_proxy(self):
        # A neighbour on the segment can't name another client.
        request = _Request("fe80::abcd%eth0", {"X-Forwarded-For": FORGED})
        self.assertEqual(remote_addr(request), "fe80::abcd%eth0")
        request = _Request(PROXY, {"X-Forwarded-For": f"{FORGED}, fe80::abcd"})
        self.assertEqual(remote_addr(request), "fe80::abcd")

    def test_a_v4_client_behind_a_v6_proxy(self):
        request = _Request("fd00::5", {"X-Forwarded-For": CLIENT})
        self.assertEqual(remote_addr(request), CLIENT)

    def test_a_v6_client_behind_a_v4_proxy(self):
        request = _Request(PROXY, {"X-Forwarded-For": f"{CLIENT6}, 10.0.0.5"})
        self.assertEqual(remote_addr(request), CLIENT6)

    def test_bracketed_entries_lose_brackets_and_port(self):
        for entry in (f"[{CLIENT6}]", f"[{CLIENT6}]:443"):
            request = _Request(PROXY, {"X-Forwarded-For": entry})
            self.assertEqual(remote_addr(request), CLIENT6, entry)

    def test_a_mapped_private_peer_is_a_trusted_proxy(self):
        # A dual-stack listener reports the IPv4 proxy as ::ffff:10.0.0.5.
        request = _Request("::ffff:10.0.0.5", {"X-Forwarded-For": CLIENT})
        self.assertEqual(remote_addr(request), CLIENT)
        request = _Request("::FFFF:127.0.0.1", {"X-Forwarded-For": CLIENT6})
        self.assertEqual(remote_addr(request), CLIENT6)

    def test_a_mapped_public_peer_is_recorded_as_ipv4(self):
        request = _Request(f"::ffff:{UNTRUSTED_PEER}", {"X-Forwarded-For": FORGED})
        self.assertEqual(remote_addr(request), UNTRUSTED_PEER)

    def test_a_mapped_entry_in_the_chain_is_ipv4(self):
        request = _Request(PROXY, {"X-Forwarded-For": f"::ffff:{CLIENT}"})
        self.assertEqual(remote_addr(request), CLIENT)

    def test_configured_v6_proxies_replace_the_defaults(self):
        os.environ["TXWTF_TRUSTED_PROXIES"] = "2001:db8:9::/48"
        request = _Request(PROXY6, {"X-Forwarded-For": CLIENT6})
        self.assertEqual(remote_addr(request), PROXY6)
        request = _Request(UNTRUSTED_PEER6, {"X-Forwarded-For": CLIENT6})
        self.assertEqual(remote_addr(request), CLIENT6)


class TestRecordedClientAddress(unittest.IsolatedAsyncioTestCase):
    """Registration and login through the API record the resolved address."""

    async def asyncSetUp(self):
        self._env = mock.patch.dict(os.environ)
        self._env.start()
        os.environ.pop("TXWTF_TRUSTED_PROXIES", None)
        self._geo = mock.patch("txwtf.core.geo.lookup_ip", side_effect=_fake_lookup)
        self._geo.start()
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()
        self._geo.stop()
        self._env.stop()

    @asynccontextmanager
    async def _client(self, peer, forwarded_for):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            transport = httpx.ASGITransport(app=manager.app, client=(peer, 4000))
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
                headers={"X-Forwarded-For": forwarded_for},
            ) as ac:
                yield ac

    async def _register_and_login(self, peer, forwarded_for):
        fake = gen_user()
        async with self._client(peer, forwarded_for) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": fake.username,
                    "password": fake.password,
                    "verify_password": fake.password,
                    "name": fake.name,
                    "email": fake.email,
                },
            )
            self.assertEqual(reg.status_code, 200, reg.text)
            login = await ac.post(
                "/user/login",
                json={"username": fake.username, "password": fake.password},
            )
            self.assertEqual(login.status_code, 200, login.text)
        async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as session:
            user = (
                await session.exec(select(User).where(User.username == fake.username))
            ).one()
            sessions = (
                await session.exec(
                    select(AuthorizedSession).where(
                        AuthorizedSession.user_id == user.id
                    )
                )
            ).all()
            logs = (
                await session.exec(
                    select(SystemLog).where(SystemLog.user_id == user.id)
                )
            ).all()
        return user, sessions, logs

    def _assert_recorded(self, user, sessions, logs, addr):
        self.assertEqual(user.last_login_addr, addr)
        self.assertEqual(user.last_login_country, COUNTRIES[addr])
        self.assertTrue(sessions)
        for row in sessions:
            self.assertEqual(row.remote_addr, addr)
            self.assertEqual(row.geo_country_code, COUNTRIES[addr])
        logs = [
            row
            for row in logs
            if row.event_code
            in (SystemLogEventCode.UserCreate, SystemLogEventCode.UserLogin)
        ]
        self.assertEqual(
            sorted(row.event_code for row in logs),
            sorted([SystemLogEventCode.UserCreate, SystemLogEventCode.UserLogin]),
        )
        for row in logs:
            self.assertEqual(row.remote_addr, addr)
            self.assertEqual(row.geo_country_code, COUNTRIES[addr])
            self.assertNotIn(FORGED, row.event_desc or "")

    async def test_forwarded_for_from_an_untrusted_peer_changes_nothing(self):
        user, sessions, logs = await self._register_and_login(UNTRUSTED_PEER, FORGED)
        self._assert_recorded(user, sessions, logs, UNTRUSTED_PEER)

    async def test_a_proxy_chain_records_the_client(self):
        user, sessions, logs = await self._register_and_login(
            PROXY, f"{FORGED}, {CLIENT}"
        )
        self._assert_recorded(user, sessions, logs, CLIENT)

    async def test_a_v6_proxy_chain_records_the_v6_client(self):
        user, sessions, logs = await self._register_and_login(
            PROXY6, f"{FORGED6}, {CLIENT6}"
        )
        self._assert_recorded(user, sessions, logs, CLIENT6)

    async def test_forwarded_for_from_an_untrusted_v6_peer_changes_nothing(self):
        user, sessions, logs = await self._register_and_login(UNTRUSTED_PEER6, FORGED6)
        self._assert_recorded(user, sessions, logs, UNTRUSTED_PEER6)


if __name__ == "__main__":
    unittest.main()
