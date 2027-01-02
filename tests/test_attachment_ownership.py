"""Which files a post or direct message may carry as attachments.

A post or message hands its viewers a URL for every attachment (signed when
the file is private), so attaching a file shares it. The author may attach:

- their own files;
- non-private global files (site assets every user can already read);
- non-private files shared with a group they belong to, but only into a GROUP
  post for that group or a conversation whose participants are all members.

Anything else, another user's private or non-private file, a missing id or a
deleted file, is refused with 400 and the same message. Rows attached before
this check are kept, but a private file the author doesn't own is listed as an
unavailable placeholder without a URL, and the disappearing-post/DM expiry
deletes only the author's own files.
"""

import os
import shutil
import tempfile
import unittest
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock
from unittest.mock import AsyncMock, patch

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import add_user_to_group, create_group, gen_user
from txwtf.core import social as core_social
from txwtf.core.db import get_session
from txwtf.core.model import (
    DirectMessage,
    DMAttachment,
    Post,
    PostAttachment,
    PostVisibility,
    StorageBackendType,
    UserFile,
)
from tests.utils import reset_test_database

REFUSED = "may not share it here"


class TestAttachmentOwnership(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._tmp = tempfile.mkdtemp(prefix="txwtf-attach-")
        # The tests seed files on disk, so they pin the filesystem backend
        # (the SeaweedFS lane runs with TXWTF_STORAGE_BACKEND=s3).
        self._env = mock.patch.dict(
            os.environ,
            {"TXWTF_STORAGE_BACKEND": "filesystem", "TXWTF_STORAGE_PATH": self._tmp},
        )
        self._env.start()
        self._app = create_app(jwt_secret="attachment-ownership-test-secret")

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()
        self._env.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    # -- helpers -----------------------------------------------------------

    @asynccontextmanager
    async def _app_client(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            self._manager = manager
            yield

    @asynccontextmanager
    async def _as(self, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with AsyncClient(
            transport=ASGITransport(app=self._manager.app),
            base_url="http://localhost",
            headers=headers,
        ) as ac:
            yield ac

    async def _user(self):
        """Register and log in a user; returns (user_id, token)."""
        fake = gen_user()
        async with self._as() as ac:
            resp = await ac.post(
                "/user/register",
                json={
                    "username": fake.username,
                    "password": fake.password,
                    "verify_password": fake.password,
                    "name": fake.name,
                    "email": fake.email,
                    "add_user_to_default_group": True,
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            user_id = resp.json()["id"]
            resp = await ac.post(
                "/user/login",
                json={"username": fake.username, "password": fake.password},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            return user_id, resp.json()["token"]

    async def _file(
        self,
        owner_id,
        *,
        is_private=False,
        is_global=False,
        group_id=None,
        deleted=False,
    ):
        """Store a file row (and its bytes) owned by ``owner_id``."""
        key = f"2026/12/06/{owner_id}/{uuid.uuid4().hex[:8]}_f.png"
        full = os.path.join(self._tmp, key)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(b"bytes")
        async with get_session(self._app._engine) as session:
            uf = UserFile(
                user_id=owner_id,
                original_name="f.png",
                mime_type="image/png",
                file_size=5,
                storage_backend=StorageBackendType.FILESYSTEM,
                storage_key=key,
                checksum_sha256="0" * 64,
                is_private=is_private,
                is_global=is_global,
                shared_with_group_id=group_id,
                deleted=deleted,
            )
            session.add(uf)
            await session.commit()
            await session.refresh(uf)
            return uf.id

    async def _group(self, *member_ids):
        async with get_session(self._app._engine) as session:
            group = await create_group(session, f"g-{uuid.uuid4().hex[:8]}")
            for uid in member_ids:
                await add_user_to_group(session, group.id, uid)
            return group.id

    async def _post(self, token, file_ids, **extra):
        async with self._as(token) as ac:
            return await ac.post(
                "/social/posts",
                json={"content": "with files", "attachment_ids": file_ids, **extra},
            )

    async def _conversation(self, token, *other_ids):
        async with self._as(token) as ac:
            if len(other_ids) == 1:
                resp = await ac.post(
                    "/social/dm/conversations",
                    params={"other_user_id": other_ids[0]},
                )
            else:
                resp = await ac.post(
                    "/social/dm/conversations/group",
                    json={"participant_ids": list(other_ids), "name": "chat"},
                )
            self.assertEqual(resp.status_code, 200, resp.text)
            return resp.json()["id"]

    async def _dm(self, token, conversation_id, file_ids):
        async with self._as(token) as ac:
            return await ac.post(
                f"/social/dm/conversations/{conversation_id}/messages",
                json={"content": "with files", "attachment_ids": file_ids},
            )

    def _assert_refused(self, resp):
        self.assertEqual(resp.status_code, 400, resp.text)
        self.assertIn(REFUSED, resp.text)

    async def _attachment_rows(self):
        async with get_session(self._app._engine) as session:
            posts = (await session.exec(select(PostAttachment))).all()
            dms = (await session.exec(select(DMAttachment))).all()
            return len(posts), len(dms)

    # -- posts -------------------------------------------------------------

    async def test_own_files_attach_and_private_ones_are_signed(self):
        async with self._app_client():
            a, token = await self._user()
            public = await self._file(a)
            private = await self._file(a, is_private=True)
            resp = await self._post(token, [public, private, public])
            self.assertEqual(resp.status_code, 200, resp.text)
            atts = resp.json()["attachments"]
            # Duplicates are dropped, order is kept.
            self.assertEqual([x["id"] for x in atts], [public, private])
            self.assertNotIn("sig=", atts[0]["url"])
            self.assertIn("sig=", atts[1]["url"])

    async def test_another_users_private_file_is_refused(self):
        async with self._app_client():
            a, _ = await self._user()
            _b, token_b = await self._user()
            private = await self._file(a, is_private=True)
            self._assert_refused(await self._post(token_b, [private]))
            self.assertEqual(await self._attachment_rows(), (0, 0))

    async def test_another_users_non_private_file_is_refused(self):
        # Not private only means unlisted: the owner never published it.
        async with self._app_client():
            a, _ = await self._user()
            _b, token_b = await self._user()
            public = await self._file(a)
            self._assert_refused(await self._post(token_b, [public]))

    async def test_missing_and_deleted_files_are_refused_the_same_way(self):
        async with self._app_client():
            a, token = await self._user()
            gone = await self._file(a, deleted=True)
            self._assert_refused(await self._post(token, [gone]))
            self._assert_refused(await self._post(token, [gone + 10_000]))

    async def test_one_refused_file_refuses_the_whole_post(self):
        async with self._app_client():
            a, _ = await self._user()
            b, token_b = await self._user()
            own = await self._file(b)
            foreign = await self._file(a, is_private=True)
            self._assert_refused(await self._post(token_b, [own, foreign]))
            async with get_session(self._app._engine) as session:
                posts = (
                    await session.exec(select(Post).where(Post.user_id == b))
                ).all()
            self.assertEqual(posts, [])

    async def test_global_file_may_be_attached_unless_private(self):
        async with self._app_client():
            admin, _ = await self._user()
            _b, token_b = await self._user()
            site_asset = await self._file(admin, is_global=True)
            resp = await self._post(token_b, [site_asset])
            self.assertEqual(resp.status_code, 200, resp.text)
            private_global = await self._file(admin, is_global=True, is_private=True)
            self._assert_refused(await self._post(token_b, [private_global]))

    async def test_group_file_only_into_that_groups_posts(self):
        async with self._app_client():
            owner, _ = await self._user()
            member, token_m = await self._user()
            outsider, token_o = await self._user()
            group = await self._group(owner, member)
            other_group = await self._group(member)
            shared = await self._file(owner, group_id=group)

            resp = await self._post(
                token_m,
                [shared],
                visibility="group",
                visible_to_group_id=group,
            )
            self.assertEqual(resp.status_code, 200, resp.text)

            self._assert_refused(await self._post(token_m, [shared]))
            self._assert_refused(
                await self._post(
                    token_m,
                    [shared],
                    visibility="group",
                    visible_to_group_id=other_group,
                )
            )
            # Not a member: refused even for the group's own posts.
            self._assert_refused(
                await self._post(
                    token_o,
                    [shared],
                    visibility="group",
                    visible_to_group_id=group,
                )
            )

            private_shared = await self._file(owner, group_id=group, is_private=True)
            self._assert_refused(
                await self._post(
                    token_m,
                    [private_shared],
                    visibility="group",
                    visible_to_group_id=group,
                )
            )

    async def test_edit_cannot_add_attachments(self):
        async with self._app_client():
            a, _ = await self._user()
            _b, token_b = await self._user()
            private = await self._file(a, is_private=True)
            async with self._as(token_b) as ac:
                resp = await ac.post("/social/posts", json={"content": "hello"})
                self.assertEqual(resp.status_code, 200, resp.text)
                post_id = resp.json()["id"]
                resp = await ac.put(
                    f"/social/posts/{post_id}",
                    json={"content": "edited", "attachment_ids": [private]},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertFalse(resp.json().get("attachments"))
            self.assertEqual(await self._attachment_rows(), (0, 0))

    async def test_link_preview_image_is_still_attached(self):
        preview = SimpleNamespace(
            short_code="abc123",
            original_url="https://example.com/article",
            og_title="Article",
            og_description="About things",
            og_image_url="https://example.com/og.png",
            og_site_name="Example",
            domain="example.com",
        )
        async with self._app_client():
            a, token = await self._user()
            with (
                patch(
                    "txwtf.core.links.process_post_links",
                    AsyncMock(return_value=[preview]),
                ),
                patch(
                    "txwtf.core.links.download_og_image",
                    AsyncMock(return_value=(b"\x89PNG og", "image/png", "og.png")),
                ),
            ):
                async with self._as(token) as ac:
                    resp = await ac.post(
                        "/social/posts",
                        json={"content": "read https://example.com/article"},
                    )
            self.assertEqual(resp.status_code, 200, resp.text)
            atts = resp.json()["attachments"]
            self.assertEqual(len(atts), 1)
            self.assertTrue(atts[0]["url"])
            async with get_session(self._app._engine) as session:
                uf = await session.get(UserFile, atts[0]["id"])
            self.assertEqual(uf.user_id, a)

    # -- direct messages ---------------------------------------------------

    async def test_dm_attachments_follow_the_same_rules(self):
        async with self._app_client():
            a, token_a = await self._user()
            b, token_b = await self._user()
            conv = await self._conversation(token_a, b)
            own = await self._file(b, is_private=True)
            resp = await self._dm(token_b, conv, [own])
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertIn("sig=", resp.json()["attachments"][0]["url"])

            self._assert_refused(
                await self._dm(token_b, conv, [await self._file(a, is_private=True)])
            )
            self._assert_refused(await self._dm(token_b, conv, [await self._file(a)]))

    async def test_group_file_only_into_conversations_inside_the_group(self):
        async with self._app_client():
            owner, _ = await self._user()
            member, token_m = await self._user()
            member2, _ = await self._user()
            outsider, _ = await self._user()
            group = await self._group(owner, member, member2)
            shared = await self._file(owner, group_id=group)

            inside = await self._conversation(token_m, member2)
            resp = await self._dm(token_m, inside, [shared])
            self.assertEqual(resp.status_code, 200, resp.text)

            mixed = await self._conversation(token_m, member2, outsider)
            self._assert_refused(await self._dm(token_m, mixed, [shared]))

    # -- rows attached before the check ------------------------------------

    async def _plant_post_attachment(self, author_id, file_id, **post_fields):
        async with get_session(self._app._engine) as session:
            post = Post(
                user_id=author_id,
                content="old",
                content_html="<p>old</p>",
                visibility=PostVisibility.PUBLIC,
                **post_fields,
            )
            session.add(post)
            await session.flush()
            session.add(PostAttachment(post_id=post.id, user_file_id=file_id))
            await session.commit()
            return post.id

    async def test_existing_foreign_private_attachment_is_not_served(self):
        async with self._app_client():
            a, token_a = await self._user()
            b, _ = await self._user()
            _c, token_c = await self._user()
            private = await self._file(a, is_private=True)
            post_id = await self._plant_post_attachment(b, private)

            async with self._as(token_c) as ac:
                resp = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(resp.status_code, 200, resp.text)
                (att,) = resp.json()["attachments"]
                self.assertIsNone(att["url"])
                self.assertTrue(att["deleted"])
                self.assertNotEqual(att["filename"], "f.png")
                # Nor through the file's own endpoint.
                resp = await ac.get(f"/social/files/{private}")
                self.assertEqual(resp.status_code, 404, resp.text)

            # The owner still has the file.
            async with self._as(token_a) as ac:
                resp = await ac.get(f"/social/files/{private}")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertIn("sig=", resp.json()["url"])

    async def test_existing_foreign_private_dm_attachment_is_not_served(self):
        async with self._app_client():
            a, _ = await self._user()
            b, token_b = await self._user()
            c, token_c = await self._user()
            conv = await self._conversation(token_b, c)
            private = await self._file(a, is_private=True)
            async with get_session(self._app._engine) as session:
                msg = DirectMessage(
                    conversation_id=conv,
                    sender_id=b,
                    content="old",
                    content_html="<p>old</p>",
                )
                session.add(msg)
                await session.flush()
                session.add(
                    DMAttachment(direct_message_id=msg.id, user_file_id=private)
                )
                await session.commit()
            async with self._as(token_c) as ac:
                resp = await ac.get(f"/social/dm/conversations/{conv}/messages")
                self.assertEqual(resp.status_code, 200, resp.text)
                (att,) = resp.json()[0]["attachments"]
                self.assertFalse(att["url"])

    async def test_expiry_deletes_only_the_authors_own_files(self):
        async with self._app_client():
            a, _ = await self._user()
            b, _ = await self._user()
            foreign = await self._file(a, is_private=True)
            own = await self._file(b)
            post_id = await self._plant_post_attachment(
                b,
                foreign,
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=1),
                is_ephemeral=True,
            )
            async with get_session(self._app._engine) as session:
                session.add(PostAttachment(post_id=post_id, user_file_id=own))
                await session.commit()
            async with get_session(self._app._engine) as session:
                await core_social._hard_delete_posts(session, [post_id])
                await session.commit()
            async with get_session(self._app._engine) as session:
                self.assertIsNotNone(await session.get(UserFile, foreign))
                self.assertIsNone(await session.get(UserFile, own))
                self.assertIsNone(await session.get(Post, post_id))
