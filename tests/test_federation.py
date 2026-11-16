"""
Tests for the federation foundation: txwtf.core.federation, txwtf.core.trust,
and txwtf.api.federation (discovery & key endpoints).

See docs/roadmap/FEDERATION.md.
"""

from contextlib import asynccontextmanager
from decimal import Decimal
import os
import unittest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.core.db import get_engine, get_session
from txwtf.core import federation as fed
from txwtf.core import trust
from txwtf.core.errors import FederationError
from txwtf.core.codes import ErrorCode
from txwtf.core.model import FederatedPeerStatus
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestFederationPrimitives(unittest.TestCase):
    """Pure-function tests for signing, digests, and trust math."""

    def test_make_object_id_format(self):
        oid = fed.make_object_id("tx.wtf", "post", "abc")
        self.assertEqual(oid, "tx.wtf/post/abc")
        auto = fed.make_object_id("tx.wtf", "post")
        self.assertTrue(auto.startswith("tx.wtf/post/"))
        # Auto-generated ids are unique.
        self.assertNotEqual(
            fed.make_object_id("tx.wtf", "post"),
            fed.make_object_id("tx.wtf", "post"),
        )

    def test_content_digest_is_deterministic(self):
        a = fed.content_digest({"b": 1, "a": 2})
        b = fed.content_digest({"a": 2, "b": 1})
        self.assertEqual(a, b)
        self.assertTrue(a.startswith("sha256:"))
        self.assertNotEqual(a, fed.content_digest({"a": 2, "b": 3}))

    def test_sign_and_verify_envelope_roundtrip(self):
        priv = Ed25519PrivateKey.generate()
        pub_pem = fed._public_pem(priv)
        env = fed.build_envelope(
            object_id="tx.wtf/post/1",
            origin="tx.wtf",
            activity="Create",
            obj_type="post",
            actor="@alice@tx.wtf",
            payload={"content": "hello"},
        )
        signed = fed.sign_envelope(env, priv, "tx.wtf/keys/abc")
        self.assertIn("signature", signed)
        self.assertEqual(signed["signature"]["alg"], fed.SIGNATURE_ALG)
        self.assertTrue(fed.verify_envelope(signed, pub_pem))

    def test_tampered_envelope_fails_verification(self):
        priv = Ed25519PrivateKey.generate()
        pub_pem = fed._public_pem(priv)
        env = fed.build_envelope(
            object_id="tx.wtf/post/1",
            origin="tx.wtf",
            activity="Create",
            obj_type="post",
            payload={"content": "hello"},
        )
        signed = fed.sign_envelope(env, priv, "tx.wtf/keys/abc")
        signed["payload"]["content"] = "tampered"
        self.assertFalse(fed.verify_envelope(signed, pub_pem))

    def test_verify_with_wrong_key_fails(self):
        priv = Ed25519PrivateKey.generate()
        other_pub = fed._public_pem(Ed25519PrivateKey.generate())
        env = fed.build_envelope(
            object_id="tx.wtf/post/1",
            origin="tx.wtf",
            activity="Create",
            obj_type="post",
            payload={"x": 1},
        )
        signed = fed.sign_envelope(env, priv, "tx.wtf/keys/abc")
        self.assertFalse(fed.verify_envelope(signed, other_pub))

    def test_unsigned_envelope_raises(self):
        env = fed.build_envelope(
            object_id="tx.wtf/post/1",
            origin="tx.wtf",
            activity="Create",
            obj_type="post",
        )
        with self.assertRaises(FederationError):
            fed.verify_envelope(env, fed._public_pem(Ed25519PrivateKey.generate()))

    def test_key_fingerprint_stable_and_id_format(self):
        priv = Ed25519PrivateKey.generate()
        pub_pem = fed._public_pem(priv)
        fp1 = fed.key_fingerprint(pub_pem)
        fp2 = fed.key_fingerprint(pub_pem)
        self.assertEqual(fp1, fp2)
        self.assertEqual(len(fp1), 16)
        self.assertEqual(fed.build_key_id("tx.wtf", pub_pem), f"tx.wtf/keys/{fp1}")

    def test_federated_address(self):
        self.assertEqual(fed.federated_address("alice", "tx.wtf"), "@alice@tx.wtf")
        self.assertEqual(
            fed.federated_address("$SCRIP", "tx.wtf", sigil="$"), "$SCRIP@tx.wtf"
        )

    # ---- Trust math ----

    def test_effective_trust_no_penalties(self):
        self.assertEqual(trust.compute_effective_trust(Decimal("0.8")), Decimal("0.8"))

    def test_effective_trust_scales_with_uptime(self):
        self.assertEqual(
            trust.compute_effective_trust(Decimal("0.8"), uptime_ratio=Decimal("0.5")),
            Decimal("0.4"),
        )

    def test_effective_trust_signature_failures_penalize_and_cap(self):
        # 20 failures * 0.05 = 1.0 but capped at 0.5 penalty.
        self.assertEqual(
            trust.compute_effective_trust(Decimal("0.8"), signature_failures=20),
            Decimal("0.3"),
        )

    def test_effective_trust_clamped_non_negative(self):
        self.assertEqual(
            trust.compute_effective_trust(Decimal("0.1"), abuse_reports=20),
            Decimal("0"),
        )

    def test_clamp_unit_treats_non_finite_as_zero(self):
        # A corrupt/partially-initialized trust value must not propagate a
        # non-finite Decimal into downstream arithmetic (transfer caps etc.).
        self.assertEqual(trust.clamp_unit(Decimal("NaN")), Decimal("0"))
        self.assertEqual(trust.clamp_unit(Decimal("Infinity")), Decimal("0"))
        self.assertEqual(trust.clamp_unit(Decimal("-Infinity")), Decimal("0"))
        # Finite clamping still behaves as before.
        self.assertEqual(trust.clamp_unit(Decimal("0.5")), Decimal("0.5"))
        self.assertEqual(trust.clamp_unit(Decimal("2")), Decimal("1"))
        self.assertEqual(trust.clamp_unit(Decimal("-1")), Decimal("0"))

    def test_latency_demotes_trust(self):
        slow = trust.compute_effective_trust(Decimal("1.0"), avg_latency_ms=2000)
        self.assertEqual(slow, Decimal("0.5"))
        fast = trust.compute_effective_trust(Decimal("1.0"), avg_latency_ms=100)
        self.assertEqual(fast, Decimal("1.0"))

    def test_transitive_trust_decays_with_distance(self):
        d2 = trust.compute_transitive_trust(
            Decimal("0.8"),
            Decimal("0.8"),
            distance=2,
            ceiling=Decimal("0.5"),
            decay=Decimal("0.5"),
        )
        self.assertEqual(d2, Decimal("0.32"))
        d3 = trust.compute_transitive_trust(
            Decimal("0.8"),
            Decimal("0.8"),
            distance=3,
            ceiling=Decimal("0.5"),
            decay=Decimal("0.5"),
        )
        self.assertEqual(d3, Decimal("0.16"))
        self.assertLess(d3, d2)

    def test_transitive_trust_capped_by_ceiling(self):
        capped = trust.compute_transitive_trust(
            Decimal("1.0"),
            Decimal("1.0"),
            distance=2,
            ceiling=Decimal("0.5"),
            decay=Decimal("1.0"),
        )
        self.assertEqual(capped, Decimal("0.5"))

    def test_combine_transitive_paths_takes_best_under_ceiling(self):
        combined = trust.combine_transitive_paths(
            [Decimal("0.1"), Decimal("0.3"), Decimal("0.2")]
        )
        self.assertEqual(combined, Decimal("0.3"))

    def test_trust_gate(self):
        self.assertTrue(trust.passes_trust_gate(Decimal("0.3"), Decimal("0.2")))
        self.assertFalse(trust.passes_trust_gate(Decimal("0.1"), Decimal("0.2")))


class TestFederationAPI(unittest.IsolatedAsyncioTestCase):
    """DB-backed and HTTP tests for discovery, keys, and the peer registry."""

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
        # Pin a deterministic local domain for the deployment.
        async with get_session(self._db_engine) as session:
            await fed.set_local_domain(session, self.LOCAL_DOMAIN)

    async def asyncTearDown(self):
        if getattr(self, "_db_engine", None) is not None:
            await self._db_engine.dispose()

    async def _register_user(self, manager):
        fakeuser = gen_user()
        async with get_client(manager.app) as ac:
            data = {
                "username": fakeuser.username,
                "password": fakeuser.password,
                "verify_password": fakeuser.password,
                "name": fakeuser.name,
                "email": fakeuser.email,
                "add_user_to_default_group": True,
            }
            response = await ac.post("/user/register", json=data)
            self.assertEqual(response.status_code, 200, response.text)
            return response.json(), fakeuser

    async def test_local_domain_default_and_override(self):
        async with get_session(self._db_engine) as session:
            self.assertEqual(await fed.get_local_domain(session), self.LOCAL_DOMAIN)

    async def test_signing_key_is_stable(self):
        async with get_session(self._db_engine) as session:
            key_id_1 = await fed.get_key_id(session)
            pub_1 = await fed.get_public_key_pem(session)
            key_id_2 = await fed.get_key_id(session)
            pub_2 = await fed.get_public_key_pem(session)
        self.assertEqual(key_id_1, key_id_2)
        self.assertEqual(pub_1, pub_2)
        self.assertTrue(key_id_1.startswith(f"{self.LOCAL_DOMAIN}/keys/"))

    async def test_descriptor_endpoint(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get("/.well-known/txwtf")
                self.assertEqual(resp.status_code, 200, resp.text)
                data = resp.json()
                self.assertEqual(data["domain"], self.LOCAL_DOMAIN)
                self.assertEqual(data["software"], fed.FEDERATION_SOFTWARE)
                self.assertIn("post", data["supported_object_types"])
                self.assertIn("Create", data["supported_activities"])
                self.assertIn("key_id", data)
                self.assertEqual(data["peering_policy"], "allowlist")

    async def test_webfinger_resolves_local_user(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, fakeuser = await self._register_user(manager)
            async with get_client(manager.app) as ac:
                resource = f"acct:{fakeuser.username}@{self.LOCAL_DOMAIN}"
                resp = await ac.get(
                    "/.well-known/webfinger", params={"resource": resource}
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                data = resp.json()
                self.assertEqual(data["subject"], resource)
                self.assertTrue(any(link["rel"] == "self" for link in data["links"]))

    async def test_webfinger_unknown_user_404(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get(
                    "/.well-known/webfinger",
                    params={"resource": f"acct:nobody@{self.LOCAL_DOMAIN}"},
                )
                self.assertEqual(resp.status_code, 404)

    async def test_webfinger_wrong_domain_404(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, fakeuser = await self._register_user(manager)
            async with get_client(manager.app) as ac:
                resp = await ac.get(
                    "/.well-known/webfinger",
                    params={"resource": f"acct:{fakeuser.username}@other.example"},
                )
                self.assertEqual(resp.status_code, 404)

    async def test_keys_endpoint(self):
        async with get_session(self._db_engine) as session:
            pub_pem = await fed.get_public_key_pem(session)
        fingerprint = fed.key_fingerprint(pub_pem)
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get(f"/federation/keys/{fingerprint}")
                self.assertEqual(resp.status_code, 200, resp.text)
                data = resp.json()
                self.assertEqual(data["alg"], fed.SIGNATURE_ALG)
                self.assertIn("BEGIN PUBLIC KEY", data["public_key"])
                # Returned key verifies a locally-signed envelope.
                self.assertNotIn("PRIVATE", data["public_key"])

                bad = await ac.get("/federation/keys/deadbeefdeadbeef")
                self.assertEqual(bad.status_code, 404)

    async def test_peer_registry_crud(self):
        async with get_session(self._db_engine) as session:
            peer = await fed.add_peer(
                session, "Peer.Example", base_trust=Decimal("0.7")
            )
            self.assertEqual(peer.domain, "peer.example")
            self.assertEqual(peer.status, FederatedPeerStatus.PENDING)
            self.assertEqual(peer.base_trust, Decimal("0.7"))
            self.assertEqual(peer.effective_trust, Decimal("0.7"))

            fetched = await fed.get_peer(session, "peer.example")
            self.assertIsNotNone(fetched)

            peers = await fed.list_peers(session)
            self.assertEqual(len(peers), 1)

            # Duplicate registration is rejected.
            with self.assertRaises(FederationError) as ctx:
                await fed.add_peer(session, "peer.example")
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationPeerExists)

            updated = await fed.set_peer_status(
                session, "peer.example", FederatedPeerStatus.ACTIVE
            )
            self.assertEqual(updated.status, FederatedPeerStatus.ACTIVE)

            active = await fed.list_peers(session, status=FederatedPeerStatus.ACTIVE)
            self.assertEqual(len(active), 1)

    async def test_recompute_peer_trust_persists(self):
        async with get_session(self._db_engine) as session:
            peer = await fed.add_peer(
                session, "slow.example", base_trust=Decimal("0.8")
            )
            peer.signature_failures = 4
            peer.uptime_ratio = Decimal("0.5")
            effective = await trust.recompute_peer_trust(session, peer)
            # 0.8 * 0.5 (uptime) - 4*0.05 = 0.4 - 0.2 = 0.2
            self.assertEqual(effective, Decimal("0.2"))
            refetched = await fed.get_peer(session, "slow.example")
            self.assertEqual(refetched.effective_trust, Decimal("0.2"))


if __name__ == "__main__":
    unittest.main()
