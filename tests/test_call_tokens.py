"""
Call tokens and the calls signing key (C1e of docs/roadmap/CALLS_AND_GUESTS.md).

The interop vector is shared with transfix/libcvc's CR1 tests, which verify the
same token on the relay's side (ARIADNE_CALLS.md §2.1). Ed25519 is
deterministic, so minting with these inputs must give this token byte for byte;
the test also pins the header's and the claims' order, so both repositories
agree on one encoding. The seeds are for tests only.

The rest covers the key: an Ed25519 ``calls`` row beside the RSA ``oidc`` ones
and never mixed with them, rotation that publishes a key before it signs, the
JWK Set at ``GET /calls/keys``, and ``txwtf call-keys`` / ``rotate-call-key``.
"""

import base64
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import jwt
from asgi_lifespan import LifespanManager
from click.testing import CliRunner
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from tests.utils import reset_test_database
from txwtf.api import create_app
from txwtf.api.ratelimit import resolve_tier
from txwtf.core import call_tokens, oidc
from txwtf.core import federation as fed
from txwtf.core.call_tokens import CallTokenError
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.model import OIDCSigningKey

# ---------------------------------------------------------------------------
# The interop vector (test-only seeds)
# ---------------------------------------------------------------------------

VECTOR_SEED = bytes.fromhex(
    "0102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f20"
)
VECTOR_KID = "calls-test-1"
VECTOR_X = "ebVWLo_mVPlAeLES6KmLp5AfhTrmlb7X4OORC60ElmQ"
# The public key of the device seed 0x21, 0x22, ... 0x40.
VECTOR_DK = "5_FioQvsVZr-oZXk3OhLaVaNXSywlj60RsBoXisX8vA"
VECTOR_HEADER = '{"alg":"EdDSA","kid":"calls-test-1","typ":"cvc-call+jwt"}'
VECTOR_CLAIMS = (
    '{"iss":"https://txwtf.test","aud":"wss://txwtf.test/relay",'
    '"call":"c4llT3stVector000000AA","sub":"42","name":"ada","guest":false,'
    '"dk":"5_FioQvsVZr-oZXk3OhLaVaNXSywlj60RsBoXisX8vA","max":8,'
    '"media":"video","iat":1765238400,"exp":1765238520,'
    '"jti":"AAECAwQFBgcICQoLDA0ODw"}'
)
VECTOR_TOKEN = (
    "eyJhbGciOiJFZERTQSIsImtpZCI6ImNhbGxzLXRlc3QtMSIsInR5cCI6ImN2Yy1jYWxsK2p3dCJ9"
    ".eyJpc3MiOiJodHRwczovL3R4d3RmLnRlc3QiLCJhdWQiOiJ3c3M6Ly90eHd0Zi50ZXN0L3JlbGF5"
    "IiwiY2FsbCI6ImM0bGxUM3N0VmVjdG9yMDAwMDAwQUEiLCJzdWIiOiI0MiIsIm5hbWUiOiJhZGEi"
    "LCJndWVzdCI6ZmFsc2UsImRrIjoiNV9GaW9RdnNWWnItb1pYazNPaExhVmFOWFN5d2xqNjBSc0Jv"
    "WGlzWDh2QSIsIm1heCI6OCwibWVkaWEiOiJ2aWRlbyIsImlhdCI6MTc2NTIzODQwMCwiZXhwIjox"
    "NzY1MjM4NTIwLCJqdGkiOiJBQUVDQXdRRkJnY0lDUW9MREEwT0R3In0"
    ".wOyJWmWZKFCBUMxya5DW1Ve_ZDQYgZEsN2vcRtK1HQvY2jZMR3pQUKYjmeEovY-Q_NU2SzDuSSTH"
    "RTHBV4OwDA"
)


def _b64url_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _vector_claims():
    return call_tokens.call_claims(
        issuer="https://txwtf.test",
        audience="wss://txwtf.test/relay",
        call_id="c4llT3stVector000000AA",
        subject="42",
        name="ada",
        guest=False,
        device_key=VECTOR_DK,
        max_members=8,
        media="video",
        issued_at=1765238400,
        jti=call_tokens._b64url(bytes(range(16))),
    )


def _verify_with_jwk(token, jwk):
    """Check a token's signature against an OKP JWK with the Ed25519
    primitive itself, not PyJWT, as a relay or another client would."""
    signing_input, _, signature = token.rpartition(".")
    public = Ed25519PublicKey.from_public_bytes(_b64url_decode(jwk["x"]))
    public.verify(_b64url_decode(signature), signing_input.encode("ascii"))


class TestInteropVector(unittest.TestCase):
    def test_minting_reproduces_the_vector_byte_for_byte(self):
        key = Ed25519PrivateKey.from_private_bytes(VECTOR_SEED)
        token = call_tokens.sign_call_token(key, VECTOR_KID, _vector_claims())
        self.assertEqual(token, VECTOR_TOKEN)

    def test_the_header_and_claims_order_is_pinned(self):
        header, claims, _ = VECTOR_TOKEN.split(".")
        self.assertEqual(_b64url_decode(header).decode(), VECTOR_HEADER)
        self.assertEqual(_b64url_decode(claims).decode(), VECTOR_CLAIMS)
        self.assertEqual(
            list(_vector_claims().keys()), list(json.loads(VECTOR_CLAIMS).keys())
        )

    def test_the_vector_verifies_against_its_jwk(self):
        key = Ed25519PrivateKey.from_private_bytes(VECTOR_SEED)
        jwk = call_tokens.call_jwk(key, VECTOR_KID)
        self.assertEqual(jwk["kty"], "OKP")
        self.assertEqual(jwk["crv"], "Ed25519")
        self.assertEqual(jwk["x"], VECTOR_X)
        _verify_with_jwk(VECTOR_TOKEN, jwk)
        # And as a JWT library would, taking the algorithm from the key.
        claims = jwt.decode(
            VECTOR_TOKEN,
            jwt.PyJWK(jwk).key,
            algorithms=["EdDSA"],
            audience="wss://txwtf.test/relay",
            issuer="https://txwtf.test",
            options={"verify_exp": False},
        )
        self.assertEqual(claims["dk"], VECTOR_DK)

    def test_the_device_key_is_the_device_seeds(self):
        from cryptography.hazmat.primitives.serialization import (
            Encoding,
            PublicFormat,
        )

        device = Ed25519PrivateKey.from_private_bytes(bytes(range(0x21, 0x41)))
        raw = device.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.assertEqual(call_tokens._b64url(raw), VECTOR_DK)


class TestClaims(unittest.TestCase):
    def _claims(self, **overrides):
        args = dict(
            issuer="https://txwtf.test",
            audience="wss://txwtf.test/relay",
            call_id="abc",
            subject="guest:g00",
            name="ada",
            guest=True,
            device_key=VECTOR_DK,
            max_members=8,
            media="audio",
            issued_at=1765238400,
        )
        args.update(overrides)
        return call_tokens.call_claims(**args)

    def test_defaults(self):
        claims = self._claims()
        self.assertEqual(claims["exp"] - claims["iat"], 120)
        self.assertEqual(len(_b64url_decode(claims["jti"])), 16)
        self.assertNotEqual(claims["jti"], self._claims()["jti"])
        self.assertIs(claims["guest"], True)

    def test_refusals(self):
        for bad in (
            {"call_id": "has space"},
            {"call_id": "x" * 65},
            {"device_key": "AAAA"},
            {"device_key": VECTOR_DK + "="},
            {"max_members": 9},
            {"max_members": 1},
            {"media": "screen"},
            {"lifetime": 301},
            {"audience": ""},
        ):
            with self.subTest(bad=bad), self.assertRaises(CallTokenError):
                self._claims(**bad)

    def test_a_long_name_is_cut_to_64_bytes_on_a_character(self):
        name = self._claims(name="é" * 40)["name"]
        self.assertLessEqual(len(name.encode("utf-8")), 64)
        self.assertEqual(name, "é" * 32)


def _engine():
    db_url = (
        os.environ.get("TXWTF_API_DB_URL")
        or os.environ.get("TXWTF_API_DATABASE_URL")
        or "sqlite+aiosqlite://"
    )
    return get_engine(db_url)


class TestCallsKey(unittest.IsolatedAsyncioTestCase):
    LOCAL_DOMAIN = "txwtf.test"

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()
        self._engine = _engine()
        async with get_session(self._engine) as session:
            await fed.set_local_domain(session, self.LOCAL_DOMAIN)

    async def asyncTearDown(self):
        await self._engine.dispose()
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()

    async def test_calls_and_oidc_keys_stay_apart(self):
        async with get_session(self._engine) as session:
            rsa = await oidc.get_active_signing_key(session)
            calls = await oidc.get_active_signing_key(session, oidc.PURPOSE_CALLS)
            self.assertEqual(rsa.purpose, "oidc")
            self.assertEqual(rsa.algorithm, "RS256")
            self.assertEqual(calls.purpose, "calls")
            self.assertEqual(calls.algorithm, "EdDSA")
            self.assertIsInstance(oidc.load_signing_key(calls), Ed25519PrivateKey)

            oidc_kids = {k["kid"] for k in (await oidc.oidc_jwks(session))["keys"]}
            call_kids = {
                k["kid"] for k in (await call_tokens.call_keys_jwks(session))["keys"]
            }
            self.assertEqual(oidc_kids, {rsa.kid})
            self.assertEqual(call_kids, {calls.kid})

            # Rotating one purpose leaves the other alone.
            await oidc.rotate_signing_key(session)
            again = await oidc.get_active_signing_key(session, oidc.PURPOSE_CALLS)
            self.assertEqual(again.kid, calls.kid)

    async def test_a_rotated_key_is_published_before_it_signs(self):
        async with get_session(self._engine) as session:
            first = await oidc.get_active_signing_key(session, oidc.PURPOSE_CALLS)
            second = await oidc.rotate_signing_key(
                session,
                purpose=oidc.PURPOSE_CALLS,
                lead_seconds=call_tokens.ROTATION_LEAD_SECONDS,
            )
            not_before = oidc._aware(second.not_before)
            self.assertGreater(
                not_before, datetime.now(timezone.utc) + timedelta(minutes=59)
            )
            kids = [
                k["kid"] for k in (await call_tokens.call_keys_jwks(session))["keys"]
            ]
            self.assertIn(first.kid, kids)
            self.assertIn(second.kid, kids)

            # No token is signed with a key before its not_before.
            minted = await call_tokens.mint_call_token(
                session,
                call_id="c1",
                subject="7",
                name="bo",
                guest=False,
                device_key=VECTOR_DK,
                media="audio",
                audience="wss://txwtf.test/relay",
                max_members=8,
            )
            self.assertEqual(minted["kid"], first.kid)
            self.assertEqual(
                jwt.get_unverified_header(minted["token"])["kid"], first.kid
            )
            old = await session.get(OIDCSigningKey, first.id)
            self.assertEqual(oidc._aware(old.retired_time), not_before)
            self.assertEqual(
                oidc._aware(old.expires_time),
                not_before + timedelta(seconds=oidc.KEY_RETIREMENT_GRACE_SECONDS),
            )

            # Once not_before passes, the new key signs.
            row = await session.get(OIDCSigningKey, second.id)
            row.not_before = datetime.now(timezone.utc) - timedelta(seconds=1)
            old.retired_time = row.not_before
            session.add(row)
            session.add(old)
            await session.commit()
            active = await oidc.get_active_signing_key(session, oidc.PURPOSE_CALLS)
            self.assertEqual(active.kid, second.kid)
            # The old key is still published in its grace window.
            kids = [
                k["kid"] for k in (await call_tokens.call_keys_jwks(session))["keys"]
            ]
            self.assertIn(first.kid, kids)

    async def test_two_rotations_in_one_lead_keep_the_first_takeover(self):
        async with get_session(self._engine) as session:
            first = await oidc.get_active_signing_key(session, oidc.PURPOSE_CALLS)
            second = await oidc.rotate_signing_key(
                session, purpose=oidc.PURPOSE_CALLS, lead_seconds=3600
            )
            third = await oidc.rotate_signing_key(
                session, purpose=oidc.PURPOSE_CALLS, lead_seconds=7200
            )
            # As stored: MySQL's DATETIME keeps whole seconds (it rounds), and
            # each pair is stored from the same value, so it rounds alike.
            first, second, third = [
                await session.get(OIDCSigningKey, key.id, populate_existing=True)
                for key in (first, second, third)
            ]
            self.assertEqual(
                oidc._aware(first.retired_time), oidc._aware(second.not_before)
            )
            self.assertEqual(
                oidc._aware(second.retired_time), oidc._aware(third.not_before)
            )
            active = await oidc.get_active_signing_key(session, oidc.PURPOSE_CALLS)
            self.assertEqual(active.kid, first.kid)

    async def test_mint_verifies_against_the_published_keys(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_session(self._engine) as session:
                minted = await call_tokens.mint_call_token(
                    session,
                    call_id="c4llT3st",
                    subject="guest:g0123",
                    name="guest-0123",
                    guest=True,
                    device_key=VECTOR_DK,
                    media="video",
                    audience="wss://txwtf.test/relay",
                    max_members=8,
                )
            async with AsyncClient(
                transport=ASGITransport(app=manager.app), base_url="http://localhost"
            ) as ac:
                resp = await ac.get("/calls/keys")
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers["content-type"], "application/jwk-set+json")
        keys = resp.json()["keys"]
        header = jwt.get_unverified_header(minted["token"])
        self.assertEqual(header["typ"], "cvc-call+jwt")
        self.assertEqual(header["alg"], "EdDSA")
        jwk = next(k for k in keys if k["kid"] == header["kid"])
        _verify_with_jwk(minted["token"], jwk)
        claims = jwt.decode(
            minted["token"],
            jwt.PyJWK(jwk).key,
            algorithms=["EdDSA"],
            audience="wss://txwtf.test/relay",
            issuer=f"https://{self.LOCAL_DOMAIN}",
        )
        self.assertEqual(claims["sub"], "guest:g0123")
        self.assertIs(claims["guest"], True)
        self.assertEqual(claims["exp"] - claims["iat"], 120)
        self.assertEqual(minted["expires"], claims["exp"])
        # Every published key is an Ed25519 OKP key, never an OIDC RSA one.
        self.assertTrue(all(k["kty"] == "OKP" for k in keys))

    def test_the_keys_route_is_on_the_read_tier(self):
        self.assertEqual(resolve_tier("GET", "/calls/keys"), "read")


class TestCallKeysCLI(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.db_path = os.path.join(self._dir.name, "calls.db")
        import asyncio

        async def init():
            engine = get_engine(f"sqlite+aiosqlite:///{self.db_path}")
            try:
                await init_db(engine)
            finally:
                await engine.dispose()

        asyncio.run(init())

    def _invoke(self, *args):
        from txwtf.__main__ import root

        return CliRunner().invoke(
            root, ["--log-file", os.devnull, *args, "--db-file", self.db_path]
        )

    def test_call_keys_prints_and_writes_the_set(self):
        out = self._invoke("call-keys")
        self.assertEqual(out.exit_code, 0, out.output)
        jwks = json.loads(out.output)
        self.assertEqual(len(jwks["keys"]), 1)
        self.assertEqual(jwks["keys"][0]["kty"], "OKP")

        path = os.path.join(self._dir.name, "call-keys.json")
        written = self._invoke("call-keys", "--output", path)
        self.assertEqual(written.exit_code, 0, written.output)
        with open(path) as fh:
            self.assertEqual(json.load(fh), jwks)

    def test_rotate_call_key_publishes_a_second_key(self):
        self.assertEqual(self._invoke("call-keys").exit_code, 0)
        rotated = self._invoke("rotate-call-key")
        self.assertEqual(rotated.exit_code, 0, rotated.output)
        self.assertIn("signs from:", rotated.output)
        jwks = json.loads(self._invoke("call-keys").output)
        self.assertEqual(len(jwks["keys"]), 2)


if __name__ == "__main__":
    unittest.main()
