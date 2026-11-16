"""Tests for content retention (docs/DATA_RETENTION.md).

Covers the age-based content sweep: local public posts/media (admin policy),
per-user private content, and per-peer cached federated objects, plus the
permission gating on the policy API.
"""

import unittest
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from contextlib import asynccontextmanager

from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import (
    add_user_to_group,
    create_system_object,
    gen_user,
    get_or_create_admin_group,
    register_user,
)
from txwtf.core import content_retention
from txwtf.core.db import get_session
from txwtf.core.model import (
    FederatedObject,
    ObjectMetadata,
    Post,
    PostVisibility,
    UserFile,
)
from txwtf.core.scrip import _root_context


@asynccontextmanager
async def get_client(app: FastAPI, headers={}):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


def _old(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


class TestContentRetention(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager, admin=False):
        fakeuser = gen_user()
        username = f"{fakeuser.username[:16]}_{uuid4().hex[:8]}"
        email = f"{uuid4().hex[:8]}_{fakeuser.email}"
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                username,
                fakeuser.password,
                fakeuser.password,
                fakeuser.name,
                email,
                add_user_to_default_group=True,
            )
            user_id = user.id
            if admin:
                admin_group = await get_or_create_admin_group(session)
                await add_user_to_group(session, admin_group.id, user_id)
        async with get_client(manager.app) as ac:
            resp = await ac.post(
                "/user/login",
                json={"username": username, "password": fakeuser.password},
            )
            assert resp.status_code == 200, f"login failed: {resp.text}"
            token = resp.json()["token"]
        return {"Authorization": f"Bearer {token}"}, user_id

    async def _make_post(self, session, user_id, visibility, created_at):
        post = await create_system_object(
            session,
            Post,
            user_id=user_id,
            content="hello",
            visibility=visibility,
            created_at=created_at,
        )
        return post.id

    async def _make_media(self, session, user_id, *, is_private, created_at):
        uf = await create_system_object(
            session,
            UserFile,
            user_id=user_id,
            original_name="pic.png",
            mime_type="image/png",
            storage_key=f"k/{uuid4().hex}",
            checksum_sha256="0" * 64,
            is_private=is_private,
            is_global=False,
            is_encrypted=False,
        )
        meta = await session.get(ObjectMetadata, uf.metadata_id)
        meta.created_time = created_at
        session.add(meta)
        await session.commit()
        return uf.id

    # -- Policy accessors ---------------------------------------------------

    async def test_local_and_peer_policy_roundtrip(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                with _root_context(session):
                    updated = await content_retention.set_local_policy(
                        session, public_post_days=10, public_media_days=5
                    )
                    self.assertEqual(updated["public_post_days"], 10)
                    self.assertEqual(updated["public_media_days"], 5)
                    # Round-trips through a fresh read.
                    roundtrip = await content_retention.get_local_policy(session)
                    self.assertEqual(roundtrip["public_post_days"], 10)
                    self.assertEqual(roundtrip["public_media_days"], 5)

                    await content_retention.set_peer_policy(
                        session, "Peer.Example", message_days=7, media_days=3
                    )
                    pol = await content_retention.get_peer_policy(
                        session, "peer.example"
                    )
                    self.assertEqual(pol["message_days"], 7)
                    self.assertEqual(pol["media_days"], 3)
                    self.assertEqual(
                        pol["object_days"],
                        content_retention.RETENTION_PEER_OBJECT_DAYS,
                    )

                    peers = await content_retention.list_peer_policies(session)
                    self.assertIn("peer.example", peers)

    # -- Local public sweeps ------------------------------------------------

    async def test_sweep_local_public_posts(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            _, uid = await self._register_and_login(manager)
            async with get_session(self._app._engine) as session:
                with _root_context(session):
                    old_pub = await self._make_post(
                        session, uid, PostVisibility.PUBLIC, _old(40)
                    )
                    fresh_pub = await self._make_post(
                        session, uid, PostVisibility.PUBLIC, _old(1)
                    )
                    old_priv = await self._make_post(
                        session, uid, PostVisibility.PRIVATE, _old(40)
                    )
                    await content_retention.set_local_policy(
                        session, public_post_days=30
                    )
                    expired = await content_retention.sweep_local_public_posts(session)
                    self.assertEqual(expired, 1)

            async with get_session(self._app._engine) as session:
                self.assertIsNone(await session.get(Post, old_pub))
                self.assertIsNotNone(await session.get(Post, fresh_pub))
                # Private post is untouched by the local *public* policy.
                self.assertIsNotNone(await session.get(Post, old_priv))

    async def test_sweep_local_public_media(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            _, uid = await self._register_and_login(manager)
            async with get_session(self._app._engine) as session:
                with _root_context(session):
                    old_pub = await self._make_media(
                        session, uid, is_private=False, created_at=_old(40)
                    )
                    fresh_pub = await self._make_media(
                        session, uid, is_private=False, created_at=_old(1)
                    )
                    old_priv = await self._make_media(
                        session, uid, is_private=True, created_at=_old(40)
                    )
                    await content_retention.set_local_policy(
                        session, public_media_days=30
                    )
                    removed = await content_retention.sweep_local_public_media(
                        session, storage=None
                    )
                    self.assertEqual(removed, 1)

            async with get_session(self._app._engine) as session:
                self.assertTrue((await session.get(UserFile, old_pub)).deleted)
                self.assertFalse((await session.get(UserFile, fresh_pub)).deleted)
                # Private media untouched by the public policy.
                self.assertFalse((await session.get(UserFile, old_priv)).deleted)

    # -- Private (per-user) sweep -------------------------------------------

    async def test_sweep_private_content(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            _, uid = await self._register_and_login(manager)
            async with get_session(self._app._engine) as session:
                with _root_context(session):
                    old_priv_post = await self._make_post(
                        session, uid, PostVisibility.PRIVATE, _old(40)
                    )
                    old_pub_post = await self._make_post(
                        session, uid, PostVisibility.PUBLIC, _old(40)
                    )
                    old_priv_media = await self._make_media(
                        session, uid, is_private=True, created_at=_old(40)
                    )
                    await content_retention.set_private_policy(
                        session, uid, post_days=30, media_days=30
                    )
                    result = await content_retention.sweep_private_content(
                        session, storage=None
                    )
                    self.assertEqual(result["posts_expired"], 1)
                    self.assertEqual(result["media_removed"], 1)

            async with get_session(self._app._engine) as session:
                self.assertIsNone(await session.get(Post, old_priv_post))
                # Public post is governed by the admin policy, not the user's.
                self.assertIsNotNone(await session.get(Post, old_pub_post))
                self.assertTrue((await session.get(UserFile, old_priv_media)).deleted)

    # -- Per-peer federated sweep -------------------------------------------

    async def test_sweep_peer_objects(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                domain = "peer.example"
                old_media = FederatedObject(
                    object_id=f"{domain}/media/{uuid4().hex}",
                    origin_domain=domain,
                    obj_type="media",
                    activity="Create",
                    is_local=False,
                    received_at=_old(30),
                )
                old_note = FederatedObject(
                    object_id=f"{domain}/note/{uuid4().hex}",
                    origin_domain=domain,
                    obj_type="note",
                    activity="Create",
                    is_local=False,
                    received_at=_old(30),
                )
                local_media = FederatedObject(
                    object_id=f"local/media/{uuid4().hex}",
                    origin_domain="local",
                    obj_type="media",
                    activity="Create",
                    is_local=True,
                    received_at=_old(30),
                )
                session.add(old_media)
                session.add(old_note)
                session.add(local_media)
                await session.commit()
                await session.refresh(old_media)
                await session.refresh(old_note)
                await session.refresh(local_media)
                old_media_id = old_media.id
                old_note_id = old_note.id
                local_id = local_media.id

                with _root_context(session):
                    # Only media has a short horizon; messages have a longer one.
                    await content_retention.set_peer_policy(
                        session, domain, media_days=14, message_days=90
                    )
                    removed = await content_retention.sweep_peer_objects(session)
                    self.assertEqual(removed, 1)

            async with get_session(self._app._engine) as session:
                self.assertIsNone(await session.get(FederatedObject, old_media_id))
                # Note is within its 90-day message horizon.
                self.assertIsNotNone(await session.get(FederatedObject, old_note_id))
                # Local/authoritative rows are never evicted.
                self.assertIsNotNone(await session.get(FederatedObject, local_id))

    # -- API permission gating ----------------------------------------------

    async def test_user_private_policy_api(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            headers, _ = await self._register_and_login(manager)
            async with get_client(manager.app, headers) as ac:
                get = await ac.get("/user/retention/private", headers=headers)
                self.assertEqual(get.status_code, 200, get.text)
                self.assertEqual(get.json()["post_days"], 0)

                put = await ac.put(
                    "/user/retention/private",
                    headers=headers,
                    json={"post_days": 45, "media_days": 30},
                )
                self.assertEqual(put.status_code, 200, put.text)
                self.assertEqual(put.json()["post_days"], 45)
                self.assertEqual(put.json()["media_days"], 30)

    async def test_admin_policy_api_requires_permission(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # The very first registered user (id==1) is auto-promoted to admin,
            # so burn it before registering the normal user under test.
            await self._register_and_login(manager)
            user_h, _ = await self._register_and_login(manager)
            admin_h, _ = await self._register_and_login(manager, admin=True)
            async with get_client(manager.app) as ac:
                # Normal user cannot read/set the admin policy.
                denied = await ac.get("/admin/retention/content", headers=user_h)
                self.assertEqual(denied.status_code, 403, denied.text)

                # Admin can read and update local + peer policy.
                ok = await ac.get("/admin/retention/content", headers=admin_h)
                self.assertEqual(ok.status_code, 200, ok.text)

                put = await ac.put(
                    "/admin/retention/content/local",
                    headers=admin_h,
                    json={"public_post_days": 60},
                )
                self.assertEqual(put.status_code, 200, put.text)
                self.assertEqual(put.json()["public_post_days"], 60)

                peer = await ac.put(
                    "/admin/retention/content/peer/peer.example",
                    headers=admin_h,
                    json={"media_days": 7},
                )
                self.assertEqual(peer.status_code, 200, peer.text)
                self.assertEqual(peer.json()["media_days"], 7)


if __name__ == "__main__":
    unittest.main()
