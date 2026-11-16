"""
Tests for federated network messaging & notifications — Federation Phase 10.

Covers:
  * activity classification (notification type + priority + high-frequency),
  * local-recipient extraction from an envelope's audience / payload,
  * raising local notifications for inbound activities targeting local users,
  * coalescing of high-frequency network events,
  * per-peer, trust-scaled rate limiting and backpressure shedding,
  * the ``process_inbound`` wiring that raises notifications on accept,
  * the ``/admin/federation/messaging/settings`` administration API.

Run CI-style with file-backed SQLite (the harness disposes engines, which
breaks bare in-memory SQLite):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/fedmsg.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/fedmsg.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_federation_messaging.py
"""

import unittest
from decimal import Decimal

from asgi_lifespan import LifespanManager
from sqlmodel import select

from txwtf.core import federation as fed
from txwtf.core import fed_messaging
from txwtf.core import propagation as prop
from txwtf.core import scrip
from txwtf.core.db import get_session
from txwtf.core.model import NotificationType, Notification, User

# Reuse the federation DB test harness + signed-peer helper.
from tests.test_federation_propagation import (
    PeerIdentity,
    _FederationDBTest,
    get_client,
)
from tests.conftest import make_user_admin


async def _mk_user(session, username: str) -> int:
    """Create a bare local user and return its id (root context, no perms)."""
    with scrip._root_context(session):
        user = User(
            username=username,
            password="x",
            name=username,
            email=f"{username}@{_FederationDBTest.LOCAL_DOMAIN}",
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
    return user.id


# ===========================================================================
# Pure-function tests (no DB)
# ===========================================================================


class TestClassifyAndRecipients(unittest.TestCase):
    def test_classify_known_activities(self):
        self.assertEqual(
            fed_messaging.classify("mention")["notification_type"],
            NotificationType.FEDERATED_MENTION,
        )
        self.assertEqual(
            fed_messaging.classify("Reply")["notification_type"],
            NotificationType.FEDERATED_REPLY,
        )
        self.assertEqual(
            fed_messaging.classify("react")["notification_type"],
            NotificationType.FEDERATED_REACTION,
        )
        self.assertEqual(
            fed_messaging.classify("Follow")["notification_type"],
            NotificationType.FEDERATED_FOLLOW,
        )
        self.assertEqual(
            fed_messaging.classify("DirectMessage")["notification_type"],
            NotificationType.FEDERATED_DIRECT_MESSAGE,
        )
        self.assertEqual(
            fed_messaging.classify("Transfer")["notification_type"],
            NotificationType.FEDERATED_TRANSFER_RECEIVED,
        )

    def test_classify_unknown_is_generic(self):
        cls = fed_messaging.classify("SomethingNew")
        self.assertEqual(cls["notification_type"], NotificationType.FEDERATED_ACTIVITY)
        self.assertFalse(cls["high_frequency"])

    def test_classify_high_frequency(self):
        cls = fed_messaging.classify("PriceUpdate")
        self.assertTrue(cls["high_frequency"])
        self.assertIsNone(cls["notification_type"])

    def test_priority_ordering(self):
        # Transfers/DMs outrank reactions.
        self.assertGreater(
            fed_messaging.classify("transfer")["priority"],
            fed_messaging.classify("react")["priority"],
        )
        self.assertGreater(
            fed_messaging.classify("directmessage")["priority"],
            fed_messaging.classify("like")["priority"],
        )

    def test_extract_local_recipients_from_audience(self):
        env = {
            "audience": [
                "@alice@test.example",
                "@bob@other.example",
                "@carol@test.example",
            ],
            "payload": {},
        }
        self.assertEqual(
            fed_messaging.extract_local_recipients(env, "test.example"),
            ["alice", "carol"],
        )

    def test_extract_local_recipients_from_payload(self):
        env = {
            "audience": [],
            "payload": {
                "recipient": "@dave@test.example",
                "mentions": ["@erin@test.example", "@frank@remote.example"],
            },
        }
        self.assertEqual(
            fed_messaging.extract_local_recipients(env, "test.example"),
            ["dave", "erin"],
        )

    def test_extract_local_recipients_dedup(self):
        env = {
            "audience": ["@alice@test.example", "@alice@test.example"],
            "payload": {"recipient": "@alice@test.example"},
        }
        self.assertEqual(
            fed_messaging.extract_local_recipients(env, "test.example"),
            ["alice"],
        )

    def test_extract_local_recipients_none_for_remote(self):
        env = {"audience": ["@bob@other.example"], "payload": {}}
        self.assertEqual(
            fed_messaging.extract_local_recipients(env, "test.example"), []
        )


# ===========================================================================
# Notification raising (core, no HTTP)
# ===========================================================================


class TestRaiseNotifications(_FederationDBTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        fed_messaging.reset_state()

    async def _peer(self, domain="peer.example", base_trust=Decimal("0.8")):
        peer = PeerIdentity(domain)
        await self._register_peer(peer, base_trust=base_trust)
        return peer

    async def _notifications_for(self, session, user_id):
        return (
            await session.exec(
                select(Notification).where(Notification.user_id == user_id)
            )
        ).all()

    async def test_mention_raises_notification(self):
        peer = await self._peer()
        async with get_session(self._db_engine) as session:
            alice = await _mk_user(session, "alice")
            env = peer.build_signed(
                activity="mention",
                audience=[f"@alice@{self.LOCAL_DOMAIN}"],
                payload={"content": "hey @alice"},
            )
            p = await fed.get_peer(session, peer.domain)
            summary = await fed_messaging.process_network_message(
                session, env, p, local_domain=self.LOCAL_DOMAIN
            )
            self.assertEqual(summary["targeted"], 1)
            self.assertEqual(summary["notified"], [alice])
            self.assertFalse(summary["shed"])
            rows = await self._notifications_for(session, alice)
            self.assertEqual(len(rows), 1)
            self.assertEqual(
                rows[0].notification_type, NotificationType.FEDERATED_MENTION
            )

    async def test_dm_raises_direct_message_notification(self):
        peer = await self._peer()
        async with get_session(self._db_engine) as session:
            dave = await _mk_user(session, "dave")
            env = peer.build_signed(
                activity="DirectMessage",
                obj_type="message",
                audience=[f"@dave@{self.LOCAL_DOMAIN}"],
                payload={"recipient": f"@dave@{self.LOCAL_DOMAIN}", "body": "hi"},
            )
            p = await fed.get_peer(session, peer.domain)
            summary = await fed_messaging.process_network_message(
                session, env, p, local_domain=self.LOCAL_DOMAIN
            )
            rows = await self._notifications_for(session, dave)
            self.assertEqual(len(rows), 1)
            self.assertEqual(
                rows[0].notification_type,
                NotificationType.FEDERATED_DIRECT_MESSAGE,
            )

    async def test_no_notification_for_remote_audience(self):
        peer = await self._peer()
        async with get_session(self._db_engine) as session:
            alice = await _mk_user(session, "alice")
            env = peer.build_signed(
                activity="mention",
                audience=["@someone@other.example"],
                payload={"content": "not for locals"},
            )
            p = await fed.get_peer(session, peer.domain)
            summary = await fed_messaging.process_network_message(
                session, env, p, local_domain=self.LOCAL_DOMAIN
            )
            self.assertEqual(summary["targeted"], 0)
            self.assertEqual(summary["notified"], [])
            rows = await self._notifications_for(session, alice)
            self.assertEqual(len(rows), 0)

    async def test_unknown_local_recipient_skipped(self):
        peer = await self._peer()
        async with get_session(self._db_engine) as session:
            env = peer.build_signed(
                activity="mention",
                audience=[f"@ghost@{self.LOCAL_DOMAIN}"],
                payload={"content": "no such user"},
            )
            p = await fed.get_peer(session, peer.domain)
            summary = await fed_messaging.process_network_message(
                session, env, p, local_domain=self.LOCAL_DOMAIN
            )
            self.assertEqual(summary["targeted"], 1)
            self.assertEqual(summary["notified"], [])

    async def test_high_frequency_coalesced(self):
        peer = await self._peer()
        async with get_session(self._db_engine) as session:
            alice = await _mk_user(session, "alice")
            p = await fed.get_peer(session, peer.domain)
            env = peer.build_signed(
                activity="PriceUpdate",
                audience=[f"@alice@{self.LOCAL_DOMAIN}"],
                payload={"symbol": "BTC", "price": "1"},
            )
            first = await fed_messaging.process_network_message(
                session, env, p, local_domain=self.LOCAL_DOMAIN
            )
            second = await fed_messaging.process_network_message(
                session, env, p, local_domain=self.LOCAL_DOMAIN
            )
            self.assertFalse(first["coalesced"])
            self.assertTrue(second["coalesced"])
            # High-frequency events never produce per-user notifications.
            rows = await self._notifications_for(session, alice)
            self.assertEqual(len(rows), 0)

    async def test_rate_limit_sheds_low_trust_low_priority(self):
        # A low-trust peer sending low-priority reactions gets shed once the
        # (tiny) window saturates.
        peer = await self._peer(base_trust=Decimal("0.2"))
        async with get_session(self._db_engine) as session:
            alice = await _mk_user(session, "alice")
            await fed_messaging.set_messaging_setting(
                session, "msg_rate_max_per_window", "2"
            )
            fed_messaging.reset_state()
            p = await fed.get_peer(session, peer.domain)
            sheds = 0
            notified = 0
            for _ in range(6):
                env = peer.build_signed(
                    activity="react",
                    audience=[f"@alice@{self.LOCAL_DOMAIN}"],
                    payload={"emoji": "+1"},
                )
                s = await fed_messaging.process_network_message(
                    session, env, p, local_domain=self.LOCAL_DOMAIN
                )
                if s["shed"]:
                    sheds += 1
                notified += len(s["notified"])
            self.assertGreater(sheds, 0)
            # Some but not all were delivered.
            self.assertGreater(notified, 0)
            self.assertLess(notified, 6)

    async def test_high_trust_not_shed_under_backpressure(self):
        # A high-trust peer is admitted best-effort even past its window.
        peer = await self._peer(base_trust=Decimal("0.9"))
        async with get_session(self._db_engine) as session:
            alice = await _mk_user(session, "alice")
            await fed_messaging.set_messaging_setting(
                session, "msg_rate_max_per_window", "1"
            )
            fed_messaging.reset_state()
            p = await fed.get_peer(session, peer.domain)
            sheds = 0
            for _ in range(4):
                env = peer.build_signed(
                    activity="react",
                    audience=[f"@alice@{self.LOCAL_DOMAIN}"],
                    payload={"emoji": "+1"},
                )
                s = await fed_messaging.process_network_message(
                    session, env, p, local_domain=self.LOCAL_DOMAIN
                )
                if s["shed"]:
                    sheds += 1
            self.assertEqual(sheds, 0)


# ===========================================================================
# process_inbound wiring
# ===========================================================================


class TestInboundHookRaisesNotification(_FederationDBTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        fed_messaging.reset_state()

    async def test_accept_raises_local_notification(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=Decimal("0.8"))
        async with get_session(self._db_engine) as session:
            alice = await _mk_user(session, "alice")
            env = peer.build_signed(
                activity="mention",
                audience=[f"@alice@{self.LOCAL_DOMAIN}"],
                payload={"content": "hi @alice"},
            )
            result = await prop.process_inbound(
                session, env, local_domain=self.LOCAL_DOMAIN
            )
            self.assertEqual(result["status"], "accepted")
            self.assertIn("messaging", result)
            self.assertEqual(result["messaging"]["notified"], [alice])
            rows = (
                await session.exec(
                    select(Notification).where(Notification.user_id == alice)
                )
            ).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(
                rows[0].notification_type, NotificationType.FEDERATED_MENTION
            )


# ===========================================================================
# Admin API (HTTP)
# ===========================================================================


class TestMessagingAdminAPI(_FederationDBTest):
    async def _admin_token(self, manager_app) -> str:
        from txwtf.core import gen_user

        fakeuser = gen_user()
        async with get_client(manager_app) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                    "add_user_to_default_group": True,
                },
            )
            self.assertEqual(reg.status_code, 200, reg.text)
            login = await ac.post(
                "/user/login",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                },
            )
            self.assertEqual(login.status_code, 200, login.text)
            token = login.json()["token"]
        async with get_session(self._db_engine) as session:
            row = (
                await session.exec(
                    select(User).where(User.username == fakeuser.username)
                )
            ).first()
            await make_user_admin(session, row.id)
        return token

    async def test_messaging_settings_get_and_update(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                resp = await ac.get("/admin/federation/messaging/settings")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertIn("rate_window_seconds", body)
                self.assertIn("shed_priority_max", body)

                upd = await ac.put(
                    "/admin/federation/messaging/settings",
                    json={
                        "rate_max_per_window": "42",
                        "shed_priority_max": "1",
                    },
                )
                self.assertEqual(upd.status_code, 200, upd.text)
                self.assertEqual(upd.json()["rate_max_per_window"], "42")
                self.assertEqual(upd.json()["shed_priority_max"], "1")

                again = await ac.get("/admin/federation/messaging/settings")
                self.assertEqual(again.json()["rate_max_per_window"], "42")
