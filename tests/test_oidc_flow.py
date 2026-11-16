"""Endpoint + unit tests for the OIDC authorization-code flow (Phase 2/3).

Covers txwtf.core.oidc_flow and the /oauth/authorize|token|userinfo endpoints
in txwtf.api.oidc. Runs entirely on sqlite (no external infra), following the
LifespanManager + AsyncClient style of tests/test_oidc.py and
tests/test_federation.py.
"""

import os
import re
import secrets
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update as sa_update

from starlette.requests import Request

from txwtf.api import create_app
from txwtf.api.oidc import OIDC_SESSION_COOKIE, _cookie_is_secure
from txwtf.core import federation as fed
from txwtf.core import gen_user, oidc_flow
from txwtf.core.db import get_engine, get_session
from txwtf.core.model import OIDCClient, User
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


def _pkce_pair():
    """Return a fresh (code_verifier, code_challenge) S256 PKCE pair."""
    verifier = secrets.token_urlsafe(48)
    return verifier, oidc_flow.s256_challenge(verifier)


def _csrf_from(resp):
    """Extract the double-submit CSRF token from a rendered login/consent form."""
    m = re.search(r'name="csrf_token" value="([^"]+)"', resp.text)
    return m.group(1) if m else None


class TestOIDCFlow(unittest.IsolatedAsyncioTestCase):
    LOCAL_DOMAIN = "test.example"
    REDIRECT_URI = "https://rp.example/callback"

    def _engine(self):
        db_url = (
            os.environ.get("TXWTF_API_DB_URL")
            or os.environ.get("TXWTF_API_DATABASE_URL")
            or "sqlite+aiosqlite://"
        )
        use_null_pool = os.environ.get("TXWTF_TEST_MODE", "0") == "1"
        return get_engine(db_url, use_null_pool=use_null_pool)

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()
        self._db_engine = self._engine()
        async with get_session(self._db_engine) as session:
            await fed.set_local_domain(session, self.LOCAL_DOMAIN)

    async def asyncTearDown(self):
        if getattr(self, "_db_engine", None) is not None:
            await self._db_engine.dispose()

    # ---- helpers ---------------------------------------------------------

    async def _register_client(
        self,
        redirect_uris=None,
        scopes="openid profile email groups",
        is_confidential=True,
        logo_uri=None,
    ):
        if redirect_uris is None:
            redirect_uris = [self.REDIRECT_URI]
        async with get_session(self._db_engine) as session:
            client_id, client_secret = await oidc_flow.register_oidc_client(
                session,
                "Test RP",
                redirect_uris,
                scopes=scopes,
                is_confidential=is_confidential,
                logo_uri=logo_uri,
            )
        return client_id, client_secret

    def _token_form(self, code, verifier, client_id, client_secret=None):
        """Build the authorization_code exchange form (secret omitted when None)."""
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.REDIRECT_URI,
            "code_verifier": verifier,
            "client_id": client_id,
        }
        if client_secret is not None:
            form["client_secret"] = client_secret
        return form

    async def _register_and_login(self, manager_app):
        """Register + log in a user; return (user_id, bearer_token, creds).

        ``creds`` is a ``{"username", "password"}`` dict so callers can drive the
        interactive login form.
        """
        fake = gen_user()
        async with get_client(manager_app) as ac:
            resp = await ac.post(
                "/user/register",
                json={
                    "username": fake.username,
                    "password": fake.password,
                    "verify_password": fake.password,
                    "name": fake.name,
                    "email": fake.email,
                    "add_user_to_default_group": True,
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            resp = await ac.post(
                "/user/login",
                json={"username": fake.username, "password": fake.password},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
        return (
            body["user"]["id"],
            body["token"],
            {"username": fake.username, "password": fake.password},
        )

    async def _authorize(
        self,
        ac,
        client_id,
        challenge,
        creds=None,
        scope="openid profile email groups",
        state="xyz-state",
        nonce="n-0S6",
        redirect_uri=None,
    ):
        """Drive the interactive authorization flow.

        Returns the GET response directly when it is a validation error (400
        JSON) or protocol redirect. When the GET renders the login page and
        ``creds`` is given, submits the login form and then the approve
        decision, returning the final 302 that carries the code. With no
        ``creds`` the login page itself is returned (for asserting on it).
        """
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri or self.REDIRECT_URI,
            "scope": scope,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        resp = await ac.get("/oauth/authorize", params=params, follow_redirects=False)
        if resp.status_code != 200 or creds is None:
            return resp

        # The forms carry a double-submit CSRF token paired with a cookie the
        # AsyncClient jar keeps for us; a real browser does exactly this.
        login = await ac.post(
            "/oauth/authorize/login",
            data={**params, **creds, "csrf_token": _csrf_from(resp)},
            follow_redirects=False,
        )
        # A failed login re-renders the login form (which still posts to
        # .../login); a success renders the consent form (which posts to
        # .../decision). Both are 200, so only proceed to the decision when we
        # actually reached consent -- otherwise return the (login) response so
        # callers can assert on the error.
        if login.status_code != 200 or "/oauth/authorize/decision" not in login.text:
            return login

        return await ac.post(
            "/oauth/authorize/decision",
            data={**params, "decision": "approve", "csrf_token": _csrf_from(login)},
            follow_redirects=False,
        )

    @staticmethod
    def _extract_query(location):
        return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}

    # ---- authorize -------------------------------------------------------

    async def test_authorize_happy_path_redirects_with_code_and_state(self):
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, token, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                resp = await self._authorize(ac, client_id, challenge, creds=creds)
        self.assertEqual(resp.status_code, 302, resp.text)
        q = self._extract_query(resp.headers["location"])
        self.assertTrue(q.get("code"))
        self.assertEqual(q.get("state"), "xyz-state")

    async def test_authorize_unknown_client_400_no_redirect(self):
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, token, creds = await self._register_and_login(m.app)
            async with get_client(
                m.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                resp = await self._authorize(ac, "bogus-client", challenge)
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertNotIn("location", {k.lower() for k in resp.headers})
        self.assertEqual(resp.json()["error"], "invalid_client")

    async def test_authorize_unregistered_redirect_uri_400_no_redirect(self):
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, token, creds = await self._register_and_login(m.app)
            async with get_client(
                m.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                resp = await self._authorize(
                    ac,
                    client_id,
                    challenge,
                    redirect_uri="https://evil.example/steal",
                )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertNotIn("location", {k.lower() for k in resp.headers})
        self.assertEqual(resp.json()["error"], "invalid_request")

    async def test_authorize_protocol_errors_redirect_to_rp(self):
        # Once the client + redirect_uri are trusted, protocol errors go BACK
        # to the RP as a 302 (never a bare 400), carrying state so the RP can
        # correlate. Each case asserts the specific RFC 6749 error code.
        client_id, _ = await self._register_client(scopes="openid profile email groups")
        _, challenge = _pkce_pair()
        base = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": self.REDIRECT_URI,
            "scope": "openid profile",
            "state": "xyz-state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        cases = [
            ({"response_type": "token"}, "unsupported_response_type"),
            ({"code_challenge": ""}, "invalid_request"),
            ({"code_challenge_method": "plain"}, "invalid_request"),
            ({"scope": "openid banana"}, "invalid_scope"),  # outside allow-list
            ({"scope": "profile email"}, "invalid_scope"),  # missing openid
        ]
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                for override, expected in cases:
                    resp = await ac.get(
                        "/oauth/authorize",
                        params={**base, **override},
                        follow_redirects=False,
                    )
                    self.assertEqual(resp.status_code, 302, f"{override}: {resp.text}")
                    q = self._extract_query(resp.headers["location"])
                    self.assertEqual(q.get("error"), expected, override)
                    self.assertEqual(q.get("state"), "xyz-state", override)
                    self.assertIsNone(q.get("code"), override)

    async def test_decision_rejects_tampered_hidden_fields(self):
        # The consent form's hidden fields are attacker-controllable; the
        # decision POST must re-validate every one of them rather than trusting
        # what comes back. Tamper with redirect_uri and with scope.
        client_id, _ = await self._register_client(scopes="openid profile email groups")
        _, challenge = _pkce_pair()
        base = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": self.REDIRECT_URI,
            "scope": "openid profile",
            "state": "xyz-state",
            "nonce": "n-0S6",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                page = await ac.get(
                    "/oauth/authorize", params=base, follow_redirects=False
                )
                login = await ac.post(
                    "/oauth/authorize/login",
                    data={**base, **creds, "csrf_token": _csrf_from(page)},
                    follow_redirects=False,
                )
                self.assertEqual(login.status_code, 200, login.text)
                csrf = _csrf_from(login)

                # Steer the code to an unregistered destination -> 400, and
                # critically NO redirect to the attacker's URI.
                stolen = await ac.post(
                    "/oauth/authorize/decision",
                    data={
                        **base,
                        "redirect_uri": "https://evil.example/steal",
                        "decision": "approve",
                        "csrf_token": csrf,
                    },
                    follow_redirects=False,
                )
                # Escalate scope beyond what the consent screen displayed.
                escalated = await ac.post(
                    "/oauth/authorize/decision",
                    data={
                        **base,
                        "scope": "openid banana",
                        "decision": "approve",
                        "csrf_token": csrf,
                    },
                    follow_redirects=False,
                )
        self.assertEqual(stolen.status_code, 400, stolen.text)
        self.assertNotIn("location", {k.lower() for k in stolen.headers})
        self.assertEqual(stolen.json()["error"], "invalid_request")
        self.assertEqual(escalated.status_code, 302, escalated.text)
        q = self._extract_query(escalated.headers["location"])
        self.assertEqual(q.get("error"), "invalid_scope")
        self.assertIsNone(q.get("code"))

    async def test_decision_without_session_reshows_login(self):
        # A consent submit with no (or an expired) session cookie must not mint
        # a code — it falls back to the login form.
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/authorize/decision",
                    data={
                        "response_type": "code",
                        "client_id": client_id,
                        "redirect_uri": self.REDIRECT_URI,
                        "scope": "openid profile email groups",
                        "state": "xyz-state",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "decision": "approve",
                    },
                    follow_redirects=False,
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("Sign in", resp.text)
        self.assertNotIn("location", {k.lower() for k in resp.headers})

    async def test_login_without_csrf_token_is_rejected(self):
        # Login CSRF: a cross-site auto-submitted form carries the ATTACKER's
        # credentials and no CSRF cookie/token pair. If it succeeded, the
        # victim's browser would end up holding the attacker's tx.wtf session
        # and would authorize RPs into the attacker's account.
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": self.REDIRECT_URI,
            "scope": "openid profile email groups",
            "state": "xyz-state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                forged = await ac.post(
                    "/oauth/authorize/login",
                    data={**params, **creds},  # no csrf_token, no csrf cookie
                    follow_redirects=False,
                )
                # A mismatched token is rejected too, not just a missing one.
                page = await ac.get(
                    "/oauth/authorize", params=params, follow_redirects=False
                )
                mismatched = await ac.post(
                    "/oauth/authorize/login",
                    data={**params, **creds, "csrf_token": "not-the-real-token"},
                    follow_redirects=False,
                )
        self.assertEqual(forged.status_code, 200, forged.text)
        self.assertNotIn("/oauth/authorize/decision", forged.text)
        self.assertNotIn(OIDC_SESSION_COOKIE, forged.headers.get("set-cookie", ""))
        self.assertEqual(mismatched.status_code, 200, mismatched.text)
        self.assertNotIn("/oauth/authorize/decision", mismatched.text)
        self.assertIsNotNone(_csrf_from(page))

    async def test_decision_without_csrf_token_mints_no_code(self):
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": self.REDIRECT_URI,
            "scope": "openid profile email groups",
            "state": "xyz-state",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                page = await ac.get(
                    "/oauth/authorize", params=params, follow_redirects=False
                )
                login = await ac.post(
                    "/oauth/authorize/login",
                    data={**params, **creds, "csrf_token": _csrf_from(page)},
                    follow_redirects=False,
                )
                self.assertEqual(login.status_code, 200, login.text)
                # Logged in, but the approve POST omits the token.
                resp = await ac.post(
                    "/oauth/authorize/decision",
                    data={**params, "decision": "approve"},
                    follow_redirects=False,
                )
        # Re-rendered consent instead of a 302 carrying a code.
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("location", {k.lower() for k in resp.headers})

    async def test_login_and_consent_pages_are_hardened(self):
        # Framing denial (consent clickjacking), no-store, and the session
        # cookie's flags. httpx records the raw Set-Cookie, so assert on it.
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                page = await self._authorize(ac, client_id, challenge)
                self.assertEqual(page.status_code, 200, page.text)
                login = await ac.post(
                    "/oauth/authorize/login",
                    data={
                        "response_type": "code",
                        "client_id": client_id,
                        "redirect_uri": self.REDIRECT_URI,
                        "scope": "openid profile email groups",
                        "state": "xyz-state",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "csrf_token": _csrf_from(page),
                        **creds,
                    },
                    follow_redirects=False,
                )
        for resp in (page, login):
            self.assertEqual(resp.headers.get("x-frame-options"), "DENY")
            self.assertIn(
                "frame-ancestors 'none'",
                resp.headers.get("content-security-policy", ""),
            )
            self.assertEqual(resp.headers.get("cache-control"), "no-store")

        cookies = login.headers.get_list("set-cookie")
        session_cookie = next(
            (c for c in cookies if c.startswith(f"{OIDC_SESSION_COOKIE}=")), None
        )
        self.assertIsNotNone(session_cookie, cookies)
        self.assertIn("HttpOnly", session_cookie)
        self.assertIn("SameSite=lax", session_cookie.replace("samesite", "SameSite"))

    async def test_authorize_rejects_oversized_and_malformed_parameters(self):
        # nonce/state land in VARCHAR(512) columns and are echoed into HTML and
        # Location headers; code_challenge must be a well-formed S256 value.
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        base = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": self.REDIRECT_URI,
            "scope": "openid profile",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                huge_nonce = await ac.get(
                    "/oauth/authorize",
                    params={**base, "nonce": "n" * 5000},
                    follow_redirects=False,
                )
                huge_state = await ac.get(
                    "/oauth/authorize",
                    params={**base, "state": "s" * 5000},
                    follow_redirects=False,
                )
                # Non-ASCII / wrong-shape challenge must be refused up front,
                # never stored to blow up the constant-time compare later.
                bad_challenge = await ac.get(
                    "/oauth/authorize",
                    params={**base, "code_challenge": "é" * 43},
                    follow_redirects=False,
                )
        for resp in (huge_nonce, huge_state):
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(resp.json()["error"], "invalid_request")
            self.assertNotIn("location", {k.lower() for k in resp.headers})
        self.assertEqual(bad_challenge.status_code, 302, bad_challenge.text)
        q = self._extract_query(bad_challenge.headers["location"])
        self.assertEqual(q.get("error"), "invalid_request")

    async def test_reflected_parameters_are_html_escaped(self):
        # state/nonce are attacker-controlled and re-emitted as hidden fields.
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        payload = '"><script>alert(1)</script>'
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                resp = await ac.get(
                    "/oauth/authorize",
                    params={
                        "response_type": "code",
                        "client_id": client_id,
                        "redirect_uri": self.REDIRECT_URI,
                        "scope": "openid profile",
                        "state": payload,
                        "nonce": payload,
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                    },
                    follow_redirects=False,
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("<script>alert(1)</script>", resp.text)
        self.assertIn("&lt;script&gt;", resp.text)

    async def test_authorize_unauthenticated_shows_login(self):
        # A browser with no session cookie is shown the login form (200 HTML),
        # never a bearer challenge — the whole point of the interactive flow.
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                resp = await self._authorize(ac, client_id, challenge)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("Sign in", resp.text)

    async def test_authorize_bad_credentials_reshows_login(self):
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                resp = await self._authorize(
                    ac,
                    client_id,
                    challenge,
                    creds={"username": "nope", "password": "wrong"},
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("Invalid username or password", resp.text)

    async def test_authorize_deny_redirects_access_denied(self):
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        params = None
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                # Log in, then submit a deny decision.
                base = {
                    "response_type": "code",
                    "client_id": client_id,
                    "redirect_uri": self.REDIRECT_URI,
                    "scope": "openid profile email groups",
                    "state": "xyz-state",
                    "nonce": "n-0S6",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                }
                page = await ac.get(
                    "/oauth/authorize", params=base, follow_redirects=False
                )
                login = await ac.post(
                    "/oauth/authorize/login",
                    data={**base, **creds, "csrf_token": _csrf_from(page)},
                    follow_redirects=False,
                )
                resp = await ac.post(
                    "/oauth/authorize/decision",
                    data={
                        **base,
                        "decision": "deny",
                        "csrf_token": _csrf_from(login),
                    },
                    follow_redirects=False,
                )
        self.assertEqual(resp.status_code, 302, resp.text)
        q = self._extract_query(resp.headers["location"])
        self.assertEqual(q.get("error"), "access_denied")
        self.assertEqual(q.get("state"), "xyz-state")
        self.assertIsNone(q.get("code"))

    # ---- token -----------------------------------------------------------

    async def _do_authorize_get_code(self, ac, client_id, challenge, creds, **kw):
        resp = await self._authorize(ac, client_id, challenge, creds=creds, **kw)
        self.assertEqual(resp.status_code, 302, resp.text)
        return self._extract_query(resp.headers["location"])["code"]

    async def test_token_happy_path(self):
        client_id, client_secret = await self._register_client()
        verifier, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, token, creds = await self._register_and_login(m.app)
            async with get_client(
                m.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.REDIRECT_URI,
                        "code_verifier": verifier,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers.get("cache-control"), "no-store")
        body = resp.json()
        self.assertTrue(body["access_token"])
        self.assertTrue(body["id_token"])
        self.assertEqual(body["token_type"], "Bearer")

    async def test_token_pkce_failure_invalid_grant(self):
        client_id, client_secret = await self._register_client()
        _, challenge = _pkce_pair()
        wrong_verifier = secrets.token_urlsafe(48)  # does not match challenge
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, token, creds = await self._register_and_login(m.app)
            async with get_client(
                m.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.REDIRECT_URI,
                        "code_verifier": wrong_verifier,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_grant")

    async def test_token_code_redeemed_by_a_different_client_fails(self):
        # Codes are bound to the issuing client: a second registered client
        # (with valid credentials of its own) must not be able to redeem it.
        client_id, client_secret = await self._register_client()
        other_id, other_secret = await self._register_client(
            redirect_uris=[self.REDIRECT_URI]
        )
        verifier, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data=self._token_form(code, verifier, other_id, other_secret),
                )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_grant")

    async def test_token_code_reuse_fails(self):
        client_id, client_secret = await self._register_client()
        verifier, challenge = _pkce_pair()
        form = None
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, token, creds = await self._register_and_login(m.app)
            async with get_client(
                m.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            form = {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.REDIRECT_URI,
                "code_verifier": verifier,
                "client_id": client_id,
                "client_secret": client_secret,
            }
            async with get_client(m.app) as ac:
                first = await ac.post("/oauth/token", data=form)
                second = await ac.post("/oauth/token", data=form)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 400, second.text)
        self.assertEqual(second.json()["error"], "invalid_grant")

    async def test_token_expired_code_invalid_grant(self):
        client_id, client_secret = await self._register_client()
        verifier, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            user_id, _, _ = await self._register_and_login(m.app)
            # Mint an already-expired code directly via the core (ttl in the past).
            async with get_session(self._db_engine) as session:
                client = await oidc_flow.get_oidc_client(session, client_id)
                raw_code = await oidc_flow.issue_authorization_code(
                    session,
                    client=client,
                    user_id=user_id,
                    redirect_uri=self.REDIRECT_URI,
                    scope="openid",
                    nonce=None,
                    code_challenge=challenge,
                    ttl_seconds=-5,
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": raw_code,
                        "redirect_uri": self.REDIRECT_URI,
                        "code_verifier": verifier,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_grant")

    async def test_token_redirect_uri_mismatch_invalid_grant(self):
        client_id, client_secret = await self._register_client(
            redirect_uris=[self.REDIRECT_URI, "https://rp.example/other"]
        )
        verifier, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, token, creds = await self._register_and_login(m.app)
            async with get_client(
                m.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        # Registered, but NOT the one the code was bound to.
                        "redirect_uri": "https://rp.example/other",
                        "code_verifier": verifier,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_grant")

    async def test_token_bad_client_secret_401(self):
        client_id, _ = await self._register_client()
        verifier, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, token, creds = await self._register_and_login(m.app)
            async with get_client(
                m.app, headers={"Authorization": f"Bearer {token}"}
            ) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.REDIRECT_URI,
                        "code_verifier": verifier,
                        "client_id": client_id,
                        "client_secret": "wrong-secret",
                    },
                )
        self.assertEqual(resp.status_code, 401, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_client")

    async def test_token_unsupported_grant_type(self):
        client_id, client_secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "client_credentials",
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "unsupported_grant_type")

    # ---- public clients (token_endpoint_auth_method=none) ----------------

    async def test_public_client_token_exchange_without_secret(self):
        client_id, client_secret = await self._register_client(is_confidential=False)
        self.assertIsNone(client_secret)  # no secret is ever issued
        verifier, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token", data=self._token_form(code, verifier, client_id)
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["access_token"])
        self.assertTrue(body["id_token"])

    async def test_public_client_still_requires_valid_pkce(self):
        client_id, _ = await self._register_client(is_confidential=False)
        _, challenge = _pkce_pair()
        wrong_verifier = secrets.token_urlsafe(48)
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data=self._token_form(code, wrong_verifier, client_id),
                )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_grant")

    async def test_token_client_secret_basic_auth(self):
        # _parse_client_auth supports HTTP Basic (client_secret_basic), which
        # keeps the secret out of the request body — exercise that path, not
        # just the POST-body form.
        client_id, client_secret = await self._register_client()
        verifier, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.REDIRECT_URI,
                        "code_verifier": verifier,
                    },
                    auth=(client_id, client_secret),
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["id_token"])

    async def test_public_client_refresh_flow(self):
        # A public client (no secret) must be able to obtain AND rotate a
        # refresh token using client_id alone.
        client_id, client_secret = await self._register_client(
            scopes=self.OFFLINE_SCOPES, is_confidential=False
        )
        self.assertIsNone(client_secret)
        verifier, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds, scope=self.OFFLINE_SCOPES
                )
            async with get_client(m.app) as ac:
                first = await ac.post(
                    "/oauth/token", data=self._token_form(code, verifier, client_id)
                )
                self.assertEqual(first.status_code, 200, first.text)
                refresh_token = first.json()["refresh_token"]
                rotated = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": refresh_token,
                        "client_id": client_id,
                    },
                )
        self.assertEqual(rotated.status_code, 200, rotated.text)
        self.assertTrue(rotated.json()["access_token"])
        self.assertNotEqual(rotated.json()["refresh_token"], refresh_token)

    async def test_confidential_client_missing_secret_401(self):
        # A confidential client must NOT be able to authenticate as public by
        # simply omitting its secret.
        client_id, _ = await self._register_client()
        verifier, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token", data=self._token_form(code, verifier, client_id)
                )
        self.assertEqual(resp.status_code, 401, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_client")

    # ---- refresh tokens --------------------------------------------------

    OFFLINE_SCOPES = "openid profile email groups offline_access"

    async def _get_tokens_with_refresh(self, m, scope=None):
        """Full authorize+exchange with offline_access.

        Returns ``(form_client, body, user_id)`` where ``form_client`` is the
        client_id/client_secret dict for token-endpoint forms.
        """
        client_id, client_secret = await self._register_client(
            scopes=self.OFFLINE_SCOPES
        )
        verifier, challenge = _pkce_pair()
        user_id, _, creds = await self._register_and_login(m.app)
        async with get_client(m.app) as ac:
            code = await self._do_authorize_get_code(
                ac, client_id, challenge, creds, scope=scope or self.OFFLINE_SCOPES
            )
        async with get_client(m.app) as ac:
            resp = await ac.post(
                "/oauth/token",
                data=self._token_form(code, verifier, client_id, client_secret),
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        return (
            {"client_id": client_id, "client_secret": client_secret},
            resp.json(),
            user_id,
        )

    async def test_refresh_token_issued_only_with_offline_access(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, body, _ = await self._get_tokens_with_refresh(m)
            self.assertTrue(body.get("refresh_token"))

            # Same flow WITHOUT offline_access -> no refresh token.
            client_id, client_secret = await self._register_client()
            verifier, challenge = _pkce_pair()
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data=self._token_form(code, verifier, client_id, client_secret),
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertNotIn("refresh_token", resp.json())

    async def test_refresh_grant_rotates_token(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            client, body, _ = await self._get_tokens_with_refresh(m)
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        **client,
                    },
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        refreshed = resp.json()
        self.assertTrue(refreshed["access_token"])
        self.assertTrue(refreshed["id_token"])
        self.assertTrue(refreshed["refresh_token"])
        # Rotation: the successor is a NEW token and the response is no-store.
        self.assertNotEqual(refreshed["refresh_token"], body["refresh_token"])
        self.assertNotEqual(refreshed["access_token"], body["access_token"])
        self.assertEqual(resp.headers.get("cache-control"), "no-store")

    async def test_refresh_reuse_detection_revokes_family(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            client, body, _ = await self._get_tokens_with_refresh(m)
            async with get_client(m.app) as ac:
                first = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        **client,
                    },
                )
                self.assertEqual(first.status_code, 200, first.text)
                successor = first.json()["refresh_token"]

                # Replaying the ORIGINAL (already-rotated) token is reuse...
                replay = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        **client,
                    },
                )
                # ...and it must also have revoked the live successor (family
                # revocation), forcing a fresh interactive authorization.
                after = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": successor,
                        **client,
                    },
                )
        self.assertEqual(replay.status_code, 400, replay.text)
        self.assertEqual(replay.json()["error"], "invalid_grant")
        self.assertEqual(after.status_code, 400, after.text)
        self.assertEqual(after.json()["error"], "invalid_grant")

    async def test_refresh_wrong_client_invalid_grant_and_revokes_family(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            client, body, _ = await self._get_tokens_with_refresh(m)
            other_id, other_secret = await self._register_client(
                redirect_uris=["https://other.example/cb"]
            )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        "client_id": other_id,
                        "client_secret": other_secret,
                    },
                )
                # The token surfacing at the wrong client is a theft signal:
                # the family must be revoked, so even the LEGITIMATE client's
                # never-used token is now dead (not just rejected for other).
                legit = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        **client,
                    },
                )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_grant")
        self.assertEqual(legit.status_code, 400, legit.text)
        self.assertEqual(legit.json()["error"], "invalid_grant")

    async def test_refresh_scope_narrowing(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            client, body, _ = await self._get_tokens_with_refresh(m)
            async with get_client(m.app) as ac:
                narrowed = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        "scope": "openid email",
                        **client,
                    },
                )
                self.assertEqual(narrowed.status_code, 200, narrowed.text)
                # Widening beyond the original grant must fail.
                widened = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": narrowed.json()["refresh_token"],
                        "scope": "openid email bogus_scope",
                        **client,
                    },
                )
        self.assertEqual(narrowed.json()["scope"], "openid email")
        self.assertEqual(widened.status_code, 400, widened.text)
        self.assertEqual(widened.json()["error"], "invalid_scope")

    async def test_refresh_widening_beyond_grant_rejected(self):
        # The client is ALLOWED the full scope set, but the user only granted
        # a subset — refreshing must be bounded by the GRANT, not the client's
        # allow-list, and a narrowed refresh must not shrink later refreshes.
        granted = "openid email offline_access"
        async with LifespanManager(self._app, startup_timeout=30) as m:
            client, body, _ = await self._get_tokens_with_refresh(m, scope=granted)
            async with get_client(m.app) as ac:
                # "groups" is client-allowed but was never granted by the user.
                widened = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        "scope": "openid groups",
                        **client,
                    },
                )
                self.assertEqual(widened.status_code, 400, widened.text)
                self.assertEqual(widened.json()["error"], "invalid_scope")

                # The failed widening happens before the burn, so the token is
                # still live: narrow to "openid" ...
                narrowed = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        "scope": "openid",
                        **client,
                    },
                )
                self.assertEqual(narrowed.status_code, 200, narrowed.text)
                self.assertEqual(narrowed.json()["scope"], "openid")

                # ... and the successor still carries the ORIGINAL grant: the
                # full granted scope refreshes fine after a narrowed refresh.
                restored = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": narrowed.json()["refresh_token"],
                        "scope": granted,
                        **client,
                    },
                )
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(set(restored.json()["scope"].split()), set(granted.split()))

    async def test_refresh_expired_token_invalid_grant(self):
        client_id, client_secret = await self._register_client(
            scopes=self.OFFLINE_SCOPES
        )
        async with LifespanManager(self._app, startup_timeout=30) as m:
            user_id, _, _ = await self._register_and_login(m.app)
            # Mint an already-expired refresh token directly via the core.
            async with get_session(self._db_engine) as session:
                raw_refresh = await oidc_flow.issue_refresh_token(
                    session,
                    client_id=client_id,
                    user_id=user_id,
                    scope=self.OFFLINE_SCOPES,
                    auth_time=datetime.now(timezone.utc),
                    ttl_seconds=-5,
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": raw_refresh,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_grant")

    async def test_disabled_user_cannot_refresh_or_use_tokens(self):
        # Banning a user (enabled=False) must cut off the refresh grant and
        # userinfo exactly like it kills interactive logins elsewhere.
        async with LifespanManager(self._app, startup_timeout=30) as m:
            client, body, user_id = await self._get_tokens_with_refresh(m)
            async with get_session(self._db_engine) as session:
                await session.exec(
                    sa_update(User).where(User.id == user_id).values(enabled=False)
                )
                await session.commit()
            async with get_client(m.app) as ac:
                refresh = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        **client,
                    },
                )
                ui = await ac.get(
                    "/oauth/userinfo",
                    headers={"Authorization": f"Bearer {body['access_token']}"},
                )
        self.assertEqual(refresh.status_code, 400, refresh.text)
        self.assertEqual(refresh.json()["error"], "invalid_grant")
        self.assertEqual(ui.status_code, 401, ui.text)

    async def test_code_replay_revokes_tokens_from_first_exchange(self):
        # RFC 6749 §4.1.2: replaying a code must deny AND revoke everything
        # the first exchange produced — access token and refresh family.
        client_id, client_secret = await self._register_client(
            scopes=self.OFFLINE_SCOPES
        )
        verifier, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds, scope=self.OFFLINE_SCOPES
                )
            form = self._token_form(code, verifier, client_id, client_secret)
            async with get_client(m.app) as ac:
                first = await ac.post("/oauth/token", data=form)
                self.assertEqual(first.status_code, 200, first.text)
                body = first.json()

                replay = await ac.post("/oauth/token", data=form)
                self.assertEqual(replay.status_code, 400, replay.text)
                self.assertEqual(replay.json()["error"], "invalid_grant")

                # The first exchange's access token is now dead ...
                ui = await ac.get(
                    "/oauth/userinfo",
                    headers={"Authorization": f"Bearer {body['access_token']}"},
                )
                # ... and so is its refresh family.
                refresh = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                )
        self.assertEqual(ui.status_code, 401, ui.text)
        self.assertEqual(refresh.status_code, 400, refresh.text)
        self.assertEqual(refresh.json()["error"], "invalid_grant")

    async def test_non_ascii_code_verifier_is_invalid_grant_not_500(self):
        client_id, client_secret = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _, _, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds
                )
            async with get_client(m.app) as ac:
                resp = await ac.post(
                    "/oauth/token",
                    data=self._token_form(code, "é" * 43, client_id, client_secret),
                )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_grant")

    # ---- userinfo --------------------------------------------------------

    async def test_userinfo_happy_and_scope_gating(self):
        client_id, client_secret = await self._register_client()
        verifier, challenge = _pkce_pair()
        # Request WITHOUT the email scope -> userinfo must omit email claims.
        scope = "openid profile groups"
        async with LifespanManager(self._app, startup_timeout=30) as m:
            user_id, token, creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                code = await self._do_authorize_get_code(
                    ac, client_id, challenge, creds, scope=scope
                )
            async with get_client(m.app) as ac:
                tok = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.REDIRECT_URI,
                        "code_verifier": verifier,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                )
                self.assertEqual(tok.status_code, 200, tok.text)
                access_token = tok.json()["access_token"]
                ui = await ac.get(
                    "/oauth/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
        self.assertEqual(ui.status_code, 200, ui.text)
        # Identity material tied to a bearer credential — never cacheable.
        self.assertEqual(ui.headers.get("cache-control"), "no-store")
        claims = ui.json()
        self.assertEqual(claims["sub"], str(user_id))
        self.assertIn("preferred_username", claims)  # profile scope present
        self.assertNotIn("email", claims)  # email scope was NOT requested

    async def test_userinfo_invalid_token(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                resp = await ac.get(
                    "/oauth/userinfo",
                    headers={"Authorization": "Bearer not-a-real-token"},
                )
        self.assertEqual(resp.status_code, 401, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_token")
        self.assertIn("www-authenticate", {k.lower() for k in resp.headers})

    async def test_userinfo_picture_from_uploaded_avatar_is_absolute(self):
        """profile scope resolves an uploaded avatar (avatar_file_id -> UserFile)
        to an ABSOLUTE picture URL and splits the display name into
        given_name/family_name.

        Regression guard: the old build_userinfo read only the legacy
        ``avatar_url`` column, so anyone who *uploaded* an avatar got no
        ``picture`` claim at all — the reason WordPress avatars never synced.
        """
        import hashlib

        from sqlmodel import select as _select

        from txwtf.core.model import UserFile
        from txwtf.core.oidc import oidc_issuer

        async with LifespanManager(self._app, startup_timeout=30) as m:
            user_id, _, _ = await self._register_and_login(m.app)
            engine = self._app._engine
            async with get_session(engine) as session:
                user = (
                    await session.exec(_select(User).where(User.id == user_id))
                ).one()
                user.name = "Ada Lovelace"
                # An uploaded avatar: referenced via avatar_file_id, with the
                # legacy avatar_url column left empty.
                uf = UserFile(
                    user_id=user_id,
                    original_name="ada.png",
                    mime_type="image/png",
                    file_size=1024,
                    storage_key="ada-avatar.png",
                    checksum_sha256=hashlib.sha256(b"ada").hexdigest(),
                )
                session.add(uf)
                await session.commit()
                await session.refresh(uf)
                user.avatar_file_id = uf.id
                user.avatar_url = None
                session.add(user)
                await session.commit()
                await session.refresh(user)

                claims = await oidc_flow.build_userinfo(session, user, "openid profile")
                issuer = await oidc_issuer(session)

        self.assertEqual(claims["name"], "Ada Lovelace")
        self.assertEqual(claims["given_name"], "Ada")
        self.assertEqual(claims["family_name"], "Lovelace")
        # Absolute, rooted at the issuer, resolved from the UserFile — not the
        # empty avatar_url column, and not a root-relative "/uploads/..." path a
        # cross-origin RP could not fetch.
        self.assertEqual(claims["picture"], f"{issuer}/uploads/ada-avatar.png")
        # email scope was not requested.
        self.assertNotIn("email", claims)

    async def test_userinfo_description_claim(self):
        """profile scope surfaces the user's bio as the private
        ``txwtf_description`` claim, truncated to
        ``oidc_flow.DESCRIPTION_CLAIM_MAX_CHARS`` — and omits the claim
        entirely when there is no bio to send.
        """
        from sqlmodel import select as _select

        async with LifespanManager(self._app, startup_timeout=30) as m:
            user_id, _, _ = await self._register_and_login(m.app)
            engine = self._app._engine

            # No bio -> claim absent, not an empty string. register_user() seeds
            # a non-empty fake description, so clear it explicitly rather than
            # relying on a freshly-registered user having none.
            async with get_session(engine) as session:
                user = (
                    await session.exec(_select(User).where(User.id == user_id))
                ).one()
                user.description = None
                session.add(user)
                await session.commit()
                await session.refresh(user)
                claims = await oidc_flow.build_userinfo(session, user, "openid profile")
            self.assertNotIn(oidc_flow.DESCRIPTION_CLAIM, claims)

            # Short bio -> passed through unchanged.
            async with get_session(engine) as session:
                user = (
                    await session.exec(_select(User).where(User.id == user_id))
                ).one()
                user.description = "  Builds chaos engines.  "
                session.add(user)
                await session.commit()
                await session.refresh(user)
                claims = await oidc_flow.build_userinfo(session, user, "openid profile")
            self.assertEqual(
                claims[oidc_flow.DESCRIPTION_CLAIM], "Builds chaos engines."
            )

            # Bio past the cap -> truncated with a trailing ellipsis, and never
            # longer than the cap.
            async with get_session(engine) as session:
                user = (
                    await session.exec(_select(User).where(User.id == user_id))
                ).one()
                user.description = "x" * (oidc_flow.DESCRIPTION_CLAIM_MAX_CHARS + 200)
                session.add(user)
                await session.commit()
                await session.refresh(user)
                claims = await oidc_flow.build_userinfo(session, user, "openid profile")
        value = claims[oidc_flow.DESCRIPTION_CLAIM]
        self.assertEqual(len(value), oidc_flow.DESCRIPTION_CLAIM_MAX_CHARS)
        self.assertTrue(value.endswith("…"))

    async def test_login_page_is_branded_with_client_name_and_logo(self):
        # A user lands on /oauth/authorize from someone ELSE's site, so the
        # login page must say whose sign-in this is: name always, logo when
        # the client registered one (https-only, enforced at registration).
        logo = "https://rp.example/logo.png"
        client_id, _ = await self._register_client(logo_uri=logo)
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                resp = await ac.get(
                    "/oauth/authorize",
                    params={
                        "response_type": "code",
                        "client_id": client_id,
                        "redirect_uri": self.REDIRECT_URI,
                        "scope": "openid profile email groups",
                        "state": "xyz-state",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                    },
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("to continue to", resp.text)
        self.assertIn("Test RP", resp.text)
        self.assertIn(logo, resp.text)
        # The CSP must keep denying framing AND restrict images to https so
        # only a registered (validated) logo can ever paint on this page.
        csp = resp.headers.get("content-security-policy", "")
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("img-src https:", csp)

    async def test_login_page_branding_without_logo_is_name_only(self):
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                resp = await ac.get(
                    "/oauth/authorize",
                    params={
                        "response_type": "code",
                        "client_id": client_id,
                        "redirect_uri": self.REDIRECT_URI,
                        "scope": "openid profile email groups",
                        "state": "xyz-state",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                    },
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("to continue to", resp.text)
        self.assertIn("Test RP", resp.text)
        # No logo registered -> the brand banner renders no <img> at all.
        self.assertNotIn('class="brand"><img', resp.text.replace("\n", ""))


class TestOIDCFlowUnits(unittest.IsolatedAsyncioTestCase):
    """Pure-logic tests for the PKCE / hashing / scope helpers."""

    def test_s256_challenge_matches_rfc_example(self):
        # RFC 7636 Appendix B canonical vector.
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        expected = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        self.assertEqual(oidc_flow.s256_challenge(verifier), expected)

    def test_verify_pkce_s256(self):
        verifier = "some-verifier-value-123456789"
        challenge = oidc_flow.s256_challenge(verifier)
        self.assertTrue(oidc_flow.verify_pkce_s256(verifier, challenge))
        self.assertFalse(oidc_flow.verify_pkce_s256("wrong", challenge))
        self.assertFalse(oidc_flow.verify_pkce_s256("", challenge))

    def test_hash_token_is_sha256_hex(self):
        h = oidc_flow.hash_token("abc")
        self.assertEqual(len(h), 64)
        self.assertEqual(
            h, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        )

    def test_parse_scope_dedupes_and_orders(self):
        self.assertEqual(
            oidc_flow.parse_scope("openid profile openid email"),
            ["openid", "profile", "email"],
        )
        self.assertEqual(oidc_flow.parse_scope(""), [])
        self.assertEqual(oidc_flow.parse_scope(None), [])

    def test_split_name_best_effort(self):
        self.assertEqual(oidc_flow._split_name("Ada Lovelace"), ("Ada", "Lovelace"))
        # Everything after the first token is the family name.
        self.assertEqual(
            oidc_flow._split_name("Mary Jane Watson"), ("Mary", "Jane Watson")
        )
        # Single token -> given name only.
        self.assertEqual(oidc_flow._split_name("Prince"), ("Prince", None))
        # Surrounding / interior whitespace is collapsed at the split point.
        self.assertEqual(
            oidc_flow._split_name("  Ada   Lovelace  "), ("Ada", "Lovelace")
        )
        self.assertEqual(oidc_flow._split_name(""), (None, None))
        self.assertEqual(oidc_flow._split_name("   "), (None, None))
        self.assertEqual(oidc_flow._split_name(None), (None, None))

    def test_truncate_claim_text(self):
        # Under the cap -> unchanged.
        self.assertEqual(oidc_flow._truncate_claim_text("short", max_chars=10), "short")
        # Exactly at the cap -> unchanged, no ellipsis.
        self.assertEqual(
            oidc_flow._truncate_claim_text("1234567890", max_chars=10), "1234567890"
        )
        # Over the cap -> cut to max_chars total, including the ellipsis.
        truncated = oidc_flow._truncate_claim_text("12345678901", max_chars=10)
        self.assertEqual(len(truncated), 10)
        self.assertEqual(truncated, "123456789…")

    def test_absolutize_url(self):
        iss = "https://tx.wtf"
        # Root-relative path (the filesystem-backend default) -> rooted at issuer.
        self.assertEqual(
            oidc_flow._absolutize_url("/uploads/a.png", iss),
            "https://tx.wtf/uploads/a.png",
        )
        # Bare relative path -> joined under the issuer root.
        self.assertEqual(
            oidc_flow._absolutize_url("uploads/a.png", iss),
            "https://tx.wtf/uploads/a.png",
        )
        # Already absolute (S3/CDN public_url) or protocol-relative -> unchanged.
        self.assertEqual(
            oidc_flow._absolutize_url("https://cdn.example/a.png", iss),
            "https://cdn.example/a.png",
        )
        self.assertEqual(
            oidc_flow._absolutize_url("//cdn.example/a.png", iss),
            "//cdn.example/a.png",
        )
        # A trailing slash on the issuer must not double up.
        self.assertEqual(
            oidc_flow._absolutize_url("/a.png", "https://tx.wtf/"),
            "https://tx.wtf/a.png",
        )

    def _request(self, scheme="http", host="tx.wtf", headers=None):
        """Build a minimal Starlette Request for the cookie-flag helpers."""
        raw_headers = [(b"host", host.encode())]
        for k, v in (headers or {}).items():
            raw_headers.append((k.lower().encode(), v.encode()))
        return Request(
            {
                "type": "http",
                "http_version": "1.1",
                "method": "GET",
                "scheme": scheme,
                "path": "/oauth/authorize",
                "raw_path": b"/oauth/authorize",
                "query_string": b"",
                "root_path": "",
                "headers": raw_headers,
                "server": (host, 80),
                "client": ("10.0.0.1", 1234),
            }
        )

    def test_cookie_secure_flag_is_not_inferred_from_scheme_alone(self):
        # Behind a TLS-terminating proxy uvicorn reports scheme "http" unless
        # the peer is in forwarded_allow_ips (default 127.0.0.1), which a
        # container behind nginx is not. This cookie carries the user's full
        # txwtf JWT, so it must not silently lose Secure there.
        self.assertTrue(_cookie_is_secure(self._request(scheme="http")))
        self.assertTrue(_cookie_is_secure(self._request(scheme="https")))
        self.assertTrue(
            _cookie_is_secure(
                self._request(scheme="http", headers={"X-Forwarded-Proto": "https"})
            )
        )
        # A proxy chain reports the client-most protocol first.
        self.assertTrue(
            _cookie_is_secure(
                self._request(
                    scheme="http", headers={"X-Forwarded-Proto": "https, http"}
                )
            )
        )
        # Only genuine loopback http development skips Secure.
        self.assertFalse(_cookie_is_secure(self._request(host="localhost")))
        self.assertFalse(_cookie_is_secure(self._request(host="127.0.0.1")))
        # ...and even locally, an explicit https forwarded proto wins.
        self.assertTrue(
            _cookie_is_secure(
                self._request(host="localhost", headers={"X-Forwarded-Proto": "https"})
            )
        )

    def test_wants_refresh_token(self):
        self.assertTrue(oidc_flow.wants_refresh_token("openid offline_access"))
        self.assertFalse(oidc_flow.wants_refresh_token("openid profile"))
        self.assertFalse(oidc_flow.wants_refresh_token(""))

    def test_verify_client_secret_never_true_without_a_stored_hash(self):
        # Public clients (and unknown client_ids) must never authenticate by
        # secret — the decoy path always returns False.
        public = OIDCClient(
            client_id="pub",
            client_secret_hash=None,
            client_name="Public",
            redirect_uris="https://rp.example/cb",
        )
        self.assertFalse(oidc_flow.verify_client_secret(public, "anything"))
        self.assertFalse(oidc_flow.verify_client_secret(public, ""))
        self.assertFalse(oidc_flow.verify_client_secret(None, "anything"))


class TestOIDCClientRegistration(unittest.IsolatedAsyncioTestCase):
    """Registration invariants that don't need the HTTP app."""

    def _engine(self):
        db_url = (
            os.environ.get("TXWTF_API_DB_URL")
            or os.environ.get("TXWTF_API_DATABASE_URL")
            or "sqlite+aiosqlite://"
        )
        use_null_pool = os.environ.get("TXWTF_TEST_MODE", "0") == "1"
        return get_engine(db_url, use_null_pool=use_null_pool)

    async def asyncSetUp(self):
        await reset_test_database()
        self._db_engine = self._engine()

    async def asyncTearDown(self):
        if getattr(self, "_db_engine", None) is not None:
            await self._db_engine.dispose()

    async def test_register_requires_a_redirect_uri(self):
        async with get_session(self._db_engine) as session:
            with self.assertRaises(ValueError):
                await oidc_flow.register_oidc_client(session, "No URIs", [])

    async def test_register_rejects_non_https_logo_uri(self):
        # The logo is rendered into an <img src> on the page where users type
        # their password: http, javascript: and data: must all be refused at
        # every write path, which core enforces for all of them.
        for bad in (
            "http://rp.example/logo.png",
            "javascript:alert(1)",
            "data:image/png;base64,AAAA",
            "https://",
        ):
            async with get_session(self._db_engine) as session:
                with self.assertRaises(ValueError, msg=bad):
                    await oidc_flow.register_oidc_client(
                        session,
                        "Bad Logo",
                        ["https://rp.example/cb"],
                        logo_uri=bad,
                    )

    async def test_register_and_update_logo_uri_round_trip(self):
        async with get_session(self._db_engine) as session:
            client_id, _ = await oidc_flow.register_oidc_client(
                session,
                "Branded",
                ["https://rp.example/cb"],
                logo_uri="https://rp.example/logo.png",
            )
            client = await oidc_flow.get_oidc_client(session, client_id)
            self.assertEqual(client.logo_uri, "https://rp.example/logo.png")
            # Explicit empty string clears; omitting leaves alone (the same
            # convention backchannel_logout_uri uses).
            client = await oidc_flow.update_oidc_client(session, client_id, logo_uri="")
            self.assertIsNone(client.logo_uri)
            client = await oidc_flow.update_oidc_client(
                session, client_id, client_name="Renamed"
            )
            self.assertIsNone(client.logo_uri)

    def test_validate_logo_uri_shapes(self):
        self.assertIsNone(oidc_flow.validate_logo_uri("https://rp.example/logo.png"))
        for bad in (
            "",
            "  ",
            "http://rp.example/x.png",
            "javascript:alert(1)",
            "https://",
            "https://rp.example/" + "a" * 512,
            "https://rp.example/lo\x00go.png",
        ):
            self.assertIsNotNone(oidc_flow.validate_logo_uri(bad), bad)

    def test_validate_https_asset_uri_rejects_css_url_breakout(self):
        # These URLs land inside a CSS url('...') on the password page, so a raw
        # quote/paren/backslash/angle-bracket/whitespace must be refused -- they
        # could otherwise close the url() and inject CSS.
        for bad in (
            "https://rp.example/a').x{color:red}.y('b.png",  # quote+paren breakout
            "https://rp.example/a(b.png",
            "https://rp.example/a)b.png",
            "https://rp.example/a b.png",  # space
            'https://rp.example/a"b.png',
            "https://rp.example/a<b.png",
            "https://rp.example/a\\b.png",
        ):
            self.assertIsNotNone(
                oidc_flow.validate_https_asset_uri(bad, "background_uri"), bad
            )
        # A clean, percent-encoded URL passes.
        self.assertIsNone(
            oidc_flow.validate_https_asset_uri(
                "https://rp.example/bg%20image.mp4", "background_video_uri"
            )
        )

    def test_validate_css_color_strict_allow_list(self):
        for good in (
            "#fff",
            "#ffff",
            "#0a0a24",
            "#0a0a24ff",
            "rgb(10,20,30)",
            "rgba(10, 20, 30, 0.5)",
            "rgb(10%, 20%, 30%)",
        ):
            self.assertIsNone(oidc_flow.validate_css_color(good, "bg_color"), good)
        for bad in (
            "",
            "red",  # named colours not allowed (keep the surface tiny)
            "#0a0a24; } body { display:none",  # CSS injection
            "url(https://evil/x)",
            "expression(alert(1))",
            "rgb(1,2,3)/*",
            "#0a0a24 }",
            "#zzzttt",
            "#12",
        ):
            self.assertIsNotNone(oidc_flow.validate_css_color(bad, "bg_color"), bad)

    async def test_register_rejects_bad_theming(self):
        async with get_session(self._db_engine) as session:
            with self.assertRaises(ValueError):
                await oidc_flow.register_oidc_client(
                    session,
                    "BadBg",
                    ["https://rp.example/cb"],
                    background_uri="http://rp.example/bg.png",  # not https
                )
            with self.assertRaises(ValueError):
                await oidc_flow.register_oidc_client(
                    session,
                    "BadColor",
                    ["https://rp.example/cb"],
                    accent_color="red; }",  # CSS injection
                )

    async def test_theming_round_trip_register_and_update(self):
        async with get_session(self._db_engine) as session:
            cid, _ = await oidc_flow.register_oidc_client(
                session,
                "Themed",
                ["https://rp.example/cb"],
                background_uri="https://rp.example/bg.jpg",
                background_video_uri="https://rp.example/bg.mp4",
                bg_color="#0a0a24",
                accent_color="rgb(255,0,255)",
            )
            c = await oidc_flow.get_oidc_client(session, cid)
            self.assertEqual(c.background_uri, "https://rp.example/bg.jpg")
            self.assertEqual(c.background_video_uri, "https://rp.example/bg.mp4")
            self.assertEqual(c.bg_color, "#0a0a24")
            self.assertEqual(c.accent_color, "rgb(255,0,255)")
            # Empty string clears; omit leaves alone.
            c = await oidc_flow.update_oidc_client(
                session, cid, background_video_uri="", accent_color="#ffffff"
            )
            self.assertIsNone(c.background_video_uri)
            self.assertEqual(c.accent_color, "#ffffff")
            self.assertEqual(c.background_uri, "https://rp.example/bg.jpg")  # untouched

    async def test_confidential_stores_only_a_hash_public_stores_none(self):
        async with get_session(self._db_engine) as session:
            conf_id, conf_secret = await oidc_flow.register_oidc_client(
                session, "Confidential", ["https://rp.example/cb"]
            )
            pub_id, pub_secret = await oidc_flow.register_oidc_client(
                session, "Public", ["https://spa.example/cb"], is_confidential=False
            )
            conf = await oidc_flow.get_oidc_client(session, conf_id)
            pub = await oidc_flow.get_oidc_client(session, pub_id)

        # The raw secret is never persisted, only a verifiable hash.
        self.assertIsNotNone(conf_secret)
        self.assertNotIn(conf_secret, conf.client_secret_hash)
        self.assertTrue(oidc_flow.verify_client_secret(conf, conf_secret))
        self.assertFalse(oidc_flow.verify_client_secret(conf, "wrong"))
        self.assertTrue(conf.is_confidential)

        self.assertIsNone(pub_secret)
        self.assertIsNone(pub.client_secret_hash)
        self.assertFalse(pub.is_confidential)


class TestBrandedPageRendering(unittest.TestCase):
    """Pure-render checks on the authorize-flow pages: no app, no DB.

    The HTTP-level branding tests above need the full app fixture; these pin
    the same rendering (and its escaping) in an environment-independent way.
    """

    @staticmethod
    def _request():
        from starlette.requests import Request

        return Request(
            {
                "type": "http",
                "method": "GET",
                "scheme": "https",
                "path": "/oauth/authorize",
                "headers": [],
                "query_string": b"",
            }
        )

    def test_brand_header_escapes_name_and_logo(self):
        from txwtf.api.oidc import _brand_header

        out = _brand_header(
            {
                "client_name": "<img src=x onerror=alert(1)>",
                "logo_uri": 'https://rp.example/l.png"onerror="alert(1)',
            }
        )
        self.assertNotIn("<img src=x", out)
        self.assertIn("&lt;img src=x", out)
        self.assertNotIn('"onerror="', out)
        self.assertIn("&quot;onerror=&quot;", out)
        self.assertIn("to continue to", out)

    def test_brand_header_empty_for_no_brand(self):
        from txwtf.api.oidc import _brand_header

        self.assertEqual(_brand_header(None), "")
        self.assertEqual(_brand_header({}), "")

    def test_login_page_branded_and_unbranded(self):
        from txwtf.api.oidc import _login_page

        params = {"client_id": "cid", "redirect_uri": "https://rp.example/cb"}
        branded = _login_page(
            params,
            self._request(),
            brand={"client_name": "Acme RP", "logo_uri": "https://rp.example/l.png"},
        ).body.decode()
        self.assertIn("to continue to", branded)
        self.assertIn("Acme RP", branded)
        self.assertIn("https://rp.example/l.png", branded)
        self.assertIn("Sign in to tx.wtf", branded)

        plain = _login_page(params, self._request()).body.decode()
        self.assertNotIn("to continue to", plain)
        self.assertIn("Sign in to tx.wtf", plain)

    def test_consent_page_carries_brand(self):
        from txwtf.api.oidc import _consent_page

        page = _consent_page(
            {"scope": "openid profile"},
            self._request(),
            "someuser",
            {"client_name": "Acme RP", "logo_uri": "https://rp.example/l.png"},
        ).body.decode()
        self.assertIn("Authorize Acme RP", page)
        self.assertIn("https://rp.example/l.png", page)
        self.assertIn("someuser", page)

    def test_page_headers_locked_down_csp_and_referrer(self):
        from txwtf.api.oidc import _PAGE_HEADERS

        csp = _PAGE_HEADERS["Content-Security-Policy"]
        # Locked down: default-src none, only what the pages actually use.
        self.assertIn("default-src 'none'", csp)
        self.assertIn("style-src 'unsafe-inline'", csp)
        self.assertIn("img-src https:", csp)
        self.assertIn("media-src https:", csp)
        self.assertIn("form-action 'self'", csp)
        self.assertIn("base-uri 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertEqual(_PAGE_HEADERS["Referrer-Policy"], "no-referrer")

    def test_background_uri_with_query_string_not_html_escaped_in_css(self):
        # A <style> block is HTML raw text: html.escape'ing '&' -> '&amp;' would
        # be requested verbatim by the CSS parser, breaking a signed/cache-
        # busting URL. The reject-list (not escaping) is the guard here.
        from txwtf.api.oidc import _brand_style

        css = _brand_style(
            {
                "client_name": "Acme RP",
                "background_uri": "https://cdn.example/bg.png?v=1&w=2&sig=abc",
            }
        )
        self.assertIn("url('https://cdn.example/bg.png?v=1&w=2&sig=abc')", css)
        self.assertNotIn("&amp;", css)

    def test_theming_renders_video_scrim_and_accent(self):
        from txwtf.api.oidc import _login_page

        brand = {
            "client_name": "Acme RP",
            "logo_uri": "https://rp.example/l.png",
            "background_uri": "https://rp.example/bg.jpg",
            "background_video_uri": "https://rp.example/bg.mp4",
            "bg_color": "#0a0a24",
            "accent_color": "#ff00ff",
        }
        html = _login_page(
            {"client_id": "x"}, self._request(), brand=brand
        ).body.decode()
        self.assertIn('<video class="bg-video"', html)
        self.assertIn('<source src="https://rp.example/bg.mp4">', html)
        self.assertIn('poster="https://rp.example/bg.jpg"', html)
        self.assertIn("body::before{content:''", html)  # scrim
        self.assertIn(".primary{background:#ff00ff}", html)  # accent
        self.assertIn("background-color:#0a0a24", html)
        # With a video set, the still image is the poster, NOT a second CSS bg.
        self.assertNotIn("background-image:url('https://rp.example/bg.jpg')", html)

    def test_theming_image_only_uses_css_background(self):
        from txwtf.api.oidc import _login_page

        brand = {
            "client_name": "Acme RP",
            "background_uri": "https://rp.example/bg.jpg",
        }
        html = _login_page(
            {"client_id": "x"}, self._request(), brand=brand
        ).body.decode()
        self.assertIn("background-image:url('https://rp.example/bg.jpg')", html)
        self.assertNotIn("<video", html)

    def test_no_theme_no_style_block_or_video(self):
        from txwtf.api.oidc import _brand_style, _brand_background

        plain = {"client_name": "Acme RP"}
        self.assertEqual(_brand_style(plain), "")
        self.assertEqual(_brand_background(plain), "")

    def test_signed_out_page_offers_a_return_link(self):
        from txwtf.api.oidc import _signed_out_html, _client_return_link

        class C:
            client_name = "Acme RP"
            # a real WP-style redirect URI with a path + query
            redirect_uris = "https://rp.example/wp-admin/admin-ajax.php?action=cb"
            post_logout_redirect_uris = None
            allowed_scopes = "openid"
            logo_uri = "https://rp.example/l.png"
            background_uri = None
            background_video_uri = None
            bg_color = None
            accent_color = None

        c = C()
        # With no registered post-logout URI, the link is the redirect_uri
        # ORIGIN -- never anything from the (untrusted) request query.
        self.assertEqual(_client_return_link(c), "https://rp.example/")
        # A registered post-logout URI is preferred.
        c.post_logout_redirect_uris = "https://rp.example/bye\nhttps://rp.example/x"
        self.assertEqual(_client_return_link(c), "https://rp.example/bye")

        page = _signed_out_html(c)
        self.assertIn("Signed out", page)
        self.assertIn("Return to Acme RP", page)
        self.assertIn("https://rp.example/bye", page)
        self.assertIn("https://rp.example/l.png", page)  # logo shown
        # "to continue to" is sign-IN copy; it must not appear on a sign-out page
        self.assertNotIn("to continue to", page)

    def test_signed_out_page_unknown_client_is_a_plain_dead_end(self):
        from txwtf.api.oidc import _signed_out_html, _client_return_link

        self.assertIsNone(_client_return_link(None))
        page = _signed_out_html(None)
        self.assertIn("Signed out", page)
        self.assertNotIn("Return to", page)
        self.assertNotIn("<img", page)


if __name__ == "__main__":
    unittest.main()
