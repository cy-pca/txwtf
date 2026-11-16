"""
Tests for admins acting on other users' posts through the API.

``DELETE /social/posts/{id}`` and ``DELETE /social/posts/{id}/expiration`` let
the author act on their own post. A caller holding the ADMIN post permission
(``SocialPostDelete`` / ``SocialPostUpdate``), either a super-admin
(``User.is_admin``) or a member of a group granted it, may act on anyone's.

Covers:
- A super-admin deletes another user's post: 200, then 410 ``deleted_by_admin``.
- A non-admin in a group granted SocialPostDelete does the same.
- An ordinary user still gets 403, and the post is still there.
- The author deleting their own post is still ``deleted_by_author``.
- Removing another user's post expiration: a super-admin may, an ordinary
  user still gets 403.
"""

from contextlib import asynccontextmanager
import unittest
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import add_group_permission, add_user_to_group, create_group, gen_user
from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session
from txwtf.core.model import PostGoneReason, User
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestAdminPostModeration(unittest.IsolatedAsyncioTestCase):
    """Admins deleting, and removing the expiration of, others' posts."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_user(self, manager, is_admin=False):
        """Register and log in a user, with User.is_admin set as asked.
        Returns (headers, user_id)."""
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

        # The first registration is bootstrapped as a super-admin; set the flag
        # explicitly so each test says who is one.
        async with get_session(self._app._engine) as session:
            user = (
                await session.exec(select(User).where(User.username == username))
            ).first()
            user.is_admin = is_admin
            session.add(user)
            await session.commit()
            uid = user.id

        return {"Authorization": f"Bearer {token}"}, uid

    async def _create_post(self, manager, headers, **extra):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                "/social/posts",
                json={"content": "a post", "visibility": "public", **extra},
            )
            assert resp.status_code == 200, resp.text
            return resp.json()["id"]

    async def _grant_to_new_group(self, user_id, codes):
        """Make a group holding ``codes`` and put ``user_id`` in it."""
        async with get_session(self._app._engine, user_id=0) as session:
            group = await create_group(session, f"moderators_{uuid4().hex[:8]}")
            await add_group_permission(session, group.id, codes)
            await add_user_to_group(session, group.id, user_id)

    async def _gone_reason(self, manager, headers, post_id):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.get(f"/social/posts/{post_id}")
            self.assertEqual(resp.status_code, 410, resp.text)
            return resp.json()["detail"]["reason"]

    async def test_super_admin_deletes_another_users_post(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            admin, _ = await self._register_user(manager, is_admin=True)
            author, _ = await self._register_user(manager)
            viewer, _ = await self._register_user(manager)
            post_id = await self._create_post(manager, author)

            async with get_client(manager.app, admin) as ac:
                resp = await ac.delete(f"/social/posts/{post_id}")
                self.assertEqual(resp.status_code, 200, resp.text)

            self.assertEqual(
                await self._gone_reason(manager, viewer, post_id),
                PostGoneReason.DELETED_BY_ADMIN.value,
            )

    async def test_group_granted_post_delete_may_delete(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager, is_admin=True)
            moderator, moderator_id = await self._register_user(manager)
            author, _ = await self._register_user(manager)
            post_id = await self._create_post(manager, author)
            await self._grant_to_new_group(
                moderator_id, [PermissionCode.SocialPostDelete]
            )

            async with get_client(manager.app, moderator) as ac:
                resp = await ac.delete(f"/social/posts/{post_id}")
                self.assertEqual(resp.status_code, 200, resp.text)

            self.assertEqual(
                await self._gone_reason(manager, author, post_id),
                PostGoneReason.DELETED_BY_ADMIN.value,
            )

    async def test_ordinary_user_still_cannot_delete(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager, is_admin=True)
            author, _ = await self._register_user(manager)
            other, _ = await self._register_user(manager)
            post_id = await self._create_post(manager, author)

            async with get_client(manager.app, other) as ac:
                resp = await ac.delete(f"/social/posts/{post_id}")
                self.assertEqual(resp.status_code, 403, resp.text)
                still = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(still.status_code, 200, still.text)

    async def test_author_delete_is_still_by_author(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            # An admin deleting their own post is the author deleting it.
            admin, _ = await self._register_user(manager, is_admin=True)
            viewer, _ = await self._register_user(manager)
            post_id = await self._create_post(manager, admin)

            async with get_client(manager.app, admin) as ac:
                resp = await ac.delete(f"/social/posts/{post_id}")
                self.assertEqual(resp.status_code, 200, resp.text)

            self.assertEqual(
                await self._gone_reason(manager, viewer, post_id),
                PostGoneReason.DELETED_BY_AUTHOR.value,
            )

    async def test_remove_expiration_of_another_users_post(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            admin, _ = await self._register_user(manager, is_admin=True)
            author, _ = await self._register_user(manager)
            other, _ = await self._register_user(manager)
            post_id = await self._create_post(manager, author, expires_in=3600)

            async with get_client(manager.app, other) as ac:
                resp = await ac.delete(f"/social/posts/{post_id}/expiration")
                self.assertEqual(resp.status_code, 403, resp.text)

            async with get_client(manager.app, admin) as ac:
                resp = await ac.delete(f"/social/posts/{post_id}/expiration")
                self.assertEqual(resp.status_code, 200, resp.text)
                post = (await ac.get(f"/social/posts/{post_id}")).json()
                self.assertIsNone(post.get("expires_at"))


if __name__ == "__main__":
    unittest.main()
