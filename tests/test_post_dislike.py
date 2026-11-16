"""
Tests for the dislike / scoring system (POST_TYPES feature 7).

A post may receive a private thumbs-down. Dislikes are stored as a reserved
``__dislike__`` emoji reaction, counted via ``Post.dislike_count``, kept out of
the public reaction summary, and are mutually exclusive with a like. Each
viewer has a ``read_level`` content-filter threshold; posts whose net score
(likes minus dislikes) falls below it are hidden from their timelines unless the
post is promoted or the viewer authored it.

Covers:
- ``POST /social/posts/{id}/dislike`` sets ``dislike_count`` and creates a
  ``__dislike__`` reaction (idempotent).
- Like/dislike mutual exclusivity in both directions, with correct counters.
- Dislikes are excluded from ``GET /social/posts/{id}/reactions`` and from a
  post's ``user_has_reacted`` signal.
- ``DELETE /social/posts/{id}/dislike`` clears the dislike.
- ``GET``/``PUT /social/settings/read-level`` round-trips and clamps.
- The read-level filter hides low-scoring posts on timelines, but promoted
  posts and the viewer's own posts bypass it.
- The generic reaction endpoint rejects the reserved ``__dislike__`` emoji.
"""

from contextlib import asynccontextmanager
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
from txwtf.core.model import Emoji, Post, Reaction, User
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestPostDislikeAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for the dislike/scoring endpoints and read-level filtering."""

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

    async def _post_counts(self, post_id):
        async with get_session(self._app._engine) as session:
            post = (await session.exec(select(Post).where(Post.id == post_id))).first()
            return post.like_count, post.dislike_count, post.reaction_count

    async def _active_dislike_rows(self, post_id):
        async with get_session(self._app._engine) as session:
            emoji = (
                await session.exec(
                    select(Emoji).where(Emoji.name == social.RESERVED_DISLIKE_EMOJI)
                )
            ).first()
            if emoji is None:
                return []
            rows = await session.exec(
                select(Reaction).where(
                    Reaction.post_id == post_id,
                    Reaction.emoji_id == emoji.id,
                    Reaction.deleted == False,
                )
            )
            return list(rows.all())

    async def _set_is_promoted(self, post_id, value=True):
        async with get_session(self._app._engine) as session:
            await session.exec(
                update(Post).where(Post.id == post_id).values(is_promoted=value)
            )
            await session.commit()

    # ------------------------------------------------------------------ tests

    async def test_dislike_sets_count_and_reaction(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, _, _ = await self._register_user(manager)
            disliker_headers, disliker_id, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers, content="meh")
            post_id = post["id"]

            async with get_client(manager.app, disliker_headers) as ac:
                resp = await ac.post(f"/social/posts/{post_id}/dislike")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertTrue(resp.json()["disliked"])

                # Idempotent: a second dislike is a no-op.
                resp2 = await ac.post(f"/social/posts/{post_id}/dislike")
                self.assertEqual(resp2.status_code, 200, resp2.text)

            like_count, dislike_count, _ = await self._post_counts(post_id)
            self.assertEqual(dislike_count, 1)
            self.assertEqual(like_count, 0)
            rows = await self._active_dislike_rows(post_id)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0].user_id, disliker_id)

    async def test_like_and_dislike_are_mutually_exclusive(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            actor_headers, _, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers)
            post_id = post["id"]

            async with get_client(manager.app, actor_headers) as ac:
                # Like first.
                like = await ac.post(
                    f"/social/posts/{post_id}/reactions", json={"emoji": "heart"}
                )
                self.assertEqual(like.status_code, 200, like.text)
                like_count, dislike_count, reaction_count = await self._post_counts(
                    post_id
                )
                self.assertEqual(like_count, 1)
                self.assertEqual(reaction_count, 1)
                self.assertEqual(dislike_count, 0)

                # Disliking clears the like.
                dislike = await ac.post(f"/social/posts/{post_id}/dislike")
                self.assertEqual(dislike.status_code, 200, dislike.text)
                like_count, dislike_count, reaction_count = await self._post_counts(
                    post_id
                )
                self.assertEqual(like_count, 0)
                self.assertEqual(reaction_count, 0)
                self.assertEqual(dislike_count, 1)

                # Liking again clears the dislike.
                like2 = await ac.post(
                    f"/social/posts/{post_id}/reactions", json={"emoji": "heart"}
                )
                self.assertEqual(like2.status_code, 200, like2.text)
                like_count, dislike_count, reaction_count = await self._post_counts(
                    post_id
                )
                self.assertEqual(like_count, 1)
                self.assertEqual(reaction_count, 1)
                self.assertEqual(dislike_count, 0)
                self.assertEqual(len(await self._active_dislike_rows(post_id)), 0)

    async def test_non_heart_reaction_is_sentiment_neutral(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            actor_headers, _, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers)
            post_id = post["id"]

            async with get_client(manager.app, actor_headers) as ac:
                # A non-heart reaction is engagement-only: reaction_count goes
                # up but the sentiment like_count stays 0.
                react = await ac.post(
                    f"/social/posts/{post_id}/reactions", json={"emoji": "cry"}
                )
                self.assertEqual(react.status_code, 200, react.text)
                like_count, dislike_count, reaction_count = await self._post_counts(
                    post_id
                )
                self.assertEqual(like_count, 0)
                self.assertEqual(reaction_count, 1)
                self.assertEqual(dislike_count, 0)

                # Disliking still clears the engagement reaction (mutual
                # exclusivity) without ever having touched like_count.
                dislike = await ac.post(f"/social/posts/{post_id}/dislike")
                self.assertEqual(dislike.status_code, 200, dislike.text)
                like_count, dislike_count, reaction_count = await self._post_counts(
                    post_id
                )
                self.assertEqual(like_count, 0)
                self.assertEqual(reaction_count, 0)
                self.assertEqual(dislike_count, 1)

    async def test_dislike_hidden_from_public_summary_and_reacted_flag(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            disliker_headers, _, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers)
            post_id = post["id"]

            async with get_client(manager.app, disliker_headers) as ac:
                await ac.post(f"/social/posts/{post_id}/dislike")

                # Public reaction summary does not surface the dislike.
                summary = await ac.get(f"/social/posts/{post_id}/reactions")
                self.assertEqual(summary.status_code, 200, summary.text)
                names = {r.get("emoji") or r.get("name") for r in summary.json()}
                self.assertNotIn(social.RESERVED_DISLIKE_EMOJI, names)

                # The disliker has NOT "reacted" (a dislike is not a like), but
                # the dislike state is reported separately.
                detail = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                d = detail.json()
                self.assertFalse(d["user_has_reacted"])
                self.assertTrue(d["user_has_disliked"])

    async def test_dislike_count_and_score_are_author_only(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            disliker_headers, _, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers)
            post_id = post["id"]

            async with get_client(manager.app, disliker_headers) as ac:
                await ac.post(f"/social/posts/{post_id}/dislike")
                # A non-author cannot see the private dislike total / score.
                other = (await ac.get(f"/social/posts/{post_id}")).json()
                self.assertIsNone(other["dislike_count"])
                self.assertIsNone(other["score"])

            async with get_client(manager.app, author_headers) as ac:
                mine = (await ac.get(f"/social/posts/{post_id}")).json()
                self.assertEqual(mine["dislike_count"], 1)
                self.assertEqual(mine["score"], -1)

    async def test_undislike_clears(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            disliker_headers, _, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers)
            post_id = post["id"]

            async with get_client(manager.app, disliker_headers) as ac:
                await ac.post(f"/social/posts/{post_id}/dislike")
                resp = await ac.delete(f"/social/posts/{post_id}/dislike")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertFalse(resp.json()["disliked"])

                detail = (await ac.get(f"/social/posts/{post_id}")).json()
                self.assertFalse(detail["user_has_disliked"])

            _, dislike_count, _ = await self._post_counts(post_id)
            self.assertEqual(dislike_count, 0)
            self.assertEqual(len(await self._active_dislike_rows(post_id)), 0)

    async def test_read_level_get_set_and_clamp(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            headers, _, _ = await self._register_user(manager)

            async with get_client(manager.app, headers) as ac:
                got = await ac.get("/social/settings/read-level")
                self.assertEqual(got.status_code, 200, got.text)
                self.assertEqual(got.json()["read_level"], social.DEFAULT_READ_LEVEL)

                upd = await ac.put(
                    "/social/settings/read-level", json={"read_level": 5}
                )
                self.assertEqual(upd.status_code, 200, upd.text)
                self.assertEqual(upd.json()["read_level"], 5)
                self.assertEqual(
                    (await ac.get("/social/settings/read-level")).json()["read_level"],
                    5,
                )

                # Out-of-range values clamp to the supported bounds.
                hi = await ac.put(
                    "/social/settings/read-level", json={"read_level": 9999}
                )
                self.assertEqual(hi.json()["read_level"], social.MAX_READ_LEVEL)
                lo = await ac.put(
                    "/social/settings/read-level", json={"read_level": -9999}
                )
                self.assertEqual(lo.json()["read_level"], social.MIN_READ_LEVEL)

    async def test_read_level_filters_timeline(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            disliker_headers, _, _ = await self._register_user(manager)
            viewer_headers, _, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers, content="filter me")
            post_id = post["id"]

            # One dislike drives the net score to -1.
            async with get_client(manager.app, disliker_headers) as ac:
                await ac.post(f"/social/posts/{post_id}/dislike")

            async def public_ids(headers):
                async with get_client(manager.app, headers) as ac:
                    resp = await ac.get("/social/timeline/public", params={"limit": 50})
                    self.assertEqual(resp.status_code, 200, resp.text)
                    return {p["id"] for p in resp.json()["posts"]}

            # Default read level (-3) keeps a score of -1 visible.
            self.assertIn(post_id, await public_ids(viewer_headers))

            # Raise the viewer's threshold to 0 → the -1 post is filtered out.
            async with get_client(manager.app, viewer_headers) as ac:
                await ac.put("/social/settings/read-level", json={"read_level": 0})
            self.assertNotIn(post_id, await public_ids(viewer_headers))

            # A promoted post bypasses the filter and reappears.
            await self._set_is_promoted(post_id, True)
            self.assertIn(post_id, await public_ids(viewer_headers))
            await self._set_is_promoted(post_id, False)
            self.assertNotIn(post_id, await public_ids(viewer_headers))

            # The author always sees their own low-scoring post regardless of
            # their own (raised) read level.
            async with get_client(manager.app, author_headers) as ac:
                await ac.put("/social/settings/read-level", json={"read_level": 0})
            self.assertIn(post_id, await public_ids(author_headers))

    async def test_generic_reaction_endpoint_rejects_reserved_dislike(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            actor_headers, _, _ = await self._register_user(manager)

            post = await self._create_post(manager, author_headers)
            post_id = post["id"]

            async with get_client(manager.app, actor_headers) as ac:
                resp = await ac.post(
                    f"/social/posts/{post_id}/reactions",
                    json={"emoji": social.RESERVED_DISLIKE_EMOJI},
                )
                self.assertEqual(resp.status_code, 400, resp.text)

    async def test_dislike_score_on_user_and_hashtag_timelines(self):
        """The author's private dislike_count/score must surface on their own
        profile timeline and the hashtag timeline, and stay hidden from a
        different viewer (feature 7 parity)."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, author_id, _ = await self._register_user(manager)
            disliker_headers, _, _ = await self._register_user(manager)

            post = await self._create_post(
                manager, author_headers, content="rate me #scored"
            )
            post_id = post["id"]

            async with get_client(manager.app, disliker_headers) as ac:
                await ac.post(f"/social/posts/{post_id}/dislike")

            def _find(body):
                return next(p for p in body["posts"] if p["id"] == post_id)

            # Author sees their private dislike total/score on BOTH timelines.
            async with get_client(manager.app, author_headers) as ac:
                ut = await ac.get(f"/social/timeline/user/{author_id}")
                self.assertEqual(ut.status_code, 200, ut.text)
                mine = _find(ut.json())
                self.assertEqual(mine["dislike_count"], 1)
                self.assertEqual(mine["score"], -1)

                ht = await ac.get("/social/timeline/tag/scored")
                self.assertEqual(ht.status_code, 200, ht.text)
                mine_tag = _find(ht.json())
                self.assertEqual(mine_tag["dislike_count"], 1)
                self.assertEqual(mine_tag["score"], -1)

            # A different viewer never sees the private totals on either feed.
            async with get_client(manager.app, disliker_headers) as ac:
                ut2 = await ac.get(f"/social/timeline/user/{author_id}")
                other = _find(ut2.json())
                self.assertIsNone(other["dislike_count"])
                self.assertIsNone(other["score"])

                ht2 = await ac.get("/social/timeline/tag/scored")
                other_tag = _find(ht2.json())
                self.assertIsNone(other_tag["dislike_count"])
                self.assertIsNone(other_tag["score"])


if __name__ == "__main__":
    unittest.main()
