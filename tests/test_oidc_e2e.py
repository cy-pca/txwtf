"""End-to-end OIDC proof: txwtf as IdP, an external app as the relying party.

This test is written to read like relying-party (RP) integration documentation.
It drives the ENTIRE OpenID Connect authorization-code + PKCE flow the way a
real external application would, and proves BOTH halves of what an IdP is for:

  * AUTHENTICATION - the RP receives a signed ID token it verifies against the
    IdP's published JWKS, and cross-checks the same identity via /oauth/userinfo.
  * AUTHORIZATION  - the ``groups`` claim carried by both the ID token surface
    and userinfo drives a concrete access-control decision in the RP.

Everything runs on sqlite with no external infrastructure, so CI's unit lane
exercises the full flow.
"""

import json
import re
import os
import secrets
import unittest
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

import jwt
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import federation as fed
from txwtf.core import gen_user, oidc_flow
from txwtf.core.db import get_engine, get_session
from txwtf.core.model import Group, GroupAssociation
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


def rp_authorize(claims: dict, required_group: str) -> bool:
    """The external app's authorization rule.

    Grant access only if the identity's ``groups`` claim (issued by the txwtf
    IdP) contains the group the RP requires. This is the whole point of the
    ``groups`` scope: the RP outsources authentication AND coarse authorization
    to txwtf and enforces it locally with a claim check.
    """
    return required_group in set(claims.get("groups", []))


def _csrf_from(resp):
    """Extract the double-submit CSRF token from a rendered login/consent form."""
    m = re.search(r'name="csrf_token" value="([^"]+)"', resp.text)
    return m.group(1) if m else None


class TestOIDCEndToEnd(unittest.IsolatedAsyncioTestCase):
    LOCAL_DOMAIN = "idp.example"
    REDIRECT_URI = "https://rp.example/callback"
    EDITORS_GROUP = "editors"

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

    async def _register_client(self):
        """Register the RP with the IdP (returns credentials, secret shown once)."""
        async with get_session(self._db_engine) as session:
            return await oidc_flow.register_oidc_client(
                session,
                "Example Editor Console",
                [self.REDIRECT_URI],
                scopes="openid profile email groups",
            )

    async def _create_user_in_group(self, app):
        """Create a txwtf user, log them in, and put them in the editors group."""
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
            resp = await ac.post(
                "/user/login",
                json={"username": fake.username, "password": fake.password},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            login = resp.json()
        user_id = login["user"]["id"]
        token = login["token"]

        # Put the user in the "editors" group (the authorization signal).
        async with get_session(self._db_engine) as session:
            group = Group(
                name=self.EDITORS_GROUP, desc="Content editors", creator_user_id=user_id
            )
            session.add(group)
            await session.commit()
            await session.refresh(group)
            session.add(GroupAssociation(group_id=group.id, user_id=user_id))
            await session.commit()

        return (
            user_id,
            token,
            fake.email,
            {"username": fake.username, "password": fake.password},
        )

    async def test_full_rp_login_and_authorization(self):
        # === RP setup: the external app is registered with the IdP =========
        client_id, client_secret = await self._register_client()

        async with LifespanManager(self._app, startup_timeout=30) as m:
            app = m.app
            user_id, user_bearer, user_email, user_creds = (
                await self._create_user_in_group(app)
            )

            # === RP step 1: generate anti-CSRF state + a PKCE verifier/challenge
            state = secrets.token_urlsafe(16)
            nonce = secrets.token_urlsafe(16)
            code_verifier = secrets.token_urlsafe(48)
            code_challenge = oidc_flow.s256_challenge(code_verifier)

            # === RP step 2: discover the IdP (metadata + signing keys) =======
            async with get_client(app) as ac:
                disco = (await ac.get("/.well-known/openid-configuration")).json()
                jwks = (await ac.get("/.well-known/jwks.json")).json()
            issuer = disco["issuer"]
            self.assertEqual(
                disco["authorization_endpoint"], f"{issuer}/oauth/authorize"
            )
            self.assertEqual(disco["token_endpoint"], f"{issuer}/oauth/token")
            self.assertEqual(disco["userinfo_endpoint"], f"{issuer}/oauth/userinfo")

            # === RP step 3: send the user's BROWSER to /oauth/authorize =======
            # A real RP performs a top-level redirect; the browser carries no
            # bearer. The OP authenticates the user interactively (login form ->
            # session cookie -> consent), then redirects back with the code.
            authorize_params = {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": self.REDIRECT_URI,
                "scope": "openid profile email groups",
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
            async with get_client(app) as ac:
                # 3a. Unauthenticated browser navigation -> login form.
                landing = await ac.get(
                    "/oauth/authorize",
                    params=authorize_params,
                    follow_redirects=False,
                )
                self.assertEqual(landing.status_code, 200, landing.text)
                self.assertIn("Sign in", landing.text)
                # 3b. User submits credentials -> consent form + session cookie.
                #     The form carries the double-submit CSRF token, exactly as
                #     a browser would echo it back.
                consent = await ac.post(
                    "/oauth/authorize/login",
                    data={
                        **authorize_params,
                        **user_creds,
                        "csrf_token": _csrf_from(landing),
                    },
                    follow_redirects=False,
                )
                self.assertEqual(consent.status_code, 200, consent.text)
                # 3c. User approves -> redirect back to the RP with the code.
                auth_resp = await ac.post(
                    "/oauth/authorize/decision",
                    data={
                        **authorize_params,
                        "decision": "approve",
                        "csrf_token": _csrf_from(consent),
                    },
                    follow_redirects=False,
                )
            self.assertEqual(auth_resp.status_code, 302, auth_resp.text)
            redirect = urlsplit(auth_resp.headers["location"])
            self.assertEqual(
                f"{redirect.scheme}://{redirect.netloc}{redirect.path}",
                self.REDIRECT_URI,
            )
            cb = {k: v[0] for k, v in parse_qs(redirect.query).items()}
            # RP MUST verify the returned state matches what it sent (CSRF).
            self.assertEqual(cb["state"], state)
            code = cb["code"]

            # === RP step 4: exchange the code at /oauth/token ===============
            async with get_client(app) as ac:
                tok_resp = await ac.post(
                    "/oauth/token",
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": self.REDIRECT_URI,
                        "code_verifier": code_verifier,
                        "client_id": client_id,
                        "client_secret": client_secret,
                    },
                )
            self.assertEqual(tok_resp.status_code, 200, tok_resp.text)
            self.assertEqual(tok_resp.headers.get("cache-control"), "no-store")
            tokens = tok_resp.json()
            id_token = tokens["id_token"]
            access_token = tokens["access_token"]

            # === RP step 5: validate the ID token like a real client ========
            # Reconstruct the public key from the published JWKS and verify the
            # RS256 signature, audience, and issuer.
            signing_jwk = jwks["keys"][0]
            public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(signing_jwk))
            id_claims = jwt.decode(
                id_token,
                public_key,
                algorithms=["RS256"],
                audience=client_id,
                issuer=issuer,
            )
            # AUTHENTICATION proven: the IdP asserts *who* the user is.
            self.assertEqual(id_claims["sub"], str(user_id))
            self.assertEqual(id_claims["nonce"], nonce)
            self.assertEqual(id_claims["email"], user_email)

            # === RP step 6: fetch /oauth/userinfo with the access token ======
            async with get_client(app) as ac:
                ui_resp = await ac.get(
                    "/oauth/userinfo",
                    headers={"Authorization": f"Bearer {access_token}"},
                )
            self.assertEqual(ui_resp.status_code, 200, ui_resp.text)
            userinfo = ui_resp.json()
            self.assertEqual(userinfo["sub"], str(user_id))
            self.assertEqual(userinfo["email"], user_email)
            self.assertIn(self.EDITORS_GROUP, userinfo["groups"])

            # === RP step 7: make an AUTHORIZATION decision from the claims ===
            # Granted: the user carries the required group claim.
            self.assertTrue(rp_authorize(userinfo, self.EDITORS_GROUP))
            # Denied: the user lacks a group the RP could require elsewhere.
            self.assertFalse(rp_authorize(userinfo, "admins"))
            # The same signal is available from the verified ID token too.
            self.assertTrue(rp_authorize(id_claims, self.EDITORS_GROUP))

            # === Negative e2e: a tampered ID token fails signature check =====
            header_b64, payload_b64, sig_b64 = id_token.split(".")
            # Flip the first signature char (stays valid base64url, wrong bytes).
            bad_first = "B" if sig_b64[0] != "B" else "A"
            tampered = ".".join([header_b64, payload_b64, bad_first + sig_b64[1:]])
            with self.assertRaises(jwt.InvalidSignatureError):
                jwt.decode(
                    tampered,
                    public_key,
                    algorithms=["RS256"],
                    audience=client_id,
                    issuer=issuer,
                )


if __name__ == "__main__":
    unittest.main()
