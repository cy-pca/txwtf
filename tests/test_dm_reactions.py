"""
Tests for direct-message reactions (POST_TYPES feature 13).

Participants in a conversation can react to DMs with emoji, including a
dedicated ❤️ "like". Reactions are grouped by emoji, the denormalized
``DirectMessage.reaction_count`` tracks the total, and a previously removed
reaction is revived rather than re-inserted (avoiding a unique-constraint
collision on ``(user_id, direct_message_id, emoji_id)``).

Covers:
- Adding a reaction increments ``reaction_count`` and appears in the list.
- The reaction endpoint defaults to ``heart`` (the like button).
- Re-reacting with the same emoji is idempotent.
- Removing a reaction decrements the counter and clears the list entry.
- A removed reaction can be re-added (soft-deleted row revived).
- Multiple users reacting with the same emoji are grouped (count == 2).
- Different emoji are reported as distinct groups.
- The ``me`` flag reflects the viewer's own reactions.
- The conversation message list embeds the reaction summary.
- A non-participant cannot react (403/401).
"""

from contextlib import asynccontextmanager
import unittest
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core.db import get_session
from txwtf.core import gen_user
from txwtf.core.model import DirectMessage, DMReaction, User
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestDirectMessageReactions(unittest.IsolatedAsyncioTestCase):
    """Integration tests for DM reactions."""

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

    async def _start_conversation(self, manager, headers, other_user_id):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                "/social/dm/conversations",
                params={"other_user_id": other_user_id},
            )
            assert resp.status_code == 200, resp.text
            return resp.json()["id"]

    async def _send_message(self, manager, headers, conv_id, content="hi"):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                f"/social/dm/conversations/{conv_id}/messages",
                json={"content": content},
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

    async def _setup(self, manager):
        """Throwaway admin (id==1), then sender + recipient + a conversation.

        Returns (sender_headers, sender_id, recip_headers, recip_id, conv_id)."""
        await self._register_user(manager)
        sender_headers, sender_id, _ = await self._register_user(manager)
        recip_headers, recip_id, _ = await self._register_user(manager)
        conv_id = await self._start_conversation(manager, sender_headers, recip_id)
        return sender_headers, sender_id, recip_headers, recip_id, conv_id

    async def _react(self, manager, headers, msg_id, emoji=None):
        body = {} if emoji is None else {"emoji": emoji}
        async with get_client(manager.app, headers) as ac:
            return await ac.post(f"/social/dm/messages/{msg_id}/reactions", json=body)

    async def _unreact(self, manager, headers, msg_id, emoji):
        async with get_client(manager.app, headers) as ac:
            return await ac.delete(f"/social/dm/messages/{msg_id}/reactions/{emoji}")

    async def _list_reactions(self, manager, headers, msg_id):
        async with get_client(manager.app, headers) as ac:
            return await ac.get(f"/social/dm/messages/{msg_id}/reactions")

    def _find(self, reactions, emoji):
        for r in reactions:
            if r["emoji"] == emoji:
                return r
        return None

    # ------------------------------------------------------------------ tests

    async def test_add_reaction_increments_and_lists(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            msg = await self._send_message(manager, sender_headers, conv_id)
            msg_id = msg["id"]

            resp = await self._react(manager, recip_headers, msg_id, "heart")
            self.assertEqual(resp.status_code, 200, resp.text)
            reactions = resp.json()["reactions"]
            heart = self._find(reactions, "heart")
            self.assertIsNotNone(heart)
            self.assertEqual(heart["count"], 1)
            self.assertTrue(heart["me"])
            # Grouped summary exposes a url field for custom-emoji rendering.
            self.assertIn("url", heart)

            async with get_session(self._app._engine) as session:
                message = (
                    await session.exec(
                        select(DirectMessage).where(DirectMessage.id == msg_id)
                    )
                ).first()
                self.assertEqual(message.reaction_count, 1)

    async def test_default_like_button(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            msg = await self._send_message(manager, sender_headers, conv_id)
            msg_id = msg["id"]

            # No emoji body -> defaults to heart (the like button).
            resp = await self._react(manager, recip_headers, msg_id, None)
            self.assertEqual(resp.status_code, 200, resp.text)
            heart = self._find(resp.json()["reactions"], "heart")
            self.assertIsNotNone(heart)
            self.assertEqual(heart["count"], 1)

    async def test_duplicate_reaction_idempotent(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            msg = await self._send_message(manager, sender_headers, conv_id)
            msg_id = msg["id"]

            await self._react(manager, recip_headers, msg_id, "heart")
            resp = await self._react(manager, recip_headers, msg_id, "heart")
            self.assertEqual(resp.status_code, 200, resp.text)
            heart = self._find(resp.json()["reactions"], "heart")
            self.assertEqual(heart["count"], 1)

            async with get_session(self._app._engine) as session:
                message = (
                    await session.exec(
                        select(DirectMessage).where(DirectMessage.id == msg_id)
                    )
                ).first()
                self.assertEqual(message.reaction_count, 1)

    async def test_remove_reaction(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            msg = await self._send_message(manager, sender_headers, conv_id)
            msg_id = msg["id"]

            await self._react(manager, recip_headers, msg_id, "heart")
            resp = await self._unreact(manager, recip_headers, msg_id, "heart")
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertTrue(resp.json()["removed"])
            self.assertIsNone(self._find(resp.json()["reactions"], "heart"))

            async with get_session(self._app._engine) as session:
                message = (
                    await session.exec(
                        select(DirectMessage).where(DirectMessage.id == msg_id)
                    )
                ).first()
                self.assertEqual(message.reaction_count, 0)

    async def test_revive_soft_deleted_reaction(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            msg = await self._send_message(manager, sender_headers, conv_id)
            msg_id = msg["id"]

            await self._react(manager, recip_headers, msg_id, "heart")
            await self._unreact(manager, recip_headers, msg_id, "heart")
            # Re-adding must not collide on the unique constraint.
            resp = await self._react(manager, recip_headers, msg_id, "heart")
            self.assertEqual(resp.status_code, 200, resp.text)
            heart = self._find(resp.json()["reactions"], "heart")
            self.assertEqual(heart["count"], 1)

            async with get_session(self._app._engine) as session:
                rows = (
                    await session.exec(
                        select(DMReaction).where(DMReaction.direct_message_id == msg_id)
                    )
                ).all()
                # Exactly one row exists (revived), not two.
                self.assertEqual(len(rows), 1)
                self.assertFalse(rows[0].deleted)

    async def test_multiple_users_grouped(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                sender_headers,
                _,
                recip_headers,
                _,
                conv_id,
            ) = await self._setup(manager)
            msg = await self._send_message(manager, sender_headers, conv_id)
            msg_id = msg["id"]

            await self._react(manager, sender_headers, msg_id, "heart")
            await self._react(manager, recip_headers, msg_id, "heart")

            resp = await self._list_reactions(manager, recip_headers, msg_id)
            self.assertEqual(resp.status_code, 200, resp.text)
            heart = self._find(resp.json()["reactions"], "heart")
            self.assertEqual(heart["count"], 2)
            self.assertTrue(heart["me"])  # recipient reacted too

    async def test_different_emojis_distinct_groups(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            msg = await self._send_message(manager, sender_headers, conv_id)
            msg_id = msg["id"]

            await self._react(manager, recip_headers, msg_id, "heart")
            await self._react(manager, recip_headers, msg_id, "fire")

            resp = await self._list_reactions(manager, recip_headers, msg_id)
            reactions = resp.json()["reactions"]
            self.assertIsNotNone(self._find(reactions, "heart"))
            self.assertIsNotNone(self._find(reactions, "fire"))
            self.assertEqual(len(reactions), 2)

    async def test_me_flag_reflects_viewer(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            msg = await self._send_message(manager, sender_headers, conv_id)
            msg_id = msg["id"]

            # Only the recipient reacts.
            await self._react(manager, recip_headers, msg_id, "heart")

            # Sender views: me should be False.
            resp = await self._list_reactions(manager, sender_headers, msg_id)
            heart = self._find(resp.json()["reactions"], "heart")
            self.assertEqual(heart["count"], 1)
            self.assertFalse(heart["me"])

    async def test_message_list_embeds_reactions(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            msg = await self._send_message(manager, sender_headers, conv_id)
            msg_id = msg["id"]

            await self._react(manager, recip_headers, msg_id, "heart")

            async with get_client(manager.app, recip_headers) as ac:
                resp = await ac.get(f"/social/dm/conversations/{conv_id}/messages")
                self.assertEqual(resp.status_code, 200, resp.text)
                msgs = resp.json()
                target = next(m for m in msgs if m["id"] == msg_id)
                self.assertEqual(target["reaction_count"], 1)
                self.assertIsNotNone(target["reactions"])
                heart = self._find(target["reactions"], "heart")
                self.assertEqual(heart["count"], 1)
                self.assertTrue(heart["me"])

    async def test_non_participant_cannot_react(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            sender_headers, _, recip_headers, _, conv_id = await self._setup(manager)
            msg = await self._send_message(manager, sender_headers, conv_id)
            msg_id = msg["id"]

            # A fourth user not in the conversation.
            outsider_headers, _, _ = await self._register_user(manager)
            resp = await self._react(manager, outsider_headers, msg_id, "heart")
            self.assertIn(resp.status_code, (401, 403), resp.text)


if __name__ == "__main__":
    unittest.main()
