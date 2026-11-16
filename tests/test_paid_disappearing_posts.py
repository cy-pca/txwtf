"""
Tests for paid-disappearing posts (POST_TYPES feature 4).

A paid-disappearing post composes paid/locked posts (feature 2) with
disappearing posts (feature 3): the content is locked behind a scrip
paywall AND the post auto-deletes after a timer.

Covers:
- Creating a post with BOTH a price and an expiration sets the paid and
  ephemeral fields together; non-owners see it locked with a countdown.
- A paid disappearing post must last at least 300 seconds (rejected with
  HTTP 400 otherwise); a *free* disappearing post has no such floor.
- Unlocking before expiry reveals the content while the timer keeps
  running.
- Expiring the post hard-deletes it and its ``PostUnlock`` records (paid
  access is time-limited and not refunded).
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
from txwtf.core.model import Post, PostUnlock, User
from txwtf.core.scrip import mint_scrip
from txwtf.core.social import expire_post
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestPaidDisappearingPostsAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for the paid-disappearing post composition."""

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

    async def _create_paid_disappearing(
        self, manager, headers, price="50", expires_in=3600, content="exclusive"
    ):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                "/social/posts",
                json={
                    "content": content,
                    "visibility": "public",
                    "is_paid_content": True,
                    "price_scrip": str(price),
                    "expires_in": expires_in,
                },
            )
            return resp

    async def _setup(self, manager, fund="1000"):
        """Throwaway admin (id==1), then author + funded buyer."""
        await self._register_user(manager)
        author_headers, author_id, _ = await self._register_user(manager)
        buyer_headers, buyer_id, _ = await self._register_user(manager)
        if fund is not None:
            await self._fund(buyer_id, fund)
        return author_headers, author_id, buyer_headers, buyer_id

    # ------------------------------------------------------------------ tests

    async def test_create_sets_paid_and_ephemeral_fields(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            author_headers, _, buyer_headers, _ = await self._setup(manager)
            resp = await self._create_paid_disappearing(
                manager, author_headers, price="50", expires_in=3600
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            created = resp.json()

            # Author view: both flags set, content visible, not locked.
            self.assertTrue(created["is_paid_content"])
            self.assertTrue(created["is_ephemeral"])
            self.assertFalse(created["is_locked"])
            self.assertIsNotNone(created["expires_at"])
            self.assertGreater(created["time_remaining_seconds"], 3500)
            post_id = created["id"]

            # Buyer view: locked AND counting down.
            async with get_client(manager.app, buyer_headers) as ac:
                detail = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                body = detail.json()
                self.assertTrue(body["is_locked"])
                self.assertTrue(body["is_ephemeral"])
                self.assertEqual(Decimal(body["price_scrip"]), Decimal("50"))
                self.assertIsNotNone(body["time_remaining_seconds"])

    async def test_paid_disappearing_requires_min_duration(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            resp = await self._create_paid_disappearing(
                manager, author_headers, price="50", expires_in=60
            )
            self.assertEqual(resp.status_code, 400, resp.text)

    async def test_free_disappearing_has_no_min_duration(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.post(
                    "/social/posts",
                    json={
                        "content": "quick",
                        "visibility": "public",
                        "expires_in": 60,
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertTrue(resp.json()["is_ephemeral"])

    async def test_unlock_before_expiry_reveals_content(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            author_headers, _, buyer_headers, _ = await self._setup(manager)
            resp = await self._create_paid_disappearing(
                manager, author_headers, price="50", expires_in=3600, content="treasure"
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            post_id = resp.json()["id"]

            async with get_client(manager.app, buyer_headers) as ac:
                unlock = await ac.post(f"/social/posts/{post_id}/unlock")
                self.assertEqual(unlock.status_code, 200, unlock.text)

                detail = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                body = detail.json()
                self.assertFalse(body["is_locked"])
                self.assertEqual(body["content"], "treasure")
                # Still disappearing, still counting down.
                self.assertTrue(body["is_ephemeral"])
                self.assertGreater(body["time_remaining_seconds"], 0)

    async def test_expiry_hard_deletes_post_and_unlock_records(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            author_headers, _, buyer_headers, _ = await self._setup(manager)
            resp = await self._create_paid_disappearing(
                manager, author_headers, price="50", expires_in=3600
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            post_id = resp.json()["id"]

            async with get_client(manager.app, buyer_headers) as ac:
                unlock = await ac.post(f"/social/posts/{post_id}/unlock")
                self.assertEqual(unlock.status_code, 200, unlock.text)

            # A PostUnlock record exists prior to expiry.
            async with get_session(self._app._engine) as session:
                unlocks = (
                    await session.exec(
                        select(PostUnlock).where(PostUnlock.post_id == post_id)
                    )
                ).all()
                self.assertEqual(len(unlocks), 1)

            # Expire the post.
            async with get_session(self._app._engine) as session:
                deleted = await expire_post(session, post_id, emit_event=False)
                self.assertTrue(deleted)

            # Post and its unlock records are gone (payment not refunded).
            async with get_session(self._app._engine) as session:
                self.assertIsNone(await session.get(Post, post_id))
                unlocks = (
                    await session.exec(
                        select(PostUnlock).where(PostUnlock.post_id == post_id)
                    )
                ).all()
                self.assertEqual(len(unlocks), 0)


if __name__ == "__main__":
    unittest.main()
