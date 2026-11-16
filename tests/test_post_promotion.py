"""
Tests for paid post promotions (POST_TYPES feature 6).

A post's author may pay scrip to boost the post in the ranked feed for a
tier-defined duration. The fee transfers 100% to the platform ``__treasury__``
account and sets the post's ``is_promoted`` / ``promoted_until`` /
``promotion_tier`` flags.

Covers:
- ``GET /social/promotion/tiers`` returns the three configured tiers.
- An author promoting their own post → 200; flags set; scrip moves to treasury.
- An unknown tier → 400.
- A non-author promoting someone else's post → 403.
- Insufficient scrip balance → 400.
- ``DELETE /social/posts/{id}/promote`` cancels (no refund) and clears flags.
- ``GET /social/posts/{id}/promote/stats`` is author-only and 404s when the
  post has never been promoted.
- ``social.expire_promotions`` clears flags for promotions past their end time.
"""

from contextlib import asynccontextmanager
from decimal import Decimal
import unittest
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from sqlalchemy import update
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core.db import get_session
from txwtf.core import social, gen_user
from txwtf.core.model import Post, PostPromotion, User
from txwtf.core.scrip import (
    get_scrip_balance,
    get_treasury_balance,
    mint_scrip,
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


class TestPostPromotionAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for the paid-promotion endpoints and core logic."""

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

    async def _grant_scrip(self, user_id, amount):
        async with get_session(self._app._engine) as session:
            await mint_scrip(session, user_id, Decimal(str(amount)), "test-topup")
            await session.commit()

    async def _create_post(self, manager, headers, content="hi", visibility="public"):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                "/social/posts",
                json={"content": content, "visibility": visibility},
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

    # ------------------------------------------------------------------ tests

    async def test_list_tiers(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            headers, _, _ = await self._register_user(manager)

            async with get_client(manager.app, headers) as ac:
                resp = await ac.get("/social/promotion/tiers")
                self.assertEqual(resp.status_code, 200, resp.text)
                tiers = resp.json()
                names = {t["tier"] for t in tiers}
                self.assertEqual(names, {"basic", "standard", "premium"})
                by_name = {t["tier"]: t for t in tiers}
                self.assertEqual(Decimal(by_name["basic"]["price"]), Decimal("100"))
                self.assertEqual(by_name["basic"]["duration_hours"], 24)
                self.assertEqual(Decimal(by_name["basic"]["boost"]), Decimal("1.5"))
                self.assertEqual(Decimal(by_name["premium"]["price"]), Decimal("2000"))

    async def test_promote_own_post_success(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, author_id, _ = await self._register_user(manager)
            await self._grant_scrip(author_id, 100)

            created = await self._create_post(manager, author_headers, content="boost")
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.post(
                    f"/social/posts/{post_id}/promote", json={"tier": "basic"}
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["tier"], "basic")
                self.assertEqual(Decimal(body["amount_paid"]), Decimal("100"))

                # Post now reflects the promotion.
                detail = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                d = detail.json()
                self.assertTrue(d["is_promoted"])
                self.assertEqual(d["promotion_tier"], "basic")
                self.assertIsNotNone(d["promoted_until"])

            # Scrip moved from the author to the treasury.
            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, author_id), Decimal("0")
                )
                self.assertEqual(await get_treasury_balance(session), Decimal("100"))

    async def test_invalid_tier_returns_400(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, author_id, _ = await self._register_user(manager)
            await self._grant_scrip(author_id, 100)
            created = await self._create_post(manager, author_headers)
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.post(
                    f"/social/posts/{post_id}/promote", json={"tier": "gold"}
                )
                self.assertEqual(resp.status_code, 400, resp.text)

    async def test_non_author_cannot_promote(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            other_headers, other_id, _ = await self._register_user(manager)
            await self._grant_scrip(other_id, 100)

            created = await self._create_post(manager, author_headers, content="mine")
            post_id = created["id"]

            async with get_client(manager.app, other_headers) as ac:
                resp = await ac.post(
                    f"/social/posts/{post_id}/promote", json={"tier": "basic"}
                )
                self.assertEqual(resp.status_code, 403, resp.text)

    async def test_insufficient_balance_returns_400(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            created = await self._create_post(manager, author_headers, content="broke")
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.post(
                    f"/social/posts/{post_id}/promote", json={"tier": "basic"}
                )
                self.assertEqual(resp.status_code, 400, resp.text)

    async def test_cancel_promotion_clears_flags(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, author_id, _ = await self._register_user(manager)
            await self._grant_scrip(author_id, 100)
            created = await self._create_post(manager, author_headers)
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                promote = await ac.post(
                    f"/social/posts/{post_id}/promote", json={"tier": "basic"}
                )
                self.assertEqual(promote.status_code, 200, promote.text)

                cancel = await ac.delete(f"/social/posts/{post_id}/promote")
                self.assertEqual(cancel.status_code, 200, cancel.text)
                self.assertTrue(cancel.json()["cancelled"])

                detail = await ac.get(f"/social/posts/{post_id}")
                self.assertFalse(detail.json()["is_promoted"])

                # No active promotion left → cancelled is False.
                again = await ac.delete(f"/social/posts/{post_id}/promote")
                self.assertEqual(again.status_code, 200, again.text)
                self.assertFalse(again.json()["cancelled"])

    async def test_promotion_stats_author_only(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, author_id, _ = await self._register_user(manager)
            other_headers, _, _ = await self._register_user(manager)
            await self._grant_scrip(author_id, 100)
            created = await self._create_post(manager, author_headers)
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                await ac.post(
                    f"/social/posts/{post_id}/promote", json={"tier": "basic"}
                )
                stats = await ac.get(f"/social/posts/{post_id}/promote/stats")
                self.assertEqual(stats.status_code, 200, stats.text)
                s = stats.json()
                self.assertEqual(s["tier"], "basic")
                self.assertEqual(s["impressions"], 0)
                self.assertEqual(s["clicks"], 0)
                self.assertTrue(s["is_active"])

            # A non-author may not read another user's promotion stats.
            async with get_client(manager.app, other_headers) as ac:
                resp = await ac.get(f"/social/posts/{post_id}/promote/stats")
                self.assertEqual(resp.status_code, 403, resp.text)

    async def test_promotion_stats_404_when_never_promoted(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            created = await self._create_post(manager, author_headers)
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.get(f"/social/posts/{post_id}/promote/stats")
                self.assertEqual(resp.status_code, 404, resp.text)

    async def test_expire_promotions_clears_flags(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, author_id, _ = await self._register_user(manager)
            await self._grant_scrip(author_id, 100)
            created = await self._create_post(manager, author_headers)
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                promote = await ac.post(
                    f"/social/posts/{post_id}/promote", json={"tier": "basic"}
                )
                self.assertEqual(promote.status_code, 200, promote.text)

            # Force the promotion window into the past, then run the sweep.
            from datetime import datetime, timedelta, timezone

            past = datetime.now(timezone.utc) - timedelta(hours=1)
            async with get_session(self._app._engine) as session:
                await session.exec(
                    update(Post).where(Post.id == post_id).values(promoted_until=past)
                )
                await session.commit()
                cleared = await social.expire_promotions(session)
                self.assertEqual(cleared, 1)

            async with get_client(manager.app, author_headers) as ac:
                detail = await ac.get(f"/social/posts/{post_id}")
                self.assertFalse(detail.json()["is_promoted"])

    async def test_record_promotion_click_increments_stats(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, author_id, _ = await self._register_user(manager)
            viewer_headers, _, _ = await self._register_user(manager)
            await self._grant_scrip(author_id, 100)
            created = await self._create_post(manager, author_headers)
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                promote = await ac.post(
                    f"/social/posts/{post_id}/promote", json={"tier": "basic"}
                )
                self.assertEqual(promote.status_code, 200, promote.text)

            # Any authenticated viewer can record a click-through.
            async with get_client(manager.app, viewer_headers) as ac:
                click = await ac.post(f"/social/posts/{post_id}/promote/click")
                self.assertEqual(click.status_code, 200, click.text)
                self.assertTrue(click.json()["recorded"])
                # A second click bumps the counter again.
                click2 = await ac.post(f"/social/posts/{post_id}/promote/click")
                self.assertTrue(click2.json()["recorded"])

            # The author's stats reflect the two clicks.
            async with get_client(manager.app, author_headers) as ac:
                stats = await ac.get(f"/social/posts/{post_id}/promote/stats")
                self.assertEqual(stats.status_code, 200, stats.text)
                self.assertEqual(stats.json()["clicks"], 2)

    async def test_record_promotion_click_no_active_promotion(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            viewer_headers, _, _ = await self._register_user(manager)
            created = await self._create_post(manager, author_headers)
            post_id = created["id"]

            # Post is not promoted → click is a no-op (recorded False).
            async with get_client(manager.app, viewer_headers) as ac:
                click = await ac.post(f"/social/posts/{post_id}/promote/click")
                self.assertEqual(click.status_code, 200, click.text)
                self.assertFalse(click.json()["recorded"])
