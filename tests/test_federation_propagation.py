"""
Tests for the federation server-to-server protocol & propagation engine
(txwtf.core.propagation + the S2S endpoints in txwtf.api.federation).

See docs/roadmap/FEDERATION.md, Phase 6.

Run with NullPool to avoid SQLite pool flakiness:

    TXWTF_TEST_MODE=1 TXWTF_API_DB_URL=sqlite+aiosqlite:///./test_unit.db \\
    TXWTF_API_DATABASE_URL=sqlite+aiosqlite:///./test_unit.db \\
    TXWTF_DISABLE_BG_JOBS=1 pytest tests/test_federation_propagation.py
"""

from contextlib import asynccontextmanager
from decimal import Decimal
import json
import os
import unittest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from txwtf.api import create_app
from txwtf.core.db import get_engine, get_session
from txwtf.core import federation as fed
from txwtf.core import propagation as prop
from txwtf.core import trust
from txwtf.core.codes import ErrorCode
from txwtf.core.errors import FederationError
from txwtf.core.model import FederatedPeerStatus, FederationPeeringPolicy
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers=headers,
    ) as ac:
        yield ac


class PeerIdentity:
    """A test stand-in for a remote peer domain with its own signing key."""

    def __init__(self, domain: str):
        self.domain = domain
        self.private_key = Ed25519PrivateKey.generate()
        self.public_pem = fed._public_pem(self.private_key)
        self.key_id = fed.build_key_id(domain, self.public_pem)

    def base_url(self) -> str:
        return f"https://{self.domain}/federation"

    def sign_envelope(self, envelope: dict) -> dict:
        return fed.sign_envelope(envelope, self.private_key, self.key_id)

    def build_signed(
        self,
        *,
        object_id=None,
        obj_type="post",
        activity="Create",
        actor=None,
        payload=None,
        audience=None,
        ref=None,
        ttl=6,
        path=None,
    ) -> dict:
        if object_id is None:
            object_id = fed.make_object_id(self.domain, obj_type)
        env = fed.build_envelope(
            object_id=object_id,
            origin=self.domain,
            activity=activity,
            obj_type=obj_type,
            actor=actor or f"@bob@{self.domain}",
            audience=audience,
            payload=payload if payload is not None else {"content": "hi"},
            ref=ref,
            ttl=ttl,
        )
        if path is not None:
            env["path"] = path
        return self.sign_envelope(env)

    def request_headers(self, method: str, path: str, raw_body: bytes = b"") -> dict:
        body_digest = fed.body_sha256_hex(raw_body) if raw_body else ""
        return fed.sign_request(
            method, path, self.private_key, self.key_id, body_sha256=body_digest
        )


# ===========================================================================
# Pure-function tests (no DB)
# ===========================================================================


class TestPropagationPrimitives(unittest.TestCase):
    def _signed(self, **kw):
        peer = PeerIdentity("peer.example")
        return peer.build_signed(**kw)

    def test_validate_envelope_structure_ok(self):
        env = self._signed()
        prop.validate_envelope_structure(env)  # no raise

    def test_validate_envelope_missing_field(self):
        env = self._signed()
        del env["object_id"]
        with self.assertRaises(FederationError) as ctx:
            prop.validate_envelope_structure(env)
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationInvalidEnvelope)

    def test_validate_envelope_bad_ttl(self):
        env = self._signed()
        env["ttl"] = -1
        with self.assertRaises(FederationError):
            prop.validate_envelope_structure(env)

    def test_validate_envelope_digest_mismatch(self):
        peer = PeerIdentity("peer.example")
        env = peer.build_signed(payload={"content": "real"})
        env["payload"] = {"content": "swapped"}  # digest no longer matches
        with self.assertRaises(FederationError) as ctx:
            prop.validate_envelope_structure(env)
        self.assertEqual(ctx.exception.args[0], ErrorCode.FederationInvalidEnvelope)

    def test_validate_envelope_payload_too_large(self):
        peer = PeerIdentity("peer.example")
        big = "x" * (prop.MAX_PAYLOAD_BYTES + 10)
        env = peer.build_signed(payload={"content": big})
        with self.assertRaises(FederationError) as ctx:
            prop.validate_envelope_structure(env)
        self.assertEqual(
            ctx.exception.args[0], ErrorCode.FederationResourceLimitExceeded
        )

    def test_in_path_case_insensitive(self):
        env = {"path": ["TX.WTF", "peer.example"]}
        self.assertTrue(prop.in_path(env, "tx.wtf"))
        self.assertTrue(prop.in_path(env, "peer.example"))
        self.assertFalse(prop.in_path(env, "other.example"))

    def test_clamp_ttl(self):
        self.assertEqual(prop.clamp_ttl(-5), 0)
        self.assertEqual(prop.clamp_ttl(3), 3)
        self.assertEqual(prop.clamp_ttl(prop.MAX_TTL + 100), prop.MAX_TTL)

    def test_is_expired(self):
        self.assertTrue(prop.is_expired({"ttl": 0}))
        self.assertFalse(prop.is_expired({"ttl": 1}))

    def test_advance_envelope(self):
        env = {"path": ["peer.example"], "hops": 1, "ttl": 5, "signature": {"sig": "x"}}
        nxt = prop.advance_envelope(env, "tx.wtf")
        self.assertEqual(nxt["path"], ["peer.example", "tx.wtf"])
        self.assertEqual(nxt["hops"], 2)
        self.assertEqual(nxt["ttl"], 4)
        self.assertNotIn("signature", nxt)
        # Original is untouched.
        self.assertEqual(env["path"], ["peer.example"])

    def test_advance_envelope_no_duplicate_self(self):
        env = {"path": ["tx.wtf"], "hops": 0, "ttl": 6}
        nxt = prop.advance_envelope(env, "tx.wtf")
        self.assertEqual(nxt["path"], ["tx.wtf"])  # not appended twice

    def test_subscription_accepts(self):
        self.assertTrue(prop.subscription_accepts(None, "post"))
        self.assertTrue(prop.subscription_accepts("", "post"))
        self.assertTrue(prop.subscription_accepts("post,reply", "post"))
        self.assertTrue(prop.subscription_accepts("Post, Reply", "reply"))
        self.assertFalse(prop.subscription_accepts("reply,dm", "post"))

    def test_request_signature_roundtrip(self):
        priv = Ed25519PrivateKey.generate()
        pub = fed._public_pem(priv)
        headers = fed.sign_request("GET", "/federation/anti-entropy", priv, "d/keys/x")
        date = headers[fed.REQUEST_DATE_HEADER]
        sig = headers[fed.REQUEST_SIGNATURE_HEADER]
        self.assertTrue(
            fed.verify_request_sig("GET", "/federation/anti-entropy", date, sig, pub)
        )
        # Wrong path / method fails.
        self.assertFalse(fed.verify_request_sig("GET", "/other", date, sig, pub))
        self.assertFalse(
            fed.verify_request_sig("POST", "/federation/anti-entropy", date, sig, pub)
        )

    def test_request_signature_body_binding(self):
        priv = Ed25519PrivateKey.generate()
        pub = fed._public_pem(priv)
        body = b'{"object_ids":["a"]}'
        digest = fed.body_sha256_hex(body)
        headers = fed.sign_request(
            "POST", "/federation/offer", priv, "d/keys/x", body_sha256=digest
        )
        date = headers[fed.REQUEST_DATE_HEADER]
        sig = headers[fed.REQUEST_SIGNATURE_HEADER]
        self.assertTrue(
            fed.verify_request_sig("POST", "/federation/offer", date, sig, pub, digest)
        )
        # A tampered body (different digest) fails verification.
        other = fed.body_sha256_hex(b'{"object_ids":["b"]}')
        self.assertFalse(
            fed.verify_request_sig("POST", "/federation/offer", date, sig, pub, other)
        )

    def test_signer_domain_from_key_id(self):
        self.assertEqual(
            fed.signer_domain_from_key_id("Peer.Example/keys/abc"), "peer.example"
        )
        with self.assertRaises(FederationError):
            fed.signer_domain_from_key_id("nope")


# ===========================================================================
# DB-backed pipeline tests
# ===========================================================================


class _FederationDBTest(unittest.IsolatedAsyncioTestCase):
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
            await fed.set_federation_enabled(session, True)

    async def asyncTearDown(self):
        if getattr(self, "_db_engine", None) is not None:
            await self._db_engine.dispose()

    async def _register_peer(
        self,
        peer: PeerIdentity,
        *,
        base_trust=Decimal("0.8"),
        status=FederatedPeerStatus.ACTIVE,
        peering_policy=FederationPeeringPolicy.PUSH_PULL,
    ):
        async with get_session(self._db_engine) as session:
            await fed.add_peer(
                session,
                peer.domain,
                base_trust=base_trust,
                status=status,
                peering_policy=peering_policy,
                federation_base_url=peer.base_url(),
                public_key=peer.public_pem,
                public_key_id=peer.key_id,
            )


class TestInboundPipeline(_FederationDBTest):
    async def test_accept_then_dedup(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        env = peer.build_signed()
        async with get_session(self._db_engine) as session:
            r1 = await prop.process_inbound(
                session, env, local_domain=self.LOCAL_DOMAIN
            )
            self.assertEqual(r1["status"], "accepted")
            self.assertTrue(await prop.seen_object(session, env["object_id"]))
            r2 = await prop.process_inbound(
                session, env, local_domain=self.LOCAL_DOMAIN
            )
            self.assertEqual(r2["status"], "duplicate")

    async def test_loop_detected(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        env = peer.build_signed(path=["peer.example", self.LOCAL_DOMAIN])
        async with get_session(self._db_engine) as session:
            result = await prop.process_inbound(
                session, env, local_domain=self.LOCAL_DOMAIN
            )
            self.assertEqual(result["status"], "loop")
            self.assertFalse(await prop.seen_object(session, env["object_id"]))

    async def test_unknown_peer_rejected(self):
        stranger = PeerIdentity("stranger.example")  # not registered
        env = stranger.build_signed()
        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await prop.process_inbound(session, env, local_domain=self.LOCAL_DOMAIN)
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationPeerNotFound)

    async def test_blocked_peer_rejected(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, status=FederatedPeerStatus.BLOCKED)
        env = peer.build_signed()
        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await prop.process_inbound(session, env, local_domain=self.LOCAL_DOMAIN)
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationPeerBlocked)

    async def test_untrusted_peer_rejected(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=Decimal("0.1"))  # below floor
        env = peer.build_signed()
        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await prop.process_inbound(session, env, local_domain=self.LOCAL_DOMAIN)
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationUntrustedPeer)

    async def test_bad_signature_rejected_and_demotes_trust(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        env = peer.build_signed(payload={"content": "real"})
        env["payload"] = {"content": "tampered"}  # invalidates signature
        # Restore a matching digest so structure validation passes and the
        # failure is attributed to the signature, not the digest check.
        env["digest"] = fed.content_digest(env["payload"])
        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await prop.process_inbound(session, env, local_domain=self.LOCAL_DOMAIN)
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationInvalidSignature
            )
            refetched = await fed.get_peer(session, peer.domain)
            self.assertEqual(refetched.signature_failures, 1)


class TestRelaySelection(_FederationDBTest):
    async def _make_subscribed_peer(
        self,
        domain,
        categories="post",
        base_trust=Decimal("0.8"),
        peering_policy=FederationPeeringPolicy.PUSH_PULL,
    ):
        peer = PeerIdentity(domain)
        await self._register_peer(
            peer, base_trust=base_trust, peering_policy=peering_policy
        )
        async with get_session(self._db_engine) as session:
            await prop.upsert_subscription(session, domain, categories)
        return peer

    async def test_subscribed_peer_selected(self):
        await self._make_subscribed_peer("a.example", categories="post")
        env = {"type": "post", "ttl": 6, "path": [self.LOCAL_DOMAIN]}
        async with get_session(self._db_engine) as session:
            targets = await prop.select_relay_targets(session, env, self.LOCAL_DOMAIN)
            self.assertEqual([p.domain for p in targets], ["a.example"])

    async def test_unsubscribed_peer_excluded(self):
        # Registered + active but never subscribed → no open relay.
        peer = PeerIdentity("a.example")
        await self._register_peer(peer)
        env = {"type": "post", "ttl": 6, "path": [self.LOCAL_DOMAIN]}
        async with get_session(self._db_engine) as session:
            targets = await prop.select_relay_targets(session, env, self.LOCAL_DOMAIN)
            self.assertEqual(targets, [])

    async def test_category_filter_excludes(self):
        await self._make_subscribed_peer("a.example", categories="reply,dm")
        env = {"type": "post", "ttl": 6, "path": [self.LOCAL_DOMAIN]}
        async with get_session(self._db_engine) as session:
            targets = await prop.select_relay_targets(session, env, self.LOCAL_DOMAIN)
            self.assertEqual(targets, [])

    async def test_peer_in_path_excluded(self):
        await self._make_subscribed_peer("a.example", categories="post")
        env = {"type": "post", "ttl": 6, "path": [self.LOCAL_DOMAIN, "a.example"]}
        async with get_session(self._db_engine) as session:
            targets = await prop.select_relay_targets(session, env, self.LOCAL_DOMAIN)
            self.assertEqual(targets, [])

    async def test_low_trust_excluded(self):
        await self._make_subscribed_peer(
            "a.example", categories="post", base_trust=Decimal("0.1")
        )
        env = {"type": "post", "ttl": 6, "path": [self.LOCAL_DOMAIN]}
        async with get_session(self._db_engine) as session:
            targets = await prop.select_relay_targets(session, env, self.LOCAL_DOMAIN)
            self.assertEqual(targets, [])

    async def test_pull_only_excluded(self):
        await self._make_subscribed_peer(
            "a.example",
            categories="post",
            peering_policy=FederationPeeringPolicy.PULL_ONLY,
        )
        env = {"type": "post", "ttl": 6, "path": [self.LOCAL_DOMAIN]}
        async with get_session(self._db_engine) as session:
            targets = await prop.select_relay_targets(session, env, self.LOCAL_DOMAIN)
            self.assertEqual(targets, [])

    async def test_expired_ttl_no_targets(self):
        await self._make_subscribed_peer("a.example", categories="post")
        env = {"type": "post", "ttl": 0, "path": [self.LOCAL_DOMAIN]}
        async with get_session(self._db_engine) as session:
            targets = await prop.select_relay_targets(session, env, self.LOCAL_DOMAIN)
            self.assertEqual(targets, [])


class TestOutboundPropagation(_FederationDBTest):
    async def test_build_local_object_is_signed_and_stored(self):
        async with get_session(self._db_engine) as session:
            signed, obj = await prop.build_local_object(
                session,
                activity="Create",
                obj_type="post",
                actor=f"@me@{self.LOCAL_DOMAIN}",
                payload={"content": "hello world"},
            )
            self.assertTrue(obj.is_local)
            self.assertEqual(obj.origin_domain, self.LOCAL_DOMAIN)
            self.assertIn("signature", signed)
            pub = await fed.get_public_key_pem(session)
            self.assertTrue(fed.verify_envelope(signed, pub))
            self.assertTrue(await prop.seen_object(session, signed["object_id"]))

    async def test_propagate_relays_resigned_envelope(self):
        peer = PeerIdentity("a.example")
        await self._register_peer(peer)
        async with get_session(self._db_engine) as session:
            await prop.upsert_subscription(session, peer.domain, "post")

        calls = []

        async def fake_deliver(target_url, envelope, p):
            calls.append((target_url, envelope, p.domain))
            return {"ok": True, "status_code": 200, "target": target_url}

        async with get_session(self._db_engine) as session:
            signed, _ = await prop.build_local_object(
                session,
                activity="Create",
                obj_type="post",
                payload={"content": "broadcast"},
            )
            results = await prop.propagate(session, signed, deliver=fake_deliver)

        self.assertEqual(len(calls), 1)
        target_url, relayed, domain = calls[0]
        self.assertEqual(domain, "a.example")
        self.assertTrue(target_url.endswith("/inbox"))
        # The relayed envelope carries our domain in the path and one less ttl.
        self.assertIn(self.LOCAL_DOMAIN, relayed["path"])
        self.assertEqual(relayed["ttl"], signed["ttl"] - 1)
        self.assertEqual(results[0]["ok"], True)

    async def test_propagate_no_subscribers_is_noop(self):
        peer = PeerIdentity("a.example")
        await self._register_peer(peer)  # active but no subscription
        delivered = []

        async def fake_deliver(target_url, envelope, p):
            delivered.append(p.domain)
            return {"ok": True}

        async with get_session(self._db_engine) as session:
            signed, _ = await prop.build_local_object(
                session, activity="Create", obj_type="post"
            )
            results = await prop.propagate(session, signed, deliver=fake_deliver)
        self.assertEqual(results, [])
        self.assertEqual(delivered, [])


class TestPropagationQueries(_FederationDBTest):
    async def test_list_objects_since_and_thread_replies(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        root = peer.build_signed(obj_type="post")
        reply = peer.build_signed(
            obj_type="reply", ref=root["object_id"], payload={"content": "re"}
        )
        async with get_session(self._db_engine) as session:
            await prop.process_inbound(session, root, local_domain=self.LOCAL_DOMAIN)
            await prop.process_inbound(session, reply, local_domain=self.LOCAL_DOMAIN)
            objs = await prop.list_objects_since(session, None)
            ids = {o.object_id for o in objs}
            self.assertIn(root["object_id"], ids)
            self.assertIn(reply["object_id"], ids)
            replies = await prop.list_thread_replies(session, root["object_id"])
            self.assertEqual([r.object_id for r in replies], [reply["object_id"]])

    async def test_subscription_upsert(self):
        async with get_session(self._db_engine) as session:
            s1 = await prop.upsert_subscription(session, "a.example", "post")
            self.assertEqual(s1.categories, "post")
            self.assertTrue(s1.active)
            s2 = await prop.upsert_subscription(
                session, "a.example", "post,reply", active=False
            )
            self.assertEqual(s2.categories, "post,reply")
            self.assertFalse(s2.active)
            # Same row was updated (unique by peer_domain).
            found = await prop.get_subscription(session, "a.example")
            self.assertEqual(found.id, s1.id)


# ===========================================================================
# Server-to-server endpoint tests
# ===========================================================================


class TestS2SEndpoints(_FederationDBTest):
    async def test_inbox_accepts_signed_push(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        env = peer.build_signed(payload={"content": "federated hello"})
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.post("/federation/inbox", json=env)
                self.assertEqual(resp.status_code, 200, resp.text)
                data = resp.json()
                self.assertEqual(data["status"], "accepted")
                self.assertEqual(data["object_id"], env["object_id"])
                # Duplicate is a no-op.
                dup = await ac.post("/federation/inbox", json=env)
                self.assertEqual(dup.json()["status"], "duplicate")

    async def test_inbox_rejects_unknown_peer(self):
        stranger = PeerIdentity("stranger.example")
        env = stranger.build_signed()
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.post("/federation/inbox", json=env)
                self.assertEqual(resp.status_code, 404, resp.text)

    async def test_inbox_rejects_tampered_signature(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        env = peer.build_signed(payload={"content": "real"})
        env["payload"] = {"content": "tampered"}
        env["digest"] = fed.content_digest(env["payload"])
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.post("/federation/inbox", json=env)
                self.assertEqual(resp.status_code, 401, resp.text)

    async def test_inbox_disabled_returns_403(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        async with get_session(self._db_engine) as session:
            await fed.set_federation_enabled(session, False)
        env = peer.build_signed()
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.post("/federation/inbox", json=env)
                self.assertEqual(resp.status_code, 403, resp.text)

    async def test_offer_returns_unknown_object_ids(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        async with get_session(self._db_engine) as session:
            have, _ = await prop.build_local_object(
                session, activity="Create", obj_type="post"
            )
        have_id = have["object_id"]
        want_id = "peer.example/post/not-seen-yet"
        body = {"object_ids": [have_id, want_id]}
        raw = json.dumps(body).encode("utf-8")
        headers = peer.request_headers("POST", "/federation/offer", raw)
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.post("/federation/offer", content=raw, headers=headers)
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["sendme"], [want_id])

    async def test_offer_requires_signature(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.post("/federation/offer", json={"object_ids": []})
                self.assertEqual(resp.status_code, 401, resp.text)

    async def test_subscribe_stores_subscription(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        body = {"categories": "post,reply"}
        raw = json.dumps(body).encode("utf-8")
        headers = peer.request_headers("POST", "/federation/subscribe", raw)
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.post(
                    "/federation/subscribe", content=raw, headers=headers
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["categories"], "post,reply")
        async with get_session(self._db_engine) as session:
            sub = await prop.get_subscription(session, peer.domain)
            self.assertIsNotNone(sub)
            self.assertEqual(sub.categories, "post,reply")

    async def test_object_pull_roundtrip(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        async with get_session(self._db_engine) as session:
            signed, _ = await prop.build_local_object(
                session, activity="Create", obj_type="post"
            )
        object_id = signed["object_id"]
        path = f"/federation/object/{object_id}"
        headers = peer.request_headers("GET", path)
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get(path, headers=headers)
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["object_id"], object_id)
                # Unknown object → 404.
                missing_path = "/federation/object/test.example/post/nope"
                missing_headers = peer.request_headers("GET", missing_path)
                miss = await ac.get(missing_path, headers=missing_headers)
                self.assertEqual(miss.status_code, 404)

    async def test_object_pull_requires_signature(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        async with get_session(self._db_engine) as session:
            signed, _ = await prop.build_local_object(
                session, activity="Create", obj_type="post"
            )
        path = f"/federation/object/{signed['object_id']}"
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get(path)  # no signature headers
                self.assertEqual(resp.status_code, 401, resp.text)

    async def test_thread_pull(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        async with get_session(self._db_engine) as session:
            root, _ = await prop.build_local_object(
                session, activity="Create", obj_type="post"
            )
            await prop.build_local_object(
                session,
                activity="Create",
                obj_type="reply",
                ref=root["object_id"],
                payload={"content": "a reply"},
            )
        path = f"/federation/thread/{root['object_id']}"
        headers = peer.request_headers("GET", path)
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get(path, headers=headers)
                self.assertEqual(resp.status_code, 200, resp.text)
                data = resp.json()
                self.assertEqual(data["root"]["object_id"], root["object_id"])
                self.assertEqual(len(data["replies"]), 1)

    async def test_anti_entropy_lists_objects(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer)
        async with get_session(self._db_engine) as session:
            a, _ = await prop.build_local_object(
                session, activity="Create", obj_type="post"
            )
            b, _ = await prop.build_local_object(
                session, activity="Create", obj_type="post"
            )
        path = "/federation/anti-entropy"
        headers = peer.request_headers("GET", path)
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get(path, headers=headers)
                self.assertEqual(resp.status_code, 200, resp.text)
                ids = resp.json()["object_ids"]
                self.assertIn(a["object_id"], ids)
                self.assertIn(b["object_id"], ids)


if __name__ == "__main__":
    unittest.main()
