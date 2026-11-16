"""
Tests for the ranked feed algorithm (POST_TYPES feature 8).

The home and public timelines support three ordering ``mode`` values:

- ``ranked`` (default): a composite ``compute_feed_score`` blending recency
  (6h half-life), engagement, net like/dislike score, and a tip boost, scaled
  by an active promotion tier multiplier.
- ``latest``: strict reverse-chronological order (the legacy behaviour).
- ``trending``: the most-engaged posts from the last 24 hours.

Active promoted posts are injected near the top of a ranked/trending feed and
have their ``PostPromotion.impressions`` counter incremented when shown.

Covers:
- ``compute_feed_score`` recency decay, promotion multiplier, and dislike
  penalty as a pure function.
- ``mode=latest`` returns posts newest-first and echoes ``feed_mode``.
- An unknown ``mode`` value coerces to ``ranked``.
- ``mode=trending`` excludes posts older than the 24h window.
- ``mode=ranked`` orders higher-engagement posts ahead of newer ones and
  injects an active promoted post at the front, incrementing its impressions.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timezone, timedelta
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
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestComputeFeedScore(unittest.TestCase):
    """Pure-function tests for ``compute_feed_score`` (no database)."""

    def _post(self, **kwargs):
        defaults = dict(user_id=1, content="x")
        defaults.update(kwargs)
        return Post(**defaults)

    def test_recency_promo_and_dislike(self):
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

        fresh = self._post(created_at=now)
        old = self._post(created_at=now - timedelta(hours=12))
        promoted = self._post(
            created_at=now,
            is_promoted=True,
            promoted_until=now + timedelta(hours=1),
            promotion_tier="premium",
        )
        disliked = self._post(created_at=now, dislike_count=20)

        score_fresh = social.compute_feed_score(fresh, now)
        score_old = social.compute_feed_score(old, now)
        score_promoted = social.compute_feed_score(promoted, now)
        score_disliked = social.compute_feed_score(disliked, now)

        # A newer post outranks an otherwise identical older one.
        self.assertGreater(score_fresh, score_old)
        # An active premium promotion lifts the score, but only gently: the
        # organic multiplier is 1 + (boost-1)*PROMO_SCORE_WEIGHT so promoted
        # posts don't bury organic content (their paid benefit is the
        # guaranteed injected slots). premium boost 3.0 -> 1 + 2*0.25 = 1.5x.
        self.assertGreater(score_promoted, score_fresh)
        expected_mult = 1.0 + (3.0 - 1.0) * social.PROMO_SCORE_WEIGHT
        self.assertAlmostEqual(score_promoted, score_fresh * expected_mult, places=6)
        # Net dislikes drag the score below the neutral baseline.
        self.assertLess(score_disliked, score_fresh)

    def test_naive_created_at_is_treated_as_utc(self):
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        naive = self._post(created_at=now.replace(tzinfo=None))
        # Should not raise on naive/aware subtraction and should match aware.
        aware = self._post(created_at=now)
        self.assertAlmostEqual(
            social.compute_feed_score(naive, now),
            social.compute_feed_score(aware, now),
            places=6,
        )

    def test_expired_promotion_gives_no_boost(self):
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        expired = self._post(
            created_at=now,
            is_promoted=True,
            promoted_until=now - timedelta(hours=1),
            promotion_tier="premium",
        )
        plain = self._post(created_at=now)
        self.assertAlmostEqual(
            social.compute_feed_score(expired, now),
            social.compute_feed_score(plain, now),
            places=6,
        )

    def test_engagement_is_saturating_so_recency_stays_competitive(self):
        """A viral older post must not infinitely outrank a fresh one.

        Fairness pass: engagement is funnelled through a saturating curve, so a
        single high-volume account (e.g. a media brand) can't permanently bury
        new posts. A brand-new empty post should outrank a wildly-engaged post
        that is several recency half-lives older.
        """
        now = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

        fresh_empty = self._post(created_at=now)
        # An "old" media post, 24h (4 half-lives) back, with enormous reach.
        viral_old = self._post(
            created_at=now - timedelta(hours=24),
            reaction_count=100000,
            reply_count=50000,
            repost_count=50000,
        )

        self.assertGreater(
            social.compute_feed_score(fresh_empty, now),
            social.compute_feed_score(viral_old, now),
        )

        # And the engagement term itself is bounded: 10x the engagement does
        # not yield anywhere near 10x the score contribution.
        low = self._post(created_at=now, reaction_count=5)
        high = self._post(created_at=now, reaction_count=5000)
        self.assertLess(
            social.compute_feed_score(high, now),
            social.compute_feed_score(low, now) * 1.5,
        )


class TestFeedAlgorithmAPI(unittest.IsolatedAsyncioTestCase):
    """Integration tests for feed modes and promoted-post injection."""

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

    async def _set_created_at(self, post_id, dt):
        async with get_session(self._app._engine) as session:
            await session.exec(
                update(Post).where(Post.id == post_id).values(created_at=dt)
            )
            await session.commit()

    async def _bump_counters(self, post_id, **counters):
        async with get_session(self._app._engine) as session:
            await session.exec(
                update(Post).where(Post.id == post_id).values(**counters)
            )
            await session.commit()

    async def _promote(self, post_id, user_id, tier="standard", hours=72):
        """Mark a post promoted and create its active PostPromotion row."""
        now = datetime.now(timezone.utc)
        async with get_session(self._app._engine) as session:
            await session.exec(
                update(Post)
                .where(Post.id == post_id)
                .values(
                    is_promoted=True,
                    promoted_until=now + timedelta(hours=hours),
                    promotion_tier=tier,
                )
            )
            session.add(
                PostPromotion(
                    post_id=post_id,
                    user_id=user_id,
                    amount_paid=Decimal("0"),
                    promotion_tier=tier,
                    expires_at=now + timedelta(hours=hours),
                    impressions=0,
                )
            )
            await session.commit()

    async def _promotion_impressions(self, post_id):
        async with get_session(self._app._engine) as session:
            row = (
                await session.exec(
                    select(PostPromotion).where(PostPromotion.post_id == post_id)
                )
            ).first()
            return row.impressions if row else None

    # ------------------------------------------------------------------ tests

    async def test_latest_mode_is_reverse_chronological(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            headers, _, _ = await self._register_user(manager)

            ids = []
            for i in range(3):
                post = await self._create_post(manager, headers, content=f"p{i}")
                ids.append(post["id"])

            async with get_client(manager.app, headers) as ac:
                resp = await ac.get("/social/timeline/public?mode=latest&limit=50")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["feed_mode"], "latest")
                returned = [p["id"] for p in body["posts"]]
                # Newest first: the created order reversed.
                self.assertEqual(returned[: len(ids)], list(reversed(ids)))

    async def test_unknown_mode_defaults_to_ranked(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            headers, _, _ = await self._register_user(manager)
            await self._create_post(manager, headers, content="hi")

            async with get_client(manager.app, headers) as ac:
                resp = await ac.get("/social/timeline/public?mode=bogus")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["feed_mode"], "ranked")

    async def test_trending_excludes_posts_older_than_window(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            headers, _, _ = await self._register_user(manager)

            recent = await self._create_post(manager, headers, content="recent")
            old = await self._create_post(manager, headers, content="old")
            await self._set_created_at(
                old["id"], datetime.now(timezone.utc) - timedelta(hours=48)
            )

            async with get_client(manager.app, headers) as ac:
                resp = await ac.get("/social/timeline/public?mode=trending&limit=50")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["feed_mode"], "trending")
                returned = {p["id"] for p in body["posts"]}
                self.assertIn(recent["id"], returned)
                self.assertNotIn(old["id"], returned)

    async def test_trending_orders_by_engagement_not_recency(self):
        """Trending must surface the most-engaged post, not merely the newest.

        This is what makes trending visibly differ from latest: an older but
        highly-engaged post outranks a brand-new empty one.
        """
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            headers, _, _ = await self._register_user(manager)

            # "popular" created first (older), then a newer empty post.
            popular = await self._create_post(manager, headers, content="popular")
            newest = await self._create_post(manager, headers, content="newest")

            now = datetime.now(timezone.utc)
            # Both well inside the 24h trending window; popular is older.
            await self._set_created_at(popular["id"], now - timedelta(hours=6))
            await self._set_created_at(newest["id"], now - timedelta(minutes=5))
            await self._bump_counters(
                popular["id"], reaction_count=80, reply_count=20, repost_count=10
            )

            async with get_client(manager.app, headers) as ac:
                trending = await ac.get(
                    "/social/timeline/public?mode=trending&limit=50"
                )
                self.assertEqual(trending.status_code, 200, trending.text)
                t_ids = [p["id"] for p in trending.json()["posts"]]
                self.assertIn(popular["id"], t_ids)
                self.assertIn(newest["id"], t_ids)
                # Trending: the engaged (older) post leads the empty newer one.
                self.assertLess(t_ids.index(popular["id"]), t_ids.index(newest["id"]))

                # Latest, by contrast, puts the newest post first — proving the
                # two modes produce genuinely different orderings.
                latest = await ac.get("/social/timeline/public?mode=latest&limit=50")
                self.assertEqual(latest.status_code, 200, latest.text)
                l_ids = [p["id"] for p in latest.json()["posts"]]
                self.assertLess(l_ids.index(newest["id"]), l_ids.index(popular["id"]))

    async def test_ranked_orders_by_engagement_for_equal_recency(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            headers, _, _ = await self._register_user(manager)

            low = await self._create_post(manager, headers, content="low")
            high = await self._create_post(manager, headers, content="high")

            # Pin both to the same timestamp so recency cancels out, then give
            # the (older-id) "low" post far more engagement.
            ts = datetime.now(timezone.utc)
            await self._set_created_at(low["id"], ts)
            await self._set_created_at(high["id"], ts)
            await self._bump_counters(low["id"], like_count=50, reaction_count=50)

            async with get_client(manager.app, headers) as ac:
                resp = await ac.get("/social/timeline/public?mode=ranked&limit=50")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["feed_mode"], "ranked")
                returned = [p["id"] for p in body["posts"]]
                self.assertIn(low["id"], returned)
                self.assertIn(high["id"], returned)
                # Higher-engagement post ranks ahead of the newer empty one.
                self.assertLess(returned.index(low["id"]), returned.index(high["id"]))

    async def test_promoted_post_injected_and_impressions_increment(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            headers, uid, _ = await self._register_user(manager)

            # A handful of ordinary posts, then a promoted one created first so
            # recency alone would bury it.
            promoted = await self._create_post(manager, headers, content="promo me")
            await self._set_created_at(
                promoted["id"], datetime.now(timezone.utc) - timedelta(hours=10)
            )
            for i in range(3):
                await self._create_post(manager, headers, content=f"newer {i}")

            await self._promote(promoted["id"], uid, tier="premium", hours=168)

            async with get_client(manager.app, headers) as ac:
                resp = await ac.get("/social/timeline/public?mode=ranked&limit=50")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                returned = [p["id"] for p in body["posts"]]
                self.assertIn(promoted["id"], returned)
                # Injected at the front of the ranked feed.
                self.assertEqual(returned[0], promoted["id"])

            # Showing the promoted post recorded an impression.
            impressions = await self._promotion_impressions(promoted["id"])
            self.assertIsNotNone(impressions)
            self.assertGreaterEqual(impressions, 1)

    async def test_friends_timeline_accepts_mode(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            a_headers, a_id, _ = await self._register_user(manager)
            b_headers, b_id, _ = await self._register_user(manager)

            # Establish a mutual follow (a<->b are "friends").
            async with get_client(manager.app, a_headers) as ac:
                r = await ac.post("/social/follow", json={"user_id": b_id})
                self.assertEqual(r.status_code, 200, r.text)
            async with get_client(manager.app, b_headers) as ac:
                r = await ac.post("/social/follow", json={"user_id": a_id})
                self.assertEqual(r.status_code, 200, r.text)

            # b authors a few posts that a should see in the friends feed.
            ids = []
            for i in range(3):
                post = await self._create_post(manager, b_headers, content=f"f{i}")
                ids.append(post["id"])

            async with get_client(manager.app, a_headers) as ac:
                # latest mode echoes feed_mode and returns newest-first.
                resp = await ac.get("/social/timeline/friends?mode=latest&limit=50")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["feed_mode"], "latest")
                returned = [p["id"] for p in body["posts"]]
                for pid in ids:
                    self.assertIn(pid, returned)
                present = [pid for pid in returned if pid in ids]
                self.assertEqual(present, sorted(ids, reverse=True))

                # An unknown mode coerces to ranked.
                resp2 = await ac.get("/social/timeline/friends?mode=bogus&limit=50")
                self.assertEqual(resp2.status_code, 200, resp2.text)
                self.assertEqual(resp2.json()["feed_mode"], "ranked")

                # Default (no mode) is ranked too.
                resp3 = await ac.get("/social/timeline/friends?limit=50")
                self.assertEqual(resp3.status_code, 200, resp3.text)
                self.assertEqual(resp3.json()["feed_mode"], "ranked")


if __name__ == "__main__":
    unittest.main()
