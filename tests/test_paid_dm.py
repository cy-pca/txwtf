"""
Tests for paid/locked direct messages (POST_TYPES feature 11).

A sender can attach a scrip ``price_scrip`` to a DM. Recipients see a locked
placeholder (``is_locked=True`` with ``content`` masked) until they pay to
unlock it. Unlocking transfers ``price_scrip`` from the buyer to the sender,
routing any platform fee (``platform_dm_unlock_fee_percent``) to the treasury,
and creates a ``DMUnlock`` record.

Covers:
- Sending a paid message marks it ``is_paid_content`` with the price.
- The sender always sees their own message in full.
- A recipient sees the message locked (masked content) before unlocking.
- Unlocking transfers scrip (with platform fee to treasury), reveals content,
  and bumps the message's unlock counters.
- A second unlock attempt by the same user is rejected (already unlocked).
- Unlocking your own message is rejected.
- Unlocking with insufficient balance is rejected (no money moves).
- The unlock-status endpoint reports the correct state.
- Unlocking a non-existent message returns 404.
"""

from contextlib import asynccontextmanager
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
from txwtf.core.scrip import (
    mint_scrip,
    get_scrip_balance,
    get_treasury_balance,
    update_monetization_settings,
)
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestPaidDirectMessages(unittest.IsolatedAsyncioTestCase):
    """Integration tests for paid/locked DMs."""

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

    async def _send_paid_message(
        self, manager, headers, conv_id, content="secret", price="25"
    ):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                f"/social/dm/conversations/{conv_id}/messages",
                json={"content": content, "price_scrip": price},
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

    async def _setup(self, manager, fund="1000"):
        """Throwaway admin (id==1), then sender + funded recipient.

        Returns (sender_headers, sender_id, recipient_headers, recipient_id,
        conv_id)."""
        await self._register_user(manager)
        sender_headers, sender_id, _ = await self._register_user(manager)
        recip_headers, recip_id, _ = await self._register_user(manager)
        if fund is not None:
            await self._fund(recip_id, fund)
        conv_id = await self._start_conversation(manager, sender_headers, recip_id)
        return sender_headers, sender_id, recip_headers, recip_id, conv_id

    # ------------------------------------------------------------------ tests

    async def test_send_paid_message_marks_locked_metadata(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, sender_id, _, _, conv_id = await self._setup(manager)
            body = await self._send_paid_message(
                manager, sender_headers, conv_id, content="top secret", price="25"
            )
            self.assertTrue(body["is_paid_content"])
            self.assertEqual(Decimal(body["price_scrip"]), Decimal("25"))
            # The sender always sees their own message unlocked.
            self.assertFalse(body["is_locked"])
            self.assertEqual(body["content"], "top secret")

    async def test_recipient_sees_locked_message(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            await self._send_paid_message(
                manager, sender_headers, conv_id, content="top secret", price="25"
            )

            async with get_client(manager.app, recip_headers) as ac:
                resp = await ac.get(f"/social/dm/conversations/{conv_id}/messages")
                self.assertEqual(resp.status_code, 200, resp.text)
                msgs = resp.json()
                self.assertEqual(len(msgs), 1)
                locked = msgs[0]
                self.assertTrue(locked["is_locked"])
                self.assertNotIn("top secret", locked["content"])
                self.assertIsNone(locked["content_html"])

    async def test_unlock_transfers_scrip_and_reveals(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                sender_headers,
                sender_id,
                recip_headers,
                recip_id,
                conv_id,
            ) = await self._setup(manager)
            msg = await self._send_paid_message(
                manager, sender_headers, conv_id, content="top secret", price="25"
            )
            msg_id = msg["id"]

            async with get_client(manager.app, recip_headers) as ac:
                resp = await ac.post(f"/social/dm/messages/{msg_id}/unlock")
                self.assertEqual(resp.status_code, 200, resp.text)
                revealed = resp.json()
                self.assertFalse(revealed["is_locked"])
                self.assertEqual(revealed["content"], "top secret")
                self.assertEqual(revealed["unlock_count"], 1)

            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, sender_id), Decimal("25")
                )
                self.assertEqual(
                    await get_scrip_balance(session, recip_id), Decimal("975")
                )
                self.assertEqual(await get_treasury_balance(session), Decimal("0"))

                message = (
                    await session.exec(
                        select(DirectMessage).where(DirectMessage.id == msg_id)
                    )
                ).first()
                self.assertEqual(message.unlock_count, 1)
                self.assertEqual(message.revenue_scrip, Decimal("25"))

                unlock = (
                    await session.exec(
                        select(DMUnlock).where(DMUnlock.direct_message_id == msg_id)
                    )
                ).first()
                self.assertIsNotNone(unlock)
                self.assertEqual(unlock.user_id, recip_id)
                self.assertEqual(unlock.amount_paid, Decimal("25"))

    async def test_unlock_with_platform_fee(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                sender_headers,
                sender_id,
                recip_headers,
                recip_id,
                conv_id,
            ) = await self._setup(manager)

            async with get_session(self._app._engine) as session:
                await update_monetization_settings(
                    session, {"platform_dm_unlock_fee_percent": "0.1"}
                )
                await session.commit()

            msg = await self._send_paid_message(
                manager, sender_headers, conv_id, price="100"
            )
            msg_id = msg["id"]

            async with get_client(manager.app, recip_headers) as ac:
                resp = await ac.post(f"/social/dm/messages/{msg_id}/unlock")
                self.assertEqual(resp.status_code, 200, resp.text)

            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, sender_id), Decimal("90")
                )
                self.assertEqual(
                    await get_scrip_balance(session, recip_id), Decimal("900")
                )
                self.assertEqual(await get_treasury_balance(session), Decimal("10"))

    async def test_double_unlock_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            msg = await self._send_paid_message(
                manager, sender_headers, conv_id, price="25"
            )
            msg_id = msg["id"]

            async with get_client(manager.app, recip_headers) as ac:
                resp1 = await ac.post(f"/social/dm/messages/{msg_id}/unlock")
                self.assertEqual(resp1.status_code, 200, resp1.text)
                resp2 = await ac.post(f"/social/dm/messages/{msg_id}/unlock")
                self.assertEqual(resp2.status_code, 400, resp2.text)

    async def test_self_unlock_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, sender_id, _, _, conv_id = await self._setup(manager)
            await self._fund(sender_id, "1000")
            msg = await self._send_paid_message(
                manager, sender_headers, conv_id, price="25"
            )
            msg_id = msg["id"]

            async with get_client(manager.app, sender_headers) as ac:
                resp = await ac.post(f"/social/dm/messages/{msg_id}/unlock")
                self.assertEqual(resp.status_code, 400, resp.text)

    async def test_insufficient_balance_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                sender_headers,
                sender_id,
                recip_headers,
                recip_id,
                conv_id,
            ) = await self._setup(manager, fund="10")
            msg = await self._send_paid_message(
                manager, sender_headers, conv_id, price="25"
            )
            msg_id = msg["id"]

            async with get_client(manager.app, recip_headers) as ac:
                resp = await ac.post(f"/social/dm/messages/{msg_id}/unlock")
                self.assertEqual(resp.status_code, 400, resp.text)

            async with get_session(self._app._engine) as session:
                # No money moved.
                self.assertEqual(
                    await get_scrip_balance(session, recip_id), Decimal("10")
                )
                self.assertEqual(
                    await get_scrip_balance(session, sender_id), Decimal("0")
                )

    async def test_unlock_status_endpoint(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            msg = await self._send_paid_message(
                manager, sender_headers, conv_id, price="25"
            )
            msg_id = msg["id"]

            async with get_client(manager.app, recip_headers) as ac:
                before = await ac.get(f"/social/dm/messages/{msg_id}/unlock/status")
                self.assertEqual(before.status_code, 200, before.text)
                self.assertTrue(before.json()["is_locked"])
                self.assertFalse(before.json()["is_unlocked"])

                await ac.post(f"/social/dm/messages/{msg_id}/unlock")

                after = await ac.get(f"/social/dm/messages/{msg_id}/unlock/status")
                self.assertEqual(after.status_code, 200, after.text)
                self.assertFalse(after.json()["is_locked"])
                self.assertTrue(after.json()["is_unlocked"])

    async def test_unlock_missing_message_404(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            headers, _, _ = await self._register_user(manager)

            async with get_client(manager.app, headers) as ac:
                resp = await ac.post("/social/dm/messages/999999/unlock")
                self.assertEqual(resp.status_code, 404, resp.text)


if __name__ == "__main__":
    unittest.main()
