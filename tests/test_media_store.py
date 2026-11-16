"""Tests for the encrypted media store (docs/roadmap/ENCRYPTED_MEDIA_STORE.md).

The server stores only opaque ciphertext and per-recipient sealed CEK blobs; it
never sees plaintext or keys. These tests exercise the access-control, grant,
rotation and revocation logic end-to-end through the API, plus assert that only
the exact ciphertext / wrapped-CEK we supplied is persisted (no plaintext).
"""

import base64
import os
import unittest
from contextlib import asynccontextmanager
from uuid import uuid4

from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import gen_user, register_user, set_setting
from txwtf.core.db import get_session
from txwtf.core.defaults import MEDIA_STORE_MAX_ENCRYPTED_BYTES
from txwtf.core.model import MediaKeyGrant, UserFile
from txwtf.core.scrip import _root_context


@asynccontextmanager
async def get_client(app: FastAPI, headers={}):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode("ascii")


class TestMediaStoreAPI(unittest.IsolatedAsyncioTestCase):
    """End-to-end encrypted media store API tests."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager):
        """Register a normal user (default group) and return (headers, user_id)."""
        fakeuser = gen_user()
        username = f"{fakeuser.username[:20]}_{uuid4().hex[:8]}"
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
        async with get_client(manager.app) as ac:
            resp = await ac.post(
                "/user/login",
                json={"username": username, "password": fakeuser.password},
            )
            assert resp.status_code == 200, f"login failed: {resp.text}"
            token = resp.json()["token"]
        return {"Authorization": f"Bearer {token}"}, user_id

    async def _upload(self, ac, headers, ciphertext, wrapped_cek):
        return await ac.post(
            "/media/encrypted",
            headers=headers,
            files={"file": ("enc.bin", ciphertext, "application/octet-stream")},
            data={
                "original_name": "secret.png",
                "checksum_sha256": "0" * 64,
                "encryption_algorithm": "xchacha20poly1305",
                "encryption_nonce": _b64(b"n" * 24),
                "self_wrapped_cek": wrapped_cek,
                "grantee_identity_key_id": "owner-key-1",
            },
        )

    async def test_upload_owner_download_and_grant(self):
        """Owner can upload, download the exact ciphertext, and read own CEK."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            headers, owner_id = await self._register_and_login(manager)
            ciphertext = os.urandom(4096)
            owner_wrap = _b64(b"owner-sealed-cek")
            async with get_client(manager.app, headers) as ac:
                up = await self._upload(ac, headers, ciphertext, owner_wrap)
                self.assertEqual(up.status_code, 200, up.text)
                obj = up.json()
                self.assertEqual(obj["cek_version"], 1)
                self.assertEqual(obj["file_size"], len(ciphertext))
                obj_id = obj["id"]

                dl = await ac.get(f"/media/encrypted/{obj_id}", headers=headers)
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(dl.content, ciphertext)
                self.assertEqual(dl.headers["X-Cek-Version"], "1")

                gr = await ac.get(f"/media/encrypted/{obj_id}/grant", headers=headers)
                self.assertEqual(gr.status_code, 200)
                self.assertEqual(gr.json()["wrapped_cek"], owner_wrap)
                self.assertEqual(gr.json()["cek_version"], 1)

            # Server persisted only ciphertext + our wrap; no plaintext leakage.
            async with get_session(self._app._engine) as session:
                row = await session.get(UserFile, obj_id)
                self.assertTrue(row.is_encrypted)
                self.assertTrue(row.is_private)
                self.assertEqual(row.mime_type, "application/octet-stream")
                grants = (
                    await session.exec(
                        select(MediaKeyGrant).where(
                            MediaKeyGrant.media_object_id == obj_id
                        )
                    )
                ).all()
                self.assertEqual(len(grants), 1)
                self.assertEqual(grants[0].wrapped_cek, owner_wrap)

    async def test_grant_second_user_and_deny_third(self):
        """A granted user can access; an ungranted user gets 403."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            owner_h, owner_id = await self._register_and_login(manager)
            u2_h, u2_id = await self._register_and_login(manager)
            u3_h, u3_id = await self._register_and_login(manager)
            ciphertext = os.urandom(2048)
            async with get_client(manager.app, owner_h) as ac:
                up = await self._upload(ac, owner_h, ciphertext, _b64(b"owner-wrap"))
                obj_id = up.json()["id"]
                u2_wrap = _b64(b"user2-sealed-cek")
                gr = await ac.post(
                    f"/media/encrypted/{obj_id}/grants",
                    headers=owner_h,
                    json={
                        "grants": [
                            {
                                "grantee": f"user:{u2_id}",
                                "wrapped_cek": u2_wrap,
                                "grantee_identity_key_id": "u2-key",
                            }
                        ]
                    },
                )
                self.assertEqual(gr.status_code, 200, gr.text)

            async with get_client(manager.app, u2_h) as ac:
                dl = await ac.get(f"/media/encrypted/{obj_id}", headers=u2_h)
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(dl.content, ciphertext)
                g = await ac.get(f"/media/encrypted/{obj_id}/grant", headers=u2_h)
                self.assertEqual(g.status_code, 200)
                self.assertEqual(g.json()["wrapped_cek"], u2_wrap)

            async with get_client(manager.app, u3_h) as ac:
                dl = await ac.get(f"/media/encrypted/{obj_id}", headers=u3_h)
                self.assertEqual(dl.status_code, 403)
                g = await ac.get(f"/media/encrypted/{obj_id}/grant", headers=u3_h)
                self.assertEqual(g.status_code, 403)

            # A non-owner cannot enumerate grants.
            async with get_client(manager.app, u2_h) as ac:
                ls = await ac.get(f"/media/encrypted/{obj_id}/grants", headers=u2_h)
                self.assertEqual(ls.status_code, 403)

    async def test_revoke_then_rotate_locks_out_viewer(self):
        """Revoking + rotating denies the old viewer and bumps the version."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            owner_h, owner_id = await self._register_and_login(manager)
            u2_h, u2_id = await self._register_and_login(manager)
            ciphertext_v1 = os.urandom(1024)
            async with get_client(manager.app, owner_h) as ac:
                up = await self._upload(
                    ac, owner_h, ciphertext_v1, _b64(b"owner-wrap-1")
                )
                obj_id = up.json()["id"]
                await ac.post(
                    f"/media/encrypted/{obj_id}/grants",
                    headers=owner_h,
                    json={
                        "grants": [
                            {
                                "grantee": f"user:{u2_id}",
                                "wrapped_cek": _b64(b"u2-wrap-1"),
                            }
                        ]
                    },
                )

            # u2 can read v1.
            async with get_client(manager.app, u2_h) as ac:
                self.assertEqual(
                    (
                        await ac.get(f"/media/encrypted/{obj_id}", headers=u2_h)
                    ).status_code,
                    200,
                )

            # Owner revokes u2.
            async with get_client(manager.app, owner_h) as ac:
                rv = await ac.delete(
                    f"/media/encrypted/{obj_id}/grants/user:{u2_id}", headers=owner_h
                )
                self.assertEqual(rv.status_code, 200, rv.text)
                self.assertEqual(rv.json()["revoked"], 1)

            # u2 is locked out at the current version immediately.
            async with get_client(manager.app, u2_h) as ac:
                self.assertEqual(
                    (
                        await ac.get(f"/media/encrypted/{obj_id}", headers=u2_h)
                    ).status_code,
                    403,
                )

            # Owner rotates the CEK (must include own self-grant).
            ciphertext_v2 = os.urandom(1024)
            import json as _json

            async with get_client(manager.app, owner_h) as ac:
                rot = await ac.post(
                    f"/media/encrypted/{obj_id}/rotate",
                    headers=owner_h,
                    files={
                        "file": ("enc.bin", ciphertext_v2, "application/octet-stream")
                    },
                    data={
                        "checksum_sha256": "1" * 64,
                        "encryption_algorithm": "xchacha20poly1305",
                        "encryption_nonce": _b64(b"m" * 24),
                        "grants": _json.dumps(
                            [
                                {
                                    "grantee": f"user:{owner_id}",
                                    "wrapped_cek": _b64(b"owner-wrap-2"),
                                }
                            ]
                        ),
                    },
                )
                self.assertEqual(rot.status_code, 200, rot.text)
                self.assertEqual(rot.json()["cek_version"], 2)

                dl = await ac.get(f"/media/encrypted/{obj_id}", headers=owner_h)
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(dl.content, ciphertext_v2)
                self.assertEqual(dl.headers["X-Cek-Version"], "2")

            # u2 remains locked out after rotation.
            async with get_client(manager.app, u2_h) as ac:
                self.assertEqual(
                    (
                        await ac.get(f"/media/encrypted/{obj_id}", headers=u2_h)
                    ).status_code,
                    403,
                )

    async def test_rotate_requires_owner_self_grant(self):
        """Rotation payload must include the owner's own grant."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            owner_h, owner_id = await self._register_and_login(manager)
            async with get_client(manager.app, owner_h) as ac:
                up = await self._upload(
                    ac, owner_h, os.urandom(512), _b64(b"owner-wrap")
                )
                obj_id = up.json()["id"]
                import json as _json

                rot = await ac.post(
                    f"/media/encrypted/{obj_id}/rotate",
                    headers=owner_h,
                    files={
                        "file": ("enc.bin", os.urandom(512), "application/octet-stream")
                    },
                    data={
                        "checksum_sha256": "2" * 64,
                        "encryption_algorithm": "xchacha20poly1305",
                        "encryption_nonce": _b64(b"z" * 24),
                        "grants": _json.dumps(
                            [{"grantee": "user:99999", "wrapped_cek": _b64(b"x")}]
                        ),
                    },
                )
                self.assertEqual(rot.status_code, 400, rot.text)

    async def test_size_limit_enforced(self):
        """Ciphertext larger than the configured cap is rejected with 413."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            owner_h, owner_id = await self._register_and_login(manager)
            # Tighten the admin-tunable cap to 1 KiB for the test.
            async with get_session(self._app._engine) as session:
                with _root_context(session):
                    await set_setting(
                        session, "media_store", "max_encrypted_bytes", "1024"
                    )
            try:
                async with get_client(manager.app, owner_h) as ac:
                    big = os.urandom(2048)
                    up = await self._upload(ac, owner_h, big, _b64(b"owner-wrap"))
                    self.assertEqual(up.status_code, 413, up.text)
            finally:
                # Restore the default so other tests sharing the DB are unaffected.
                async with get_session(self._app._engine) as session:
                    with _root_context(session):
                        await set_setting(
                            session,
                            "media_store",
                            "max_encrypted_bytes",
                            str(MEDIA_STORE_MAX_ENCRYPTED_BYTES),
                        )

    async def test_owner_delete(self):
        """Owner delete removes grants and denies subsequent access."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            owner_h, owner_id = await self._register_and_login(manager)
            async with get_client(manager.app, owner_h) as ac:
                up = await self._upload(
                    ac, owner_h, os.urandom(256), _b64(b"owner-wrap")
                )
                obj_id = up.json()["id"]
                d = await ac.delete(f"/media/encrypted/{obj_id}", headers=owner_h)
                self.assertEqual(d.status_code, 200, d.text)
                dl = await ac.get(f"/media/encrypted/{obj_id}", headers=owner_h)
                self.assertEqual(dl.status_code, 404)
            async with get_session(self._app._engine) as session:
                grants = (
                    await session.exec(
                        select(MediaKeyGrant).where(
                            MediaKeyGrant.media_object_id == obj_id
                        )
                    )
                ).all()
                self.assertEqual(len(grants), 0)


if __name__ == "__main__":
    unittest.main()
