"""OIDC sign-in for native, terminal and browser clients (roadmap T1).

What a client such as nicotina needs to sign a person in with OIDC and then
use the REST API:

* the Device Authorization Grant (RFC 8628) -- ``/oauth/device_authorization``,
  the ``/oauth/device`` verification page, and ``device_code`` polling at
  ``/oauth/token`` with ``authorization_pending``, ``slow_down``,
  ``access_denied`` and ``expired_token``;
* ``POST /user/login/oidc``, which turns an access token carrying
  ``txwtf.api`` into an ordinary, revocable API session -- the only way a user
  with no local password (a shadow account brokered from a peer) can use the
  API;
* RFC 8252 loopback redirects on any port, next to an https redirect for the
  browser build;
* CORS for the cross-origin browser build, and a rate-limit tier that lets a
  device poll at the interval it was told.

The end-to-end federated cases (a user homed on a peer instance signing in
through the broker with code+PKCE and with the device grant) live in
tests/test_federated_auth.py, which already boots the two-instance mesh.

Most tests here mount the real OIDC, user and auth routers on a bare FastAPI
app over a per-test SQLite file instead of booting ``create_app()``: a full
application lifespan costs ~10s (~30s under the coverage tracer) per test, and
nothing these tests exercise depends on it. The middleware-dependent checks
(CORS) boot the real application once.
"""

import os
import re
import secrets
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import jwt
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update as sa_update
from sqlmodel import select
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from werkzeug.security import generate_password_hash

import txwtf.core
from txwtf.api import create_app, get_auth_router, get_user_router
from txwtf.api.oidc import get_oidc_flow_router, get_oidc_router
from txwtf.api.ratelimit import RateLimitMiddleware, _is_device_poll
from txwtf.api.user_oidc import get_user_oidc_router
from txwtf.core import federation as fed
from txwtf.core import oidc_flow
from txwtf.core import ratelimit as rl
from txwtf.core.db import ensure_system_user, get_engine, get_session, init_db
from txwtf.core.defaults import DEFAULT_JWT_ALGORITHM
from txwtf.core.events import MemoryBackend, init_event_bus, is_event_bus_initialized
from txwtf.core.model import (
    AuthorizedSession,
    GroupAssociation,
    OIDCClient,
    OIDCDeviceAuthorization,
    OIDCToken,
    User,
)
from txwtf.core.ratelimit import RatePolicy

JWT_SECRET = "native-clients-test-secret-0123456789abcdef"
DOMAIN = "test.example"
PASSWORD = "Sup3rSecret!"
LOOPBACK = "http://127.0.0.1/callback"
BROWSER = "https://cyberpcangel.com/nicotina/"
NATIVE_SCOPES = "openid profile offline_access txwtf.api"

_DB_DIR = tempfile.mkdtemp(prefix="txwtf_native_oidc_")


def _pkce():
    verifier = secrets.token_urlsafe(48)
    return verifier, oidc_flow.s256_challenge(verifier)


def _csrf(text: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', text)
    assert match, "no csrf_token in the rendered form"
    return match.group(1)


def _hidden(text: str) -> dict:
    """A rendered form's hidden fields, as a browser would resubmit them."""
    return dict(
        re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', text)
    )


def _query(location: str) -> dict:
    return {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}


@asynccontextmanager
async def _client(app, base_url="http://localhost", headers=None):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url=base_url, headers=headers or {}
    ) as ac:
        yield ac


class NativeClientTestBase(unittest.IsolatedAsyncioTestCase):
    """The real routers on a bare app, over a fresh SQLite file per test."""

    async def asyncSetUp(self):
        path = os.path.join(_DB_DIR, f"{self.id().rsplit('.', 1)[-1]}.db")
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except FileNotFoundError:
                pass
        self.engine = get_engine(f"sqlite+aiosqlite:///{path}", use_null_pool=True)
        await init_db(self.engine)
        await ensure_system_user(self.engine)
        if not is_event_bus_initialized():
            # _complete_login emits a USER_LOGIN event, as for a password login.
            await init_event_bus(backend=MemoryBackend())
        async with get_session(self.engine) as s:
            await fed.set_local_domain(s, DOMAIN)
            # authorize_database_session fails OPEN while there are no groups
            # and no users; the app's lifespan seeds these, so do the same.
            await txwtf.core.get_default_group(s)
            await txwtf.core.get_or_create_admin_group(s)

        alg = DEFAULT_JWT_ALGORITHM
        app = FastAPI()
        app.include_router(
            get_user_router(self.engine, JWT_SECRET, alg), prefix="/user"
        )
        app.include_router(
            get_auth_router(self.engine, JWT_SECRET, alg), prefix="/auth"
        )
        app.include_router(
            get_user_oidc_router(self.engine, JWT_SECRET, alg), prefix="/user/oidc"
        )
        app.include_router(get_oidc_router(self.engine, JWT_SECRET, alg))
        app.include_router(get_oidc_flow_router(self.engine, JWT_SECRET, alg))
        self.app = app

    async def asyncTearDown(self):
        await self.engine.dispose()

    # -- fixtures ------------------------------------------------------------

    async def _user(self, username="alice", home_domain=None, **fields) -> int:
        async with get_session(self.engine) as s:
            user = User(
                username=username,
                password=generate_password_hash(PASSWORD),
                name=username.title(),
                email=f"{username}@{DOMAIN}",
                email_verified=True,
                home_domain=home_domain,
                **fields,
            )
            s.add(user)
            await s.commit()
            await s.refresh(user)
            # Every account joins the default group, which carries the
            # ordinary user permissions (reading one's own sessions, etc.).
            group = await txwtf.core.get_default_group(s)
            s.add(GroupAssociation(group_id=group.id, user_id=user.id))
            await s.commit()
            return user.id

    async def _client_row(
        self,
        name="nicotina",
        redirect_uris=(LOOPBACK, BROWSER),
        scopes=NATIVE_SCOPES,
        first_party=True,
        device=True,
        public=True,
    ):
        async with get_session(self.engine) as s:
            client_id, secret = await oidc_flow.register_oidc_client(
                s,
                name,
                list(redirect_uris),
                scopes=scopes,
                is_confidential=not public,
                is_first_party=first_party,
                allow_device_grant=device,
            )
        return client_id, secret

    async def _set(self, model, where, **values):
        async with get_session(self.engine) as s:
            await s.exec(sa_update(model).where(where).values(**values))
            await s.commit()

    # -- the authorization-code leg ----------------------------------------

    async def _authorize(
        self,
        ac,
        client_id,
        redirect_uri,
        scope=NATIVE_SCOPES,
        username="alice",
        login=True,
        extra=None,
    ):
        """Drive /oauth/authorize to the code. Returns (location, verifier)."""
        verifier, challenge = _pkce()
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "state": "st-1",
            "nonce": "n-1",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            **(extra or {}),
        }
        resp = await ac.get("/oauth/authorize", params=params)
        if resp.status_code == 302:
            return resp.headers["location"], verifier
        self.assertEqual(resp.status_code, 200, resp.text)
        if "/oauth/authorize/login" in resp.text and login:
            form = {**_hidden(resp.text), "csrf_token": _csrf(resp.text)}
            form.update(username=username, password=PASSWORD)
            resp = await ac.post("/oauth/authorize/login", data=form)
            self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("/oauth/authorize/decision", resp.text)
        form = {**_hidden(resp.text), "csrf_token": _csrf(resp.text)}
        form["decision"] = "approve"
        resp = await ac.post("/oauth/authorize/decision", data=form)
        self.assertEqual(resp.status_code, 302, resp.text)
        return resp.headers["location"], verifier

    async def _code_tokens(self, ac, client_id, redirect_uri, **kw):
        location, verifier = await self._authorize(ac, client_id, redirect_uri, **kw)
        self.assertTrue(location.startswith(redirect_uri), location)
        code = _query(location)["code"]
        resp = await ac.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
                "client_id": client_id,
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def _exchange(self, ac, access_token, **kw):
        return await ac.post(
            "/user/login/oidc",
            headers={"Authorization": f"Bearer {access_token}"},
            **kw,
        )

    # -- the device leg ----------------------------------------------------

    async def _start_device(self, ac, client_id, scope=NATIVE_SCOPES):
        resp = await ac.post(
            "/oauth/device_authorization",
            data={"client_id": client_id, "scope": scope},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def _poll(self, ac, client_id, device_code):
        return await ac.post(
            "/oauth/token",
            data={
                "grant_type": oidc_flow.DEVICE_CODE_GRANT_TYPE,
                "device_code": device_code,
                "client_id": client_id,
            },
        )

    async def _verify_device(self, ac, user_code, decision="approve", login=True):
        """Drive the browser through /oauth/device. Returns the last response."""
        resp = await ac.get("/oauth/device", params={"user_code": user_code})
        self.assertEqual(resp.status_code, 200, resp.text)
        resp = await ac.post(
            "/oauth/device",
            data={"user_code": user_code, "csrf_token": _csrf(resp.text)},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        if "/oauth/authorize/login" in resp.text:
            if not login:
                return resp
            form = {**_hidden(resp.text), "csrf_token": _csrf(resp.text)}
            form.update(username="alice", password=PASSWORD)
            resp = await ac.post("/oauth/authorize/login", data=form)
            self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn('action="/oauth/device/decision"', resp.text)
        form = {**_hidden(resp.text), "csrf_token": _csrf(resp.text)}
        form["decision"] = decision
        return await ac.post("/oauth/device/decision", data=form)


class DeviceGrantTest(NativeClientTestBase):
    """RFC 8628 end to end on one instance."""

    async def test_device_authorization_response(self):
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            resp = await ac.post(
                "/oauth/device_authorization",
                data={"client_id": client_id, "scope": NATIVE_SCOPES},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers["cache-control"], "no-store")
        body = resp.json()
        self.assertRegex(body["user_code"], r"^[BCDFGHJKLMNPQRSTVWXZ]{4}-[A-Z]{4}$")
        self.assertGreaterEqual(len(body["device_code"]), 43)
        self.assertEqual(body["verification_uri"], f"https://{DOMAIN}/oauth/device")
        self.assertEqual(
            body["verification_uri_complete"],
            f"https://{DOMAIN}/oauth/device?user_code={body['user_code']}",
        )
        self.assertEqual(body["expires_in"], 600)
        self.assertEqual(body["interval"], 5)
        # Neither code is stored in the clear.
        async with get_session(self.engine) as s:
            row = (await s.exec(select(OIDCDeviceAuthorization))).one()
        self.assertEqual(
            row.device_code_hash, oidc_flow.hash_token(body["device_code"])
        )
        self.assertNotIn(body["user_code"].replace("-", ""), row.user_code_hash)
        self.assertEqual(row.scope, NATIVE_SCOPES)

    async def test_grant_is_per_client_opt_in(self):
        client_id, _ = await self._client_row(device=False)
        async with _client(self.app) as ac:
            resp = await ac.post(
                "/oauth/device_authorization", data={"client_id": client_id}
            )
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(resp.json()["error"], "unauthorized_client")

            # Turning the grant off mid-flight stops a device already polling.
            client_id, _ = await self._client_row(name="other")
            started = await self._start_device(ac, client_id)
            await self._set(
                OIDCClient,
                OIDCClient.client_id == client_id,
                allow_device_grant=False,
            )
            resp = await self._poll(ac, client_id, started["device_code"])
            self.assertEqual(resp.json()["error"], "unauthorized_client")

    async def test_scope_must_include_openid_and_stay_registered(self):
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            for scope in ("profile", "openid email", "openid groups"):
                resp = await ac.post(
                    "/oauth/device_authorization",
                    data={"client_id": client_id, "scope": scope},
                )
                self.assertEqual(resp.json().get("error"), "invalid_scope", scope)
            resp = await ac.post(
                "/oauth/device_authorization", data={"client_id": client_id}
            )
            self.assertEqual(resp.status_code, 200, resp.text)
        async with get_session(self.engine) as s:
            row = (await s.exec(select(OIDCDeviceAuthorization))).one()
        self.assertEqual(row.scope, "openid")

    async def test_unknown_client_is_refused(self):
        async with _client(self.app) as ac:
            resp = await ac.post(
                "/oauth/device_authorization", data={"client_id": "nope"}
            )
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()["error"], "invalid_client")

    async def test_pending_then_slow_down(self):
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            started = await self._start_device(ac, client_id)
            resp = await self._poll(ac, client_id, started["device_code"])
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(resp.json()["error"], "authorization_pending")
            self.assertEqual(resp.headers["cache-control"], "no-store")

            # Polling again at once is too fast: slow_down, and the interval
            # the device must keep grows by five seconds each time.
            resp = await self._poll(ac, client_id, started["device_code"])
            self.assertEqual(resp.json()["error"], "slow_down")
            resp = await self._poll(ac, client_id, started["device_code"])
            self.assertEqual(resp.json()["error"], "slow_down")
        async with get_session(self.engine) as s:
            row = (await s.exec(select(OIDCDeviceAuthorization))).one()
        self.assertEqual(row.interval, 15)

        # Waiting out the interval is pending again, not slow_down.
        await self._set(
            OIDCDeviceAuthorization,
            OIDCDeviceAuthorization.id == row.id,
            last_poll_time=datetime.now(timezone.utc) - timedelta(seconds=16),
        )
        async with _client(self.app) as ac:
            resp = await self._poll(ac, client_id, started["device_code"])
        self.assertEqual(resp.json()["error"], "authorization_pending")

    async def test_approve_issues_tokens_once(self):
        user_id = await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            started = await self._start_device(ac, client_id)
            await self._poll(ac, client_id, started["device_code"])

            resp = await self._verify_device(ac, started["user_code"])
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertIn("Device connected", resp.text)

            # Approved: the poll returns tokens even though it comes sooner
            # than the interval after the last one.
            resp = await self._poll(ac, client_id, started["device_code"])
            self.assertEqual(resp.status_code, 200, resp.text)
            tokens = resp.json()
            self.assertEqual(tokens["token_type"], "Bearer")
            self.assertEqual(tokens["scope"], NATIVE_SCOPES)
            self.assertIn("refresh_token", tokens)  # offline_access was granted

            jwks = (await ac.get("/.well-known/jwks.json")).json()
            header = jwt.get_unverified_header(tokens["id_token"])
            key = next(k for k in jwks["keys"] if k["kid"] == header["kid"])
            claims = jwt.decode(
                tokens["id_token"],
                jwt.algorithms.RSAAlgorithm.from_jwk(key),
                algorithms=["RS256"],
                audience=client_id,
                issuer=f"https://{DOMAIN}",
            )
            self.assertEqual(claims["sub"], str(user_id))

            # Single use: the device code cannot be redeemed twice...
            resp = await self._poll(ac, client_id, started["device_code"])
            self.assertEqual(resp.json()["error"], "invalid_grant")
            # ...and the user code is spent.
            page = await ac.get("/oauth/device")
            resp = await ac.post(
                "/oauth/device",
                data={
                    "user_code": started["user_code"],
                    "csrf_token": _csrf(page.text),
                },
            )
            self.assertEqual(resp.status_code, 400)

            # The refresh token works like any other.
            resp = await ac.post(
                "/oauth/token",
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": tokens["refresh_token"],
                    "client_id": client_id,
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)

        # The approval is a recorded grant, listed under Authorized
        # Applications, and logged.
        async with get_session(self.engine) as s:
            self.assertTrue(
                await oidc_flow.has_consent_for(s, user_id, client_id, NATIVE_SCOPES)
            )

    async def test_deny(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            started = await self._start_device(ac, client_id)
            resp = await self._verify_device(ac, started["user_code"], decision="deny")
            self.assertIn("Request denied", resp.text)
            resp = await self._poll(ac, client_id, started["device_code"])
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(resp.json()["error"], "access_denied")

    async def test_expired(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            started = await self._start_device(ac, client_id)
            # The user reached the consent screen, then the code ran out.
            page = await ac.get(
                "/oauth/device", params={"user_code": started["user_code"]}
            )
            login = await ac.post(
                "/oauth/device",
                data={
                    "user_code": started["user_code"],
                    "csrf_token": _csrf(page.text),
                },
            )
            form = {**_hidden(login.text), "csrf_token": _csrf(login.text)}
            form.update(username="alice", password=PASSWORD)
            consent = await ac.post("/oauth/authorize/login", data=form)
            self.assertIn("/oauth/device/decision", consent.text)

            await self._set(
                OIDCDeviceAuthorization,
                OIDCDeviceAuthorization.client_id == client_id,
                expires_time=datetime.now(timezone.utc) - timedelta(seconds=1),
            )
            form = {**_hidden(consent.text), "csrf_token": _csrf(consent.text)}
            form["decision"] = "approve"
            resp = await ac.post("/oauth/device/decision", data=form)
            self.assertEqual(resp.status_code, 400)
            self.assertIn("expired", resp.text)

            resp = await self._poll(ac, client_id, started["device_code"])
            self.assertEqual(resp.status_code, 400)
            self.assertEqual(resp.json()["error"], "expired_token")

            page = await ac.get("/oauth/device")
            resp = await ac.post(
                "/oauth/device",
                data={
                    "user_code": started["user_code"],
                    "csrf_token": _csrf(page.text),
                },
            )
            self.assertEqual(resp.status_code, 400)

    async def test_unknown_or_foreign_device_code(self):
        client_id, _ = await self._client_row()
        other_id, _ = await self._client_row(name="other")
        async with _client(self.app) as ac:
            resp = await self._poll(ac, client_id, "not-a-device-code")
            self.assertEqual(resp.json()["error"], "invalid_grant")
            started = await self._start_device(ac, client_id)
            resp = await self._poll(ac, other_id, started["device_code"])
            self.assertEqual(resp.json()["error"], "invalid_grant")

    async def test_user_code_entry_is_forgiving_and_csrf_protected(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            started = await self._start_device(ac, client_id)
            page = await ac.get("/oauth/device")
            self.assertEqual(page.status_code, 200)
            self.assertIn("DENY", page.headers["x-frame-options"])

            # No CSRF token: refused, and nothing is looked up.
            resp = await ac.post(
                "/oauth/device", data={"user_code": started["user_code"]}
            )
            self.assertIn("session expired", resp.text)

            # Lower case, spaces, no dash: the same code. (The refusal
            # re-rendered the form with a fresh CSRF pair.)
            typed = started["user_code"].replace("-", " ").lower()
            resp = await ac.post(
                "/oauth/device",
                data={"user_code": typed, "csrf_token": _csrf(resp.text)},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            # The sign-in page carries the handle and the code, never asks for
            # the code again, and offers sign-up inside the same flow.
            hidden = _hidden(resp.text)
            self.assertEqual(hidden["user_code"], started["user_code"])
            self.assertGreaterEqual(len(hidden["device_ref"]), 32)
            self.assertIn("/oauth/authorize/register?", resp.text)

            # The "sign in again" link resumes from the handle.
            resp = await ac.get(
                "/oauth/device",
                params={
                    "device_ref": hidden["device_ref"],
                    "user_code": hidden["user_code"],
                },
            )
            self.assertIn("/oauth/authorize/login", resp.text)

    async def test_handle_and_code_must_belong_together(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            mine = await self._start_device(ac, client_id)
            theirs = await self._start_device(ac, client_id)
            page = await ac.get("/oauth/device")
            login = await ac.post(
                "/oauth/device",
                data={"user_code": mine["user_code"], "csrf_token": _csrf(page.text)},
            )
            form = {**_hidden(login.text), "csrf_token": _csrf(login.text)}
            form.update(username="alice", password=PASSWORD)
            consent = await ac.post("/oauth/authorize/login", data=form)
            self.assertIn(mine["user_code"], consent.text)

            # A tampered form showing one code while carrying another's handle
            # approves nothing.
            form = {**_hidden(consent.text), "csrf_token": _csrf(consent.text)}
            form["decision"] = "approve"
            form["user_code"] = theirs["user_code"]
            resp = await ac.post("/oauth/device/decision", data=form)
            self.assertEqual(resp.status_code, 400)
            resp = await self._poll(ac, client_id, mine["device_code"])
            self.assertEqual(resp.json()["error"], "authorization_pending")

            # A device form posted to the code-flow decision route is still a
            # device decision, never an authorization code.
            form["user_code"] = mine["user_code"]
            resp = await ac.post("/oauth/authorize/decision", data=form)
            self.assertIn("Device connected", resp.text)

    async def test_signed_in_user_goes_straight_to_consent(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            # Sign in through a code flow first, leaving the OIDC browser
            # session cookie behind.
            await self._code_tokens(ac, client_id, BROWSER)
            started = await self._start_device(ac, client_id)
            page = await ac.get("/oauth/device")
            resp = await ac.post(
                "/oauth/device",
                data={
                    "user_code": started["user_code"],
                    "csrf_token": _csrf(page.text),
                },
            )
            self.assertIn('action="/oauth/device/decision"', resp.text)
            # Always a consent screen for a device, never silent approval,
            # even with consent on record: the code has to be checked.
            self.assertIn(started["user_code"], resp.text)
            self.assertIn("Full access to your account", resp.text)

    async def test_two_factor_sign_in_continues_the_device_flow(self):
        from unittest.mock import AsyncMock, patch

        await self._user(login_2fa_email_enabled=True)
        client_id, _ = await self._client_row()
        captured = {}
        cfg = AsyncMock()
        cfg.smtp_configured = True

        async def _cfg(session):
            return cfg

        async def _send(cfg, to_address, username, code, **_kw):
            captured["code"] = code
            return True

        with patch.multiple(
            "txwtf.core.email",
            get_email_config_from_settings=_cfg,
            send_login_2fa_email=_send,
        ):
            async with _client(self.app) as ac:
                started = await self._start_device(ac, client_id)
                resp = await self._verify_device(ac, started["user_code"], login=False)
                form = {**_hidden(resp.text), "csrf_token": _csrf(resp.text)}
                form.update(username="alice", password=PASSWORD)
                resp = await ac.post("/oauth/authorize/login", data=form)
                self.assertIn("/oauth/authorize/2fa", resp.text)
                # The "sign in again" link goes back to the device flow.
                self.assertIn("/oauth/device?device_ref=", resp.text)
                form = {**_hidden(resp.text), "csrf_token": _csrf(resp.text)}
                form["code"] = captured["code"]
                resp = await ac.post("/oauth/authorize/2fa", data=form)
                self.assertIn('action="/oauth/device/decision"', resp.text)
                form = {**_hidden(resp.text), "csrf_token": _csrf(resp.text)}
                form["decision"] = "approve"
                await ac.post("/oauth/device/decision", data=form)
                resp = await self._poll(ac, client_id, started["device_code"])
                self.assertEqual(resp.status_code, 200, resp.text)

    async def test_confidential_client_authenticates_to_poll(self):
        await self._user()
        client_id, secret = await self._client_row(public=False)
        async with _client(self.app) as ac:
            resp = await ac.post(
                "/oauth/device_authorization", data={"client_id": client_id}
            )
            self.assertEqual(resp.status_code, 401)
            resp = await ac.post(
                "/oauth/device_authorization",
                data={"client_id": client_id, "scope": "openid"},
                auth=(client_id, secret),
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            started = resp.json()
            resp = await self._poll(ac, client_id, started["device_code"])
            self.assertEqual(resp.status_code, 401)
            self.assertEqual(resp.json()["error"], "invalid_client")

    async def test_discovery_advertises_the_grant(self):
        async with _client(self.app) as ac:
            doc = (await ac.get("/.well-known/openid-configuration")).json()
        self.assertEqual(
            doc["device_authorization_endpoint"],
            f"https://{DOMAIN}/oauth/device_authorization",
        )
        self.assertIn(oidc_flow.DEVICE_CODE_GRANT_TYPE, doc["grant_types_supported"])
        self.assertIn("txwtf.api", doc["scopes_supported"])


class APISessionExchangeTest(NativeClientTestBase):
    """POST /user/login/oidc: an access token becomes an API session."""

    async def test_exchange_is_a_login(self):
        user_id = await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            tokens = await self._code_tokens(ac, client_id, BROWSER)
            resp = await self._exchange(ac, tokens["access_token"])
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            # Exactly the LoginResponse a password login returns. guest_merge
            # is null unless the body sent a live guest's guest_token.
            self.assertEqual(
                set(body),
                {
                    "user",
                    "expires",
                    "token",
                    "session_uuid",
                    "force_password_change",
                    "guest_merge",
                },
            )
            self.assertIsNone(body["guest_merge"])
            self.assertEqual(body["user"]["id"], user_id)
            # The application is never handed the password hash, and the
            # stored one is untouched.
            self.assertEqual(body["user"]["password"], "")
            async with get_session(self.engine) as s:
                stored = (await s.exec(select(User).where(User.id == user_id))).one()
            self.assertTrue(stored.password.startswith("scrypt:"))
            api = {"Authorization": f"Bearer {body['token']}"}

            resp = await ac.get("/user/", headers=api)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()["username"], "alice")

            # Listed on the sessions screen under the application's name.
            sessions = (await ac.get("/auth/sessions", headers=api)).json()
            mine = [x for x in sessions if x["uuid"] == body["session_uuid"]]
            self.assertEqual(mine[0]["oidc_client_name"], "nicotina")
            self.assertEqual(mine[0]["oidc_client_id"], client_id)

    async def test_session_length_follows_expire_delta_with_a_cap(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            tokens = await self._code_tokens(ac, client_id, BROWSER)
            resp = await self._exchange(
                ac, tokens["access_token"], json={"expire_delta": 10 * 365 * 86400}
            )
            self.assertEqual(resp.status_code, 200, resp.text)
        async with get_session(self.engine) as s:
            row = (
                await s.exec(
                    select(AuthorizedSession).where(
                        AuthorizedSession.uuid == resp.json()["session_uuid"]
                    )
                )
            ).one()
        lifetime = oidc_flow._as_aware(row.expires_time) - oidc_flow._as_aware(
            row.created_time
        )
        self.assertLessEqual(lifetime, timedelta(days=30, seconds=5))

    async def test_scope_is_required(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            tokens = await self._code_tokens(
                ac, client_id, BROWSER, scope="openid profile"
            )
            resp = await self._exchange(ac, tokens["access_token"])
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertEqual(resp.json()["error"], "insufficient_scope")
        self.assertIn('scope="txwtf.api"', resp.headers["www-authenticate"])

    async def test_client_must_be_first_party(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            tokens = await self._code_tokens(ac, client_id, BROWSER)
            first = await self._exchange(ac, tokens["access_token"])
            self.assertEqual(first.status_code, 200)

            # The admin withdraws first-party status (which needs the scope
            # dropped in the same edit).
            async with get_session(self.engine) as s:
                with self.assertRaises(ValueError):
                    await oidc_flow.update_oidc_client(
                        s, client_id, is_first_party=False
                    )
            async with get_session(self.engine) as s:
                await oidc_flow.update_oidc_client(
                    s, client_id, is_first_party=False, scopes="openid profile"
                )

            # The token minted while it was trusted no longer exchanges...
            resp = await self._exchange(ac, tokens["access_token"])
            self.assertEqual(resp.status_code, 403, resp.text)
            # ...and the session it already minted is signed out.
            resp = await ac.get(
                "/user/", headers={"Authorization": f"Bearer {first.json()['token']}"}
            )
            self.assertEqual(resp.status_code, 401)

    async def test_third_party_client_cannot_hold_the_scope(self):
        async with get_session(self.engine) as s:
            with self.assertRaises(ValueError):
                await oidc_flow.register_oidc_client(
                    s, "an rp", [BROWSER], scopes=NATIVE_SCOPES
                )
        # Even if the row is edited by hand, authorization refuses the scope.
        await self._user()
        client_id, _ = await self._client_row(first_party=True)
        await self._set(
            OIDCClient, OIDCClient.client_id == client_id, is_first_party=False
        )
        async with _client(self.app) as ac:
            location, _ = await self._authorize(ac, client_id, BROWSER, login=False)
            self.assertEqual(_query(location)["error"], "invalid_scope")
            resp = await ac.post(
                "/oauth/device_authorization",
                data={"client_id": client_id, "scope": NATIVE_SCOPES},
            )
            self.assertEqual(resp.json()["error"], "invalid_scope")

    async def test_bad_tokens_are_refused(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            resp = await ac.post("/user/login/oidc")
            self.assertEqual(resp.status_code, 401)
            resp = await self._exchange(ac, "not-a-token")
            self.assertEqual(resp.status_code, 401)
            self.assertEqual(resp.json()["error"], "invalid_token")

            tokens = await self._code_tokens(ac, client_id, BROWSER)
            # An ID token is not an access token, and neither is a session JWT
            # or a token from any other issuer: none resolves here.
            resp = await self._exchange(ac, tokens["id_token"])
            self.assertEqual(resp.status_code, 401)
            session_jwt = (await self._exchange(ac, tokens["access_token"])).json()[
                "token"
            ]
            resp = await self._exchange(ac, session_jwt)
            self.assertEqual(resp.status_code, 401)

            # Expired.
            await self._set(
                OIDCToken,
                OIDCToken.token_hash == oidc_flow.hash_token(tokens["access_token"]),
                expires_time=datetime.now(timezone.utc) - timedelta(seconds=1),
            )
            resp = await self._exchange(ac, tokens["access_token"])
            self.assertEqual(resp.status_code, 401)

            # Revoked through RFC 7009.
            tokens = await self._code_tokens(ac, client_id, BROWSER)
            await ac.post(
                "/oauth/revoke",
                data={"token": tokens["access_token"], "client_id": client_id},
            )
            resp = await self._exchange(ac, tokens["access_token"])
            self.assertEqual(resp.status_code, 401)

            # A disabled account.
            tokens = await self._code_tokens(ac, client_id, BROWSER)
            await self._set(User, User.username == "alice", enabled=False)
            resp = await self._exchange(ac, tokens["access_token"])
            self.assertEqual(resp.status_code, 401)

    async def test_revoked_session(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            # A password session alongside, which is NOT one of the app's.
            own = (
                await ac.post(
                    "/user/login", json={"username": "alice", "password": PASSWORD}
                )
            ).json()
            own_api = {"Authorization": f"Bearer {own['token']}"}

            tokens = await self._code_tokens(ac, client_id, BROWSER)
            login = (await self._exchange(ac, tokens["access_token"])).json()
            api = {"Authorization": f"Bearer {login['token']}"}
            self.assertEqual((await ac.get("/user/", headers=api)).status_code, 200)

            # Deactivated from the sessions screen like any other session.
            resp = await ac.post(
                "/auth/deactivate",
                headers=api,
                json={"session_uuid": login["session_uuid"]},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual((await ac.get("/user/", headers=api)).status_code, 401)

            # Withdrawing the application's grant signs its sessions out too,
            # and leaves the password session alone.
            login = (await self._exchange(ac, tokens["access_token"])).json()
            api = {"Authorization": f"Bearer {login['token']}"}
            self.assertEqual((await ac.get("/user/", headers=api)).status_code, 200)
            resp = await ac.delete(f"/user/oidc/consents/{client_id}", headers=own_api)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual((await ac.get("/user/", headers=api)).status_code, 401)
            self.assertEqual((await ac.get("/user/", headers=own_api)).status_code, 200)
            # The grant's access token is gone with it.
            resp = await self._exchange(ac, tokens["access_token"])
            self.assertEqual(resp.status_code, 401)

    async def test_refresh_reuse_signs_out_the_apps_sessions(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            tokens = await self._code_tokens(ac, client_id, BROWSER)
            login = (await self._exchange(ac, tokens["access_token"])).json()
            refresh = {
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": client_id,
            }
            self.assertEqual(
                (await ac.post("/oauth/token", data=refresh)).status_code, 200
            )
            # The rotated token comes back: theft. The family dies and so do
            # the API sessions the app minted.
            resp = await ac.post("/oauth/token", data=refresh)
            self.assertEqual(resp.json()["error"], "invalid_grant")
            resp = await ac.get(
                "/user/", headers={"Authorization": f"Bearer {login['token']}"}
            )
            self.assertEqual(resp.status_code, 401)

    async def test_shadow_user(self):
        # A user brokered from a peer has no local password; the exchange is
        # how they reach the API. (The full brokered sign-in is exercised in
        # tests/test_federated_auth.py.)
        user_id = await self._user("bob@beta.example", home_domain="beta.example")
        client_id, _ = await self._client_row()
        async with get_session(self.engine) as s:
            with self.assertRaises(txwtf.core.TXWTFError):
                await txwtf.core.execute_login(
                    s, "bob@beta.example", PASSWORD, JWT_SECRET, DEFAULT_JWT_ALGORITHM
                )
            access = await oidc_flow.issue_access_token(
                s, client_id=client_id, user_id=user_id, scope=NATIVE_SCOPES
            )
        async with _client(self.app) as ac:
            resp = await self._exchange(ac, access)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()["user"]["home_domain"], "beta.example")
            api = {"Authorization": f"Bearer {resp.json()['token']}"}
            me = (await ac.get("/user/", headers=api)).json()
        self.assertEqual(me["id"], user_id)
        self.assertEqual(me["username"], "bob@beta.example")


class RedirectAndConsentTest(NativeClientTestBase):
    """Loopback on any port, https for the browser build, and when consent for
    full account access may be skipped."""

    async def test_loopback_on_any_port_next_to_https(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            for redirect in (
                "http://127.0.0.1:53124/callback",
                "http://127.0.0.1:8/callback",
                BROWSER,
            ):
                tokens = await self._code_tokens(ac, client_id, redirect)
                self.assertIn("access_token", tokens)

            # The token request must name the same redirect, port included.
            location, verifier = await self._authorize(
                ac, client_id, "http://127.0.0.1:40000/callback"
            )
            resp = await ac.post(
                "/oauth/token",
                data={
                    "grant_type": "authorization_code",
                    "code": _query(location)["code"],
                    "redirect_uri": "http://127.0.0.1:40001/callback",
                    "code_verifier": verifier,
                    "client_id": client_id,
                },
            )
            self.assertEqual(resp.json()["error"], "invalid_grant")

            _verifier, challenge = _pkce()
            for bad in (
                "http://127.0.0.1:53124/other",
                "http://127.0.0.1:53124/callback?x=1",
                "http://localhost:53124/callback",
                "http://127.0.0.1.evil.example:53124/callback",
                "http://evil.example@127.0.0.1:53124/callback",
                "https://127.0.0.1:53124/callback",
                "https://cyberpcangel.com:444/nicotina/",
                "https://cyberpcangel.com/nicotina",
            ):
                resp = await ac.get(
                    "/oauth/authorize",
                    params={
                        "response_type": "code",
                        "client_id": client_id,
                        "redirect_uri": bad,
                        "scope": "openid",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                    },
                )
                self.assertEqual(resp.status_code, 400, bad)

    async def test_full_access_is_never_approved_silently_for_loopback(self):
        await self._user()
        client_id, _ = await self._client_row()
        async with _client(self.app) as ac:
            await self._code_tokens(ac, client_id, "http://127.0.0.1:5000/callback")
            # Consent is on record and the browser session is live. For an
            # https redirect that is enough...
            location, _ = await self._authorize(ac, client_id, BROWSER)
            self.assertIn("code=", location)
            # ...but any local program can send this client_id with a loopback
            # redirect, so full access shows the consent screen every time.
            _verifier, challenge = _pkce()
            params = {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "http://127.0.0.1:5001/callback",
                "scope": NATIVE_SCOPES,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
            resp = await ac.get("/oauth/authorize", params=params)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("Full access to your account", resp.text)
            resp = await ac.get("/oauth/authorize", params={**params, "prompt": "none"})
            self.assertEqual(
                _query(resp.headers["location"])["error"], "consent_required"
            )
            # Without txwtf.api a loopback client is approved silently as before.
            resp = await ac.get(
                "/oauth/authorize", params={**params, "scope": "openid profile"}
            )
            self.assertEqual(resp.status_code, 302)


class RedirectMatchingUnitTest(unittest.TestCase):
    def test_loopback_port_is_not_part_of_the_match(self):
        m = oidc_flow.redirect_uri_matches
        self.assertTrue(m("http://127.0.0.1/cb", "http://127.0.0.1:1234/cb"))
        self.assertTrue(m("http://127.0.0.1:80/cb", "http://127.0.0.1:1234/cb"))
        self.assertTrue(m("http://[::1]/cb", "http://[::1]:1234/cb"))
        self.assertTrue(m("http://localhost/cb", "http://localhost:1234/cb"))
        self.assertFalse(m("http://127.0.0.1/cb", "http://[::1]:1234/cb"))
        self.assertFalse(m("http://127.0.0.1/cb", "http://127.0.0.1:99999/cb"))
        self.assertFalse(m("http://127.0.0.1/cb", "http://127.0.0.1:12ab/cb"))
        self.assertFalse(m("http://127.0.0.1/cb", "http://127.0.0.1:1234/cb#"))
        self.assertFalse(m("https://app.example/cb", "https://app.example:1/cb"))
        self.assertFalse(m("app.example:/cb", "app.example:/cb/"))
        self.assertTrue(m("https://app.example/cb", "https://app.example/cb"))


class DevicePollRateLimitTest(unittest.IsolatedAsyncioTestCase):
    """A device polling at its interval must not be 429'd by auth_strict."""

    async def asyncSetUp(self):
        rl.reset_state()
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"
        rl.configure_policies(
            {
                "auth_strict": RatePolicy("auth_strict", limit=3, window_seconds=60),
                "oauth_device_poll": RatePolicy(
                    "oauth_device_poll", limit=30, window_seconds=60
                ),
            }
        )

    async def asyncTearDown(self):
        rl.reset_policies()
        rl.reset_state()
        os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)

    def _app(self):
        async def token(request):
            form = await request.form()
            return JSONResponse({"grant_type": form.get("grant_type")})

        app = Starlette(routes=[Route("/oauth/token", token, methods=["POST"])])
        app.add_middleware(RateLimitMiddleware)
        return app

    async def test_device_polls_get_their_own_budget(self):
        app = self._app()
        async with _client(app) as ac:
            for _ in range(10):
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": oidc_flow.DEVICE_CODE_GRANT_TYPE,
                        "device_code": "x",
                    },
                )
                self.assertEqual(resp.status_code, 200)
                # The handler still sees the body the limiter read.
                self.assertEqual(
                    resp.json()["grant_type"], oidc_flow.DEVICE_CODE_GRANT_TYPE
                )
                self.assertEqual(
                    resp.headers["x-ratelimit-policy"], "oauth_device_poll"
                )
            statuses = [
                (
                    await ac.post(
                        "/oauth/token", data={"grant_type": "authorization_code"}
                    )
                ).status_code
                for _ in range(4)
            ]
        self.assertEqual(statuses, [200, 200, 200, 429])

    async def test_a_non_form_body_is_not_read_and_keeps_auth_strict(self):
        app = self._app()
        async with _client(app) as ac:
            resp = await ac.post(
                "/oauth/token",
                json={"grant_type": oidc_flow.DEVICE_CODE_GRANT_TYPE},
            )
        self.assertEqual(resp.headers["x-ratelimit-policy"], "auth_strict")

    def test_only_a_pure_device_grant_body_qualifies(self):
        form = "application/x-www-form-urlencoded"
        grant = "grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Adevice_code"
        self.assertTrue(_is_device_poll(grant.encode(), form))
        self.assertFalse(_is_device_poll(b"grant_type=authorization_code", form))
        self.assertFalse(
            _is_device_poll((grant + "&grant_type=refresh_token").encode(), form)
        )
        self.assertFalse(_is_device_poll(grant.encode(), "application/json"))
        self.assertFalse(_is_device_poll(b"", form))


class CORSTest(unittest.IsolatedAsyncioTestCase):
    """The browser build calls these endpoints cross-origin."""

    ORIGIN = "https://cyberpcangel.com"

    async def test_preflights_and_responses_carry_cors(self):
        from tests.utils import reset_test_database

        await reset_test_database()
        app = create_app(origins=[self.ORIGIN], jwt_secret=JWT_SECRET)
        async with LifespanManager(app):
            async with _client(app) as ac:
                for path in (
                    "/oauth/token",
                    "/oauth/device_authorization",
                    "/user/login/oidc",
                    "/.well-known/openid-configuration",
                ):
                    resp = await ac.options(
                        path,
                        headers={
                            "Origin": self.ORIGIN,
                            "Access-Control-Request-Method": "POST",
                            "Access-Control-Request-Headers": (
                                "authorization,content-type"
                            ),
                        },
                    )
                    self.assertEqual(resp.status_code, 200, path)
                    self.assertEqual(
                        resp.headers["access-control-allow-origin"], self.ORIGIN, path
                    )
                    allowed = resp.headers["access-control-allow-headers"].lower()
                    self.assertIn("authorization", allowed, path)

                    # An origin not on the list gets no grant.
                    resp = await ac.options(
                        path,
                        headers={
                            "Origin": "https://evil.example",
                            "Access-Control-Request-Method": "POST",
                        },
                    )
                    self.assertNotIn("access-control-allow-origin", resp.headers)

                # The actual responses, errors included, are readable.
                resp = await ac.post(
                    "/oauth/token",
                    data={"grant_type": "authorization_code", "client_id": "x"},
                    headers={"Origin": self.ORIGIN},
                )
                self.assertEqual(resp.status_code, 401)
                self.assertEqual(
                    resp.headers["access-control-allow-origin"], self.ORIGIN
                )
                resp = await ac.post(
                    "/user/login/oidc",
                    headers={"Origin": self.ORIGIN, "Authorization": "Bearer x"},
                )
                self.assertEqual(resp.status_code, 401)
                self.assertEqual(
                    resp.headers["access-control-allow-origin"], self.ORIGIN
                )
                # Including the rate limiter's own 429, now that CORS is the
                # outermost middleware.
                os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"
                rl.reset_state()
                rl.configure_policies(
                    {
                        "auth_strict": RatePolicy(
                            "auth_strict", limit=1, window_seconds=60
                        )
                    }
                )
                try:
                    statuses = []
                    for _ in range(2):
                        resp = await ac.post(
                            "/oauth/device_authorization",
                            data={"client_id": "x"},
                            headers={"Origin": self.ORIGIN},
                        )
                        statuses.append(resp.status_code)
                    self.assertEqual(statuses[-1], 429)
                    self.assertEqual(
                        resp.headers["access-control-allow-origin"], self.ORIGIN
                    )
                finally:
                    rl.reset_policies()
                    rl.reset_state()
                    os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)
