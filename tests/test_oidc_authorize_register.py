"""Signing up from inside an authorization request.

The authorize page offered a password prompt and nothing else. A newcomer sent
there by a relying party — cvcpkg.org, or any of the WordPress sites — had no
way to create an account: they had to work out on their own that tx.wtf has an
app, register there, and then start the whole flow again from the relying
party. Most people simply do not.

So registration now happens *inside* the request: create the account, get
signed in, and land on the consent screen for the client that sent you. These
tests exercise that, and the ways it must refuse.
"""

import os
import re
import unittest
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

from asgi_lifespan import LifespanManager  # noqa: F401  (parity with siblings)
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import federation as fed
from txwtf.core import oidc_flow, set_setting
from txwtf.core.db import get_engine, get_session
from tests.utils import reset_test_database

PKCE_CHALLENGE = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


@asynccontextmanager
async def get_client(app: FastAPI):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost"
    ) as ac:
        yield ac


def _csrf_from(resp):
    m = re.search(r'name="csrf_token" value="([^"]+)"', resp.text)
    return m.group(1) if m else None


class TestAuthorizeRegister(unittest.IsolatedAsyncioTestCase):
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
            # Registration validates email deliverability with a live DNS
            # lookup by default; a test that depends on the network — and on
            # test.example not resolving — is a test that fails for reasons
            # unrelated to what it checks.
            await set_setting(session, "email_validate_deliv_enabled", "0")
            self.client_id, _secret = await oidc_flow.register_oidc_client(
                session,
                "Test RP",
                [self.REDIRECT_URI],
                scopes="openid profile email groups",
            )

    async def asyncTearDown(self):
        if getattr(self, "_db_engine", None) is not None:
            await self._db_engine.dispose()

    def _params(self):
        return {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.REDIRECT_URI,
            "scope": "openid profile email groups",
            "state": "xyz-state",
            "nonce": "n-0S6",
            "code_challenge": PKCE_CHALLENGE,
            "code_challenge_method": "S256",
        }

    _GOOD = {
        "username": "newcomer",
        "name": "New Comer",
        "email": "newcomer@test.example",
        "password": "TestPw@NotReal123",
        "verify_password": "TestPw@NotReal123",
    }

    # ── the link ────────────────────────────────────────────

    async def test_sign_in_page_offers_account_creation(self):
        """The dead end this exists to remove."""
        async with get_client(self._app) as ac:
            resp = await ac.get(
                "/oauth/authorize", params=self._params(), follow_redirects=False
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn("/oauth/authorize/register", resp.text)
            self.assertIn("Create one", resp.text)

    async def test_the_link_carries_the_flow_so_the_user_comes_back(self):
        async with get_client(self._app) as ac:
            resp = await ac.get(
                "/oauth/authorize", params=self._params(), follow_redirects=False
            )
            href = re.search(r'href="(/oauth/authorize/register\?[^"]+)"', resp.text)
            self.assertIsNotNone(href, "register link missing its flow parameters")
            qs = parse_qs(urlsplit(href.group(1).replace("&amp;", "&")).query)
            self.assertEqual(qs["client_id"][0], self.client_id)
            self.assertEqual(qs["state"][0], "xyz-state")
            self.assertEqual(qs["code_challenge"][0], PKCE_CHALLENGE)

    # ── the happy path ──────────────────────────────────────

    async def test_registering_signs_you_in_and_reaches_consent(self):
        async with get_client(self._app) as ac:
            form = await ac.get("/oauth/authorize/register", params=self._params())
            self.assertEqual(form.status_code, 200)

            resp = await ac.post(
                "/oauth/authorize/register",
                data={**self._params(), **self._GOOD, "csrf_token": _csrf_from(form)},
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            # Consent, not a second password prompt.
            self.assertIn("/oauth/authorize/decision", resp.text)
            self.assertIn("Test RP", resp.text)

    async def test_approving_after_registering_returns_a_code_to_the_rp(self):
        """End to end: a stranger arrives and leaves with an authorization code."""
        async with get_client(self._app) as ac:
            form = await ac.get("/oauth/authorize/register", params=self._params())
            consent = await ac.post(
                "/oauth/authorize/register",
                data={**self._params(), **self._GOOD, "csrf_token": _csrf_from(form)},
                follow_redirects=False,
            )
            final = await ac.post(
                "/oauth/authorize/decision",
                data={
                    **self._params(),
                    "decision": "approve",
                    "csrf_token": _csrf_from(consent),
                },
                follow_redirects=False,
            )
            self.assertIn(final.status_code, (302, 303))
            q = parse_qs(urlsplit(final.headers["location"]).query)
            self.assertIn("code", q)
            self.assertEqual(q["state"][0], "xyz-state")

    # ── refusals ────────────────────────────────────────────

    async def test_an_invalid_client_is_refused_before_the_form(self):
        """Fail on the bad request, not after the user has typed a password."""
        async with get_client(self._app) as ac:
            params = {**self._params(), "client_id": "not-a-client"}
            resp = await ac.get("/oauth/authorize/register", params=params)
            self.assertNotEqual(resp.status_code, 200)

    async def test_mismatched_passwords_are_refused_and_fields_survive(self):
        async with get_client(self._app) as ac:
            form = await ac.get("/oauth/authorize/register", params=self._params())
            resp = await ac.post(
                "/oauth/authorize/register",
                data={
                    **self._params(),
                    **self._GOOD,
                    "verify_password": "Different@123",
                    "csrf_token": _csrf_from(form),
                },
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn("/oauth/authorize/register", resp.text)
            # Retyping everything after one mistake is the difference between
            # a correctable error and an abandoned sign-up.
            self.assertIn("newcomer@test.example", resp.text)
            self.assertNotIn("TestPw@NotReal123", resp.text)

    async def test_a_weak_password_reports_the_actual_reason(self):
        async with get_client(self._app) as ac:
            form = await ac.get("/oauth/authorize/register", params=self._params())
            resp = await ac.post(
                "/oauth/authorize/register",
                data={
                    **self._params(),
                    **self._GOOD,
                    "password": "short",
                    "verify_password": "short",
                    "csrf_token": _csrf_from(form),
                },
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertNotIn("ErrorCode", resp.text)
            self.assertRegex(resp.text.lower(), r"password")

    async def test_a_duplicate_username_is_refused(self):
        async with get_client(self._app) as ac:
            form = await ac.get("/oauth/authorize/register", params=self._params())
            await ac.post(
                "/oauth/authorize/register",
                data={**self._params(), **self._GOOD, "csrf_token": _csrf_from(form)},
                follow_redirects=False,
            )
        async with get_client(self._app) as ac2:
            form2 = await ac2.get("/oauth/authorize/register", params=self._params())
            resp = await ac2.post(
                "/oauth/authorize/register",
                data={**self._params(), **self._GOOD, "csrf_token": _csrf_from(form2)},
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn("/oauth/authorize/register", resp.text)

    async def test_a_missing_csrf_token_is_refused(self):
        """Without this an attacker can plant a session they control."""
        async with get_client(self._app) as ac:
            await ac.get("/oauth/authorize/register", params=self._params())
            resp = await ac.post(
                "/oauth/authorize/register",
                data={**self._params(), **self._GOOD},
                follow_redirects=False,
            )
            self.assertEqual(resp.status_code, 200)
            self.assertIn("session expired", resp.text.lower())

    async def test_the_register_page_is_not_framable_and_not_cached(self):
        async with get_client(self._app) as ac:
            resp = await ac.get("/oauth/authorize/register", params=self._params())
            self.assertEqual(resp.headers.get("x-frame-options"), "DENY")
            self.assertIn("no-store", resp.headers.get("cache-control", ""))


if __name__ == "__main__":
    unittest.main()
