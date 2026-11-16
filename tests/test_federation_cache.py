"""
Tests for the federation lazy-caching layer (txwtf.core.fed_cache).

See docs/roadmap/FEDERATION.md, Phase 7.

Run CI-style with a file-backed SQLite URL:

    TXWTF_TEST_MODE=1 TXWTF_API_DB_URL=sqlite+aiosqlite:///./test_unit.db \\
    TXWTF_API_DATABASE_URL=sqlite+aiosqlite:///./test_unit.db \\
    TXWTF_DISABLE_BG_JOBS=1 pytest tests/test_federation_cache.py
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest

from txwtf.core import federation as fed
from txwtf.core import fed_cache
from txwtf.core import propagation as prop
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_session
from txwtf.core.errors import FederationError
from txwtf.core.model import (
    FederatedObject,
    FederatedPeerStatus,
    FederationPeeringPolicy,
)

# Reuse the propagation test harness (PeerIdentity + DB base + register helper).
from tests.test_federation_propagation import PeerIdentity, _FederationDBTest


def _utcnow():
    return datetime.now(timezone.utc)


# ===========================================================================
# Pure-function tests (no DB)
# ===========================================================================


class TestCachePolicyPrimitives(unittest.TestCase):
    def test_ttl_scales_with_trust(self):
        low = fed_cache.cache_ttl_seconds(Decimal("0"))
        mid = fed_cache.cache_ttl_seconds(Decimal("0.5"))
        high = fed_cache.cache_ttl_seconds(Decimal("1"))
        self.assertEqual(low, fed_cache.CACHE_TTL_SECONDS)
        self.assertGreater(mid, low)
        self.assertGreater(high, mid)
        # Full trust => base * (1 + bonus).
        expected_high = int(
            Decimal(fed_cache.CACHE_TTL_SECONDS)
            * (Decimal("1") + fed_cache.CACHE_TTL_TRUST_BONUS)
        )
        self.assertEqual(high, expected_high)

    def test_ttl_clamps_out_of_range_trust(self):
        # Negative / >1 trust are clamped into [0, 1].
        self.assertEqual(
            fed_cache.cache_ttl_seconds(Decimal("-5")),
            fed_cache.cache_ttl_seconds(Decimal("0")),
        )
        self.assertEqual(
            fed_cache.cache_ttl_seconds(Decimal("9")),
            fed_cache.cache_ttl_seconds(Decimal("1")),
        )

    def test_expiry_and_freshness(self):
        now = _utcnow()
        obj = FederatedObject(
            object_id="peer.example/post/abc",
            origin_domain="peer.example",
            obj_type="post",
            activity="Create",
            is_local=False,
            cache_expires_at=now + timedelta(seconds=100),
        )
        self.assertFalse(fed_cache.is_expired(obj, now))
        self.assertTrue(fed_cache.is_fresh(obj, now))
        later = now + timedelta(seconds=200)
        self.assertTrue(fed_cache.is_expired(obj, later))
        self.assertFalse(fed_cache.is_fresh(obj, later))

    def test_local_object_never_expires(self):
        now = _utcnow()
        obj = FederatedObject(
            object_id="test.example/post/local",
            origin_domain="test.example",
            obj_type="post",
            activity="Create",
            is_local=True,
            cache_expires_at=now - timedelta(days=999),
        )
        self.assertFalse(fed_cache.is_expired(obj, now))
        self.assertTrue(fed_cache.is_fresh(obj, now))

    def test_deleted_object_not_fresh(self):
        now = _utcnow()
        obj = FederatedObject(
            object_id="peer.example/post/d",
            origin_domain="peer.example",
            obj_type="post",
            activity="Create",
            is_local=False,
            is_deleted=True,
            cache_expires_at=now + timedelta(seconds=100),
        )
        self.assertFalse(fed_cache.is_fresh(obj, now))

    def test_within_stale_grace(self):
        now = _utcnow()
        obj = FederatedObject(
            object_id="peer.example/post/g",
            origin_domain="peer.example",
            obj_type="post",
            activity="Create",
            is_local=False,
            cache_expires_at=now - timedelta(seconds=10),
        )
        self.assertTrue(fed_cache.within_stale_grace(obj, now))
        beyond = now + timedelta(seconds=fed_cache.CACHE_STALE_GRACE_SECONDS + 100)
        self.assertFalse(fed_cache.within_stale_grace(obj, beyond))

    def test_origin_from_object_id(self):
        self.assertEqual(
            fed_cache.origin_from_object_id("peer.example/post/uuid"), "peer.example"
        )
        self.assertIsNone(fed_cache.origin_from_object_id("malformed"))
        self.assertIsNone(fed_cache.origin_from_object_id(""))

    def test_activity_target_resolution(self):
        # ref takes precedence.
        env = {"activity": "Delete", "ref": "peer.example/post/x"}
        self.assertEqual(fed_cache.activity_target(env), "peer.example/post/x")
        # payload.target fallback.
        env2 = {"activity": "Delete", "payload": {"target": "peer.example/post/y"}}
        self.assertEqual(fed_cache.activity_target(env2), "peer.example/post/y")
        # nothing.
        self.assertIsNone(fed_cache.activity_target({"activity": "Delete"}))

    def test_apply_cache_metadata_sets_expiry_clears_stale(self):
        now = _utcnow()
        obj = FederatedObject(
            object_id="peer.example/post/m",
            origin_domain="peer.example",
            obj_type="post",
            activity="Create",
            is_local=False,
            is_stale=True,
        )
        fed_cache.apply_cache_metadata(obj, Decimal("0.8"), now=now)
        self.assertIsNotNone(obj.cache_expires_at)
        self.assertGreater(obj.cache_expires_at, now)
        self.assertFalse(obj.is_stale)


# ===========================================================================
# DB-backed pull-on-access + invalidation tests
# ===========================================================================


class TestLazyCache(_FederationDBTest):
    async def _cache_remote_object(self, peer, **build_kw):
        """Accept a remote Create via the inbound pipeline (caches it)."""
        await self._register_peer(peer)
        env = peer.build_signed(**build_kw)
        async with get_session(self._db_engine) as session:
            result = await prop.process_inbound(
                session, env, local_domain=self.LOCAL_DOMAIN
            )
        return env, result

    async def test_pull_local_object_is_authoritative(self):
        async with get_session(self._db_engine) as session:
            signed, obj = await prop.build_local_object(
                session,
                activity="Create",
                obj_type="post",
                payload={"content": "mine"},
            )
            object_id = obj.object_id

        async def _no_fetch(peer, oid):
            raise AssertionError("must not fetch a local object")

        async with get_session(self._db_engine) as session:
            pulled = await fed_cache.pull_object(session, object_id, fetch=_no_fetch)
            self.assertTrue(pulled.is_local)
            self.assertEqual(pulled.access_count, 1)

    async def test_pull_fresh_cached_skips_fetch(self):
        peer = PeerIdentity("peer.example")
        env, _ = await self._cache_remote_object(peer)

        async def _no_fetch(p, oid):
            raise AssertionError("fresh cache must not trigger a fetch")

        async with get_session(self._db_engine) as session:
            pulled = await fed_cache.pull_object(
                session, env["object_id"], fetch=_no_fetch
            )
            self.assertFalse(pulled.is_local)
            self.assertFalse(pulled.is_stale)
            self.assertGreaterEqual(pulled.access_count, 1)

    async def test_pull_expired_refetches_and_refreshes(self):
        peer = PeerIdentity("peer.example")
        env, _ = await self._cache_remote_object(peer, payload={"content": "v1"})

        # Force-expire the cached copy.
        past = _utcnow() - timedelta(seconds=10)
        async with get_session(self._db_engine) as session:
            obj = await prop.get_object(session, env["object_id"])
            obj.cache_expires_at = past
            session.add(obj)
            await session.commit()

        # The origin now serves an updated body.
        fresh_env = peer.build_signed(
            object_id=env["object_id"], payload={"content": "v2"}
        )
        calls = {"n": 0}

        async def _fetch(p, oid):
            calls["n"] += 1
            self.assertEqual(oid, env["object_id"])
            return fresh_env

        async with get_session(self._db_engine) as session:
            pulled = await fed_cache.pull_object(
                session, env["object_id"], fetch=_fetch
            )
            self.assertEqual(calls["n"], 1)
            self.assertFalse(pulled.is_stale)
            self.assertIn("v2", pulled.payload or "")
            self.assertGreater(fed_cache._aware(pulled.cache_expires_at), _utcnow())

    async def test_pull_origin_unreachable_serves_stale(self):
        peer = PeerIdentity("peer.example")
        env, _ = await self._cache_remote_object(peer, payload={"content": "v1"})

        past = _utcnow() - timedelta(seconds=10)
        async with get_session(self._db_engine) as session:
            obj = await prop.get_object(session, env["object_id"])
            obj.cache_expires_at = past
            session.add(obj)
            await session.commit()

        async def _failing_fetch(p, oid):
            raise RuntimeError("origin down")

        async with get_session(self._db_engine) as session:
            pulled = await fed_cache.pull_object(
                session, env["object_id"], fetch=_failing_fetch
            )
            self.assertTrue(pulled.is_stale)
            self.assertIn("v1", pulled.payload or "")

    async def test_pull_unknown_object_no_origin_raises(self):
        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await fed_cache.pull_object(session, "ghost.example/post/none")
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationObjectUnavailable
            )

    async def test_inbound_delete_tombstones_target(self):
        peer = PeerIdentity("peer.example")
        env, _ = await self._cache_remote_object(peer, payload={"content": "doomed"})

        delete_env = peer.build_signed(
            activity="Delete", obj_type="post", ref=env["object_id"], payload={}
        )
        async with get_session(self._db_engine) as session:
            result = await prop.process_inbound(
                session, delete_env, local_domain=self.LOCAL_DOMAIN
            )
            self.assertEqual(result["status"], "accepted")
            target = await prop.get_object(session, env["object_id"])
            self.assertTrue(target.is_deleted)
            self.assertIsNone(target.payload)

    async def test_inbound_update_refreshes_target(self):
        peer = PeerIdentity("peer.example")
        env, _ = await self._cache_remote_object(peer, payload={"content": "old"})

        update_env = peer.build_signed(
            activity="Update",
            obj_type="post",
            ref=env["object_id"],
            payload={"content": "new"},
        )
        async with get_session(self._db_engine) as session:
            result = await prop.process_inbound(
                session, update_env, local_domain=self.LOCAL_DOMAIN
            )
            self.assertEqual(result["status"], "accepted")
            target = await prop.get_object(session, env["object_id"])
            self.assertIn("new", target.payload or "")
            self.assertFalse(target.is_deleted)
            self.assertIsNotNone(target.cache_expires_at)

    async def test_update_delete_authority_violation_rejected(self):
        owner = PeerIdentity("owner.example")
        attacker = PeerIdentity("attacker.example")
        env, _ = await self._cache_remote_object(owner, payload={"content": "owned"})
        await self._register_peer(attacker)

        # Attacker tries to Delete an object owned by another domain.
        forged = attacker.build_signed(
            activity="Delete", obj_type="post", ref=env["object_id"], payload={}
        )
        async with get_session(self._db_engine) as session:
            with self.assertRaises(FederationError) as ctx:
                await prop.process_inbound(
                    session, forged, local_domain=self.LOCAL_DOMAIN
                )
            self.assertEqual(
                ctx.exception.args[0], ErrorCode.FederationAuthorityViolation
            )

        # The owned object must remain intact.
        async with get_session(self._db_engine) as session:
            target = await prop.get_object(session, env["object_id"])
            self.assertFalse(target.is_deleted)
            self.assertIn("owned", target.payload or "")

    async def test_evict_drops_cold_remote_keeps_local(self):
        # A local authoritative object.
        async with get_session(self._db_engine) as session:
            _, local_obj = await prop.build_local_object(
                session, activity="Create", obj_type="post", payload={"content": "L"}
            )
            local_id = local_obj.object_id

        # A remote object expired well beyond the eviction horizon.
        peer = PeerIdentity("peer.example")
        env, _ = await self._cache_remote_object(peer)
        async with get_session(self._db_engine) as session:
            obj = await prop.get_object(session, env["object_id"])
            obj.cache_expires_at = _utcnow() - timedelta(
                seconds=fed_cache.CACHE_EVICT_AFTER_SECONDS + 100
            )
            session.add(obj)
            await session.commit()

        async with get_session(self._db_engine) as session:
            evicted = await fed_cache.evict_expired(session)
            self.assertEqual(evicted, 1)

        async with get_session(self._db_engine) as session:
            self.assertIsNone(await prop.get_object(session, env["object_id"]))
            self.assertIsNotNone(await prop.get_object(session, local_id))

    async def test_evict_keeps_recently_expired_remote(self):
        peer = PeerIdentity("peer.example")
        env, _ = await self._cache_remote_object(peer)
        async with get_session(self._db_engine) as session:
            obj = await prop.get_object(session, env["object_id"])
            obj.cache_expires_at = _utcnow() - timedelta(seconds=60)
            session.add(obj)
            await session.commit()

        async with get_session(self._db_engine) as session:
            evicted = await fed_cache.evict_expired(session)
            self.assertEqual(evicted, 0)
            self.assertIsNotNone(await prop.get_object(session, env["object_id"]))


if __name__ == "__main__":
    unittest.main()
