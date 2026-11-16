"""
Tests for user preferences functionality.

Tests cover:
- Getting/setting user preferences
- Getting effective settings (user pref or site default)
- Deleting preferences (reverting to default)
- Listing all user preferences
"""

from contextlib import asynccontextmanager
import unittest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI

from txwtf.api import create_app
from txwtf.core.db import get_session
from txwtf.core import (
    gen_user,
    register_user,
    get_or_create_admin_group,
    add_user_to_group,
)
from txwtf.core.errors import GroupError
from txwtf.client import TxwtfClient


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


class TestUserPreferencesAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for user preferences API endpoints."""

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

            return user, token, fakeuser.password

    # =========================================================================
    # User Preference Tests
    # =========================================================================

    async def test_get_all_preferences_empty(self):
        """Test getting all preferences when none are set."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.get("/site/preferences")

                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertIsInstance(data, dict)
                self.assertEqual(len(data), 0)

    async def test_set_and_get_preference(self):
        """Test setting and then getting a preference."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Set a preference
                response = await ac.put(
                    "/site/preferences/post-truncation-length", json={"value": "500"}
                )
                self.assertEqual(response.status_code, 200)

                # Get the preference
                response = await ac.get("/site/preferences/post-truncation-length")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), "500")

    async def test_get_nonexistent_preference_returns_null(self):
        """Test getting a preference that doesn't exist returns null."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.get("/site/preferences/nonexistent-key")
                self.assertEqual(response.status_code, 200)
                self.assertIsNone(response.json())

    async def test_get_preference_with_default(self):
        """Test getting a preference with a default value."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.get(
                    "/site/preferences/nonexistent-key",
                    params={"default": "my-default"},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), "my-default")

    async def test_delete_preference(self):
        """Test deleting a preference."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Set a preference
                response = await ac.put(
                    "/site/preferences/test-key", json={"value": "test-value"}
                )
                self.assertEqual(response.status_code, 200)

                # Verify it's set
                response = await ac.get("/site/preferences/test-key")
                self.assertEqual(response.json(), "test-value")

                # Delete it
                response = await ac.delete("/site/preferences/test-key")
                self.assertEqual(response.status_code, 200)

                # Verify it's gone
                response = await ac.get("/site/preferences/test-key")
                self.assertIsNone(response.json())

    async def test_get_all_preferences_after_setting(self):
        """Test getting all preferences after setting some."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Set multiple preferences
                await ac.put("/site/preferences/key1", json={"value": "value1"})
                await ac.put("/site/preferences/key2", json={"value": "value2"})
                await ac.put("/site/preferences/key3", json={"value": "value3"})

                # Get all
                response = await ac.get("/site/preferences")
                self.assertEqual(response.status_code, 200)

                data = response.json()
                self.assertEqual(len(data), 3)
                self.assertEqual(data["key1"], "value1")
                self.assertEqual(data["key2"], "value2")
                self.assertEqual(data["key3"], "value3")

    async def test_effective_preference_uses_user_value(self):
        """Test that effective preference returns user value when set."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            # Make user admin to set site setting
            await make_user_admin(self._app._engine, user["id"])

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Set site-wide setting
                response = await ac.put(
                    "/site/setting",
                    json={"key": "post_truncation_length", "value": "256"},
                )
                self.assertEqual(response.status_code, 200)

                # Set user preference to a different value
                response = await ac.put(
                    "/site/preferences/post_truncation_length", json={"value": "500"}
                )
                self.assertEqual(response.status_code, 200)

                # Get effective - should be user's value
                response = await ac.get(
                    "/site/preferences/post_truncation_length/effective"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), "500")

    async def test_effective_preference_falls_back_to_site(self):
        """Test that effective preference returns site value when user pref not set."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            # Make user admin to set site setting
            await make_user_admin(self._app._engine, user["id"])

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Set site-wide setting
                response = await ac.put(
                    "/site/setting",
                    json={"key": "test_site_setting", "value": "site-value"},
                )
                self.assertEqual(response.status_code, 200)

                # Get effective without user pref - should be site value
                response = await ac.get("/site/preferences/test_site_setting/effective")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), "site-value")

    async def test_effective_preference_falls_back_to_default(self):
        """Test that effective preference returns default when neither pref nor site setting exists."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Get effective with default
                response = await ac.get(
                    "/site/preferences/no_such_key/effective",
                    params={"default": "fallback-value"},
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), "fallback-value")

    async def test_preferences_are_user_specific(self):
        """Test that preferences are isolated per user."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Create two users
            user1, token1, _ = await self._register_and_login(manager)
            user2, token2, _ = await self._register_and_login(manager)

            # User 1 sets a preference
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token1}"}
            ) as ac:
                await ac.put("/site/preferences/my-pref", json={"value": "user1-value"})

            # User 2 sets the same key to a different value
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token2}"}
            ) as ac:
                await ac.put("/site/preferences/my-pref", json={"value": "user2-value"})

            # Verify each user sees their own value
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token1}"}
            ) as ac:
                response = await ac.get("/site/preferences/my-pref")
                self.assertEqual(response.json(), "user1-value")

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token2}"}
            ) as ac:
                response = await ac.get("/site/preferences/my-pref")
                self.assertEqual(response.json(), "user2-value")

    async def test_update_preference_overwrites(self):
        """Test that setting a preference again overwrites the previous value."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Set initial value
                await ac.put(
                    "/site/preferences/overwrite-test", json={"value": "first"}
                )
                response = await ac.get("/site/preferences/overwrite-test")
                self.assertEqual(response.json(), "first")

                # Overwrite
                await ac.put(
                    "/site/preferences/overwrite-test", json={"value": "second"}
                )
                response = await ac.get("/site/preferences/overwrite-test")
                self.assertEqual(response.json(), "second")


class TestUserPreferencesCore(unittest.IsolatedAsyncioTestCase):
    """Tests for user preferences core functions."""

    async def asyncSetUp(self):
        from txwtf.core.db import get_engine, init_db

        # Import models to ensure they are registered with SQLModel.metadata
        import txwtf.core.model  # noqa: F401

        self._engine = get_engine()
        await init_db(self._engine)

    async def asyncTearDown(self):
        await self._engine.dispose()

    async def test_get_user_preference_core(self):
        """Test the core get_user_preference function."""
        from txwtf.core import (
            get_user_preference,
            set_user_preference,
            register_user,
            gen_user,
        )

        async with get_session(self._engine) as session:
            # Create a user
            fakeuser = gen_user()
            user = await register_user(
                session,
                fakeuser.username,
                fakeuser.password,
                fakeuser.password,  # verify_password
                fakeuser.name,
                fakeuser.email,
            )

            # Initially no preference
            result = await get_user_preference(session, user.id, "test-key")
            self.assertIsNone(result)

            # With default
            result = await get_user_preference(
                session, user.id, "test-key", "my-default"
            )
            self.assertEqual(result, "my-default")

    async def test_set_user_preference_core(self):
        """Test the core set_user_preference function."""
        from txwtf.core import (
            get_user_preference,
            set_user_preference,
            register_user,
            gen_user,
        )

        async with get_session(self._engine) as session:
            # Create a user
            fakeuser = gen_user()
            user = await register_user(
                session,
                fakeuser.username,
                fakeuser.password,
                fakeuser.password,  # verify_password
                fakeuser.name,
                fakeuser.email,
            )

            # Set preference
            pref = await set_user_preference(session, user.id, "test-key", "test-value")
            self.assertEqual(pref.key, "test-key")
            self.assertEqual(pref.value, "test-value")

            # Get it back
            result = await get_user_preference(session, user.id, "test-key")
            self.assertEqual(result, "test-value")

    async def test_delete_user_preference_core(self):
        """Test the core delete_user_preference function."""
        from txwtf.core import (
            get_user_preference,
            set_user_preference,
            delete_user_preference,
            register_user,
            gen_user,
        )

        async with get_session(self._engine) as session:
            # Create a user
            fakeuser = gen_user()
            user = await register_user(
                session,
                fakeuser.username,
                fakeuser.password,
                fakeuser.password,  # verify_password
                fakeuser.name,
                fakeuser.email,
            )

            # Set and then delete
            await set_user_preference(session, user.id, "to-delete", "value")
            result = await delete_user_preference(session, user.id, "to-delete")
            self.assertTrue(result)

            # Verify gone
            result = await get_user_preference(session, user.id, "to-delete")
            self.assertIsNone(result)

            # Deleting non-existent returns False
            result = await delete_user_preference(session, user.id, "nonexistent")
            self.assertFalse(result)

    async def test_get_all_user_preferences_core(self):
        """Test the core get_all_user_preferences function."""
        from txwtf.core import (
            get_all_user_preferences,
            set_user_preference,
            register_user,
            gen_user,
        )

        async with get_session(self._engine) as session:
            # Create a user
            fakeuser = gen_user()
            user = await register_user(
                session,
                fakeuser.username,
                fakeuser.password,
                fakeuser.password,  # verify_password
                fakeuser.name,
                fakeuser.email,
            )

            # Set multiple
            await set_user_preference(session, user.id, "pref1", "val1")
            await set_user_preference(session, user.id, "pref2", "val2")

            # Get all
            prefs = await get_all_user_preferences(session, user.id)
            self.assertEqual(len(prefs), 2)
            self.assertEqual(prefs["pref1"], "val1")
            self.assertEqual(prefs["pref2"], "val2")


if __name__ == "__main__":
    unittest.main()
