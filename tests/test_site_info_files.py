"""
The site logo, small logo and login hero can each name an uploaded file
(site_logo_file_id, site_logo_small_file_id, login_hero_file_id). The public
/social/site-info resolves those to the files' URLs, which signed-out pages
(the login form, nicotina's sign-in) load as they are.

Through 0.7.2 the handler used sqlmodel's ``select`` without importing it, and
swallowed the NameError, so all three URLs were always null.
"""

import io
import os
import shutil
import tempfile
import unittest
from unittest import mock

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from PIL import Image

from txwtf.api import create_app
from txwtf.core import (
    gen_user,
    set_login_hero_file_id,
    set_site_logo_file_id,
    set_site_logo_small_file_id,
)
from txwtf.core import storage
from txwtf.core.db import get_session
from tests.utils import reset_test_database


def _png(color) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(buf, "PNG")
    return buf.getvalue()


class TestSiteInfoFileUrls(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._tmp = tempfile.mkdtemp(prefix="txwtf-site-info-")
        # The URLs are fetched from the app's /uploads mount, so pin the
        # filesystem backend (the SeaweedFS lane runs with
        # TXWTF_STORAGE_BACKEND=s3).
        self._env = mock.patch.dict(
            os.environ,
            {"TXWTF_STORAGE_BACKEND": "filesystem", "TXWTF_STORAGE_PATH": self._tmp},
        )
        self._env.start()
        self._app = create_app()

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()
        self._env.stop()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _client(self, app, headers=None):
        return AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://localhost",
            headers=headers,
        )

    async def _upload(self, app, images):
        """Upload each image as a new user; returns their file ids."""
        fake = gen_user()
        async with self._client(app) as ac:
            r = await ac.post(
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
            self.assertEqual(r.status_code, 200, r.text)
            r = await ac.post(
                "/user/login",
                json={"username": fake.username, "password": fake.password},
            )
            self.assertEqual(r.status_code, 200, r.text)
            token = r.json()["token"]
        ids = []
        async with self._client(app, {"Authorization": f"Bearer {token}"}) as ac:
            for name, data in images:
                r = await ac.post(
                    "/social/files", files={"file": (name, data, "image/png")}
                )
                self.assertEqual(r.status_code, 200, r.text)
                ids.append(r.json()["id"])
        return ids

    async def _set_site_files(self, logo, logo_small, hero):
        async with get_session(self._app._engine, user_id=0) as session:
            await set_site_logo_file_id(session, logo)
            await set_site_logo_small_file_id(session, logo_small)
            await set_login_hero_file_id(session, hero)

    async def test_uploaded_site_files_resolve_and_load_signed_out(self):
        images = [
            ("logo.png", _png("red")),
            ("logo-small.png", _png("green")),
            ("hero.png", _png("blue")),
        ]
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            logo, logo_small, hero = await self._upload(manager.app, images)
            await self._set_site_files(logo, logo_small, hero)

            async with self._client(manager.app) as ac:
                r = await ac.get("/social/site-info")
                self.assertEqual(r.status_code, 200, r.text)
                info = r.json()
                self.assertEqual(info["logo_file_id"], logo)
                self.assertEqual(info["logo_small_file_id"], logo_small)
                self.assertEqual(info["login_hero_file_id"], hero)

                fields = ("logo_file_url", "logo_small_file_url", "login_hero_file_url")
                for field, (_name, data) in zip(fields, images):
                    url = info[field]
                    self.assertIsNotNone(url, field)
                    self.assertTrue(url.startswith("/uploads/"), url)
                    # No session: the login page loads these before sign-in.
                    resp = await ac.get(url)
                    self.assertEqual(resp.status_code, 200, f"{field}: {url}")
                    self.assertEqual(resp.content, data, field)

    async def test_a_deleted_logo_file_has_no_url(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            (logo,) = await self._upload(manager.app, [("logo.png", _png("red"))])
            await self._set_site_files(logo, None, None)
            async with self._client(manager.app) as ac:
                r = await ac.get("/social/site-info")
                self.assertIsNotNone(r.json()["logo_file_url"])

            from txwtf.core.model import UserFile

            async with get_session(self._app._engine, user_id=0) as session:
                user_file = await session.get(UserFile, logo)
                user_file.deleted = True
                session.add(user_file)
                await session.commit()

            async with self._client(manager.app) as ac:
                r = await ac.get("/social/site-info")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["logo_file_id"], logo)
            self.assertIsNone(r.json()["logo_file_url"])

    async def test_a_storage_url_failure_is_logged_and_leaves_null(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            (logo,) = await self._upload(manager.app, [("logo.png", _png("red"))])
            await self._set_site_files(logo, None, None)

            backend = storage.get_storage_backend()
            failing = mock.AsyncMock(side_effect=OSError("storage unreachable"))
            with mock.patch.object(backend, "get_url", failing):
                with self.assertLogs("txwtf.api.social", level="WARNING") as logs:
                    async with self._client(manager.app) as ac:
                        r = await ac.get("/social/site-info")
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["logo_file_id"], logo)
            self.assertIsNone(r.json()["logo_file_url"])
            self.assertTrue(
                any(
                    "site_logo_file_id" in line and "storage unreachable" in line
                    for line in logs.output
                ),
                logs.output,
            )


if __name__ == "__main__":
    unittest.main()
