"""
Tests for post analytics and the author revenue dashboard (POST_TYPES
feature 10).

Three endpoints expose analytics, all restricted to the resource owner
(``SocialAnalyticsReadAsUser``) or an admin (``StatsUserView``):

- ``GET /social/posts/{post_id}/analytics`` — per-post engagement, revenue,
  time series, and traffic sources.
- ``GET /social/user/{user_id}/analytics`` — an author's aggregate dashboard.
- ``GET /social/user/{user_id}/analytics/revenue`` — a quick revenue summary.

Covers:
- Per-post counters: view_count, unique viewers, anonymous views, reactions.
- Per-post revenue math: tips + unlocks − promotion spend = net revenue.
- Top referrers grouping and a non-empty views time series.
- A non-author, non-admin user is denied (401) for both per-post and revenue.
- An admin may read another user's post analytics.
- The author dashboard aggregates totals and surfaces top posts.
- The revenue summary reports totals and the top-earning post.
- A missing post returns 404.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timezone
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
from txwtf.core import gen_user
from txwtf.core.model import (
    Post,
    PostPromotion,
    PostTip,
    PostUnlock,
    PostView,
    User,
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


class TestPostAnalyticsAPI(unittest.IsolatedAsyncioTestCase):
    """Integration tests for the analytics endpoints."""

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

    async def _create_post(self, manager, headers, content="hi", visibility="public"):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                "/social/posts",
                json={"content": content, "visibility": visibility},
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

    async def _bump_counters(self, post_id, **counters):
        async with get_session(self._app._engine) as session:
            await session.exec(
                update(Post).where(Post.id == post_id).values(**counters)
            )
            await session.commit()

    async def _seed_analytics(self, post_id, author_id, viewer1, viewer2):
        """Insert view/tip/unlock/promotion rows for ``post_id``."""
        now = datetime.now(timezone.utc)
        async with get_session(self._app._engine) as session:
            session.add(
                PostView(
                    post_id=post_id,
                    viewer_user_id=viewer1,
                    referrer="https://google.com",
                    viewed_at=now,
                )
            )
            session.add(
                PostView(
                    post_id=post_id,
                    viewer_user_id=viewer1,
                    referrer="https://google.com",
                    viewed_at=now,
                )
            )
            session.add(
                PostView(
                    post_id=post_id,
                    viewer_user_id=viewer2,
                    referrer="https://twitter.com",
                    viewed_at=now,
                )
            )
            session.add(
                PostView(
                    post_id=post_id,
                    viewer_user_id=None,
                    referrer=None,
                    viewed_at=now,
                )
            )
            session.add(
                PostTip(
                    user_id=viewer1,
                    post_id=post_id,
                    amount=Decimal("50"),
                    net_amount=Decimal("45"),
                    fee_amount=Decimal("5"),
                    created_at=now,
                )
            )
            session.add(
                PostUnlock(
                    user_id=viewer2,
                    post_id=post_id,
                    amount_paid=Decimal("30"),
                    net_amount=Decimal("27"),
                    fee_amount=Decimal("3"),
                    created_at=now,
                )
            )
            session.add(
                PostPromotion(
                    post_id=post_id,
                    user_id=author_id,
                    amount_paid=Decimal("10"),
                    promotion_tier="standard",
                    expires_at=now,
                )
            )
            await session.commit()

        await self._bump_counters(
            post_id,
            view_count=3,
            reaction_count=2,
            reply_count=1,
            repost_count=3,
            tip_count=1,
            tip_total_scrip=Decimal("50"),
            unlock_count=1,
            revenue_scrip=Decimal("30"),
        )

    # ------------------------------------------------------------------ tests

    async def test_post_analytics_counters_and_revenue(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, author_id, _ = await self._register_user(manager)
            _, viewer1, _ = await self._register_user(manager)
            _, viewer2, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers, content="hello")
            await self._seed_analytics(post["id"], author_id, viewer1, viewer2)

            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.get(f"/social/posts/{post['id']}/analytics")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()

            self.assertEqual(body["view_count"], 3)
            self.assertEqual(body["unique_viewers"], 2)
            self.assertEqual(body["anonymous_views"], 1)
            self.assertEqual(body["reaction_count"], 2)
            self.assertEqual(body["reply_count"], 1)
            self.assertEqual(body["repost_count"], 3)
            self.assertEqual(Decimal(body["tip_total_scrip"]), Decimal("50"))
            self.assertEqual(Decimal(body["unlock_revenue_scrip"]), Decimal("30"))
            self.assertEqual(Decimal(body["total_revenue_scrip"]), Decimal("80"))
            self.assertEqual(Decimal(body["promotion_spend_scrip"]), Decimal("10"))
            self.assertEqual(Decimal(body["net_revenue_scrip"]), Decimal("70"))
            # Three distinct referrers (google, twitter, direct).
            self.assertEqual(len(body["top_referrers"]), 3)
            self.assertAlmostEqual(
                sum(r["percentage"] for r in body["top_referrers"]), 100.0, places=1
            )
            self.assertTrue(body["views_over_time"])

    async def test_post_analytics_forbidden_for_other_user(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, author_id, _ = await self._register_user(manager)
            other_headers, _, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers)

            async with get_client(manager.app, other_headers) as ac:
                resp = await ac.get(f"/social/posts/{post['id']}/analytics")
                self.assertEqual(resp.status_code, 401, resp.text)

    async def test_admin_can_read_other_users_post_analytics(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            admin_headers, _, _ = await self._register_user(manager)  # id==1 admin
            author_headers, _, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers)

            async with get_client(manager.app, admin_headers) as ac:
                resp = await ac.get(f"/social/posts/{post['id']}/analytics")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["post_id"], post["id"])

    async def test_post_analytics_not_found(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, _, _ = await self._register_user(manager)

            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.get("/social/posts/999999/analytics")
                self.assertEqual(resp.status_code, 404, resp.text)

    async def test_author_dashboard_aggregates(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, author_id, _ = await self._register_user(manager)
            _, viewer1, _ = await self._register_user(manager)
            _, viewer2, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers, content="dash")
            await self._seed_analytics(post["id"], author_id, viewer1, viewer2)

            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.get(f"/social/user/{author_id}/analytics")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()

            self.assertEqual(body["total_posts"], 1)
            self.assertEqual(body["total_views"], 3)
            self.assertEqual(Decimal(body["total_revenue"]), Decimal("80"))
            self.assertEqual(Decimal(body["net_revenue"]), Decimal("70"))
            self.assertEqual(Decimal(body["total_promotion_spend"]), Decimal("10"))
            self.assertTrue(body["top_posts_by_views"])
            self.assertEqual(body["top_posts_by_views"][0]["post_id"], post["id"])
            self.assertEqual(body["avg_views_per_post"], 3)

    async def test_revenue_summary_and_top_earner(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, author_id, _ = await self._register_user(manager)
            _, viewer1, _ = await self._register_user(manager)
            _, viewer2, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers, content="rev")
            await self._seed_analytics(post["id"], author_id, viewer1, viewer2)

            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.get(f"/social/user/{author_id}/analytics/revenue")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()

            self.assertEqual(Decimal(body["total_tips_received"]), Decimal("50"))
            self.assertEqual(Decimal(body["total_unlock_revenue"]), Decimal("30"))
            self.assertEqual(Decimal(body["total_revenue"]), Decimal("80"))
            self.assertEqual(Decimal(body["net_revenue"]), Decimal("70"))
            self.assertIsNotNone(body["top_earner"])
            self.assertEqual(body["top_earner"]["post_id"], post["id"])

    async def test_revenue_summary_forbidden_for_other_user(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            _, author_id, _ = await self._register_user(manager)
            other_headers, _, _ = await self._register_user(manager)

            async with get_client(manager.app, other_headers) as ac:
                resp = await ac.get(f"/social/user/{author_id}/analytics/revenue")
                self.assertEqual(resp.status_code, 401, resp.text)


if __name__ == "__main__":
    unittest.main()
