"""
Tests for the deleted/expired post error response (POST_TYPES feature 5).

When a post no longer exists, ``GET /social/posts/{id}`` returns HTTP 410
Gone with a structured reason (deleted by author/admin, or expired) instead
of a bare 404 — and a never-existed ID still returns 404.

Covers:
- Deleting your own post → 410 ``deleted_by_author`` with the author username
  (public post) and a ``deleted_at`` timestamp.
- An admin deleting another user's post → 410 ``deleted_by_admin``.
- An expired disappearing post → 410 ``expired``.
- An ID that never existed → 404.
- A deleted *private* post does not leak the author username.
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
from txwtf.core import social, gen_user
from txwtf.core.model import Post, PostGoneReason, User
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestPostGoneAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for the 410 Gone error response on missing posts."""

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

    # ------------------------------------------------------------------ tests

    async def test_deleted_by_author_returns_410(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, _, author_username = await self._register_user(manager)
            viewer_headers, _, _ = await self._register_user(manager)

            created = await self._create_post(manager, author_headers, content="bye")
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                d = await ac.delete(f"/social/posts/{post_id}")
                self.assertEqual(d.status_code, 200, d.text)

            async with get_client(manager.app, viewer_headers) as ac:
                resp = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(resp.status_code, 410, resp.text)
                detail = resp.json()["detail"]
                self.assertEqual(
                    detail["reason"], PostGoneReason.DELETED_BY_AUTHOR.value
                )
                self.assertEqual(detail["error"], "post_gone")
                self.assertTrue(detail["message"])
                self.assertIsNotNone(detail["deleted_at"])
                self.assertEqual(detail["author_username"], author_username)

    async def test_deleted_by_admin_returns_410(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            admin_headers, admin_id, _ = await self._register_user(manager)  # id==1
            author_headers, _, _ = await self._register_user(manager)
            viewer_headers, _, _ = await self._register_user(manager)

            created = await self._create_post(manager, author_headers, content="oops")
            post_id = created["id"]

            # Admin (non-author) hard-removes another user's post via core logic.
            async with get_session(self._app._engine, user_id=admin_id) as session:
                await social.delete_post(
                    session=session,
                    post_id=post_id,
                    user_id=admin_id,
                    is_admin=True,
                )

            async with get_client(manager.app, viewer_headers) as ac:
                resp = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(resp.status_code, 410, resp.text)
                detail = resp.json()["detail"]
                self.assertEqual(
                    detail["reason"], PostGoneReason.DELETED_BY_ADMIN.value
                )

    async def test_expired_returns_410(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            viewer_headers, _, _ = await self._register_user(manager)

            async with get_client(manager.app, author_headers) as ac:
                created = await ac.post(
                    "/social/posts",
                    json={
                        "content": "poof",
                        "visibility": "public",
                        "expires_in": 3600,
                    },
                )
                self.assertEqual(created.status_code, 200, created.text)
                post_id = created.json()["id"]

            # Hard-delete via expiry.
            async with get_session(self._app._engine) as session:
                deleted = await social.expire_post(session, post_id, emit_event=False)
                self.assertTrue(deleted)

            async with get_client(manager.app, viewer_headers) as ac:
                resp = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(resp.status_code, 410, resp.text)
                detail = resp.json()["detail"]
                self.assertEqual(detail["reason"], PostGoneReason.EXPIRED.value)

    async def test_never_existed_returns_404(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            viewer_headers, _, _ = await self._register_user(manager)
            async with get_client(manager.app, viewer_headers) as ac:
                resp = await ac.get("/social/posts/999999")
                self.assertEqual(resp.status_code, 404, resp.text)

    async def test_deleted_private_post_hides_author(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            viewer_headers, _, _ = await self._register_user(manager)

            created = await self._create_post(
                manager, author_headers, content="secret", visibility="private"
            )
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                d = await ac.delete(f"/social/posts/{post_id}")
                self.assertEqual(d.status_code, 200, d.text)

            async with get_client(manager.app, viewer_headers) as ac:
                resp = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(resp.status_code, 410, resp.text)
                detail = resp.json()["detail"]
                self.assertEqual(
                    detail["reason"], PostGoneReason.DELETED_BY_AUTHOR.value
                )
                self.assertIsNone(detail["author_username"])

    async def test_deleting_post_marks_notifications_stale(self):
        """Deleting a post marks notifications that point at it as stale (with a
        gone_reason) instead of removing them, so recipients keep their history
        but a click routes to the friendly gone page (POST_TYPES feature 5)."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, _, _ = await self._register_user(manager)
            mentioned_headers, _, mentioned_username = await self._register_user(
                manager
            )

            # Author mentions the other user → creates a POST_MENTIONED
            # notification pointing at this post.
            created = await self._create_post(
                manager,
                author_headers,
                content=f"hello @{mentioned_username}",
            )
            post_id = created["id"]

            async with get_client(manager.app, mentioned_headers) as ac:
                before = await ac.get("/notifications/")
                self.assertEqual(before.status_code, 200, before.text)
                notes = before.json()["notifications"]
                target = next(
                    (n for n in notes if n.get("related_id") == post_id), None
                )
                self.assertIsNotNone(
                    target, f"expected a notification for post {post_id}: {notes}"
                )
                # Not stale while the post is live.
                self.assertFalse(target.get("stale"))
                self.assertIsNone(target.get("gone_reason"))

            # Delete the post.
            async with get_client(manager.app, author_headers) as ac:
                d = await ac.delete(f"/social/posts/{post_id}")
                self.assertEqual(d.status_code, 200, d.text)

            # The mention notification is retained but flagged stale.
            async with get_client(manager.app, mentioned_headers) as ac:
                after = await ac.get("/notifications/")
                self.assertEqual(after.status_code, 200, after.text)
                notes_after = after.json()["notifications"]
                target_after = next(
                    (n for n in notes_after if n.get("related_id") == post_id),
                    None,
                )
                self.assertIsNotNone(
                    target_after,
                    f"notification for deleted post {post_id} should be "
                    f"retained: {notes_after}",
                )
                self.assertTrue(
                    target_after.get("stale"),
                    f"notification should be flagged stale: {target_after}",
                )
                self.assertEqual(
                    target_after.get("gone_reason"),
                    "deleted_by_author",
                )

    async def test_expiring_post_marks_notifications_stale(self):
        """Hard-deleting an expired disappearing post marks notifications that
        reference it as stale with an ``expired`` reason (POST_TYPES feat 5)."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, _, _ = await self._register_user(manager)
            mentioned_headers, _, mentioned_username = await self._register_user(
                manager
            )

            created = await self._create_post(
                manager,
                author_headers,
                content=f"poof @{mentioned_username}",
            )
            post_id = created["id"]

            async with get_client(manager.app, mentioned_headers) as ac:
                before = await ac.get("/notifications/")
                self.assertTrue(
                    any(
                        n.get("related_id") == post_id
                        for n in before.json()["notifications"]
                    )
                )

            # Expire (hard-delete) the post directly.
            async with get_session(self._app._engine) as session:
                deleted = await social.expire_post(session, post_id, emit_event=False)
                self.assertTrue(deleted)

            async with get_client(manager.app, mentioned_headers) as ac:
                after = await ac.get("/notifications/")
                target_after = next(
                    (
                        n
                        for n in after.json()["notifications"]
                        if n.get("related_id") == post_id
                    ),
                    None,
                )
                self.assertIsNotNone(
                    target_after,
                    "expired-post notification should be retained",
                )
                self.assertTrue(target_after.get("stale"))
                self.assertEqual(target_after.get("gone_reason"), "expired")


if __name__ == "__main__":
    unittest.main()
