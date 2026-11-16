"""
Tests for disappearing direct messages (POST_TYPES feature 12).

A sender can attach an ``expires_in`` (seconds) to a DM, or a conversation can
have a ``default_message_ttl`` so all new messages auto-expire. Ephemeral
messages carry ``is_ephemeral=True`` plus ``expires_at`` /
``time_remaining_seconds``. A background job (here exercised directly via
``get_expired_dm_ids`` + ``expire_dm``) hard-deletes expired messages along with
their attachments and unlock records.

Covers:
- Sending with ``expires_in`` marks the message ephemeral with a future expiry.
- A conversation ``default_message_ttl`` applies to new messages.
- An explicit ``expires_in`` overrides the conversation default.
- The settings endpoint sets / clears the default TTL; non-participants cannot.
- Invalid ``expires_in`` / TTL values are rejected (422).
- ``get_expired_dm_ids`` finds past-due messages and ``expire_dm`` hard-deletes
  them along with their ``DMUnlock`` records.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core.db import get_session
from txwtf.core import gen_user
from txwtf.core.model import DirectMessage, DMUnlock, User
from txwtf.core.scrip import mint_scrip
from txwtf.core.social import get_expired_dm_ids, expire_dm, get_dm_gone_stats
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestDisappearingDirectMessages(unittest.IsolatedAsyncioTestCase):
    """Integration tests for disappearing DMs."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_user(self, manager):
        """Register + log in a user. Returns (headers, user_id, username)."""
        fakeuser = gen_user()
        username = f"{fakeuser.username[:20]}_{uuid4().hex[:8]}"
        email = f"{uuid4().hex[:8]}_{fakeuser.email}"
        async with get_client(manager.app) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": email,
                    "add_user_to_default_group": True,
                },
            )
            assert reg.status_code == 200, reg.text
            login = await ac.post(
                "/user/login",
                json={"username": username, "password": fakeuser.password},
            )
            assert login.status_code == 200, login.text
            token = login.json()["token"]

        async with get_session(self._app._engine) as session:
            res = await session.exec(select(User).where(User.username == username))
            uid = res.first().id

        return {"Authorization": f"Bearer {token}"}, uid, username

    async def _fund(self, user_id, amount):
        async with get_session(self._app._engine) as session:
            await mint_scrip(session, user_id, Decimal(amount), "test_funding")
            await session.commit()

    async def _start_conversation(self, manager, headers, other_user_id):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                "/social/dm/conversations",
                params={"other_user_id": other_user_id},
            )
            assert resp.status_code == 200, resp.text
            return resp.json()["id"]

    async def _setup(self, manager):
        """Throwaway admin (id==1), then sender + recipient + conversation.

        Returns (sender_headers, sender_id, recip_headers, recip_id, conv_id)."""
        await self._register_user(manager)
        sender_headers, sender_id, _ = await self._register_user(manager)
        recip_headers, recip_id, _ = await self._register_user(manager)
        conv_id = await self._start_conversation(manager, sender_headers, recip_id)
        return sender_headers, sender_id, recip_headers, recip_id, conv_id

    async def _send(self, manager, headers, conv_id, content="hi", **extra):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                f"/social/dm/conversations/{conv_id}/messages",
                json={"content": content, **extra},
            )
            return resp

    # ------------------------------------------------------------------ tests

    async def test_send_with_expires_in_marks_ephemeral(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, _, _, conv_id = await self._setup(manager)
            resp = await self._send(
                manager, sender_headers, conv_id, content="poof", expires_in=300
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertTrue(body["is_ephemeral"])
            self.assertIsNotNone(body["expires_at"])
            self.assertIsNotNone(body["time_remaining_seconds"])
            self.assertGreater(body["time_remaining_seconds"], 0)
            self.assertLessEqual(body["time_remaining_seconds"], 300)

    async def test_plain_message_not_ephemeral(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, _, _, conv_id = await self._setup(manager)
            resp = await self._send(manager, sender_headers, conv_id, content="forever")
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertFalse(body["is_ephemeral"])
            self.assertIsNone(body["expires_at"])
            self.assertIsNone(body["time_remaining_seconds"])

    async def test_conversation_ttl_applies_to_new_messages(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, _, _, conv_id = await self._setup(manager)
            # Enable disappearing mode on the conversation.
            async with get_client(manager.app, sender_headers) as ac:
                settings = await ac.put(
                    f"/social/dm/conversations/{conv_id}/settings",
                    json={"default_message_ttl": 600},
                )
                self.assertEqual(settings.status_code, 200, settings.text)
                self.assertEqual(settings.json()["default_message_ttl"], 600)

            resp = await self._send(manager, sender_headers, conv_id, content="auto")
            body = resp.json()
            self.assertTrue(body["is_ephemeral"])
            self.assertLessEqual(body["time_remaining_seconds"], 600)
            self.assertGreater(body["time_remaining_seconds"], 540)

    async def test_explicit_expires_in_overrides_conversation_ttl(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, _, _, conv_id = await self._setup(manager)
            async with get_client(manager.app, sender_headers) as ac:
                await ac.put(
                    f"/social/dm/conversations/{conv_id}/settings",
                    json={"default_message_ttl": 600},
                )
            resp = await self._send(
                manager, sender_headers, conv_id, content="short", expires_in=30
            )
            body = resp.json()
            self.assertTrue(body["is_ephemeral"])
            self.assertLessEqual(body["time_remaining_seconds"], 30)

    async def test_settings_can_disable_disappearing(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, _, _, conv_id = await self._setup(manager)
            async with get_client(manager.app, sender_headers) as ac:
                await ac.put(
                    f"/social/dm/conversations/{conv_id}/settings",
                    json={"default_message_ttl": 600},
                )
                cleared = await ac.put(
                    f"/social/dm/conversations/{conv_id}/settings",
                    json={"default_message_ttl": None},
                )
                self.assertEqual(cleared.status_code, 200, cleared.text)
                self.assertIsNone(cleared.json()["default_message_ttl"])
            resp = await self._send(manager, sender_headers, conv_id, content="kept")
            self.assertFalse(resp.json()["is_ephemeral"])

    async def test_non_participant_cannot_change_settings(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, _, _, conv_id = await self._setup(manager)
            outsider_headers, _, _ = await self._register_user(manager)
            async with get_client(manager.app, outsider_headers) as ac:
                resp = await ac.put(
                    f"/social/dm/conversations/{conv_id}/settings",
                    json={"default_message_ttl": 60},
                )
            self.assertIn(resp.status_code, (401, 403), resp.text)

    async def test_invalid_expires_in_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, _, _, conv_id = await self._setup(manager)
            resp = await self._send(
                manager, sender_headers, conv_id, content="bad", expires_in=0
            )
            self.assertEqual(resp.status_code, 422, resp.text)

    async def test_invalid_ttl_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, _, _, conv_id = await self._setup(manager)
            async with get_client(manager.app, sender_headers) as ac:
                resp = await ac.put(
                    f"/social/dm/conversations/{conv_id}/settings",
                    json={"default_message_ttl": -5},
                )
            self.assertEqual(resp.status_code, 422, resp.text)

    async def test_expired_message_hidden_from_list_before_purge(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            resp = await self._send(
                manager, sender_headers, conv_id, content="ghost", expires_in=300
            )
            message_id = resp.json()["id"]

            # Force the message past its expiry without running the purge job.
            async with get_session(self._app._engine) as session:
                msg = (
                    await session.exec(
                        select(DirectMessage).where(DirectMessage.id == message_id)
                    )
                ).first()
                msg.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
                session.add(msg)
                await session.commit()

            # The recipient should not see it in the conversation listing.
            async with get_client(manager.app, recip_headers) as ac:
                listing = await ac.get(f"/social/dm/conversations/{conv_id}/messages")
                self.assertEqual(listing.status_code, 200, listing.text)
                ids = [m["id"] for m in listing.json()]
                self.assertNotIn(message_id, ids)

    async def test_expire_job_hard_deletes_message_and_unlocks(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                sender_headers,
                _,
                recip_headers,
                recip_id,
                conv_id,
            ) = await self._setup(manager)
            # Send a paid + ephemeral message and have the recipient unlock it.
            await self._fund(recip_id, "1000")
            resp = await self._send(
                manager,
                sender_headers,
                conv_id,
                content="paid+poof",
                price_scrip="25",
                expires_in=300,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            message_id = resp.json()["id"]

            async with get_client(manager.app, recip_headers) as ac:
                unlock = await ac.post(f"/social/dm/messages/{message_id}/unlock")
                self.assertEqual(unlock.status_code, 200, unlock.text)

            # Force the message to be past-due.
            async with get_session(self._app._engine) as session:
                msg = (
                    await session.exec(
                        select(DirectMessage).where(DirectMessage.id == message_id)
                    )
                ).first()
                msg.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
                session.add(msg)
                await session.commit()

            # The expiration query should find it.
            async with get_session(self._app._engine) as session:
                expired_ids = await get_expired_dm_ids(session)
                self.assertIn(message_id, expired_ids)

            # Expiring it hard-deletes the message and its unlock records.
            async with get_session(self._app._engine) as session:
                deleted = await expire_dm(session, message_id, emit_event=False)
                self.assertTrue(deleted)

            async with get_session(self._app._engine) as session:
                gone = (
                    await session.exec(
                        select(DirectMessage).where(DirectMessage.id == message_id)
                    )
                ).first()
                self.assertIsNone(gone)
                unlocks = (
                    await session.exec(
                        select(DMUnlock).where(DMUnlock.direct_message_id == message_id)
                    )
                ).all()
                self.assertEqual(len(unlocks), 0)

    async def test_expire_dm_records_analytics_tombstone(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                sender_headers,
                _,
                recip_headers,
                recip_id,
                conv_id,
            ) = await self._setup(manager)
            await self._fund(recip_id, "1000")
            resp = await self._send(
                manager,
                sender_headers,
                conv_id,
                content="paid+poof",
                price_scrip="25",
                expires_in=300,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            message_id = resp.json()["id"]

            async with get_client(manager.app, recip_headers) as ac:
                unlock = await ac.post(f"/social/dm/messages/{message_id}/unlock")
                self.assertEqual(unlock.status_code, 200, unlock.text)

            # Force past-due and expire the message.
            async with get_session(self._app._engine) as session:
                msg = (
                    await session.exec(
                        select(DirectMessage).where(DirectMessage.id == message_id)
                    )
                ).first()
                msg.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
                session.add(msg)
                await session.commit()

            async with get_session(self._app._engine) as session:
                self.assertTrue(await expire_dm(session, message_id, emit_event=False))

            # The message is gone but an anonymized tombstone remains, and the
            # analytics aggregate reflects the expired paid DM.
            async with get_session(self._app._engine) as session:
                stats = await get_dm_gone_stats(session)
                self.assertEqual(stats["total"], 1)
                self.assertEqual(stats["expired"], 1)
                self.assertEqual(stats["deleted"], 0)
                self.assertEqual(stats["paid_count"], 1)
                self.assertEqual(Decimal(stats["revenue_scrip"]), Decimal("25"))
                self.assertEqual(stats["unlock_count"], 1)


if __name__ == "__main__":
    unittest.main()
