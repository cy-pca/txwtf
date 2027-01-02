"""Private files under /uploads are served only with a signed URL.

The /uploads mount looks up the file record behind a request path. A private
file (``UserFile.is_private``) needs a valid ``exp``/``sig`` query from
txwtf.core.upload_access, which the API puts on the URLs it returns to callers
it has authorized. A soft-deleted file is not served at all. Public files, and
paths with no file record, are served as before.
"""

import contextlib
import os
import shutil
import tempfile
import time
import unittest
import uuid
from unittest import mock

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.api import create_app
from txwtf.api.social import _blob_item_dict, _build_file_response
from txwtf.core import gen_user, register_user, upload_access
from txwtf.core.db import get_session
from txwtf.core.model import StorageBackendType, UserFile


class TestUploadSigning(unittest.TestCase):
    def setUp(self):
        self._saved = upload_access._SIGNING_KEY
        upload_access.set_upload_signing_key("unit-test-secret")

    def tearDown(self):
        upload_access._SIGNING_KEY = self._saved

    def _parts(self, query):
        parts = dict(p.split("=", 1) for p in query.split("&"))
        return parts["exp"], parts["sig"]

    def test_round_trip(self):
        exp, sig = self._parts(upload_access.sign_storage_key("2026/11/16/5/ab_x.png"))
        self.assertTrue(
            upload_access.signature_valid("2026/11/16/5/ab_x.png", exp, sig)
        )

    def test_signature_is_bound_to_the_key(self):
        exp, sig = self._parts(upload_access.sign_storage_key("a/b.png"))
        self.assertFalse(upload_access.signature_valid("a/c.png", exp, sig))
        self.assertFalse(upload_access.signature_valid("a/b.png", exp, "0" * 32))
        self.assertFalse(
            upload_access.signature_valid("a/b.png", str(int(exp) + 1), sig)
        )

    def test_expired_signature_fails(self):
        exp, sig = self._parts(upload_access.sign_storage_key("a/b.png"))
        later = int(exp) + 1
        self.assertFalse(upload_access.signature_valid("a/b.png", exp, sig, now=later))

    def test_expiry_covers_the_ttl(self):
        now = time.time()
        exp, _sig = self._parts(upload_access.sign_storage_key("a/b.png", now=now))
        self.assertGreaterEqual(int(exp), now + upload_access.SIGNED_URL_TTL_SECONDS)

    def test_other_secret_fails(self):
        exp, sig = self._parts(upload_access.sign_storage_key("a/b.png"))
        upload_access.set_upload_signing_key("another-secret")
        self.assertFalse(upload_access.signature_valid("a/b.png", exp, sig))

    def test_no_key_never_validates(self):
        exp, sig = self._parts(upload_access.sign_storage_key("a/b.png"))
        upload_access.set_upload_signing_key(None)
        self.assertIsNone(upload_access.sign_storage_key("a/b.png"))
        self.assertFalse(upload_access.signature_valid("a/b.png", exp, sig))

    def test_only_private_local_urls_are_signed(self):
        f = upload_access.upload_url_for
        self.assertEqual(f("/uploads/a/b.png", "a/b.png", False), "/uploads/a/b.png")
        self.assertTrue(
            f("/uploads/a/b.png", "a/b.png", True).startswith("/uploads/a/b.png?exp=")
        )
        presigned = "https://s3.example/b?X-Amz-Signature=1"
        self.assertEqual(f(presigned, "a/b.png", True), presigned)
        self.assertEqual(
            f("https://cdn.example/a/b.png", "a/b.png", False),
            "https://cdn.example/a/b.png",
        )
        self.assertIsNone(f(None, "a/b.png", True))

    def test_private_files_behind_a_public_prefix_go_through_the_app(self):
        # An S3/SFTP public-prefix URL is fetchable by anyone who has it, and
        # never expires, so a private file gets the app's signed content URL.
        f = upload_access.upload_url_for
        url = f("https://cdn.example/a/b.png", "a/b.png", True, file_id=7)
        self.assertTrue(url.startswith("/social/files/7/content?exp="), url)
        exp, sig = self._parts(url.split("?", 1)[1])
        self.assertTrue(upload_access.signature_valid("a/b.png", exp, sig))
        self.assertIsNone(f("https://cdn.example/a/b.png", "a/b.png", True))
        upload_access.set_upload_signing_key(None)
        self.assertEqual(
            f("https://cdn.example/a/b.png", "a/b.png", True, file_id=7),
            "/social/files/7/content",
        )

    def test_file_responses_sign_private_urls(self):
        private = UserFile(
            id=1,
            user_id=1,
            original_name="x.png",
            mime_type="image/png",
            storage_key="a/x.png",
            checksum_sha256="0" * 64,
            is_private=True,
        )
        public = UserFile(
            id=2,
            user_id=1,
            original_name="y.png",
            mime_type="image/png",
            storage_key="a/y.png",
            checksum_sha256="0" * 64,
        )
        self.assertIn("sig=", _build_file_response(private, "/uploads/a/x.png").url)
        self.assertIn("sig=", _blob_item_dict(private, "/uploads/a/x.png")["url"])
        self.assertEqual(
            _build_file_response(public, "/uploads/a/y.png").url, "/uploads/a/y.png"
        )
        self.assertEqual(
            _blob_item_dict(public, "/uploads/a/y.png")["url"], "/uploads/a/y.png"
        )


class TestPrivateUploadsMount(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._saved_key = upload_access._SIGNING_KEY
        self._tmp = tempfile.mkdtemp(prefix="txwtf-uploads-")
        # The tests seed files on disk, so they pin the filesystem backend
        # (the SeaweedFS lane runs with TXWTF_STORAGE_BACKEND=s3).
        self._env = mock.patch.dict(
            os.environ,
            {"TXWTF_STORAGE_BACKEND": "filesystem", "TXWTF_STORAGE_PATH": self._tmp},
        )
        self._env.start()
        self._app = create_app(jwt_secret="private-uploads-test-secret")

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()
        self._env.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)
        upload_access._SIGNING_KEY = self._saved_key

    def _write(self, key: str, data: bytes = b"bytes") -> None:
        full = os.path.join(self._tmp, key)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(data)

    async def _seed(self, *, is_private: bool, deleted: bool = False, preview=False):
        fake = gen_user()
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                fake.username,
                fake.password,
                fake.password,
                fake.name,
                fake.email,
            )
            key = f"2026/11/16/{user.id}/{uuid.uuid4().hex[:8]}_file.png"
            preview_key = key[:-4] + "_thumb.jpg" if preview else None
            session.add(
                UserFile(
                    user_id=user.id,
                    original_name="file.png",
                    mime_type="image/png",
                    file_size=5,
                    storage_backend=StorageBackendType.FILESYSTEM,
                    storage_key=key,
                    preview_storage_key=preview_key,
                    checksum_sha256="0" * 64,
                    is_private=is_private,
                    deleted=deleted,
                )
            )
            await session.commit()
        self._write(key)
        if preview_key:
            self._write(preview_key)
        return key, preview_key

    @contextlib.asynccontextmanager
    async def _client(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                yield ac

    async def test_private_file_needs_a_signature(self):
        async with self._client() as ac:
            key, _ = await self._seed(is_private=True)
            resp = await ac.get(f"/uploads/{key}")
            self.assertEqual(resp.status_code, 404, resp.text)

            signed = upload_access.upload_url_for(f"/uploads/{key}", key, True)
            resp = await ac.get(signed)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.content, b"bytes")
            self.assertEqual(resp.headers.get("content-disposition"), "attachment")

    async def test_tampered_or_borrowed_signature_is_refused(self):
        async with self._client() as ac:
            key, _ = await self._seed(is_private=True)
            other, _ = await self._seed(is_private=True)
            signed_other = upload_access.upload_url_for(
                f"/uploads/{other}", other, True
            )
            query = signed_other.split("?", 1)[1]
            resp = await ac.get(f"/uploads/{key}?{query}")
            self.assertEqual(resp.status_code, 404, resp.text)

            exp = query.split("&")[0]
            resp = await ac.get(f"/uploads/{key}?{exp}&sig={'0' * 32}")
            self.assertEqual(resp.status_code, 404, resp.text)

    async def test_private_preview_needs_a_signature(self):
        async with self._client() as ac:
            _key, preview = await self._seed(is_private=True, preview=True)
            resp = await ac.get(f"/uploads/{preview}")
            self.assertEqual(resp.status_code, 404, resp.text)
            signed = upload_access.upload_url_for(f"/uploads/{preview}", preview, True)
            resp = await ac.get(signed)
            self.assertEqual(resp.status_code, 200, resp.text)

    async def test_public_file_is_served_unsigned(self):
        async with self._client() as ac:
            key, _ = await self._seed(is_private=False)
            resp = await ac.get(f"/uploads/{key}")
            self.assertEqual(resp.status_code, 200, resp.text)

    async def test_deleted_file_is_not_served(self):
        async with self._client() as ac:
            key, _ = await self._seed(is_private=False, deleted=True)
            resp = await ac.get(f"/uploads/{key}")
            self.assertEqual(resp.status_code, 404, resp.text)

    async def _file_id(self, key):
        async with get_session(self._app._engine) as session:
            uf = (
                await session.exec(select(UserFile).where(UserFile.storage_key == key))
            ).first()
            return uf.id

    async def test_content_endpoint_serves_a_private_file_with_a_signature(self):
        async with self._client() as ac:
            key, _ = await self._seed(is_private=True)
            file_id = await self._file_id(key)
            resp = await ac.get(f"/social/files/{file_id}/content")
            self.assertEqual(resp.status_code, 401, resp.text)

            query = upload_access.sign_storage_key(key)
            resp = await ac.get(f"/social/files/{file_id}/content?{query}")
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.content, b"bytes")
            self.assertTrue(
                resp.headers["content-disposition"].startswith("attachment")
            )
            self.assertEqual(resp.headers["x-content-type-options"], "nosniff")
            self.assertIn("sandbox", resp.headers["content-security-policy"])

    async def test_content_endpoint_refuses_another_files_signature(self):
        async with self._client() as ac:
            key, _ = await self._seed(is_private=True)
            other, _ = await self._seed(is_private=True)
            file_id = await self._file_id(key)
            query = upload_access.sign_storage_key(other)
            resp = await ac.get(f"/social/files/{file_id}/content?{query}")
            self.assertEqual(resp.status_code, 401, resp.text)
            exp = query.split("&")[0]
            resp = await ac.get(f"/social/files/{file_id}/content?{exp}&sig={'0' * 32}")
            self.assertEqual(resp.status_code, 401, resp.text)

    async def test_path_without_a_record_is_served(self):
        self._write("global/site-asset.png")
        async with self._client() as ac:
            resp = await ac.get("/uploads/global/site-asset.png")
            self.assertEqual(resp.status_code, 200, resp.text)
