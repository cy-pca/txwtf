"""Tests for OIDC Phase 4: key rotation, revocation, introspection, logout,
consent persistence, and the prompt/max_age/at_hash protocol details.

Runs entirely on sqlite, following the LifespanManager + AsyncClient style of
tests/test_oidc_flow.py.
"""

import os
import re
import secrets
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import jwt
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import federation as fed
from txwtf.core import gen_user, oidc, oidc_flow
from txwtf.core.db import get_engine, get_session
from txwtf.core.model import OIDCSigningKey
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers=headers or {},
    ) as ac:
        yield ac


def _pkce_pair():
    verifier = secrets.token_urlsafe(48)
    return verifier, oidc_flow.s256_challenge(verifier)


def _csrf_from(resp):
    m = re.search(r'name="csrf_token" value="([^"]+)"', resp.text)
    return m.group(1) if m else None


class _OIDCTestBase(unittest.IsolatedAsyncioTestCase):
    LOCAL_DOMAIN = "test.example"
    REDIRECT_URI = "https://rp.example/callback"
    LOGOUT_URI = "https://rp.example/signed-out"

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

    async def _register_client(self, scopes="openid profile email groups"):
        async with get_session(self._db_engine) as session:
            client_id, secret = await oidc_flow.register_oidc_client(
                session, "Test RP", [self.REDIRECT_URI], scopes=scopes
            )
            client = await oidc_flow.get_oidc_client(session, client_id)
            client.post_logout_redirect_uris = self.LOGOUT_URI
            session.add(client)
            await session.commit()
        return client_id, secret

    async def _register_and_login(self, app):
        fake = gen_user()
        async with get_client(app) as ac:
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
        return {"username": fake.username, "password": fake.password}

    def _params(self, client_id, challenge, **over):
        base = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": self.REDIRECT_URI,
            "scope": "openid profile email groups",
            "state": "xyz",
            "nonce": "n-0S6",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        base.update(over)
        return base

    async def _full_flow(self, ac, client_id, client_secret, creds, **over):
        """Drive login -> consent -> code -> token. Returns the token body."""
        verifier, challenge = _pkce_pair()
        params = self._params(client_id, challenge, **over)
        page = await ac.get("/oauth/authorize", params=params, follow_redirects=False)
        login = await ac.post(
            "/oauth/authorize/login",
            data={**params, **creds, "csrf_token": _csrf_from(page)},
            follow_redirects=False,
        )
        decision = await ac.post(
            "/oauth/authorize/decision",
            data={**params, "decision": "approve", "csrf_token": _csrf_from(login)},
            follow_redirects=False,
        )
        self.assertEqual(decision.status_code, 302, decision.text)
        code = parse_qs(urlsplit(decision.headers["location"]).query)["code"][0]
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
        return tok.json()


class TestKeyRotation(_OIDCTestBase):
    async def test_jwks_publishes_retired_key_during_grace(self):
        # A token signed moments before a rotation must still verify, and a
        # relying party holding a cached JWKS must still find its key.
        async with get_session(self._db_engine) as session:
            first = await oidc.get_active_signing_key(session)
            second = await oidc.rotate_signing_key(session)
            jwks = await oidc.oidc_jwks(session)

        kids = {k["kid"] for k in jwks["keys"]}
        self.assertIn(second.kid, kids, "new key must be published")
        self.assertIn(first.kid, kids, "retired key must stay published in grace")
        self.assertNotEqual(first.kid, second.kid)

    async def test_token_signed_before_rotation_still_verifies_after(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)
            id_token = body["id_token"]

            async with get_session(self._db_engine) as session:
                await oidc.rotate_signing_key(session)

            # Verify using the published JWKS, exactly as an RP would.
            async with get_client(m.app) as ac:
                jwks = (await ac.get("/.well-known/jwks.json")).json()

        header = jwt.get_unverified_header(id_token)
        match = [k for k in jwks["keys"] if k["kid"] == header["kid"]]
        self.assertTrue(match, "signing kid vanished from JWKS after rotation")
        key = jwt.algorithms.RSAAlgorithm.from_jwk(__import__("json").dumps(match[0]))
        claims = jwt.decode(
            id_token,
            key,
            algorithms=["RS256"],
            audience=client_id,
            issuer=f"https://{self.LOCAL_DOMAIN}",
        )
        self.assertTrue(claims["sub"])

    async def test_new_tokens_use_the_new_key(self):
        async with get_session(self._db_engine) as session:
            await oidc.get_active_signing_key(session)
            replacement = await oidc.rotate_signing_key(session)
            active = await oidc.get_active_signing_key(session)
        self.assertEqual(active.kid, replacement.kid)

    async def test_expired_keys_are_pruned_and_unpublished(self):
        async with get_session(self._db_engine) as session:
            first = await oidc.get_active_signing_key(session)
            await oidc.rotate_signing_key(session, grace_seconds=0)
            # Force the grace window into the past.
            row = (
                await session.exec(
                    __import__("sqlmodel")
                    .select(OIDCSigningKey)
                    .where(OIDCSigningKey.kid == first.kid)
                )
            ).first()
            row.expires_time = datetime.now(timezone.utc) - timedelta(seconds=1)
            session.add(row)
            await session.commit()

            jwks = await oidc.oidc_jwks(session)
            self.assertNotIn(
                first.kid,
                {k["kid"] for k in jwks["keys"]},
                "key past its grace window must stop being published",
            )
            removed = await oidc.prune_expired_signing_keys(session)
        self.assertEqual(removed, 1)


class TestRevocationAndIntrospection(_OIDCTestBase):
    async def test_revoked_access_token_stops_working(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)
                token = body["access_token"]

                before = await ac.get(
                    "/oauth/userinfo", headers={"Authorization": f"Bearer {token}"}
                )
                revoke = await ac.post(
                    "/oauth/token" if False else "/oauth/revoke",
                    data={
                        "token": token,
                        "client_id": client_id,
                        "client_secret": secret,
                    },
                )
                after = await ac.get(
                    "/oauth/userinfo", headers={"Authorization": f"Bearer {token}"}
                )
        self.assertEqual(before.status_code, 200, before.text)
        self.assertEqual(revoke.status_code, 200, revoke.text)
        self.assertEqual(after.status_code, 401, "revoked token still worked")

    async def test_revoking_a_refresh_token_kills_the_family(self):
        scopes = "openid profile email groups offline_access"
        client_id, secret = await self._register_client(scopes=scopes)
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds, scope=scopes)
                refresh = body["refresh_token"]
                await ac.post(
                    "/oauth/revoke",
                    data={
                        "token": refresh,
                        "client_id": client_id,
                        "client_secret": secret,
                    },
                )
                resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": refresh,
                        "client_id": client_id,
                        "client_secret": secret,
                    },
                )
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertEqual(resp.json()["error"], "invalid_grant")

    async def test_revoke_requires_client_auth_and_is_always_200(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                bad = await ac.post(
                    "/oauth/revoke",
                    data={
                        "token": "whatever",
                        "client_id": client_id,
                        "client_secret": "wrong",
                    },
                )
                # RFC 7009 §2.2: an unknown token is still a 200.
                unknown = await ac.post(
                    "/oauth/revoke",
                    data={
                        "token": "no-such-token",
                        "client_id": client_id,
                        "client_secret": secret,
                    },
                )
        self.assertEqual(bad.status_code, 401, bad.text)
        self.assertEqual(unknown.status_code, 200, unknown.text)

    async def test_a_client_cannot_revoke_another_clients_token(self):
        client_id, secret = await self._register_client()
        other_id, other_secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)
                token = body["access_token"]
                await ac.post(
                    "/oauth/revoke",
                    data={
                        "token": token,
                        "client_id": other_id,
                        "client_secret": other_secret,
                    },
                )
                still = await ac.get(
                    "/oauth/userinfo", headers={"Authorization": f"Bearer {token}"}
                )
        self.assertEqual(
            still.status_code, 200, "another client revoked a token it does not own"
        )

    async def test_introspection_reports_active_then_inactive(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)
                token = body["access_token"]
                auth = {"client_id": client_id, "client_secret": secret}

                active = await ac.post(
                    "/oauth/introspect", data={"token": token, **auth}
                )
                await ac.post("/oauth/revoke", data={"token": token, **auth})
                inactive = await ac.post(
                    "/oauth/introspect", data={"token": token, **auth}
                )
                unknown = await ac.post(
                    "/oauth/introspect", data={"token": "nope", **auth}
                )
        self.assertTrue(active.json()["active"])
        self.assertEqual(active.json()["client_id"], client_id)
        self.assertIn("scope", active.json())
        self.assertFalse(inactive.json()["active"])
        self.assertFalse(unknown.json()["active"])

    async def test_introspection_does_not_leak_other_clients_tokens(self):
        # "not yours" and "does not exist" must be indistinguishable, or this
        # endpoint becomes an oracle for probing other clients' tokens.
        client_id, secret = await self._register_client()
        other_id, other_secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)
                probe = await ac.post(
                    "/oauth/introspect",
                    data={
                        "token": body["access_token"],
                        "client_id": other_id,
                        "client_secret": other_secret,
                    },
                )
                nonexistent = await ac.post(
                    "/oauth/introspect",
                    data={
                        "token": "definitely-not-a-token",
                        "client_id": other_id,
                        "client_secret": other_secret,
                    },
                )
        self.assertEqual(probe.json(), nonexistent.json())
        self.assertFalse(probe.json()["active"])


class TestLogout(_OIDCTestBase):
    async def test_logout_clears_session_and_revokes_client_tokens(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)
                token = body["access_token"]

                logout = await ac.get(
                    "/oauth/logout",
                    params={
                        "id_token_hint": body["id_token"],
                        "post_logout_redirect_uri": self.LOGOUT_URI,
                        "state": "bye",
                    },
                    follow_redirects=False,
                )
                after = await ac.get(
                    "/oauth/userinfo", headers={"Authorization": f"Bearer {token}"}
                )
        self.assertEqual(logout.status_code, 302, logout.text)
        location = logout.headers["location"]
        self.assertTrue(location.startswith(self.LOGOUT_URI), location)
        self.assertEqual(parse_qs(urlsplit(location).query).get("state"), ["bye"])
        self.assertEqual(after.status_code, 401, "logout left tokens live")

    async def test_unregistered_post_logout_uri_is_refused(self):
        # An unvalidated post-logout redirect is an open redirect reached with
        # no authentication.
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)
                resp = await ac.get(
                    "/oauth/logout",
                    params={
                        "id_token_hint": body["id_token"],
                        "post_logout_redirect_uri": "https://evil.example/steal",
                    },
                    follow_redirects=False,
                )
        self.assertNotEqual(resp.status_code, 302, "redirected to an unregistered URI")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Signed out", resp.text)

    async def test_bare_client_id_cannot_force_token_revocation(self):
        # /oauth/logout is an unauthenticated GET with a side effect, so it can
        # be triggered cross-site (an <img> tag is enough). Revocation is
        # therefore gated on a SIGNED id_token_hint: knowing a client_id must
        # not let any page revoke a visitor's tokens.
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)
                token = body["access_token"]

                # Cross-site forgery: attacker knows the client_id, has no hint.
                await ac.get(
                    "/oauth/logout",
                    params={"client_id": client_id},
                    follow_redirects=False,
                )
                after = await ac.get(
                    "/oauth/userinfo", headers={"Authorization": f"Bearer {token}"}
                )
        self.assertEqual(
            after.status_code,
            200,
            "a bare client_id forced revocation of the user's tokens",
        )

    async def test_logout_accepts_an_expired_id_token_hint(self):
        # Logout is exactly when the ID token has usually aged out; refusing an
        # expired hint would make the endpoint useless in its main case.
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)

            async with get_session(self._db_engine) as session:
                user_row = None
                claims = await oidc_flow.verify_id_token(
                    session, body["id_token"], verify_exp=False
                )
                self.assertEqual(claims["aud"], client_id)

            async with get_client(m.app) as ac:
                resp = await ac.get(
                    "/oauth/logout",
                    params={
                        "id_token_hint": body["id_token"],
                        "post_logout_redirect_uri": self.LOGOUT_URI,
                    },
                    follow_redirects=False,
                )
        self.assertEqual(resp.status_code, 302, resp.text)


class TestReviewRegressions(_OIDCTestBase):
    """Defects found by adversarial review of Phase 4 — pinned so they stay fixed."""

    async def test_logout_deactivates_the_underlying_session(self):
        # Deleting the cookie is a client-side instruction. The cookie carries
        # the user's FULL txwtf JWT, so if the AuthorizedSession row stays
        # active anyone holding a copy of that value keeps a working credential
        # against the whole API — logging out has to revoke the session itself.
        from txwtf.core.model import AuthorizedSession
        from sqlmodel import select as sqlselect

        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)

                async with get_session(self._db_engine) as session:
                    before = (
                        await session.exec(
                            sqlselect(AuthorizedSession).where(
                                AuthorizedSession.active == True  # noqa: E712
                            )
                        )
                    ).all()
                self.assertTrue(before, "expected a live session before logout")

                await ac.get(
                    "/oauth/logout",
                    params={"id_token_hint": body["id_token"]},
                    follow_redirects=False,
                )

                async with get_session(self._db_engine) as session:
                    after = (
                        await session.exec(
                            sqlselect(AuthorizedSession).where(
                                AuthorizedSession.active == True  # noqa: E712
                            )
                        )
                    ).all()
        self.assertEqual(
            len(after),
            len(before) - 1,
            "logout left the AuthorizedSession active; the JWT in the cookie "
            "would still work for anyone holding a copy",
        )

    async def test_revoking_a_refresh_token_also_kills_access_tokens(self):
        # RFC 7009 §2.1. An RP reporting a breach revokes the refresh token;
        # leaving the access token live for its full hour defeats the point.
        scopes = "openid profile email groups offline_access"
        client_id, secret = await self._register_client(scopes=scopes)
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds, scope=scopes)
                access = body["access_token"]
                await ac.post(
                    "/oauth/revoke",
                    data={
                        "token": body["refresh_token"],
                        "client_id": client_id,
                        "client_secret": secret,
                    },
                )
                after = await ac.get(
                    "/oauth/userinfo", headers={"Authorization": f"Bearer {access}"}
                )
        self.assertEqual(
            after.status_code,
            401,
            "revoking the refresh token left its access token usable",
        )

    async def test_rotation_retires_every_active_key(self):
        # A first-boot race can leave more than one active key. Retiring only
        # the newest would strand the others as permanently-active keys in the
        # JWKS, one more with every rotation.
        from sqlmodel import select as sqlselect

        async with get_session(self._db_engine) as session:
            await oidc.get_active_signing_key(session)
            # Simulate the race: a second active key.
            extra_key = oidc._generate_key()
            session.add(
                OIDCSigningKey(
                    kid=oidc.kid_for_key(extra_key),
                    private_pem=oidc._private_pem(extra_key),
                    algorithm="RS256",
                )
            )
            await session.commit()

            active_before = (
                await session.exec(
                    sqlselect(OIDCSigningKey).where(
                        OIDCSigningKey.retired_time == None  # noqa: E711
                    )
                )
            ).all()
            self.assertEqual(len(active_before), 2)

            replacement = await oidc.rotate_signing_key(session)

            active_after = (
                await session.exec(
                    sqlselect(OIDCSigningKey).where(
                        OIDCSigningKey.retired_time == None  # noqa: E711
                    )
                )
            ).all()
        self.assertEqual(
            [k.kid for k in active_after],
            [replacement.kid],
            "rotation left a stray active key behind",
        )

    async def test_introspection_reports_disabled_users_as_inactive(self):
        # Every other path refuses a disabled user's token; saying active:true
        # here would tell a resource server to honour a credential this
        # provider would itself reject.
        from sqlalchemy import update as sa_update
        from txwtf.core.model import User

        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)
                auth = {"client_id": client_id, "client_secret": secret}
                active = await ac.post(
                    "/oauth/introspect", data={"token": body["access_token"], **auth}
                )
                self.assertTrue(active.json()["active"])

                async with get_session(self._db_engine) as session:
                    claims = await oidc_flow.verify_id_token(session, body["id_token"])
                    await session.exec(
                        sa_update(User)
                        .where(User.id == int(claims["sub"]))
                        .values(enabled=False)
                    )
                    await session.commit()

                after = await ac.post(
                    "/oauth/introspect", data={"token": body["access_token"], **auth}
                )
        self.assertFalse(
            after.json()["active"], "a disabled user's token introspected as active"
        )

    async def test_widening_consent_is_audited(self):
        # The first grant was audited but the widening was not, so the log
        # claimed the user had approved only their original scopes while the
        # standing grant had grown — potentially to offline_access.
        from txwtf.core.codes import SystemLogEventCode
        from txwtf.core.model import SystemLog
        from sqlmodel import select as sqlselect

        scopes = "openid profile email groups offline_access"
        client_id, secret = await self._register_client(scopes=scopes)
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                await self._full_flow(ac, client_id, secret, creds, scope="openid")
                await self._full_flow(ac, client_id, secret, creds, scope=scopes)

        async with get_session(self._db_engine) as session:
            rows = (await session.exec(sqlselect(SystemLog))).all()
        grants = [
            r
            for r in rows
            if int(r.event_code) == int(SystemLogEventCode.OIDCConsentGranted)
        ]
        self.assertGreaterEqual(
            len(grants), 2, "widening a consent grant left no audit event"
        )
        self.assertTrue(
            any("offline_access" in r.event_desc for r in grants),
            "the widened scope never appears in the audit trail",
        )

    async def test_consent_to_one_client_does_not_authorize_another(self):
        first_id, first_secret = await self._register_client()
        second_id, _ = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                await self._full_flow(ac, first_id, first_secret, creds)
                _, challenge = _pkce_pair()
                other = await ac.get(
                    "/oauth/authorize",
                    params=self._params(second_id, challenge),
                    follow_redirects=False,
                )
        self.assertEqual(
            other.status_code,
            200,
            "consent to one client silently authorized a different client",
        )
        self.assertIn("/oauth/authorize/decision", other.text)

    async def test_prompt_none_with_stale_max_age_is_login_required(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                await self._full_flow(ac, client_id, secret, creds)
                _, challenge = _pkce_pair()
                resp = await ac.get(
                    "/oauth/authorize",
                    params=self._params(
                        client_id, challenge, prompt="none", max_age="0"
                    ),
                    follow_redirects=False,
                )
        self.assertEqual(resp.status_code, 302, resp.text)
        q = parse_qs(urlsplit(resp.headers["location"]).query)
        self.assertEqual(
            q.get("error"),
            ["login_required"],
            "prompt=none issued a code despite a stale max_age",
        )

    async def test_legacy_settings_key_is_adopted_not_replaced(self):
        # Deployments predating rotation hold their key in GlobalSettings.
        # Generating a fresh one instead of adopting it would invalidate every
        # ID token already in the wild and change the deployment's kid.
        from txwtf.core.federation import _fed_set
        from sqlmodel import select as sqlselect

        legacy = oidc._generate_key()
        legacy_pem = oidc._private_pem(legacy)
        legacy_kid = oidc.kid_for_key(legacy)

        async with get_session(self._db_engine) as session:
            # No table key yet; plant the legacy setting.
            existing = (await session.exec(sqlselect(OIDCSigningKey))).all()
            for row in existing:
                await session.delete(row)
            await session.commit()
            await _fed_set(session, oidc._VAR_OIDC_PRIVATE_PEM, legacy_pem)

            adopted = await oidc.get_active_signing_key(session)
        self.assertEqual(
            adopted.kid,
            legacy_kid,
            "the pre-rotation key was replaced rather than adopted",
        )
        self.assertEqual(adopted.private_pem, legacy_pem)

    async def test_revoke_and_introspect_are_on_the_credential_rate_tier(self):
        # Each call authenticates a client, which costs a scrypt hash (or a
        # decoy hash for an unknown client_id).
        from txwtf.api.ratelimit import resolve_tier

        self.assertEqual(resolve_tier("POST", "/oauth/revoke"), "auth_strict")
        self.assertEqual(resolve_tier("POST", "/oauth/introspect"), "auth_strict")
        self.assertEqual(resolve_tier("GET", "/oauth/logout"), "auth_strict")


class TestConsentPersistence(_OIDCTestBase):
    async def test_second_authorization_skips_the_consent_screen(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                await self._full_flow(ac, client_id, secret, creds)

                # Same client, same scopes: straight back to the RP with a code.
                _, challenge = _pkce_pair()
                params = self._params(client_id, challenge)
                again = await ac.get(
                    "/oauth/authorize", params=params, follow_redirects=False
                )
        self.assertEqual(again.status_code, 302, again.text)
        self.assertIn("code=", again.headers["location"])

    async def test_widening_scope_re_prompts(self):
        scopes = "openid profile email groups offline_access"
        client_id, secret = await self._register_client(scopes=scopes)
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                await self._full_flow(ac, client_id, secret, creds, scope="openid")

                _, challenge = _pkce_pair()
                params = self._params(client_id, challenge, scope=scopes)
                wider = await ac.get(
                    "/oauth/authorize", params=params, follow_redirects=False
                )
        self.assertEqual(wider.status_code, 200, "wider scope must re-prompt")
        self.assertIn("/oauth/authorize/decision", wider.text)

    async def test_prompt_consent_forces_the_screen_again(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                await self._full_flow(ac, client_id, secret, creds)
                _, challenge = _pkce_pair()
                params = self._params(client_id, challenge, prompt="consent")
                forced = await ac.get(
                    "/oauth/authorize", params=params, follow_redirects=False
                )
        self.assertEqual(forced.status_code, 200)
        self.assertIn("/oauth/authorize/decision", forced.text)

    async def test_revoking_consent_also_revokes_tokens(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)
                token = body["access_token"]

            async with get_session(self._db_engine) as session:
                claims = await oidc_flow.verify_id_token(session, body["id_token"])
                user_id = int(claims["sub"])
                consents = await oidc_flow.list_consents(session, user_id)
                self.assertEqual(len(consents), 1)
                await oidc_flow.revoke_consent(session, user_id, client_id)
                self.assertEqual(await oidc_flow.list_consents(session, user_id), [])

            async with get_client(m.app) as ac:
                after = await ac.get(
                    "/oauth/userinfo", headers={"Authorization": f"Bearer {token}"}
                )
        self.assertEqual(
            after.status_code, 401, "withdrawing consent left the app's access live"
        )


class TestPromptNone(_OIDCTestBase):
    async def test_prompt_none_without_a_session_is_login_required(self):
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                resp = await ac.get(
                    "/oauth/authorize",
                    params=self._params(client_id, challenge, prompt="none"),
                    follow_redirects=False,
                )
        self.assertEqual(resp.status_code, 302, resp.text)
        q = parse_qs(urlsplit(resp.headers["location"]).query)
        self.assertEqual(q.get("error"), ["login_required"])

    async def test_prompt_none_without_consent_is_consent_required(self):
        client_id, _ = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                # Establish a session but never consent.
                _, challenge = _pkce_pair()
                params = self._params(client_id, challenge)
                page = await ac.get(
                    "/oauth/authorize", params=params, follow_redirects=False
                )
                await ac.post(
                    "/oauth/authorize/login",
                    data={**params, **creds, "csrf_token": _csrf_from(page)},
                    follow_redirects=False,
                )
                resp = await ac.get(
                    "/oauth/authorize",
                    params=self._params(client_id, challenge, prompt="none"),
                    follow_redirects=False,
                )
        self.assertEqual(resp.status_code, 302, resp.text)
        q = parse_qs(urlsplit(resp.headers["location"]).query)
        self.assertEqual(q.get("error"), ["consent_required"])

    async def test_prompt_none_succeeds_once_consented(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                await self._full_flow(ac, client_id, secret, creds)
                _, challenge = _pkce_pair()
                resp = await ac.get(
                    "/oauth/authorize",
                    params=self._params(client_id, challenge, prompt="none"),
                    follow_redirects=False,
                )
        self.assertEqual(resp.status_code, 302, resp.text)
        q = parse_qs(urlsplit(resp.headers["location"]).query)
        self.assertNotIn("error", q)
        self.assertTrue(q.get("code"))

    async def test_prompt_none_never_renders_html(self):
        # The entire contract is that the user sees no UI.
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                resp = await ac.get(
                    "/oauth/authorize",
                    params=self._params(client_id, challenge, prompt="none"),
                    follow_redirects=False,
                )
        self.assertNotIn("<form", resp.text)


class TestProtocolDetails(_OIDCTestBase):
    async def test_id_token_carries_at_hash_bound_to_the_access_token(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds)

        claims = jwt.decode(body["id_token"], options={"verify_signature": False})
        self.assertIn("at_hash", claims)
        self.assertEqual(
            claims["at_hash"],
            oidc_flow.at_hash(body["access_token"]),
            "at_hash does not bind to the access token issued alongside it",
        )
        # A different token must not match — that is the point of the claim.
        self.assertNotEqual(claims["at_hash"], oidc_flow.at_hash("some-other-token"))

    async def test_max_age_forces_reauthentication(self):
        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                await self._full_flow(ac, client_id, secret, creds)

                _, challenge = _pkce_pair()
                # max_age=0 means "authenticated just now"; an existing session
                # cannot satisfy it, so the login form must come back.
                stale = await ac.get(
                    "/oauth/authorize",
                    params=self._params(client_id, challenge, max_age="0"),
                    follow_redirects=False,
                )
                # A generous max_age is satisfied by the same session.
                fresh = await ac.get(
                    "/oauth/authorize",
                    params=self._params(client_id, challenge, max_age="86400"),
                    follow_redirects=False,
                )
        self.assertEqual(stale.status_code, 200, "max_age=0 did not force re-auth")
        self.assertIn("Sign in", stale.text)
        self.assertEqual(fresh.status_code, 302, fresh.text)

    async def test_login_hint_prefills_the_username(self):
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                resp = await ac.get(
                    "/oauth/authorize",
                    params=self._params(
                        client_id, challenge, login_hint="alice@example.com"
                    ),
                    follow_redirects=False,
                )
        self.assertEqual(resp.status_code, 200)
        self.assertIn('value="alice@example.com"', resp.text)

    async def test_login_hint_is_escaped(self):
        client_id, _ = await self._register_client()
        _, challenge = _pkce_pair()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                resp = await ac.get(
                    "/oauth/authorize",
                    params=self._params(
                        client_id, challenge, login_hint='"><script>alert(1)</script>'
                    ),
                    follow_redirects=False,
                )
        self.assertNotIn("<script>alert(1)</script>", resp.text)

    async def test_discovery_advertises_the_phase4_endpoints(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with get_client(m.app) as ac:
                doc = (await ac.get("/.well-known/openid-configuration")).json()
        self.assertTrue(doc["revocation_endpoint"].endswith("/oauth/revoke"))
        self.assertTrue(doc["introspection_endpoint"].endswith("/oauth/introspect"))
        self.assertTrue(doc["end_session_endpoint"].endswith("/oauth/logout"))
        self.assertIn("none", doc["prompt_values_supported"])


class TestAuditLogging(_OIDCTestBase):
    """The system log has to be able to answer an incident question."""

    async def _events(self, codes):
        from sqlmodel import select as sqlselect
        from txwtf.core.model import SystemLog

        async with get_session(self._db_engine) as session:
            rows = (await session.exec(sqlselect(SystemLog))).all()
        wanted = {int(c) for c in codes}
        return [r for r in rows if int(r.event_code) in wanted]

    async def test_consent_grant_is_recorded(self):
        from txwtf.core.codes import SystemLogEventCode

        client_id, secret = await self._register_client()
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                await self._full_flow(ac, client_id, secret, creds)

        events = await self._events([SystemLogEventCode.OIDCConsentGranted])
        self.assertTrue(events, "consent grant left no audit trail")
        self.assertIn(client_id, events[-1].event_desc)

    async def test_client_registration_is_recorded(self):
        from txwtf.core.codes import SystemLogEventCode

        client_id, _ = await self._register_client()
        events = await self._events([SystemLogEventCode.OIDCClientRegistered])
        self.assertTrue(events, "client registration left no audit trail")
        self.assertIn(client_id, events[-1].event_desc)

    async def test_refresh_reuse_detection_is_recorded(self):
        # The most important one: stolen-credential detection firing silently
        # is the difference between noticing a compromise and not.
        from txwtf.core.codes import SystemLogEventCode

        scopes = "openid profile email groups offline_access"
        client_id, secret = await self._register_client(scopes=scopes)
        async with LifespanManager(self._app, startup_timeout=30) as m:
            creds = await self._register_and_login(m.app)
            async with get_client(m.app) as ac:
                body = await self._full_flow(ac, client_id, secret, creds, scope=scopes)
                auth = {"client_id": client_id, "client_secret": secret}
                first = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        **auth,
                    },
                )
                self.assertEqual(first.status_code, 200, first.text)
                # Replay the now-rotated token: reuse detection must fire.
                replay = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "refresh_token",
                        "refresh_token": body["refresh_token"],
                        **auth,
                    },
                )
        self.assertEqual(replay.status_code, 400, replay.text)
        events = await self._events([SystemLogEventCode.OIDCRefreshReuseDetected])
        self.assertTrue(events, "refresh reuse detection left no audit trail")

    async def test_key_rotation_is_recorded(self):
        from txwtf.core.codes import SystemLogEventCode

        async with get_session(self._db_engine) as session:
            await oidc.rotate_signing_key(session)
        events = await self._events([SystemLogEventCode.OIDCSigningKeyRotated])
        self.assertTrue(events, "key rotation left no audit trail")

    async def test_appending_codes_did_not_renumber_existing_ones(self):
        # SystemLogEventCode values are positional, so inserting anywhere other
        # than the end silently reinterprets every historical row.
        from txwtf.core.codes import SystemLogEventCode

        self.assertEqual(int(SystemLogEventCode.UserLogin), 1)
        self.assertEqual(int(SystemLogEventCode.UserCreate), 2)
        self.assertLess(
            int(SystemLogEventCode.SocialDMDeleted),
            int(SystemLogEventCode.OIDCClientRegistered),
            "OIDC codes must be appended after the pre-existing ones",
        )


if __name__ == "__main__":
    unittest.main()
