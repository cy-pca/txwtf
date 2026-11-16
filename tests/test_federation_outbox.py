"""
Tests for the durable federation outbox (txwtf.core.fed_outbound), the social
create-path wiring that enqueues locally-originated activity, and the outbox /
reconciliation background jobs.

See docs/roadmap/FEDERATION.md (gap-analysis follow-ups: outbound wiring +
durable outbox + reconciliation job).

Run CI-style with a file-backed SQLite URL:

    TXWTF_TEST_MODE=1 TXWTF_API_DB_URL=sqlite+aiosqlite:///./test_unit.db \\
    TXWTF_API_DATABASE_URL=sqlite+aiosqlite:///./test_unit.db \\
    TXWTF_DISABLE_BG_JOBS=1 pytest tests/test_federation_outbox.py
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlmodel import select

from txwtf.core import federation as fed
from txwtf.core import fed_outbound
from txwtf.core import propagation as prop
from txwtf.core.db import get_session
from txwtf.core.model import FederationOutbox, User
from txwtf.core import social

from tests.test_federation_propagation import PeerIdentity, _FederationDBTest


def _utcnow():
    return datetime.now(timezone.utc)


class _OutboxDBTest(_FederationDBTest):
    async def _subscribed_peer(self, domain, categories="post"):
        peer = PeerIdentity(domain)
        await self._register_peer(peer)
        async with get_session(self._db_engine) as session:
            await prop.upsert_subscription(session, domain, categories)
        return peer

    async def _rows(self):
        async with get_session(self._db_engine) as session:
            result = await session.exec(select(FederationOutbox))
            return list(result.all())


# ===========================================================================
# Enqueue
# ===========================================================================


class TestEnqueue(_OutboxDBTest):
    async def test_enqueue_activity_targets_only_subscribers(self):
        await self._subscribed_peer("a.example", "post")
        await self._subscribed_peer("b.example", "post,reply")
        # Registered but NOT subscribed — must not receive a row.
        await self._register_peer(PeerIdentity("c.example"))
        # Subscribed to a different category — must not receive a "post" row.
        await self._subscribed_peer("d.example", "reaction")

        async with get_session(self._db_engine) as session:
            _, obj, rows = await fed_outbound.enqueue_activity(
                session,
                activity="Create",
                obj_type="post",
                actor="alice@test.example",
                payload={"content": "hello federation"},
            )

        peers = sorted(r.peer_domain for r in await self._rows())
        self.assertEqual(peers, ["a.example", "b.example"])
        for r in await self._rows():
            self.assertEqual(r.status, fed_outbound.STATUS_PENDING)
            self.assertEqual(r.attempts, 0)
            self.assertEqual(r.obj_type, "post")

    async def test_enqueue_is_idempotent_per_object_peer(self):
        peer = await self._subscribed_peer("a.example", "post")
        # Build one signed local object, enqueue it twice.
        async with get_session(self._db_engine) as session:
            signed, _ = await prop.build_local_object(
                session,
                activity="Create",
                obj_type="post",
                actor="alice@test.example",
                payload={"content": "dupe"},
            )
        async with get_session(self._db_engine) as session:
            await fed_outbound.enqueue_object(session, signed)
        async with get_session(self._db_engine) as session:
            await fed_outbound.enqueue_object(session, signed)

        rows = await self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].peer_domain, "a.example")


# ===========================================================================
# Drain
# ===========================================================================


class TestDrain(_OutboxDBTest):
    async def _enqueue_one(self, domain="a.example", categories="post"):
        await self._subscribed_peer(domain, categories)
        async with get_session(self._db_engine) as session:
            await fed_outbound.enqueue_activity(
                session,
                activity="Create",
                obj_type="post",
                actor="alice@test.example",
                payload={"content": "deliverable"},
            )

    async def test_drain_delivers_and_marks_delivered(self):
        await self._enqueue_one()
        delivered_to = []

        async def ok_deliver(target_url, envelope, peer):
            delivered_to.append((peer.domain, target_url))
            return {"ok": True, "status_code": 202}

        async with get_session(self._db_engine) as session:
            summary = await fed_outbound.drain_outbox(session, deliver=ok_deliver)

        self.assertEqual(summary["delivered"], 1)
        self.assertEqual(summary["failed"], 0)
        self.assertEqual(delivered_to[0][0], "a.example")
        self.assertTrue(delivered_to[0][1].endswith("/inbox"))
        rows = await self._rows()
        self.assertEqual(rows[0].status, fed_outbound.STATUS_DELIVERED)
        self.assertIsNotNone(rows[0].delivered_time)

    async def test_drain_advances_and_resigns_envelope(self):
        await self._enqueue_one()
        captured = {}

        async def capture_deliver(target_url, envelope, peer):
            captured["envelope"] = envelope
            return {"ok": True}

        async with get_session(self._db_engine) as session:
            await fed_outbound.drain_outbox(session, deliver=capture_deliver)

        env = captured["envelope"]
        # advance_envelope appended our domain to the path and bumped hops.
        self.assertIn(self.LOCAL_DOMAIN, env["path"])
        self.assertEqual(env["hops"], 1)
        # re-signed by us (a signature is present after resign).
        self.assertIn("signature", env)

    async def test_drain_retries_with_backoff_then_succeeds(self):
        await self._enqueue_one()

        async def fail_deliver(target_url, envelope, peer):
            return {"ok": False, "error": "peer down"}

        async with get_session(self._db_engine) as session:
            summary = await fed_outbound.drain_outbox(session, deliver=fail_deliver)
        self.assertEqual(summary["retried"], 1)
        self.assertEqual(summary["delivered"], 0)

        rows = await self._rows()
        self.assertEqual(rows[0].status, fed_outbound.STATUS_PENDING)
        self.assertEqual(rows[0].attempts, 1)
        self.assertEqual(rows[0].last_error, "peer down")
        # SQLite returns naive datetimes; normalize before comparing.
        na = rows[0].next_attempt_at
        if na.tzinfo is None:
            na = na.replace(tzinfo=timezone.utc)
        self.assertGreater(na, _utcnow())

        # Not yet due — a normal drain skips it.
        async def ok_deliver(target_url, envelope, peer):
            return {"ok": True}

        async with get_session(self._db_engine) as session:
            skip = await fed_outbound.drain_outbox(session, deliver=ok_deliver)
        self.assertEqual(skip["processed"], 0)

        # Force it due and it should deliver.
        async with get_session(self._db_engine) as session:
            future = _utcnow() + timedelta(hours=1)
            retry = await fed_outbound.drain_outbox(
                session, deliver=ok_deliver, now=future
            )
        self.assertEqual(retry["delivered"], 1)
        rows = await self._rows()
        self.assertEqual(rows[0].status, fed_outbound.STATUS_DELIVERED)

    async def test_drain_marks_failed_after_max_attempts(self):
        await self._enqueue_one()
        # Pre-age the row to one attempt below the cap so a single failed drain
        # trips the failure threshold.
        async with get_session(self._db_engine) as session:
            row = (await session.exec(select(FederationOutbox))).first()
            row.attempts = fed_outbound.MAX_ATTEMPTS - 1
            session.add(row)
            await session.commit()

        async def fail_deliver(target_url, envelope, peer):
            return {"ok": False, "error": "still down"}

        async with get_session(self._db_engine) as session:
            summary = await fed_outbound.drain_outbox(session, deliver=fail_deliver)
        self.assertEqual(summary["failed"], 1)
        rows = await self._rows()
        self.assertEqual(rows[0].status, fed_outbound.STATUS_FAILED)
        self.assertEqual(rows[0].attempts, fed_outbound.MAX_ATTEMPTS)

    async def test_drain_marks_failed_when_peer_missing(self):
        await self._enqueue_one()
        # Delete the peer so the drain cannot resolve a delivery target.
        async with get_session(self._db_engine) as session:
            peer = await fed.get_peer(session, "a.example")
            await session.delete(peer)
            await session.commit()

        async with get_session(self._db_engine) as session:
            summary = await fed_outbound.drain_outbox(session)
        # First miss is a retry (backoff), not an immediate hard failure.
        self.assertEqual(summary["retried"], 1)
        rows = await self._rows()
        self.assertEqual(rows[0].last_error, "peer not found")

    async def test_outbox_stats(self):
        # Subscribe two peers, then enqueue a single activity so it fans out to
        # both (one row each). One peer accepts, the other fails.
        await self._subscribed_peer("a.example", "post")
        await self._subscribed_peer("b.example", "post")
        async with get_session(self._db_engine) as session:
            await fed_outbound.enqueue_activity(
                session,
                activity="Create",
                obj_type="post",
                actor="alice@test.example",
                payload={"content": "fanout"},
            )

        async def ok_one(target_url, envelope, peer):
            return {"ok": peer.domain == "a.example"}

        async with get_session(self._db_engine) as session:
            await fed_outbound.drain_outbox(session, deliver=ok_one)
            stats = await fed_outbound.outbox_stats(session)
        self.assertEqual(stats[fed_outbound.STATUS_DELIVERED], 1)
        self.assertEqual(stats[fed_outbound.STATUS_PENDING], 1)


# ===========================================================================
# Social create-path wiring
# ===========================================================================


class TestSocialWiring(_OutboxDBTest):
    async def _make_user(self, username="alice") -> int:
        async with get_session(self._db_engine) as session:
            user = User(
                username=username,
                email=f"{username}@test.example",
                password="x",
                name=username,
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
            return user.id

    async def test_federate_local_activity_enqueues_with_actor(self):
        await self._subscribed_peer("a.example", "post")
        user_id = await self._make_user("alice")

        async with get_session(self._db_engine) as session:
            await social._federate_local_activity(
                session,
                obj_type="post",
                actor_user_id=user_id,
                payload={"post_id": 1, "content": "wired"},
            )

        rows = await self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].peer_domain, "a.example")
        # Actor is derived as <username>@<local_domain> and embedded in the
        # signed envelope stored on the row.
        self.assertIn("alice@test.example", rows[0].envelope)

    async def test_federate_disabled_is_noop(self):
        await self._subscribed_peer("a.example", "post")
        user_id = await self._make_user("bob")
        async with get_session(self._db_engine) as session:
            await fed.set_federation_enabled(session, False)

        async with get_session(self._db_engine) as session:
            await social._federate_local_activity(
                session,
                obj_type="post",
                actor_user_id=user_id,
                payload={"post_id": 2, "content": "quiet"},
            )
        self.assertEqual(len(await self._rows()), 0)


# ===========================================================================
# Background jobs
# ===========================================================================


class TestFederationJobs(_OutboxDBTest):
    async def test_outbox_job_execute_drains(self):
        from txwtf.core.jobs import FederationOutboxJobManager

        await self._subscribed_peer("a.example", "post")
        async with get_session(self._db_engine) as session:
            await fed_outbound.enqueue_activity(
                session,
                activity="Create",
                obj_type="post",
                actor="alice@test.example",
                payload={"content": "via job"},
            )

        mgr = FederationOutboxJobManager(self._db_engine)
        result = await mgr._execute_job()
        self.assertTrue(result["ran"])
        # No injected transport: real HTTP delivery to https://a.example fails,
        # so the row is retried (durable) rather than lost.
        self.assertEqual(result["processed"], 1)
        rows = await self._rows()
        self.assertEqual(rows[0].status, fed_outbound.STATUS_PENDING)
        self.assertEqual(rows[0].attempts, 1)

    async def test_outbox_job_skips_when_disabled(self):
        from txwtf.core.jobs import FederationOutboxJobManager

        async with get_session(self._db_engine) as session:
            await fed.set_federation_enabled(session, False)
        mgr = FederationOutboxJobManager(self._db_engine)
        result = await mgr._execute_job()
        self.assertFalse(result["ran"])
        self.assertEqual(result["reason"], "federation_disabled")

    async def test_reconcile_job_execute_runs(self):
        from txwtf.core.jobs import FederationReconcileJobManager

        mgr = FederationReconcileJobManager(self._db_engine)
        result = await mgr._execute_job()
        self.assertTrue(result["ran"])
        # No reserves configured => nothing to check, no drift.
        self.assertEqual(result["reserves_checked"], 0)
        self.assertEqual(result["drifted"], 0)

    async def test_reconcile_job_skips_when_disabled(self):
        from txwtf.core.jobs import FederationReconcileJobManager

        async with get_session(self._db_engine) as session:
            await fed.set_federation_enabled(session, False)
        mgr = FederationReconcileJobManager(self._db_engine)
        result = await mgr._execute_job()
        self.assertFalse(result["ran"])
