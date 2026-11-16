"""
Tests for user profile image functionality including:
- Profile background images
- Header images
- Card images
- Avatar resolution

These tests verify both the core functions and API endpoints.
"""

import hashlib
import unittest
from contextlib import asynccontextmanager

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI

from txwtf.api import create_app
from txwtf.core import (
    gen_user,
    register_user,
    get_or_create_admin_group,
    add_user_to_group,
    update_user,
)
from txwtf.core import resolve_user_avatar_url, resolve_user_card_image_url
from txwtf.core import resolve_user_header_image_url, resolve_user_profile_bg_url
from txwtf.core.db import get_session
from txwtf.core.model import User, UserFile
from txwtf.core.errors import GroupError


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


async def make_user_admin(engine, user_id):
    """Helper function to make a user an admin."""
    async with get_session(engine) as session:
        admin_group = await get_or_create_admin_group(session)
        try:
            await add_user_to_group(session, admin_group.id, user_id, do_commit=False)
            await session.commit()
        except GroupError:
            pass


async def create_test_user_file(
    session,
    user_id,
    storage_key,
    *,
    original_name=None,
    deleted=False,
):
    """Create a minimal UserFile row for tests with required metadata."""
    userfile = UserFile(
        user_id=user_id,
        original_name=original_name or storage_key,
        mime_type="image/jpeg",
        file_size=1024,
        storage_key=storage_key,
        checksum_sha256=hashlib.sha256(storage_key.encode()).hexdigest(),
        deleted=deleted,
    )
    session.add(userfile)
    await session.commit()
    await session.refresh(userfile)
    return userfile


class TestProfileBackgroundCore(unittest.IsolatedAsyncioTestCase):
    """Tests for profile background core functionality."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def test_resolve_profile_bg_url_with_url(self):
        """Test resolving profile background URL when user has a URL set."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            engine = self._app._engine

            # Create a user
            fakeuser = gen_user()
            async with get_session(engine) as session:
                user = await register_user(
                    session,
                    fakeuser.username,
                    fakeuser.password,
                    fakeuser.password,
                    fakeuser.name,
                    fakeuser.email,
                )
                user_id = user.id

            # Set profile_bg_url
            test_url = "https://example.com/bg.jpg"
            async with get_session(engine) as session:
                await update_user(session, user_id, profile_bg_url=test_url)

            # Resolve the URL
            async with get_session(engine) as session:
                from sqlmodel import select

                result = await session.exec(select(User).where(User.id == user_id))
                user = result.one()
                resolved_url = await resolve_user_profile_bg_url(session, user)

            self.assertEqual(resolved_url, test_url)

    async def test_resolve_profile_bg_url_with_file_id(self):
        """Test resolving profile background URL when user has a file ID set."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            engine = self._app._engine

            # Create a user
            fakeuser = gen_user()
            async with get_session(engine) as session:
                user = await register_user(
                    session,
                    fakeuser.username,
                    fakeuser.password,
                    fakeuser.password,
                    fakeuser.name,
                    fakeuser.email,
                )
                user_id = user.id

            # Create a UserFile
            async with get_session(engine) as session:
                userfile = await create_test_user_file(
                    session,
                    user_id,
                    storage_key="test_bg.jpg",
                    original_name="test_bg.jpg",
                )
                file_id = userfile.id

            # Set profile_bg_file_id
            async with get_session(engine) as session:
                await update_user(session, user_id, profile_bg_file_id=file_id)

            # Resolve the URL - should return the file path
            async with get_session(engine) as session:
                from sqlmodel import select

                result = await session.exec(select(User).where(User.id == user_id))
                user = result.one()
                resolved_url = await resolve_user_profile_bg_url(session, user)

            self.assertEqual(resolved_url, "/uploads/test_bg.jpg")

    async def test_resolve_profile_bg_url_file_takes_precedence(self):
        """Test that file ID takes precedence over URL."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            engine = self._app._engine

            # Create a user
            fakeuser = gen_user()
            async with get_session(engine) as session:
                user = await register_user(
                    session,
                    fakeuser.username,
                    fakeuser.password,
                    fakeuser.password,
                    fakeuser.name,
                    fakeuser.email,
                )
                user_id = user.id

            # Create a UserFile
            async with get_session(engine) as session:
                userfile = await create_test_user_file(
                    session,
                    user_id,
                    storage_key="bg_from_file.jpg",
                    original_name="bg_from_file.jpg",
                )
                file_id = userfile.id

            # Set both URL and file_id - file should take precedence
            async with get_session(engine) as session:
                await update_user(
                    session,
                    user_id,
                    profile_bg_url="https://example.com/should_not_use.jpg",
                    profile_bg_file_id=file_id,
                )

            # Resolve the URL - should return file path, not URL
            async with get_session(engine) as session:
                from sqlmodel import select

                result = await session.exec(select(User).where(User.id == user_id))
                user = result.one()
                resolved_url = await resolve_user_profile_bg_url(session, user)

            self.assertEqual(resolved_url, "/uploads/bg_from_file.jpg")

    async def test_resolve_profile_bg_url_deleted_file_fallback(self):
        """Test that a deleted file falls back to URL."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            engine = self._app._engine

            # Create a user
            fakeuser = gen_user()
            async with get_session(engine) as session:
                user = await register_user(
                    session,
                    fakeuser.username,
                    fakeuser.password,
                    fakeuser.password,
                    fakeuser.name,
                    fakeuser.email,
                )
                user_id = user.id

            # Create a deleted UserFile
            async with get_session(engine) as session:
                userfile = await create_test_user_file(
                    session,
                    user_id,
                    storage_key="deleted_bg.jpg",
                    original_name="deleted_bg.jpg",
                    deleted=True,
                )
                file_id = userfile.id

            # Set both URL and file_id (deleted file)
            fallback_url = "https://example.com/fallback.jpg"
            async with get_session(engine) as session:
                from sqlmodel import select

                result = await session.exec(select(User).where(User.id == user_id))
                user_record = result.one()
                user_record.profile_bg_file_id = file_id
                user_record.profile_bg_url = fallback_url
                await session.commit()

            # Resolve the URL - should return URL since file is deleted
            async with get_session(engine) as session:
                from sqlmodel import select

                result = await session.exec(select(User).where(User.id == user_id))
                user = result.one()
                resolved_url = await resolve_user_profile_bg_url(session, user)

            self.assertEqual(resolved_url, fallback_url)

    async def test_resolve_profile_bg_url_no_background(self):
        """Test that None is returned when user has no profile background."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            engine = self._app._engine

            # Create a user with no profile background
            fakeuser = gen_user()
            async with get_session(engine) as session:
                user = await register_user(
                    session,
                    fakeuser.username,
                    fakeuser.password,
                    fakeuser.password,
                    fakeuser.name,
                    fakeuser.email,
                )
                user_id = user.id

            # Resolve the URL - should return None
            async with get_session(engine) as session:
                from sqlmodel import select

                result = await session.exec(select(User).where(User.id == user_id))
                user = result.one()
                resolved_url = await resolve_user_profile_bg_url(session, user)

            self.assertIsNone(resolved_url)


class TestProfileBackgroundAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for profile background API functionality."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager):
        """Helper to register a user and get auth token."""
        fakeuser = gen_user()

        async with get_client(manager.app) as ac:
            # Register
            data = {
                "username": fakeuser.username,
                "password": fakeuser.password,
                "verify_password": fakeuser.password,
                "name": fakeuser.name,
                "email": fakeuser.email,
                "add_user_to_default_group": True,
            }
            response = await ac.post("/user/register", json=data)
            self.assertEqual(response.status_code, 200)
            user = response.json()

            # Login
            login_data = {
                "username": fakeuser.username,
                "password": fakeuser.password,
            }
            response = await ac.post("/user/login", json=login_data)
            self.assertEqual(response.status_code, 200)
            token = response.json()["token"]

            return user, token

    async def test_update_profile_bg_url(self):
        """Test updating profile background URL via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token = await self._register_and_login(manager)

            headers = {"Authorization": f"Bearer {token}"}
            test_url = "https://example.com/profile_bg.jpg"

            async with get_client(manager.app, headers) as ac:
                response = await ac.put(
                    "/user/update",
                    json={"user_id": user["id"], "profile_bg_url": test_url},
                )

                self.assertEqual(response.status_code, 200)
                updated_user = response.json()
                self.assertEqual(updated_user.get("profile_bg_url"), test_url)

    async def test_update_profile_bg_file_id(self):
        """Test updating profile background file ID via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token = await self._register_and_login(manager)
            headers = {"Authorization": f"Bearer {token}"}

            # First upload a file
            file_content = b"test background image data"
            files = {"file": ("bg.jpg", file_content, "image/jpeg")}

            async with get_client(manager.app, headers) as ac:
                upload_response = await ac.post("/social/files", files=files)
                self.assertEqual(upload_response.status_code, 200)
                uploaded_file = upload_response.json()
                file_id = uploaded_file["id"]

                # Update profile_bg_file_id
                response = await ac.put(
                    "/user/update",
                    json={"user_id": user["id"], "profile_bg_file_id": file_id},
                )

                self.assertEqual(response.status_code, 200)
                updated_user = response.json()
                self.assertEqual(updated_user.get("profile_bg_file_id"), file_id)

    async def test_profile_includes_bg_url(self):
        """Test that profile endpoint includes profile_bg_url."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token = await self._register_and_login(manager)
            headers = {"Authorization": f"Bearer {token}"}

            test_url = "https://example.com/my_bg.jpg"

            async with get_client(manager.app, headers) as ac:
                # Set profile background
                await ac.put(
                    "/user/update",
                    json={"user_id": user["id"], "profile_bg_url": test_url},
                )

                # Get profile - should include profile_bg_url
                response = await ac.get(f"/user/profile/{user['id']}")

                self.assertEqual(response.status_code, 200)
                profile = response.json()
                self.assertEqual(profile.get("profile_bg_url"), test_url)


class TestHeaderAndCardImages(unittest.IsolatedAsyncioTestCase):
    """Tests for header and card image functionality."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def test_resolve_header_image_url(self):
        """Test resolving header image URL."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            engine = self._app._engine

            fakeuser = gen_user()
            async with get_session(engine) as session:
                user = await register_user(
                    session,
                    fakeuser.username,
                    fakeuser.password,
                    fakeuser.password,
                    fakeuser.name,
                    fakeuser.email,
                )
                user_id = user.id

            test_url = "https://example.com/header.jpg"
            async with get_session(engine) as session:
                await update_user(session, user_id, header_image_url=test_url)

            async with get_session(engine) as session:
                from sqlmodel import select

                result = await session.exec(select(User).where(User.id == user_id))
                user = result.one()
                resolved_url = await resolve_user_header_image_url(session, user)

            self.assertEqual(resolved_url, test_url)

    async def test_resolve_card_image_url(self):
        """Test resolving card image URL."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            engine = self._app._engine

            fakeuser = gen_user()
            async with get_session(engine) as session:
                user = await register_user(
                    session,
                    fakeuser.username,
                    fakeuser.password,
                    fakeuser.password,
                    fakeuser.name,
                    fakeuser.email,
                )
                user_id = user.id

            test_url = "https://example.com/card.jpg"
            async with get_session(engine) as session:
                await update_user(session, user_id, card_image_url=test_url)

            async with get_session(engine) as session:
                from sqlmodel import select

                result = await session.exec(select(User).where(User.id == user_id))
                user = result.one()
                resolved_url = await resolve_user_card_image_url(session, user)

            self.assertEqual(resolved_url, test_url)


if __name__ == "__main__":
    unittest.main()
