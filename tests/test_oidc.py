"""Tests for the OIDC identity-provider Phase 1: signing keys + discovery.

Covers txwtf.core.oidc (key management, JWKS, discovery document) and
txwtf.api.oidc (the anonymous ``.well-known`` discovery endpoints).

See docs/roadmap/OIDC_PROVIDER_DESIGN.md.
"""

import json
import os
import unittest
from contextlib import asynccontextmanager

import jwt
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import federation as fed
from txwtf.core import oidc
from txwtf.core.db import get_engine, get_session
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestOIDCProvider(unittest.IsolatedAsyncioTestCase):
    """DB-backed and HTTP tests for OIDC keys and discovery."""

    LOCAL_DOMAIN = "test.example"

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

    # ---- Core helpers ----

    async def test_signing_key_is_idempotent(self):
        """Calling the key getter twice yields the same kid (persisted, not
        regenerated)."""
        async with get_session(self._db_engine) as session:
            kid_1 = await oidc.oidc_kid(session)
            kid_2 = await oidc.oidc_kid(session)
        self.assertEqual(kid_1, kid_2)
        self.assertTrue(kid_1)

    async def test_public_jwk_shape(self):
        async with get_session(self._db_engine) as session:
            jwk = await oidc.oidc_public_jwk(session)
        self.assertEqual(jwk["kty"], "RSA")
        self.assertEqual(jwk["use"], "sig")
        self.assertEqual(jwk["alg"], "RS256")
        for field in ("kid", "n", "e"):
            self.assertTrue(jwk[field], f"{field} must be non-empty")

    async def test_issuer_uses_local_domain(self):
        async with get_session(self._db_engine) as session:
            issuer = await oidc.oidc_issuer(session)
        self.assertEqual(issuer, f"https://{self.LOCAL_DOMAIN}")

    # ---- HTTP discovery endpoints ----

    async def test_jwks_endpoint(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get("/.well-known/jwks.json")
                self.assertEqual(resp.status_code, 200, resp.text)
                data = resp.json()
                self.assertIn("keys", data)
                key = data["keys"][0]
                self.assertEqual(key["kty"], "RSA")
                self.assertEqual(key["use"], "sig")
                self.assertEqual(key["alg"], "RS256")
                self.assertTrue(key["n"])
                self.assertTrue(key["e"])
                self.assertTrue(key["kid"])
                # Never expose private material.
                self.assertNotIn("d", key)

    async def test_openid_configuration_endpoint(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get("/.well-known/openid-configuration")
                self.assertEqual(resp.status_code, 200, resp.text)
                data = resp.json()
                self.assertTrue(data["issuer"])
                self.assertEqual(data["issuer"], f"https://{self.LOCAL_DOMAIN}")
                self.assertTrue(
                    data["jwks_uri"].endswith("/.well-known/jwks.json"),
                    data["jwks_uri"],
                )
                self.assertEqual(
                    data["id_token_signing_alg_values_supported"], ["RS256"]
                )
                self.assertEqual(data["code_challenge_methods_supported"], ["S256"])
                self.assertEqual(data["response_types_supported"], ["code"])
                self.assertIn("openid", data["scopes_supported"])
                self.assertIn("offline_access", data["scopes_supported"])
                self.assertIn("refresh_token", data["grant_types_supported"])
                self.assertIn("none", data["token_endpoint_auth_methods_supported"])

    async def test_id_token_roundtrip_with_published_jwk(self):
        """Sign an ID-token-like JWT with the stored private key and verify it
        using a public key reconstructed from the published JWK. Proves the JWK
        (n/e) and kid are correct end to end."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get("/.well-known/jwks.json")
                self.assertEqual(resp.status_code, 200, resp.text)
                jwk = resp.json()["keys"][0]

            async with get_session(self._db_engine) as session:
                record = await oidc.get_active_signing_key(session)
                private_key = oidc.load_signing_key(record)
                kid = record.kid

            token = jwt.encode(
                {"sub": "42", "iss": f"https://{self.LOCAL_DOMAIN}"},
                private_key,
                algorithm="RS256",
                headers={"kid": kid},
            )

            # Header kid must match the published JWK's kid.
            header = jwt.get_unverified_header(token)
            self.assertEqual(header["kid"], jwk["kid"])

            public_key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
            decoded = jwt.decode(token, public_key, algorithms=["RS256"])
            self.assertEqual(decoded["sub"], "42")


if __name__ == "__main__":
    unittest.main()
