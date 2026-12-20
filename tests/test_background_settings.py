"""
Tests for background settings functionality.
"""

from contextlib import asynccontextmanager
import os
import tempfile
import unittest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from txwtf.api import create_app
from txwtf.core.db import get_session
from txwtf.core import gen_user, get_or_create_admin_group, add_user_to_group
import txwtf.core as core
from txwtf.core.defaults import (
    BACKGROUND_MODE,
    BACKGROUND_ATTACHMENT_FIT,
    BACKGROUND_VIDEOS_FIT,
    BACKGROUND_VIDEOS_CYCLE,
    VALID_BACKGROUND_MODES,
    VALID_BACKGROUND_ATTACHMENT_FITS,
)
from txwtf.core.errors import GroupError
from tests.test_e2ee_devices import _load_migration


async def make_user_admin(session, user_id):
    """Helper function to make a user an admin by adding them to the admin group."""
    admin_group = await get_or_create_admin_group(session)
    try:
        await add_user_to_group(session, admin_group.id, user_id, do_commit=False)
        await session.commit()
    except GroupError:
        pass


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


async def reset_background_settings(app: FastAPI):
    """Reset background-related settings so each test starts from defaults."""

    async def _apply(engine):
        async with get_session(engine) as session:
            await core.set_background_mode(session, BACKGROUND_MODE)
            await core.set_background_attachment_id(session, None)
            await core.set_background_attachment_fit(session, BACKGROUND_ATTACHMENT_FIT)
            await core.set_background_videos_ids(session, None)
            await core.set_background_videos_fit(session, BACKGROUND_VIDEOS_FIT)
            await core.set_background_videos_cycle(
                session, bool(BACKGROUND_VIDEOS_CYCLE)
            )

    engine = getattr(app, "_engine", None)
    if engine is not None:
        await _apply(engine)
        return

    async with LifespanManager(app, shutdown_timeout=60):
        await _apply(app._engine)


class TestBackgroundSettingsCore(unittest.IsolatedAsyncioTestCase):
    """Test cases for background settings core functions."""

    async def asyncSetUp(self):
        self._app = create_app()
        await reset_background_settings(self._app)

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def test_background_mode_defaults(self):
        """Test that background mode returns default value."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                mode = await core.get_background_mode(session)
                self.assertEqual(mode, BACKGROUND_MODE)

    async def test_background_mode_get_set(self):
        """Test get/set background mode as admin."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                # Register admin user
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            # Test setting each valid mode
            for mode in VALID_BACKGROUND_MODES:
                async with get_session(self._app._engine, user_id=admin_id) as session:
                    await core.set_background_mode(session, mode)
                    result = await core.get_background_mode(session)
                    self.assertEqual(result, mode)

    async def test_background_mode_invalid(self):
        """Test that invalid background mode raises ValueError."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_session(self._app._engine, user_id=admin_id) as session:
                with self.assertRaises(ValueError) as ctx:
                    await core.set_background_mode(session, "invalid_mode")
                self.assertIn("Invalid background mode", str(ctx.exception))

    async def test_background_mode_default_is_theme(self):
        """The default is the SPA's gradient, and WebGL is no mode."""
        self.assertEqual(BACKGROUND_MODE, "theme")
        self.assertNotIn("webgl", VALID_BACKGROUND_MODES)
        self.assertFalse(hasattr(core, "get_background_webgl_type"))
        self.assertFalse(hasattr(core, "set_background_webgl_type"))

    async def test_background_mode_webgl_refused(self):
        """Setting the retired WebGL mode raises ValueError."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_session(self._app._engine, user_id=admin_id) as session:
                with self.assertRaises(ValueError) as ctx:
                    await core.set_background_mode(session, "webgl")
                self.assertIn("Invalid background mode", str(ctx.exception))

    async def test_stored_unknown_mode_reads_as_default(self):
        """A stored 'webgl' (or any unknown mode) reads as the default."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            for stored in ("webgl", "no-such-mode"):
                # The generic setting writer takes any value, as an older
                # release's set_background_mode took "webgl".
                async with get_session(self._app._engine, user_id=admin_id) as session:
                    await core.set_site_setting(session, "background", "mode", stored)
                    self.assertEqual(
                        await core.get_setting(session, "background", "mode"), stored
                    )
                async with get_session(self._app._engine) as session:
                    self.assertEqual(
                        await core.get_background_mode(session), BACKGROUND_MODE
                    )
                    settings = await core.get_background_settings(session)
                    self.assertEqual(settings["mode"], BACKGROUND_MODE)
                    self.assertNotIn("webgl_type", settings)

    async def test_background_attachment_id_defaults(self):
        """Test that attachment ID returns None by default."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                attachment_id = await core.get_background_attachment_id(session)
                self.assertIsNone(attachment_id)

    async def test_background_attachment_id_get_set(self):
        """Test get/set attachment ID as admin."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            # Set an attachment ID
            async with get_session(self._app._engine, user_id=admin_id) as session:
                await core.set_background_attachment_id(session, 123)
                result = await core.get_background_attachment_id(session)
                self.assertEqual(result, 123)

            # Clear the attachment ID
            async with get_session(self._app._engine, user_id=admin_id) as session:
                await core.set_background_attachment_id(session, None)
                result = await core.get_background_attachment_id(session)
                self.assertIsNone(result)

    async def test_background_attachment_fit_defaults(self):
        """Test that attachment fit returns default value."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                fit = await core.get_background_attachment_fit(session)
                self.assertEqual(fit, BACKGROUND_ATTACHMENT_FIT)

    async def test_background_attachment_fit_get_set(self):
        """Test get/set attachment fit mode as admin."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            for fit in VALID_BACKGROUND_ATTACHMENT_FITS:
                async with get_session(self._app._engine, user_id=admin_id) as session:
                    await core.set_background_attachment_fit(session, fit)
                    result = await core.get_background_attachment_fit(session)
                    self.assertEqual(result, fit)

    async def test_background_attachment_fit_invalid(self):
        """Test that invalid attachment fit raises ValueError."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_session(self._app._engine, user_id=admin_id) as session:
                with self.assertRaises(ValueError) as ctx:
                    await core.set_background_attachment_fit(session, "invalid_fit")
                self.assertIn("Invalid attachment fit mode", str(ctx.exception))

    async def test_background_videos_ids_defaults(self):
        """Test that videos IDs return an empty list by default."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                ids = await core.get_background_videos_ids(session)
                self.assertEqual(ids, [])

    async def test_background_videos_ids_get_set(self):
        """Test get/set videos IDs as admin (CSV round-trip)."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            # Set a list of IDs
            async with get_session(self._app._engine, user_id=admin_id) as session:
                await core.set_background_videos_ids(session, [2, 3, 4])
                result = await core.get_background_videos_ids(session)
                self.assertEqual(result, [2, 3, 4])

            # Clear the IDs
            async with get_session(self._app._engine, user_id=admin_id) as session:
                await core.set_background_videos_ids(session, None)
                result = await core.get_background_videos_ids(session)
                self.assertEqual(result, [])

    async def test_background_videos_ids_tolerates_junk(self):
        """Test that videos IDs parsing tolerates junk entries."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            # Write a junk CSV directly and confirm parsing filters it out
            async with get_session(self._app._engine, user_id=admin_id) as session:
                await core.set_setting(
                    session, "background", "videos", "ids", "2, ,x,3,"
                )
                result = await core.get_background_videos_ids(session)
                self.assertEqual(result, [2, 3])

    async def test_background_videos_fit_defaults(self):
        """Test that videos fit returns default value."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                fit = await core.get_background_videos_fit(session)
                self.assertEqual(fit, BACKGROUND_VIDEOS_FIT)

    async def test_background_videos_fit_get_set(self):
        """Test get/set videos fit mode as admin."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            for fit in VALID_BACKGROUND_ATTACHMENT_FITS:
                async with get_session(self._app._engine, user_id=admin_id) as session:
                    await core.set_background_videos_fit(session, fit)
                    result = await core.get_background_videos_fit(session)
                    self.assertEqual(result, fit)

    async def test_background_videos_fit_invalid(self):
        """Test that invalid videos fit raises ValueError."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_session(self._app._engine, user_id=admin_id) as session:
                with self.assertRaises(ValueError) as ctx:
                    await core.set_background_videos_fit(session, "invalid_fit")
                self.assertIn("Invalid videos fit mode", str(ctx.exception))

    async def test_background_videos_cycle_defaults(self):
        """Test that videos cycle defaults to off."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_session(self._app._engine) as session:
                cycle = await core.get_background_videos_cycle(session)
                self.assertEqual(cycle, bool(BACKGROUND_VIDEOS_CYCLE))
                self.assertFalse(cycle)

    async def test_background_videos_cycle_get_set(self):
        """Test get/set videos cycle flag as admin."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            for value in (True, False):
                async with get_session(self._app._engine, user_id=admin_id) as session:
                    await core.set_background_videos_cycle(session, value)
                    result = await core.get_background_videos_cycle(session)
                    self.assertEqual(result, value)
                    self.assertIsInstance(result, bool)

    async def test_get_background_settings(self):
        """Test getting all background settings as a dictionary."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            # Set some values
            async with get_session(self._app._engine, user_id=admin_id) as session:
                await core.set_background_mode(session, "videos")
                await core.set_background_attachment_id(session, 42)
                await core.set_background_attachment_fit(session, "contain")
                await core.set_background_videos_ids(session, [2, 3, 4])
                await core.set_background_videos_fit(session, "contain")
                await core.set_background_videos_cycle(session, True)

            # Get all settings
            async with get_session(self._app._engine) as session:
                settings = await core.get_background_settings(session)

                self.assertEqual(settings["mode"], "videos")
                self.assertNotIn("webgl_type", settings)
                self.assertEqual(settings["attachment_id"], 42)
                self.assertEqual(settings["attachment_fit"], "contain")
                self.assertEqual(settings["video_ids"], [2, 3, 4])
                self.assertEqual(settings["videos_fit"], "contain")
                self.assertEqual(settings["videos_cycle"], True)


class TestBackgroundSettingsAPI(unittest.IsolatedAsyncioTestCase):
    """Test cases for background settings API endpoints."""

    async def asyncSetUp(self):
        self._app = create_app()
        await reset_background_settings(self._app)

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def test_get_background_settings_public(self):
        """Test that background settings can be retrieved without auth."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/background")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertIn("mode", data)
                self.assertEqual(data["mode"], BACKGROUND_MODE)
                self.assertNotIn("webgl_type", data)
                self.assertIn("attachment_id", data)
                self.assertIn("attachment_fit", data)
                self.assertIn("video_ids", data)
                self.assertIn("videos_fit", data)

    async def test_get_background_mode_public(self):
        """Test that background mode can be retrieved without auth."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/background/mode")
                self.assertEqual(response.status_code, 200)
                # API returns raw string
                data = response.json()
                self.assertIn(data, VALID_BACKGROUND_MODES)

    async def test_set_background_mode_requires_auth(self):
        """Test that setting background mode requires authentication."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.put(
                    "/site/background/mode", json={"mode": "attachment"}
                )
                self.assertEqual(response.status_code, 401)

    async def test_set_background_mode_requires_admin(self):
        """Test that setting background mode requires SiteSettingSet permission.

        Creates an admin user who sets the mode, then creates a non-admin user
        who should be denied access.
        """
        admin_user = gen_user()
        regular_user = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": admin_user.username,
                    "password": admin_user.password,
                    "verify_password": admin_user.password,
                    "name": admin_user.name,
                    "email": admin_user.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

            # Make the first user an admin
            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            # Register a non-admin user (after admin so they don't get auto-admin)
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": regular_user.username,
                    "password": regular_user.password,
                    "verify_password": regular_user.password,
                    "name": regular_user.name,
                    "email": regular_user.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                regular_id = response.json()["id"]

            # Login as non-admin user
            async with get_client(manager.app) as ac:
                login_data = {
                    "username": regular_user.username,
                    "password": regular_user.password,
                }
                response = await ac.post("/user/login", json=login_data)
                self.assertEqual(response.status_code, 200)
                regular_token = response.json()["token"]

            # Try to set mode as non-admin - should fail with 401 or 403
            async with get_client(
                manager.app, {"Authorization": f"Bearer {regular_token}"}
            ) as ac:
                response = await ac.put(
                    "/site/background/mode", json={"mode": "attachment"}
                )
                self.assertIn(
                    response.status_code,
                    [401, 403],
                    f"Expected 401/403 for non-admin user, got {response.status_code}: {response.text}",
                )

            # Login as admin user
            async with get_client(manager.app) as ac:
                login_data = {
                    "username": admin_user.username,
                    "password": admin_user.password,
                }
                response = await ac.post("/user/login", json=login_data)
                self.assertEqual(response.status_code, 200)
                admin_token = response.json()["token"]

            # Set mode as admin - should succeed
            async with get_client(
                manager.app, {"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.put(
                    "/site/background/mode", json={"mode": "attachment"}
                )
                self.assertEqual(
                    response.status_code,
                    200,
                    f"Expected 200 for admin user, got {response.status_code}: {response.text}",
                )

    async def test_set_background_mode_as_admin(self):
        """Test setting background mode as admin."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                # Register and make admin
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_client(manager.app) as ac:
                # Login
                login_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=login_data)
                token = response.json()["token"]

            # Set mode as admin
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.put(
                    "/site/background/mode", json={"mode": "attachment"}
                )
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["url"], "attachment")

                # Verify the change
                response = await ac.get("/site/background/mode")
                self.assertEqual(response.json(), "attachment")

    async def test_set_background_mode_invalid(self):
        """Test that invalid mode returns 400."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_client(manager.app) as ac:
                login_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=login_data)
                token = response.json()["token"]

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                for mode in ("invalid", "webgl"):
                    response = await ac.put(
                        "/site/background/mode", json={"mode": mode}
                    )
                    self.assertEqual(response.status_code, 400, mode)

    async def test_webgl_endpoints_are_gone(self):
        """The WebGL type endpoints are gone; a stored 'webgl' serves the default."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_client(manager.app) as ac:
                login_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=login_data)
                token = response.json()["token"]

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.get("/site/background/webgl/type")
                self.assertIn(response.status_code, (404, 405))
                response = await ac.put(
                    "/site/background/webgl/type", json={"type": "earth"}
                )
                self.assertIn(response.status_code, (404, 405))

                # What an older release stored, through the generic writer:
                # the site still answers, with the default.
                response = await ac.put(
                    "/site/setting", json={"key": "background.mode", "value": "webgl"}
                )
                self.assertEqual(response.status_code, 200, response.text)
                response = await ac.get("/site/background")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["mode"], BACKGROUND_MODE)
                self.assertNotIn("webgl_type", response.json())
                response = await ac.get("/site/background/mode")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), BACKGROUND_MODE)

    async def test_attachment_id_api(self):
        """Test attachment ID get/set API endpoints."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_client(manager.app) as ac:
                login_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=login_data)
                token = response.json()["token"]

            # Get default (None)
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/background/attachment/id")
                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.json())

            # Set ID as admin
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.put(
                    "/site/background/attachment/id", json={"attachment_id": 123}
                )
                self.assertEqual(response.status_code, 200)

                # Verify
                response = await ac.get("/site/background/attachment/id")
                self.assertEqual(response.json(), 123)

    async def test_attachment_fit_api(self):
        """Test attachment fit get/set API endpoints."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_client(manager.app) as ac:
                login_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=login_data)
                token = response.json()["token"]

            # Get default
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/background/attachment/fit")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), BACKGROUND_ATTACHMENT_FIT)

            # Set fit as admin
            for fit in VALID_BACKGROUND_ATTACHMENT_FITS:
                async with get_client(
                    manager.app, {"Authorization": f"Bearer {token}"}
                ) as ac:
                    response = await ac.put(
                        "/site/background/attachment/fit", json={"fit": fit}
                    )
                    self.assertEqual(response.status_code, 200)

                    response = await ac.get("/site/background/attachment/fit")
                    self.assertEqual(response.json(), fit)

    async def test_videos_ids_api(self):
        """Test videos IDs get/set API endpoints."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_client(manager.app) as ac:
                login_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=login_data)
                token = response.json()["token"]

            # Get default (empty list)
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/background/videos/ids")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), [])

            # Set IDs as admin
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.put(
                    "/site/background/videos/ids", json={"ids": [2, 3, 4]}
                )
                self.assertEqual(response.status_code, 200)

                # Verify
                response = await ac.get("/site/background/videos/ids")
                self.assertEqual(response.json(), [2, 3, 4])

    async def test_set_videos_ids_requires_admin(self):
        """Test that setting videos IDs requires SiteSettingSet permission."""
        admin_user = gen_user()
        regular_user = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Register admin user
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": admin_user.username,
                    "password": admin_user.password,
                    "verify_password": admin_user.password,
                    "name": admin_user.name,
                    "email": admin_user.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            # Register a non-admin user (after admin so they don't get auto-admin)
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": regular_user.username,
                    "password": regular_user.password,
                    "verify_password": regular_user.password,
                    "name": regular_user.name,
                    "email": regular_user.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                self.assertEqual(response.status_code, 200)

            # Unauthenticated PUT is rejected
            async with get_client(manager.app) as ac:
                response = await ac.put(
                    "/site/background/videos/ids", json={"ids": [2, 3]}
                )
                self.assertEqual(response.status_code, 401)

            # Login as non-admin user
            async with get_client(manager.app) as ac:
                login_data = {
                    "username": regular_user.username,
                    "password": regular_user.password,
                }
                response = await ac.post("/user/login", json=login_data)
                self.assertEqual(response.status_code, 200)
                regular_token = response.json()["token"]

            # Non-admin PUT is denied
            async with get_client(
                manager.app, {"Authorization": f"Bearer {regular_token}"}
            ) as ac:
                response = await ac.put(
                    "/site/background/videos/ids", json={"ids": [2, 3]}
                )
                self.assertIn(
                    response.status_code,
                    [401, 403],
                    f"Expected 401/403 for non-admin user, got "
                    f"{response.status_code}: {response.text}",
                )

            # Login as admin user
            async with get_client(manager.app) as ac:
                login_data = {
                    "username": admin_user.username,
                    "password": admin_user.password,
                }
                response = await ac.post("/user/login", json=login_data)
                self.assertEqual(response.status_code, 200)
                admin_token = response.json()["token"]

            # Admin PUT succeeds
            async with get_client(
                manager.app, {"Authorization": f"Bearer {admin_token}"}
            ) as ac:
                response = await ac.put(
                    "/site/background/videos/ids", json={"ids": [2, 3]}
                )
                self.assertEqual(
                    response.status_code,
                    200,
                    f"Expected 200 for admin user, got "
                    f"{response.status_code}: {response.text}",
                )

    async def test_videos_fit_api(self):
        """Test videos fit get/set API endpoints."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_client(manager.app) as ac:
                login_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=login_data)
                token = response.json()["token"]

            # Get default
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/background/videos/fit")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), BACKGROUND_VIDEOS_FIT)

            # Set fit as admin
            for fit in VALID_BACKGROUND_ATTACHMENT_FITS:
                async with get_client(
                    manager.app, {"Authorization": f"Bearer {token}"}
                ) as ac:
                    response = await ac.put(
                        "/site/background/videos/fit", json={"fit": fit}
                    )
                    self.assertEqual(response.status_code, 200)

                    response = await ac.get("/site/background/videos/fit")
                    self.assertEqual(response.json(), fit)

    async def test_videos_cycle_api(self):
        """Test videos cycle get/set API endpoints (public GET, admin PUT)."""
        fakeuser = gen_user()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                reg_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                }
                response = await ac.post("/user/register", json=reg_data)
                admin_id = response.json()["id"]

            async with get_session(self._app._engine) as session:
                await make_user_admin(session, admin_id)

            async with get_client(manager.app) as ac:
                login_data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                }
                response = await ac.post("/user/login", json=login_data)
                token = response.json()["token"]

            # Default is off (public GET)
            async with get_client(manager.app) as ac:
                response = await ac.get("/site/background/videos/cycle")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), bool(BACKGROUND_VIDEOS_CYCLE))

            # Unauthenticated PUT is rejected
            async with get_client(manager.app) as ac:
                response = await ac.put(
                    "/site/background/videos/cycle", json={"cycle": True}
                )
                self.assertIn(response.status_code, (401, 403))

            # Set on/off as admin and read back
            for value in (True, False):
                async with get_client(
                    manager.app, {"Authorization": f"Bearer {token}"}
                ) as ac:
                    response = await ac.put(
                        "/site/background/videos/cycle", json={"cycle": value}
                    )
                    self.assertEqual(response.status_code, 200)

                    response = await ac.get("/site/background/videos/cycle")
                    self.assertEqual(response.json(), value)


if __name__ == "__main__":
    unittest.main()


class TestRetireWebglMigration(unittest.TestCase):
    """bg1a on a SQLite database whose settings predate it."""

    ROWS = [
        # path, value, type, rev
        ("background", None, "str", 1),
        ("background.mode", "webgl", "str", 4),
        ("background.webgl", None, "str", 1),
        ("background.webgl.type", "earth", "str", 2),
        ("background.videos.fit", "cover", "str", 3),
        ("site_title", "webgl", "str", 5),
    ]

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.engine = sa.create_engine(
            f"sqlite:///{os.path.join(self._dir.name, 'pre_bg1a.db')}"
        )
        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "CREATE TABLE state_node (path VARCHAR(768) PRIMARY KEY, "
                    "value TEXT, type VARCHAR(16) NOT NULL DEFAULT 'str', "
                    "secret BOOLEAN NOT NULL DEFAULT 0, owner_id INTEGER, "
                    "rev BIGINT NOT NULL DEFAULT 0, modified_time DATETIME, "
                    "modified_by INTEGER)"
                )
            )
            for path, value, type_, rev in self.ROWS:
                conn.execute(
                    sa.text(
                        "INSERT INTO state_node (path, value, type, rev) "
                        "VALUES (:p, :v, :t, :r)"
                    ),
                    {"p": path, "v": value, "t": type_, "r": rev},
                )
        self.m = _load_migration("bg1a_retire_webgl_background.py")

    def tearDown(self):
        self.engine.dispose()
        self._dir.cleanup()

    def _run(self, fn):
        with self.engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                fn()

    def _nodes(self):
        with self.engine.begin() as conn:
            rows = conn.execute(
                sa.text("SELECT path, value, type, rev FROM state_node")
            ).all()
        return {r.path: (r.value, r.type, r.rev) for r in rows}

    def test_up_twice_then_down(self):
        self.assertEqual(self.m.down_revision, "dm3c4a")
        self._run(self.m.upgrade)
        self._run(self.m.upgrade)  # a second run changes nothing
        nodes = self._nodes()
        # Deleted as txwtf.core.settings.delete does: tombstones, rev + 1 once.
        self.assertEqual(nodes["background.mode"], (None, "gone", 5))
        self.assertEqual(nodes["background.webgl"], (None, "gone", 2))
        self.assertEqual(nodes["background.webgl.type"], (None, "gone", 3))
        # The rest is untouched.
        self.assertEqual(nodes["background"], (None, "str", 1))
        self.assertEqual(nodes["background.videos.fit"], ("cover", "str", 3))
        self.assertEqual(nodes["site_title"], ("webgl", "str", 5))
        self._run(self.m.downgrade)
        self.assertEqual(self._nodes(), nodes)

    def test_another_mode_is_kept(self):
        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "UPDATE state_node SET value = 'videos' "
                    "WHERE path = 'background.mode'"
                )
            )
        self._run(self.m.upgrade)
        self.assertEqual(self._nodes()["background.mode"], ("videos", "str", 4))

    def test_no_state_node_table(self):
        with self.engine.begin() as conn:
            conn.execute(sa.text("DROP TABLE state_node"))
        self._run(self.m.upgrade)  # nothing to do, and no error
