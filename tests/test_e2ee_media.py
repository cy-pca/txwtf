"""
Tests for E2EE media in transit — server side (Phase E5).

See docs/roadmap/E2EE.md. Media shared in private communication is encrypted
client-side before upload; the server stores only the opaque ciphertext, never
the key, and must not downsample/preview/transcode or MIME-check it. The
``is_encrypted`` flag plus non-secret ``encryption_algorithm`` /
``encryption_nonce`` metadata round-trip through the file API; the actual file
key is delivered client-to-client inside the E2EE message body.

Run CI-style with file-backed SQLite:

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/e2ee_media.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/e2ee_media.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_e2ee_media.py
"""

import base64
import os
import unittest
from contextlib import asynccontextmanager

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI

from txwtf.api import create_app
from txwtf.core import gen_user
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers=headers,
    ) as ac:
        yield ac


class _E2EEMediaHTTPTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager):
        fakeuser = gen_user()
        async with get_client(manager.app) as ac:
            data = {
                "username": fakeuser.username,
                "password": fakeuser.password,
                "verify_password": fakeuser.password,
                "name": fakeuser.name,
                "email": fakeuser.email,
                "add_user_to_default_group": True,
            }
            r = await ac.post("/user/register", json=data)
            self.assertEqual(r.status_code, 200, r.text)
            user = r.json()
            r = await ac.post(
                "/user/login",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            token = r.json()["token"]
        return user, token

    @staticmethod
    def _auth(token):
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    async def _get_stored(ac, url):
        """GET a file's bytes from the URL the API returned for it.

        On the filesystem backend that is an app path, served through
        ``ac``. On the S3 backend it is a presigned URL on the storage
        host, which the in-process client can't reach, so fetch it over
        the network, without the session token.
        """
        if url.startswith(("http://", "https://")):
            async with AsyncClient() as storage:
                return await storage.get(url)
        return await ac.get(url)


class TestE2EEMedia(_E2EEMediaHTTPTest):
    async def test_encrypted_upload_roundtrips_and_bytes_are_unchanged(self):
        """An encrypted blob uploads with its flag + opaque metadata, is served
        back byte-for-byte, and is never altered by the server."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)

            ciphertext = os.urandom(4096)
            nonce_b64 = base64.b64encode(os.urandom(24)).decode("ascii")

            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.post(
                    "/social/files",
                    files={
                        "file": (
                            "attachment.enc",
                            ciphertext,
                            "application/octet-stream",
                        )
                    },
                    data={
                        "is_encrypted": "true",
                        "encryption_algorithm": "xchacha20poly1305",
                        "encryption_nonce": nonce_b64,
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
                data = r.json()
                self.assertTrue(data["is_encrypted"])
                self.assertEqual(data["encryption_algorithm"], "xchacha20poly1305")
                self.assertEqual(data["encryption_nonce"], nonce_b64)
                self.assertEqual(data["file_size"], len(ciphertext))
                self.assertFalse(data["downsampled"])
                file_id = data["id"]
                url = data["url"]

                # File info reflects the encryption metadata.
                r = await ac.get(f"/social/files/{file_id}")
                self.assertEqual(r.status_code, 200, r.text)
                info = r.json()
                self.assertTrue(info["is_encrypted"])
                self.assertEqual(info["encryption_algorithm"], "xchacha20poly1305")
                self.assertEqual(info["encryption_nonce"], nonce_b64)

                # The stored bytes are the exact ciphertext — the server never
                # decrypted, transcoded, or otherwise touched them.
                r = await self._get_stored(ac, url)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.content, ciphertext)

    async def test_encrypted_upload_is_never_downsampled(self):
        """Even if downsampling is requested, an encrypted blob is left intact
        (the server can't read it)."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)

            ciphertext = os.urandom(2048)
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.post(
                    "/social/files",
                    files={
                        "file": ("image.enc", ciphertext, "application/octet-stream")
                    },
                    data={"is_encrypted": "true", "downsample": "true"},
                )
                self.assertEqual(r.status_code, 200, r.text)
                data = r.json()
                self.assertTrue(data["is_encrypted"])
                self.assertFalse(data["downsampled"])
                self.assertEqual(data["file_size"], len(ciphertext))

                r = await self._get_stored(ac, data["url"])
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.content, ciphertext)

    async def test_encrypted_blob_listed_with_flag(self):
        """The file listing surfaces the encryption flag + metadata."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)

            nonce_b64 = base64.b64encode(os.urandom(24)).decode("ascii")
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.post(
                    "/social/files",
                    files={
                        "file": ("a.enc", os.urandom(512), "application/octet-stream")
                    },
                    data={
                        "is_encrypted": "true",
                        "encryption_algorithm": "xchacha20poly1305",
                        "encryption_nonce": nonce_b64,
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
                file_id = r.json()["id"]

                r = await ac.get("/social/files")
                self.assertEqual(r.status_code, 200, r.text)
                files = {f["id"]: f for f in r.json()["files"]}
                self.assertIn(file_id, files)
                entry = files[file_id]
                self.assertTrue(entry["is_encrypted"])
                self.assertEqual(entry["encryption_algorithm"], "xchacha20poly1305")
                self.assertEqual(entry["encryption_nonce"], nonce_b64)

    async def test_plain_upload_is_not_flagged_encrypted(self):
        """A normal (non-encrypted) upload defaults to is_encrypted False."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token = await self._register_and_login(manager)

            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.post(
                    "/social/files",
                    files={"file": ("note.txt", b"hello world", "text/plain")},
                )
                self.assertEqual(r.status_code, 200, r.text)
                data = r.json()
                self.assertFalse(data["is_encrypted"])
                self.assertIsNone(data["encryption_algorithm"])
                self.assertIsNone(data["encryption_nonce"])


if __name__ == "__main__":
    unittest.main()
