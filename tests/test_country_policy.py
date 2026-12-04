"""
Tests for TA6 of docs/roadmap/TRAFFIC_ANALYTICS.md: the country deny/allow
policy (section 7).

- the policy itself: modes, unknown addresses, validation;
- the middleware: refusals (403 ``CountryRefused`` with the country), the
  request log row, the front end's shell, live sessions moving country;
- exemptions: admins, accounts an admin lists, federation and back-channel
  endpoints, each behind its setting;
- the login rule: from a refused country only an exempt account gets a
  session, and every other attempt gets the same refusal;
- WebSocket upgrades;
- ``GET/PUT /admin/traffic/country-policy``.
"""

import unittest
from contextlib import contextmanager
from unittest import mock
from uuid import uuid4

import httpx
from asgi_lifespan import LifespanManager
from sqlmodel import select

from tests.utils import reset_test_database
from txwtf.api import country_policy as api_cp
from txwtf.api import create_app
from txwtf.core import (
    add_user_to_group,
    gen_user,
    geo,
    get_or_create_admin_group,
    register_user,
)
from txwtf.core import country_policy as cp
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.errors import GroupError
from txwtf.core.model import AuthorizedSession, RequestLog

# Addresses the tests place, by the country GeoLite2 would give them.
PLACES = {
    "203.0.113.10": "US",
    "203.0.113.20": "KP",
    "203.0.113.30": "FR",
}
US, KP, FR, UNPLACED = "203.0.113.10", "203.0.113.20", "203.0.113.30", "10.9.9.9"


def _fake_country(addr):
    return PLACES.get(addr)


class TestPolicy(unittest.TestCase):
    def test_off_refuses_nothing(self):
        policy = cp.CountryPolicy()
        self.assertFalse(policy.active)
        self.assertFalse(policy.refuses("KP"))
        self.assertFalse(policy.refuses(None))

    def test_deny_and_allow(self):
        deny = cp.policy_from_dict({"mode": "deny", "countries": ["kp", " IR "]})
        self.assertEqual(deny.countries, {"KP", "IR"})
        self.assertTrue(deny.refuses("KP"))
        self.assertFalse(deny.refuses("US"))
        allow = cp.policy_from_dict({"mode": "allow", "countries": ["US"]})
        self.assertFalse(allow.refuses("US"))
        self.assertTrue(allow.refuses("FR"))

    def test_unknown_addresses_follow_their_setting(self):
        admit = cp.policy_from_dict({"mode": "allow", "countries": ["US"]})
        self.assertTrue(admit.admit_unknown)
        self.assertFalse(admit.refuses(None))
        self.assertFalse(admit.refuses("ZZ"))
        refuse = cp.policy_from_dict(
            {"mode": "deny", "countries": ["KP"], "admit_unknown": False}
        )
        self.assertTrue(refuse.refuses(None))

    def test_validation(self):
        for bad in (
            {"mode": "block"},
            {"mode": "deny", "countries": ["USA"]},
            {"mode": "deny", "countries": ["1A"]},
            {"mode": "deny", "countries": ["ZZ"]},
            {"mode": "allow", "countries": []},
        ):
            with self.assertRaises(ValueError, msg=bad):
                cp.policy_from_dict(bad)

    def test_exemptions_default_on(self):
        policy = cp.CountryPolicy()
        self.assertTrue(policy.exempt_federation)
        self.assertTrue(policy.exempt_backchannel)


class _AppCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        cp.invalidate_cache()
        self.addCleanup(cp.invalidate_cache)
        patcher = mock.patch.object(geo, "country_code", side_effect=_fake_country)
        patcher.start()
        self.addCleanup(patcher.stop)
        self._app = create_app()
        self._lifespan = LifespanManager(self._app, startup_timeout=30)
        await self._lifespan.__aenter__()
        self.engine = self._app._engine
        # The first account registered is made an admin; take it here so the
        # accounts the tests make are ordinary unless they ask otherwise.
        self.admin = await self._account(admin=True)
        self.admin_headers = await self._login_headers(self.admin, US)

    async def asyncTearDown(self):
        # The test database may be a file other test modules reuse without
        # resetting it: leave the policy off, as every other test expects.
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            await cp.write_policy(session, cp.CountryPolicy())
        cp.invalidate_cache()
        await self._lifespan.__aexit__(None, None, None)

    def _client(self, addr=US, **kwargs):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self._lifespan.app),
            base_url="http://test",
            headers={"X-Forwarded-For": addr},
            **kwargs,
        )

    async def _account(self, admin=False):
        fake = gen_user()
        username = f"{fake.username[:16]}_{uuid4().hex[:8]}"
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            user = await register_user(
                session,
                username,
                fake.password,
                fake.password,
                fake.name,
                f"{uuid4().hex[:8]}_{fake.email}",
                add_user_to_default_group=True,
            )
            if admin:
                group = await get_or_create_admin_group(session)
                try:
                    await add_user_to_group(session, group.id, user.id)
                except GroupError:
                    pass  # the first account is put in the admin group anyway
            return {"id": user.id, "username": username, "password": fake.password}

    async def _login(self, account, addr, password=None):
        async with self._client(addr) as ac:
            return await ac.post(
                "/user/login",
                json={
                    "username": account["username"],
                    "password": password or account["password"],
                },
            )

    async def _login_headers(self, account, addr):
        resp = await self._login(account, addr)
        self.assertEqual(resp.status_code, 200, resp.text)
        return {"Authorization": f"Bearer {resp.json()['token']}"}

    async def _set_policy(self, **fields):
        async with self._client(US) as ac:
            resp = await ac.put(
                "/admin/traffic/country-policy", json=fields, headers=self.admin_headers
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def _sessions(self, user_id):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            return list(
                (
                    await session.exec(
                        select(AuthorizedSession).where(
                            AuthorizedSession.user_id == user_id
                        )
                    )
                ).all()
            )

    def assertRefused(self, resp, country):
        self.assertEqual(resp.status_code, 403, resp.text)
        body = resp.json()
        self.assertEqual(body["error"], "CountryRefused")
        self.assertEqual(body["country"], country)
        self.assertIn("detail", body)


class TestMiddleware(_AppCase):
    async def test_off_by_default(self):
        async with self._client(KP) as ac:
            resp = await ac.get("/user/info")
        self.assertNotEqual(resp.status_code, 403, resp.text)

    async def test_denylist_refuses_and_logs(self):
        await self._set_policy(mode="deny", countries=["KP"])
        async with self._client(KP) as ac:
            refused = await ac.get("/social/site-info")
        self.assertRefused(refused, "KP")
        async with self._client(FR) as ac:
            admitted = await ac.get("/social/site-info")
        self.assertNotEqual(admitted.status_code, 403, admitted.text)

        await self._app._request_log_writer.flush()
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            rows = (
                await session.exec(
                    select(RequestLog).where(RequestLog.endpoint == "/social/site-info")
                )
            ).all()
        refused_rows = [r for r in rows if r.status_code == 403]
        self.assertEqual(len(refused_rows), 1)
        self.assertEqual(refused_rows[0].geo_country_code, "KP")
        self.assertEqual(refused_rows[0].remote_addr, KP)

    async def test_allowlist(self):
        await self._set_policy(mode="allow", countries=["US"])
        async with self._client(FR) as ac:
            self.assertRefused(await ac.get("/social/site-info"), "FR")
        async with self._client(US) as ac:
            resp = await ac.get("/social/site-info")
        self.assertNotEqual(resp.status_code, 403)

    async def test_unknown_addresses(self):
        await self._set_policy(mode="allow", countries=["US"])
        async with self._client(UNPLACED) as ac:
            resp = await ac.get("/social/site-info")
        self.assertNotEqual(resp.status_code, 403, "unplaced is admitted by default")

        await self._set_policy(mode="allow", countries=["US"], admit_unknown=False)
        async with self._client(UNPLACED) as ac:
            self.assertRefused(await ac.get("/social/site-info"), "ZZ")

    async def test_front_end_and_probes_are_served(self):
        await self._set_policy(mode="deny", countries=["KP"])
        async with self._client(KP) as ac:
            for path in ("/health", "/"):
                resp = await ac.get(path)
                self.assertNotEqual(resp.status_code, 403, path)

    async def test_live_session_moving_into_a_refused_country(self):
        user = await self._account()
        headers = await self._login_headers(user, FR)
        await self._set_policy(mode="deny", countries=["KP"])
        async with self._client(FR) as ac:
            self.assertEqual((await ac.get("/user/", headers=headers)).status_code, 200)
        async with self._client(KP) as ac:
            self.assertRefused(await ac.get("/user/", headers=headers), "KP")

    async def test_forged_forwarded_for_is_ignored(self):
        """The address is the rate limiter's: an untrusted peer can't pick it."""
        await self._set_policy(mode="deny", countries=["KP"])
        transport = httpx.ASGITransport(app=self._lifespan.app, client=(KP, 4000))
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"X-Forwarded-For": US},
        ) as ac:
            self.assertRefused(await ac.get("/social/site-info"), "KP")


class TestExemptions(_AppCase):
    async def test_admin_session_is_exempt(self):
        admin_kp = await self._login_headers(self.admin, US)
        await self._set_policy(mode="deny", countries=["KP"])
        async with self._client(KP) as ac:
            resp = await ac.get("/user/", headers=admin_kp)
        self.assertEqual(resp.status_code, 200, resp.text)

    async def test_listed_account_is_exempt(self):
        user = await self._account()
        headers = await self._login_headers(user, US)
        await self._set_policy(mode="deny", countries=["KP"])
        async with self._client(KP) as ac:
            self.assertRefused(await ac.get("/user/", headers=headers), "KP")
        await self._set_policy(
            mode="deny", countries=["KP"], exempt_users=[user["username"]]
        )
        async with self._client(KP) as ac:
            self.assertEqual((await ac.get("/user/", headers=headers)).status_code, 200)

    async def test_invalid_token_is_not_exempt(self):
        await self._set_policy(mode="deny", countries=["KP"])
        async with self._client(KP) as ac:
            resp = await ac.get("/user/", headers={"Authorization": "Bearer nope"})
        self.assertRefused(resp, "KP")

    async def test_federation_calls_exempt_by_default(self):
        await self._set_policy(mode="deny", countries=["KP"])
        async with self._client(KP) as ac:
            resp = await ac.post("/federation/inbox", content=b"not json")
            # Reaches the handler, which judges it on its signature.
            self.assertNotEqual(resp.status_code, 403, resp.text)
            # Signing in through a peer is a person, not a server.
            auth = await ac.post("/federation/auth/client", json={})
            self.assertRefused(auth, "KP")

        await self._set_policy(mode="deny", countries=["KP"], exempt_federation=False)
        async with self._client(KP) as ac:
            self.assertRefused(await ac.post("/federation/inbox", content=b"x"), "KP")

    async def test_backchannel_exempt_by_default(self):
        await self._set_policy(mode="deny", countries=["KP"])
        async with self._client(KP) as ac:
            for method, path in (
                ("POST", "/oauth/token"),
                ("GET", "/oauth/userinfo"),
                ("GET", "/.well-known/jwks.json"),
                ("POST", "/webhooks/square"),
            ):
                resp = await ac.request(method, path)
                self.assertNotEqual(resp.status_code, 403, f"{method} {path}")
                self.assertNotEqual(
                    (resp.json() if resp.content else {}).get("error"),
                    "CountryRefused",
                    f"{method} {path}",
                )

        await self._set_policy(mode="deny", countries=["KP"], exempt_backchannel=False)
        async with self._client(KP) as ac:
            self.assertRefused(await ac.post("/oauth/token"), "KP")
            self.assertRefused(await ac.get("/.well-known/jwks.json"), "KP")
            self.assertRefused(await ac.post("/webhooks/square"), "KP")


class TestLoginRule(_AppCase):
    async def test_ordinary_account_refused_with_right_or_wrong_password(self):
        user = await self._account()
        await self._set_policy(mode="deny", countries=["KP"])
        right = await self._login(user, KP)
        wrong = await self._login(user, KP, password="not-the-password")
        nobody = await self._login(
            {"username": "nobody_" + uuid4().hex[:8], "password": "x"}, KP
        )
        for resp in (right, wrong, nobody):
            self.assertRefused(resp, "KP")
        self.assertEqual(right.json(), wrong.json())
        self.assertEqual(right.json(), nobody.json())
        self.assertEqual(await self._sessions(user["id"]), [])

    async def test_exempt_account_signs_in_with_the_right_password(self):
        await self._set_policy(mode="deny", countries=["KP"])
        before = len(await self._sessions(self.admin["id"]))
        ok = await self._login(self.admin, KP)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertIn("token", ok.json())
        self.assertEqual(len(await self._sessions(self.admin["id"])), before + 1)
        # Still the country refusal, not "wrong password", so the response
        # doesn't confirm that the account is exempt.
        wrong = await self._login(self.admin, KP, password="not-the-password")
        self.assertRefused(wrong, "KP")

    async def test_listed_account_signs_in(self):
        user = await self._account()
        await self._set_policy(
            mode="deny", countries=["KP"], exempt_users=[user["username"]]
        )
        resp = await self._login(user, KP)
        self.assertEqual(resp.status_code, 200, resp.text)

    async def test_admitted_country_logs_in_as_usual(self):
        user = await self._account()
        await self._set_policy(mode="deny", countries=["KP"])
        self.assertEqual((await self._login(user, FR)).status_code, 200)
        wrong = await self._login(user, FR, password="not-the-password")
        self.assertNotEqual(wrong.status_code, 403)
        self.assertNotIn("CountryRefused", wrong.text)

    async def test_registration_is_refused(self):
        await self._set_policy(mode="deny", countries=["KP"])
        fake = gen_user()
        async with self._client(KP) as ac:
            resp = await ac.post(
                "/user/register",
                json={
                    "username": fake.username,
                    "password": fake.password,
                    "verify_password": fake.password,
                    "name": fake.name,
                    "email": fake.email,
                },
            )
        self.assertRefused(resp, "KP")

    async def test_second_factor_from_a_refused_country(self):
        await self._set_policy(mode="deny", countries=["KP"])
        async with self._client(KP) as ac:
            resp = await ac.post(
                "/user/login/2fa", json={"challenge": "unknown", "code": "123456"}
            )
        self.assertRefused(resp, "KP")

    async def test_oidc_login_from_a_refused_country(self):
        await self._set_policy(mode="deny", countries=["KP"])
        async with self._client(KP) as ac:
            resp = await ac.post(
                "/user/login/oidc", headers={"Authorization": "Bearer not-a-token"}
            )
        self.assertRefused(resp, "KP")

    async def test_core_login_without_a_request_scope_is_unaffected(self):
        """The CLI and direct callers have no ASGI scope, so no refusal."""
        await self._set_policy(mode="deny", countries=["KP"])
        self.assertIsNone(cp.pending_refusal(None))
        self.assertIsNone(cp.pending_refusal(object()))


class TestOidcLoginPages(_AppCase):
    """The OIDC provider's own login form follows the same rule."""

    REDIRECT_URI = "https://rp.example/callback"

    async def _authorize_login(self, account, addr, password=None):
        from tests.test_oidc_phase4 import _csrf_from, _pkce_pair
        from txwtf.core import oidc_flow

        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            client_id, _secret = await oidc_flow.register_oidc_client(
                session, "Test RP", [self.REDIRECT_URI], scopes="openid profile"
            )
        _verifier, challenge = _pkce_pair()
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": self.REDIRECT_URI,
            "scope": "openid profile",
            "state": "xyz",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self._lifespan.app),
            base_url="http://localhost",
            headers={"X-Forwarded-For": addr},
        ) as ac:
            page = await ac.get("/oauth/authorize", params=params)
            # The form itself is served, so an exempt account can use it.
            self.assertEqual(page.status_code, 200, page.text)
            return await ac.post(
                "/oauth/authorize/login",
                data={
                    **params,
                    "username": account["username"],
                    "password": password or account["password"],
                    "csrf_token": _csrf_from(page),
                },
            )

    async def test_ordinary_account_gets_the_refusal_page(self):
        user = await self._account()
        await self._set_policy(mode="deny", countries=["KP"])
        for password in (None, "not-the-password"):
            resp = await self._authorize_login(user, KP, password)
            self.assertEqual(resp.status_code, 403, resp.text)
            self.assertIn(
                "does not accept connections from your country (KP)", resp.text
            )
            self.assertNotIn("txwtf_oidc_session", resp.headers.get("set-cookie", ""))

    async def test_exempt_account_gets_consent(self):
        await self._set_policy(mode="deny", countries=["KP"])
        resp = await self._authorize_login(self.admin, KP)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("txwtf_oidc_session", resp.headers.get("set-cookie", ""))


class _FakeWebSocket:
    def __init__(self, scope):
        self.scope = scope
        self.closed = None

    async def close(self, code=1000, reason=None):
        self.closed = code


class TestWebSocket(_AppCase):
    async def _run(self, query: bytes, accept_marks_exempt=False):
        sent = []
        incoming = [{"type": "websocket.connect"}]

        async def inner(scope, receive, send):
            await receive()
            if accept_marks_exempt:
                scope[cp.SCOPE_EXEMPT] = True
            await send({"type": "websocket.accept"})

        middleware = api_cp.CountryPolicyMiddleware(
            inner, engine=self.engine, jwt_secret="x", jwt_algorithm="HS256"
        )
        scope = {
            "type": "websocket",
            "path": "/ws/events",
            "query_string": query,
            "headers": [(b"x-forwarded-for", KP.encode())],
            "client": ("127.0.0.1", 1),
        }

        async def receive():
            return incoming.pop(0) if incoming else {"type": "websocket.disconnect"}

        async def send(message):
            sent.append(message)

        await middleware(scope, receive, send)
        return scope, sent

    async def test_anonymous_upgrade_is_refused(self):
        await self._set_policy(mode="deny", countries=["KP"])
        _scope, sent = await self._run(b"channels=events.public")
        self.assertEqual(sent[0]["type"], "websocket.close")
        self.assertEqual(sent[0]["code"], api_cp.WS_CLOSE_COUNTRY_REFUSED)

    async def test_authenticated_upgrade_needs_an_exemption(self):
        await self._set_policy(mode="deny", countries=["KP"])
        scope, sent = await self._run(b"ticket=wst_x")
        self.assertEqual(scope[cp.SCOPE_REFUSED], "KP")
        self.assertEqual(sent[0]["type"], "websocket.close")
        _scope, sent = await self._run(b"ticket=wst_x", accept_marks_exempt=True)
        self.assertEqual(sent[0]["type"], "websocket.accept")

    async def test_admitted_country_is_untouched(self):
        await self._set_policy(mode="deny", countries=["FR"])
        scope, sent = await self._run(b"")
        self.assertNotIn(cp.SCOPE_REFUSED, scope)
        self.assertEqual(sent[0]["type"], "websocket.accept")

    async def test_exemption_after_authentication(self):
        await self._set_policy(mode="deny", countries=["KP"])
        user = await self._account()

        ws = _FakeWebSocket({cp.SCOPE_REFUSED: "KP"})
        self.assertFalse(await api_cp.apply_to_websocket(self.engine, ws, user["id"]))
        self.assertEqual(ws.closed, api_cp.WS_CLOSE_COUNTRY_REFUSED)

        ws = _FakeWebSocket({cp.SCOPE_REFUSED: "KP"})
        self.assertFalse(await api_cp.apply_to_websocket(self.engine, ws, None))

        ws = _FakeWebSocket({cp.SCOPE_REFUSED: "KP"})
        self.assertTrue(
            await api_cp.apply_to_websocket(self.engine, ws, self.admin["id"])
        )
        self.assertTrue(ws.scope[cp.SCOPE_EXEMPT])
        self.assertIsNone(ws.closed)

        ws = _FakeWebSocket({})
        self.assertTrue(await api_cp.apply_to_websocket(self.engine, ws, None))


class TestSettingsApi(_AppCase):
    async def test_defaults(self):
        async with self._client(US) as ac:
            resp = await ac.get(
                "/admin/traffic/country-policy", headers=self.admin_headers
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["mode"], "off")
        self.assertEqual(body["countries"], [])
        self.assertTrue(body["admit_unknown"])
        self.assertTrue(body["exempt_federation"])
        self.assertTrue(body["exempt_backchannel"])
        self.assertEqual(body["exempt_users"], [])
        self.assertIn("geoip_available", body)

    async def test_round_trip(self):
        user = await self._account()
        put = await self._set_policy(
            mode="allow",
            countries=["us", "fr"],
            admit_unknown=False,
            exempt_backchannel=False,
            exempt_users=[user["username"]],
        )
        self.assertEqual(put["countries"], ["FR", "US"])
        async with self._client(US) as ac:
            got = (
                await ac.get(
                    "/admin/traffic/country-policy", headers=self.admin_headers
                )
            ).json()
        self.assertEqual(got["mode"], "allow")
        self.assertEqual(got["countries"], ["FR", "US"])
        self.assertFalse(got["admit_unknown"])
        self.assertTrue(got["exempt_federation"])
        self.assertFalse(got["exempt_backchannel"])
        self.assertEqual(got["exempt_users"], [user["username"]])

    async def test_rejects_invalid_input(self):
        async with self._client(US) as ac:
            for body in (
                {"mode": "block"},
                {"mode": "deny", "countries": ["Korea"]},
                {"mode": "allow", "countries": []},
                {"mode": "deny", "countries": ["KP"], "exempt_users": ["no_such_x"]},
            ):
                resp = await ac.put(
                    "/admin/traffic/country-policy",
                    json=body,
                    headers=self.admin_headers,
                )
                self.assertEqual(resp.status_code, 400, (body, resp.text))

    async def test_needs_the_permission(self):
        user = await self._account()
        headers = await self._login_headers(user, US)
        async with self._client(US) as ac:
            got = await ac.get("/admin/traffic/country-policy", headers=headers)
            put = await ac.put(
                "/admin/traffic/country-policy",
                json={"mode": "deny", "countries": ["US"]},
                headers=headers,
            )
            anon = await ac.get("/admin/traffic/country-policy")
        self.assertIn(got.status_code, (401, 403), got.text)
        self.assertIn(put.status_code, (401, 403), put.text)
        self.assertIn(anon.status_code, (401, 403), anon.text)
        self.assertEqual(cp.CountryPolicy(), await self._stored())

    async def _stored(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            return await cp.read_policy(session)
