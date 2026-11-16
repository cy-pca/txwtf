"""
Tests for post tipping (POST_TYPES feature 1).

Covers:
- A tip transfers scrip from the tipper to the post's author.
- Platform fee (``platform_tip_fee_percent``) is routed to ``__treasury__``.
- Denormalized post counters (``tip_count`` / ``tip_total_scrip``) update.
- A ``PostTip`` record is created with amount / fee / net.
- Self-tipping is rejected.
- Insufficient balance is rejected (no money moves).
- Duplicate tips (same user + post) are rejected.
- Invalid amounts are rejected.
- Listing tips on a post.
- Tipping a non-existent post returns 404.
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
from txwtf.core.model import Post, PostTip, User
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


class TestTippingAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for the post tipping endpoints and core logic."""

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

    async def _create_post(self, manager, headers, content="hello"):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                "/social/posts",
                json={"content": content, "visibility": "public"},
            )
            assert resp.status_code == 200, resp.text
            return resp.json()["id"]

    async def _fund(self, user_id, amount):
        async with get_session(self._app._engine) as session:
            await mint_scrip(session, user_id, Decimal(amount), "test_funding")
            await session.commit()

    async def _setup_author_and_tipper(self, manager, fund="1000"):
        """Register a throwaway admin (id==1), then an author and a funded
        tipper. Returns (author_headers, author_id, tipper_headers, tipper_id)."""
        # First registered user is auto-admin; keep it out of the tip flow.
        await self._register_user(manager)
        author_headers, author_id, _ = await self._register_user(manager)
        tipper_headers, tipper_id, _ = await self._register_user(manager)
        if fund is not None:
            await self._fund(tipper_id, fund)
        return author_headers, author_id, tipper_headers, tipper_id

    async def test_tip_transfers_scrip_no_fee(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                tipper_headers,
                tipper_id,
            ) = await self._setup_author_and_tipper(manager)
            post_id = await self._create_post(manager, author_headers)

            async with get_client(manager.app, tipper_headers) as ac:
                resp = await ac.post(
                    f"/social/posts/{post_id}/tip", json={"amount": "100"}
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(Decimal(body["amount"]), Decimal("100"))
                self.assertEqual(Decimal(body["fee_amount"]), Decimal("0"))
                self.assertEqual(Decimal(body["net_amount"]), Decimal("100"))

            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, author_id), Decimal("100")
                )
                self.assertEqual(
                    await get_scrip_balance(session, tipper_id), Decimal("900")
                )
                self.assertEqual(await get_treasury_balance(session), Decimal("0"))

                post = (
                    await session.exec(select(Post).where(Post.id == post_id))
                ).first()
                self.assertEqual(post.tip_count, 1)
                self.assertEqual(post.tip_total_scrip, Decimal("100"))

                tip = (
                    await session.exec(
                        select(PostTip).where(PostTip.post_id == post_id)
                    )
                ).first()
                self.assertIsNotNone(tip)
                self.assertEqual(tip.user_id, tipper_id)
                self.assertEqual(tip.amount, Decimal("100"))
                self.assertEqual(tip.net_amount, Decimal("100"))

    async def test_tip_with_platform_fee(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                tipper_headers,
                tipper_id,
            ) = await self._setup_author_and_tipper(manager)
            post_id = await self._create_post(manager, author_headers)

            # Set a 10% tip fee via the root path (bypasses settings perms).
            async with get_session(self._app._engine) as session:
                await update_monetization_settings(
                    session, {"platform_tip_fee_percent": "0.1"}
                )
                await session.commit()

            async with get_client(manager.app, tipper_headers) as ac:
                resp = await ac.post(
                    f"/social/posts/{post_id}/tip", json={"amount": "100"}
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(Decimal(body["fee_amount"]), Decimal("10"))
                self.assertEqual(Decimal(body["net_amount"]), Decimal("90"))

            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, author_id), Decimal("90")
                )
                self.assertEqual(
                    await get_scrip_balance(session, tipper_id), Decimal("900")
                )
                self.assertEqual(await get_treasury_balance(session), Decimal("10"))

                post = (
                    await session.exec(select(Post).where(Post.id == post_id))
                ).first()
                # tip_total tracks the net amount delivered to the author.
                self.assertEqual(post.tip_total_scrip, Decimal("90"))

    async def test_cannot_tip_own_post(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, author_id, _ = await self._register_user(manager)
            await self._fund(author_id, "500")
            post_id = await self._create_post(manager, author_headers)

            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.post(
                    f"/social/posts/{post_id}/tip", json={"amount": "50"}
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertIn("PostTipSelfTip", resp.text)

            # No money moved.
            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, author_id), Decimal("500")
                )

    async def test_tip_insufficient_balance(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                tipper_headers,
                tipper_id,
            ) = await self._setup_author_and_tipper(manager, fund=None)
            post_id = await self._create_post(manager, author_headers)

            async with get_client(manager.app, tipper_headers) as ac:
                resp = await ac.post(
                    f"/social/posts/{post_id}/tip", json={"amount": "100"}
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertIn("PostTipInsufficientBalance", resp.text)

            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, author_id), Decimal("0")
                )
                self.assertEqual(await get_treasury_balance(session), Decimal("0"))

    async def test_duplicate_tip_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                tipper_headers,
                tipper_id,
            ) = await self._setup_author_and_tipper(manager)
            post_id = await self._create_post(manager, author_headers)

            async with get_client(manager.app, tipper_headers) as ac:
                first = await ac.post(
                    f"/social/posts/{post_id}/tip", json={"amount": "100"}
                )
                self.assertEqual(first.status_code, 200, first.text)

                second = await ac.post(
                    f"/social/posts/{post_id}/tip", json={"amount": "25"}
                )
                self.assertEqual(second.status_code, 400, second.text)
                self.assertIn("PostTipAlreadyTipped", second.text)

            # Only the first tip's funds moved.
            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, author_id), Decimal("100")
                )
                self.assertEqual(
                    await get_scrip_balance(session, tipper_id), Decimal("900")
                )
                tips = (
                    await session.exec(
                        select(PostTip).where(PostTip.post_id == post_id)
                    )
                ).all()
                self.assertEqual(len(tips), 1)

    async def test_tip_invalid_amount(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                tipper_headers,
                tipper_id,
            ) = await self._setup_author_and_tipper(manager)
            post_id = await self._create_post(manager, author_headers)

            async with get_client(manager.app, tipper_headers) as ac:
                for bad in ("0", "-5"):
                    resp = await ac.post(
                        f"/social/posts/{post_id}/tip", json={"amount": bad}
                    )
                    self.assertEqual(resp.status_code, 400, resp.text)
                    self.assertIn("PostTipInvalidAmount", resp.text)

    async def test_list_tips(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                tipper_headers,
                tipper_id,
            ) = await self._setup_author_and_tipper(manager)
            post_id = await self._create_post(manager, author_headers)

            async with get_client(manager.app, tipper_headers) as ac:
                await ac.post(f"/social/posts/{post_id}/tip", json={"amount": "75"})
                resp = await ac.get(f"/social/posts/{post_id}/tips")
                self.assertEqual(resp.status_code, 200, resp.text)
                tips = resp.json()
                self.assertEqual(len(tips), 1)
                self.assertEqual(Decimal(tips[0]["amount"]), Decimal("75"))
                self.assertEqual(tips[0]["user"]["id"], tipper_id)

    async def test_tip_nonexistent_post(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            tipper_headers, tipper_id, _ = await self._register_user(manager)
            await self._fund(tipper_id, "100")

            async with get_client(manager.app, tipper_headers) as ac:
                resp = await ac.post("/social/posts/999999/tip", json={"amount": "10"})
                self.assertEqual(resp.status_code, 404, resp.text)
