"""Anonymous routes return only public content.

The unauthenticated social routes (the public feed, a hashtag feed, a public
post and its replies, and a file's content) take no caller. The feeds and posts
open their session as the system principal and query as an anonymous viewer;
the file-content path opens with no principal at all. These tests check that
only public content comes back, that paid posts stay locked, and that the
routes do not depend on any particular account.
"""

from contextlib import asynccontextmanager
import os
import shutil
import tempfile
import unittest
import uuid
from unittest import mock

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import GroupAssociation, StorageBackendType, User, UserFile
from tests.utils import reset_test_database

TAG = "anonroutes"


class _AnonymousRoutesBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._tmp = tempfile.mkdtemp(prefix="txwtf-anon-")
        self._env = mock.patch.dict(
            os.environ,
            {"TXWTF_STORAGE_BACKEND": "filesystem", "TXWTF_STORAGE_PATH": self._tmp},
        )
        self._env.start()
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()
        self._env.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    @asynccontextmanager
    async def _client(self, manager, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with AsyncClient(
            transport=ASGITransport(app=manager.app),
            base_url="http://localhost",
            headers=headers,
        ) as ac:
            yield ac

    async def _register_and_login(self, manager, default_group=True):
        fake = gen_user()
        async with self._client(manager) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": fake.username,
                    "password": fake.password,
                    "verify_password": fake.password,
                    "name": fake.name,
                    "email": fake.email,
                    "add_user_to_default_group": default_group,
                },
            )
            self.assertEqual(reg.status_code, 200, reg.text)
            login = await ac.post(
                "/user/login",
                json={"username": fake.username, "password": fake.password},
            )
            self.assertEqual(login.status_code, 200, login.text)
        async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as session:
            user = (
                await session.exec(select(User).where(User.username == fake.username))
            ).one()
        return user.id, login.json()["token"]

    async def _post(self, manager, token, content, visibility="public", **extra):
        async with self._client(manager, token) as ac:
            resp = await ac.post(
                "/social/posts",
                json={"content": content, "visibility": visibility, **extra},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            return resp.json()["id"]

    async def _delete(self, manager, token, post_id):
        async with self._client(manager, token) as ac:
            resp = await ac.delete(f"/social/posts/{post_id}")
            self.assertEqual(resp.status_code, 200, resp.text)

    async def _seed_posts(self, manager):
        """An author's posts in every visibility, all carrying the same tag.

        Returns the token and a dict of post ids. The first account (the one
        registration makes an admin) follows the author, so a route that ran
        as that account would see the followers-only post.
        """
        _first_id, first_token = await self._register_and_login(manager)
        author_id, author_token = await self._register_and_login(manager)
        async with self._client(manager, first_token) as ac:
            resp = await ac.post("/social/follow", json={"user_id": author_id})
            self.assertEqual(resp.status_code, 200, resp.text)

        ids = {}
        ids["public"] = await self._post(manager, author_token, f"open post #{TAG}")
        ids["followers"] = await self._post(
            manager, author_token, f"followers secret #{TAG}", "followers"
        )
        ids["private"] = await self._post(
            manager, author_token, f"private secret #{TAG}", "private"
        )
        ids["unlisted"] = await self._post(
            manager, author_token, f"unlisted secret #{TAG}", "unlisted"
        )
        ids["deleted"] = await self._post(
            manager, author_token, f"deleted secret #{TAG}"
        )
        await self._delete(manager, author_token, ids["deleted"])
        ids["paid"] = await self._post(
            manager,
            author_token,
            f"paid secret #{TAG}",
            is_paid_content=True,
            price_scrip="100",
        )
        return author_id, author_token, ids


class TestAnonymousPosts(_AnonymousRoutesBase):
    async def test_a_public_post_loads_and_the_rest_are_refused(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _author, _token, ids = await self._seed_posts(manager)
            async with self._client(manager) as ac:
                ok = await ac.get(f"/social/posts/{ids['public']}/public")
                self.assertEqual(ok.status_code, 200, ok.text)
                self.assertIn("open post", ok.json()["content"])

                # Posts an anonymous viewer may not see look missing; an
                # unlisted one is visible by link but not served here.
                for name, status in (
                    ("followers", 404),
                    ("private", 404),
                    ("deleted", 404),
                    ("unlisted", 403),
                ):
                    resp = await ac.get(f"/social/posts/{ids[name]}/public")
                    self.assertEqual(resp.status_code, status, (name, resp.text))
                    self.assertNotIn("secret", resp.text)

                paid = await ac.get(f"/social/posts/{ids['paid']}/public")
                self.assertEqual(paid.status_code, 200, paid.text)
                self.assertTrue(paid.json()["is_locked"])
                self.assertNotIn("secret", paid.text)

    async def test_the_public_feed_lists_only_public_posts(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _author, _token, ids = await self._seed_posts(manager)
            async with self._client(manager) as ac:
                for mode in ("latest", "ranked"):
                    feed = await ac.get(
                        "/social/timeline/public/feed",
                        params={"mode": mode, "limit": 100},
                    )
                    self.assertEqual(feed.status_code, 200, feed.text)
                    posts = {p["id"]: p for p in feed.json()["posts"]}
                    self.assertIn(ids["public"], posts)
                    for name in ("followers", "private", "unlisted", "deleted"):
                        self.assertNotIn(ids[name], posts, (mode, name))
                    self.assertTrue(posts[ids["paid"]]["is_locked"])
                    self.assertNotIn("secret", feed.text)

    async def test_the_hashtag_feed_lists_only_public_posts_and_locks_paid_ones(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _author, _token, ids = await self._seed_posts(manager)
            async with self._client(manager) as ac:
                feed = await ac.get(
                    f"/social/hashtags/{TAG}/feed", params={"limit": 50}
                )
                self.assertEqual(feed.status_code, 200, feed.text)
                posts = {p["id"]: p for p in feed.json()["posts"]}
                self.assertEqual(set(posts), {ids["public"], ids["paid"]})
                paid = posts[ids["paid"]]
                self.assertTrue(paid["is_locked"])
                self.assertIsNone(paid["content_html"])
                self.assertIsNone(paid["attachments"])
                self.assertNotIn("secret", feed.text)

                # The page size equals the number of public posts, so a total
                # that counted the others would claim there is more.
                page = await ac.get(f"/social/hashtags/{TAG}/feed", params={"limit": 2})
                self.assertEqual(page.status_code, 200, page.text)
                self.assertFalse(page.json()["has_more"])

    async def test_replies_list_only_public_replies(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _author, author_token, ids = await self._seed_posts(manager)
            _replier, replier_token = await self._register_and_login(manager)
            parent = ids["public"]
            reply_ids = {
                "public": await self._post(
                    manager, replier_token, "open reply", reply_to_id=parent
                ),
                "followers": await self._post(
                    manager,
                    author_token,
                    "followers secret reply",
                    "followers",
                    reply_to_id=parent,
                ),
                "private": await self._post(
                    manager,
                    author_token,
                    "private secret reply",
                    "private",
                    reply_to_id=parent,
                ),
                "deleted": await self._post(
                    manager, replier_token, "deleted secret reply", reply_to_id=parent
                ),
            }
            await self._delete(manager, replier_token, reply_ids["deleted"])

            async with self._client(manager) as ac:
                resp = await ac.get(f"/social/posts/{parent}/replies/public")
                self.assertEqual(resp.status_code, 200, resp.text)
                listed = [r["id"] for r in resp.json()["replies"]]
                self.assertEqual(listed, [reply_ids["public"]])
                self.assertNotIn("secret", resp.text)

                for name, status in (
                    ("followers", 404),
                    ("private", 404),
                    ("deleted", 404),
                    ("unlisted", 403),
                ):
                    resp = await ac.get(f"/social/posts/{ids[name]}/replies/public")
                    self.assertEqual(resp.status_code, status, (name, resp.text))

    async def test_the_routes_do_not_run_as_the_first_account(self):
        """The first account can lose its admin rights without breaking them."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            first_id, _ = await self._register_and_login(manager, default_group=False)
            async with get_session(
                self._app._engine, user_id=SYSTEM_USER_ID
            ) as session:
                first = await session.get(User, first_id)
                first.is_admin = False
                session.add(first)
                memberships = await session.exec(
                    select(GroupAssociation).where(GroupAssociation.user_id == first_id)
                )
                for membership in memberships.all():
                    await session.delete(membership)
                await session.commit()

            _author_id, author_token = await self._register_and_login(manager)
            post_id = await self._post(manager, author_token, f"open post #{TAG}")
            await self._post(manager, author_token, "open reply", reply_to_id=post_id)

            async with self._client(manager) as ac:
                for url in (
                    "/social/timeline/public/feed",
                    f"/social/hashtags/{TAG}/feed",
                    f"/social/posts/{post_id}/public",
                    f"/social/posts/{post_id}/replies/public",
                ):
                    resp = await ac.get(url)
                    self.assertEqual(resp.status_code, 200, (url, resp.text))


class TestAnonymousFileContent(_AnonymousRoutesBase):
    async def _seed_file(self, owner_id, *, is_private, is_global, deleted=False):
        key = f"2026/12/08/{owner_id}/{uuid.uuid4().hex[:8]}_file.png"
        full = os.path.join(self._tmp, key)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(b"file bytes")
        async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as session:
            row = UserFile(
                user_id=owner_id,
                original_name="file.png",
                mime_type="image/png",
                file_size=10,
                storage_backend=StorageBackendType.FILESYSTEM,
                storage_key=key,
                checksum_sha256="0" * 64,
                is_private=is_private,
                is_global=is_global,
                deleted=deleted,
            )
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row.id

    async def test_only_public_global_files_load_anonymously(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            owner_id, owner_token = await self._register_and_login(manager)
            public = await self._seed_file(owner_id, is_private=False, is_global=True)
            private = await self._seed_file(owner_id, is_private=True, is_global=False)
            private_global = await self._seed_file(
                owner_id, is_private=True, is_global=True
            )
            owned = await self._seed_file(owner_id, is_private=False, is_global=False)
            deleted = await self._seed_file(
                owner_id, is_private=False, is_global=True, deleted=True
            )

            async with self._client(manager) as ac:
                ok = await ac.get(f"/social/files/{public}/content")
                self.assertEqual(ok.status_code, 200, ok.text)
                self.assertEqual(ok.content, b"file bytes")

                for file_id in (private, private_global, owned):
                    resp = await ac.get(f"/social/files/{file_id}/content")
                    self.assertEqual(resp.status_code, 401, (file_id, resp.text))
                    self.assertNotIn(b"file bytes", resp.content)

                gone = await ac.get(f"/social/files/{deleted}/content")
                self.assertEqual(gone.status_code, 404, gone.text)

            # The owner still reads their own private file.
            async with self._client(manager, owner_token) as ac:
                mine = await ac.get(f"/social/files/{private}/content")
                self.assertEqual(mine.status_code, 200, mine.text)


if __name__ == "__main__":
    unittest.main()
