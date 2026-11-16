"""
Tests for disappearing (ephemeral) posts (POST_TYPES feature 3).

Covers:
- Creating a post with ``expires_in`` marks it ephemeral, sets ``expires_at``
  and a positive ``time_remaining_seconds``.
- An invalid ``expires_in`` (0 or negative) is rejected with HTTP 400.
- ``expire_post`` hard-deletes the post, its reply thread, and all associated
  rows (reactions, tips, views).
- ``get_expired_post_ids`` returns only posts whose timer has passed and
  never returns non-ephemeral posts.
- ``remove_post_expiration`` (DELETE /posts/{id}/expiration) clears the timer
  and the ephemeral flag for the author.
- A non-author cannot remove another user's expiration timer.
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
from txwtf.core.model import Post, PostTip, PostView, Reaction, User
from txwtf.core.scrip import mint_scrip
from txwtf.core.social import expire_post, get_expired_post_ids
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestDisappearingPostsAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for the disappearing-post endpoints and core logic."""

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

    async def _create_disappearing_post(
        self, manager, headers, expires_in=3600, content="poof"
    ):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                "/social/posts",
                json={
                    "content": content,
                    "visibility": "public",
                    "expires_in": expires_in,
                },
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

    async def _fund(self, user_id, amount):
        async with get_session(self._app._engine) as session:
            await mint_scrip(session, user_id, Decimal(amount), "test_funding")
            await session.commit()

    async def _set_expires_at(self, post_id, when):
        async with get_session(self._app._engine) as session:
            post = await session.get(Post, post_id)
            post.expires_at = when
            session.add(post)
            await session.commit()

    # ------------------------------------------------------------------ tests

    async def test_create_disappearing_post_sets_fields(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, _, _ = await self._register_user(manager)

            created = await self._create_disappearing_post(
                manager, author_headers, expires_in=3600, content="vanishing"
            )
            self.assertTrue(created["is_ephemeral"])
            self.assertIsNotNone(created["expires_at"])
            self.assertIsNotNone(created["time_remaining_seconds"])
            self.assertGreater(created["time_remaining_seconds"], 3500)
            self.assertLessEqual(created["time_remaining_seconds"], 3600)

    async def test_create_with_invalid_expires_in_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            async with get_client(manager.app, author_headers) as ac:
                for bad in (0, -5):
                    resp = await ac.post(
                        "/social/posts",
                        json={
                            "content": "nope",
                            "visibility": "public",
                            "expires_in": bad,
                        },
                    )
                    self.assertEqual(resp.status_code, 400, resp.text)

    async def test_expire_post_hard_deletes_thread_and_associations(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, author_id, _ = await self._register_user(manager)
            other_headers, other_id, _ = await self._register_user(manager)
            await self._fund(other_id, "500")

            created = await self._create_disappearing_post(
                manager, author_headers, expires_in=3600, content="ephemeral root"
            )
            post_id = created["id"]

            # Another user reacts, replies, and tips the post.
            async with get_client(manager.app, other_headers) as ac:
                react = await ac.post(
                    f"/social/posts/{post_id}/reactions", json={"emoji": "heart"}
                )
                self.assertEqual(react.status_code, 200, react.text)

                reply = await ac.post(
                    "/social/posts",
                    json={
                        "content": "a reply",
                        "visibility": "public",
                        "reply_to_id": post_id,
                    },
                )
                self.assertEqual(reply.status_code, 200, reply.text)
                reply_id = reply.json()["id"]

                tip = await ac.post(
                    f"/social/posts/{post_id}/tip", json={"amount": "10"}
                )
                self.assertEqual(tip.status_code, 200, tip.text)

            # Sanity: rows exist before expiry.
            async with get_session(self._app._engine) as session:
                self.assertIsNotNone(await session.get(Post, post_id))
                self.assertIsNotNone(await session.get(Post, reply_id))
                tips = (
                    await session.exec(
                        select(PostTip).where(PostTip.post_id == post_id)
                    )
                ).all()
                self.assertEqual(len(tips), 1)

            # Expire the post (hard delete the whole thread + associations).
            async with get_session(self._app._engine) as session:
                deleted = await expire_post(session, post_id, emit_event=False)
                self.assertTrue(deleted)

            # The root post, the reply, and all associations are gone.
            async with get_session(self._app._engine) as session:
                self.assertIsNone(await session.get(Post, post_id))
                self.assertIsNone(await session.get(Post, reply_id))
                self.assertEqual(
                    len(
                        (
                            await session.exec(
                                select(Reaction).where(Reaction.post_id == post_id)
                            )
                        ).all()
                    ),
                    0,
                )
                self.assertEqual(
                    len(
                        (
                            await session.exec(
                                select(PostTip).where(PostTip.post_id == post_id)
                            )
                        ).all()
                    ),
                    0,
                )
                self.assertEqual(
                    len(
                        (
                            await session.exec(
                                select(PostView).where(PostView.post_id == post_id)
                            )
                        ).all()
                    ),
                    0,
                )

    async def test_get_expired_post_ids_returns_only_past_due(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)

            # A future-dated disappearing post is NOT expired.
            future = await self._create_disappearing_post(
                manager, author_headers, expires_in=3600, content="future"
            )
            future_id = future["id"]

            # A non-ephemeral post is never expired.
            async with get_client(manager.app, author_headers) as ac:
                plain = await ac.post(
                    "/social/posts",
                    json={"content": "permanent", "visibility": "public"},
                )
                self.assertEqual(plain.status_code, 200, plain.text)
                plain_id = plain.json()["id"]

            # A past-dated disappearing post IS expired.
            past = await self._create_disappearing_post(
                manager, author_headers, expires_in=3600, content="past"
            )
            past_id = past["id"]
            await self._set_expires_at(
                past_id, datetime.now(timezone.utc) - timedelta(minutes=5)
            )

            async with get_session(self._app._engine) as session:
                expired_ids = await get_expired_post_ids(session)

            self.assertIn(past_id, expired_ids)
            self.assertNotIn(future_id, expired_ids)
            self.assertNotIn(plain_id, expired_ids)

    async def test_remove_post_expiration_clears_fields(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)

            created = await self._create_disappearing_post(
                manager, author_headers, expires_in=3600, content="keep me"
            )
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.delete(f"/social/posts/{post_id}/expiration")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertIsNone(resp.json()["expires_at"])

                detail = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                body = detail.json()
                self.assertFalse(body["is_ephemeral"])
                self.assertIsNone(body["expires_at"])

    async def test_non_author_cannot_remove_expiration(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            other_headers, _, _ = await self._register_user(manager)

            created = await self._create_disappearing_post(
                manager, author_headers, expires_in=3600, content="mine"
            )
            post_id = created["id"]

            async with get_client(manager.app, other_headers) as ac:
                resp = await ac.delete(f"/social/posts/{post_id}/expiration")
                self.assertEqual(resp.status_code, 403, resp.text)


if __name__ == "__main__":
    unittest.main()
