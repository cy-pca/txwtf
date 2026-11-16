"""
Tests for the system timezone setting.

This module tests:
1. Default timezone value (UTC)
2. Timezone persistence across sessions
3. Permission enforcement (only admins can modify)
4. API endpoint functionality
5. Client method functionality
"""

import unittest
from datetime import datetime, timezone

from asgi_lifespan import LifespanManager
import httpx
import email_validator

from txwtf.api import create_app
from txwtf.core import (
    gen_user,
    register_user,
    get_system_timezone,
    set_system_timezone,
    create_group,
    add_user_to_group,
    add_group_permission,
    get_or_create_admin_group,
)
from txwtf.core.db import get_engine, init_db, get_session
from txwtf.core.codes import PermissionCode
from txwtf.core.defaults import SYSTEM_TIMEZONE
from txwtf.core.errors import PermissionError, GroupError
from txwtf.client import TxwtfClient

# Turn off DNS validation for tests
email_validator.TEST_ENVIRONMENT = True


async def make_user_admin(engine, user_id):
    """Helper function to make a user an admin by adding them to the admin group."""
    async with get_session(engine) as session:
        admin_group = await get_or_create_admin_group(session)
        if admin_group.id is None:
            raise ValueError("Admin group has no ID")
        try:
            await add_user_to_group(session, admin_group.id, user_id, do_commit=False)
            await session.commit()
        except GroupError:
            pass  # User already in admin group


class FakeRequest:
    """Fake request object for testing."""

    def __init__(self, **kwargs):
        self.referrer = kwargs.get("referrer", "localhost")
        self.user_agent = kwargs.get("user_agent", "test-agent")
        self.endpoint = kwargs.get("endpoint", "/test")
        self.remote_addr = kwargs.get("remote_addr", "127.0.0.1")
        self.headers = kwargs.get("headers", {"X-Forwarded-For": "192.168.0.1"})


class TestTimezoneCore(unittest.IsolatedAsyncioTestCase):
    """Tests for timezone functionality at the core level."""

    async def asyncSetUp(self):
        self._engine = get_engine("sqlite+aiosqlite://")
        await init_db(self._engine)

    async def asyncTearDown(self):
        await self._engine.dispose()

    async def test_default_timezone(self):
        """Test that the default timezone is UTC."""
        async with get_session(self._engine) as session:
            tz = await get_system_timezone(session)
            self.assertEqual(tz, SYSTEM_TIMEZONE)
            self.assertEqual(tz, "UTC")

    async def test_timezone_persistence(self):
        """Test that timezone setting persists across sessions."""
        # Set timezone in one session
        async with get_session(self._engine) as session:
            await set_system_timezone(session, "America/New_York")

        # Read back in a new session
        async with get_session(self._engine) as session:
            tz = await get_system_timezone(session)
            self.assertEqual(tz, "America/New_York")

    async def test_timezone_permission_required(self):
        """Test that modifying timezone requires SettingModify permission."""
        cur_time = datetime.now(timezone.utc)
        request = FakeRequest()

        async with get_session(self._engine) as session:
            # Create admin user first (gets admin permissions)
            admin_fake = gen_user()
            admin_user = await register_user(
                session,
                admin_fake.username,
                admin_fake.password,
                admin_fake.password,
                admin_fake.name,
                admin_fake.email,
                request,
                cur_time,
                add_user_to_default_group=True,
            )

            # Create unprivileged user
            user_fake = gen_user()
            unprivileged_user = await register_user(
                session,
                user_fake.username,
                user_fake.password,
                user_fake.password,
                user_fake.name,
                user_fake.email,
                request,
                cur_time,
                add_user_to_default_group=False,  # No group = no permissions
            )

        # Try to set timezone as unprivileged user - should fail
        async with get_session(self._engine, user_id=unprivileged_user.id) as session:
            with self.assertRaises(PermissionError):
                await set_system_timezone(session, "Europe/London")

        # Admin user should be able to set timezone
        async with get_session(self._engine, user_id=admin_user.id) as session:
            await set_system_timezone(session, "Europe/London")

        # Verify the change persisted
        async with get_session(self._engine) as session:
            tz = await get_system_timezone(session)
            self.assertEqual(tz, "Europe/London")

    async def test_timezone_various_values(self):
        """Test setting various valid timezone values."""
        timezones = [
            "UTC",
            "America/New_York",
            "America/Los_Angeles",
            "Europe/London",
            "Europe/Paris",
            "Asia/Tokyo",
            "Australia/Sydney",
            "Pacific/Auckland",
        ]

        for tz_value in timezones:
            async with get_session(self._engine) as session:
                await set_system_timezone(session, tz_value)
                result = await get_system_timezone(session)
                self.assertEqual(result, tz_value)


class TestTimezoneAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for timezone functionality via the API."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def test_get_timezone_public(self):
        """Test that GET /site/timezone is publicly accessible."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Should be able to get timezone without authentication
                tz = await client.site.get_timezone()
                self.assertEqual(tz, "UTC")
            finally:
                await client.close()

    async def test_set_timezone_requires_auth(self):
        """Test that PUT /site/timezone requires authentication."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Should fail without authentication (401 or 403)
                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.site.set_timezone("America/New_York")
                self.assertIn(context.exception.response.status_code, [401, 403])
            finally:
                await client.close()

    async def test_set_timezone_admin_only(self):
        """Test that only admin users can modify timezone."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register admin user
                admin_fake = gen_user()
                reg_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                    add_user_to_default_group=True,
                )

                # Make user admin (handles shared database state)
                await make_user_admin(self._app._engine, reg_resp["id"])

                # Login as admin
                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Admin should be able to set timezone
                result = await client.site.set_timezone("America/New_York")
                self.assertEqual(result["url"], "America/New_York")

                # Verify the change
                tz = await client.site.get_timezone()
                self.assertEqual(tz, "America/New_York")

            finally:
                await client.close()

    async def test_set_timezone_non_admin_denied(self):
        """Test that non-admin users cannot modify timezone."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register admin user first (to initialize the system)
                admin_fake = gen_user()
                admin_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )

                # Make the first user admin (handles shared database state)
                await make_user_admin(self._app._engine, admin_resp["id"])

                # Register regular user (without default group to avoid permissions)
                # We need to do this via the core to avoid default group permissions
                user_fake = gen_user()
                async with get_session(self._app._engine) as session:
                    await register_user(
                        session,
                        user_fake.username,
                        user_fake.password,
                        user_fake.password,
                        user_fake.name,
                        user_fake.email,
                        add_user_to_default_group=False,
                    )

                # Login as regular user
                login_resp = await client.user.login(
                    username=user_fake.username, password=user_fake.password
                )
                client.set_token(login_resp["token"])

                # Regular user should NOT be able to set timezone
                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.site.set_timezone("Europe/London")
                self.assertEqual(context.exception.response.status_code, 401)

            finally:
                await client.close()

    async def test_timezone_persistence_via_api(self):
        """Test that timezone changes persist across API sessions."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register and login as admin
                admin_fake = gen_user()
                reg_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )

                # Make user admin (handles shared database state)
                await make_user_admin(self._app._engine, reg_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Set timezone
                await client.site.set_timezone("Asia/Tokyo")

                # Logout
                await client.user.logout()
                client.set_token(None)

                # Read timezone without auth - should still be Asia/Tokyo
                tz = await client.site.get_timezone()
                self.assertEqual(tz, "Asia/Tokyo")

            finally:
                await client.close()


class TestClientJWTToken(unittest.IsolatedAsyncioTestCase):
    """Tests for the TxwtfClient JWT token functionality."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def test_client_with_preexisting_token(self):
        """Test that client can be initialized with a pre-existing token."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # First, get a token using normal login
            client1 = TxwtfClient("http://test")
            client1.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register user
                user_fake = gen_user()
                await client1.user.register(
                    username=user_fake.username,
                    password=user_fake.password,
                    verify_password=user_fake.password,
                    name=user_fake.name,
                    email=user_fake.email,
                    add_user_to_default_group=True,
                )

                # Login and get token
                login_resp = await client1.user.login(
                    username=user_fake.username, password=user_fake.password
                )
                saved_token = login_resp["token"]

                # Now create a NEW client with the saved token
                client2 = TxwtfClient("http://test", token=saved_token)
                client2.client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=manager.app),
                    base_url="http://test",
                )

                # Client2 should be able to use authenticated endpoints
                self_user = await client2.user.get_self()
                self.assertEqual(self_user["username"], user_fake.username)

                await client2.close()
            finally:
                await client1.close()

    async def test_convenience_login_method(self):
        """Test the convenience login method on TxwtfClient."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register user
                user_fake = gen_user()
                await client.user.register(
                    username=user_fake.username,
                    password=user_fake.password,
                    verify_password=user_fake.password,
                    name=user_fake.name,
                    email=user_fake.email,
                    add_user_to_default_group=True,
                )

                # Use convenience login method
                login_resp = await client.login(
                    username=user_fake.username, password=user_fake.password
                )

                # Token should be automatically set
                self.assertIsNotNone(client.token)
                self.assertEqual(client.token, login_resp["token"])

                # Should be able to use authenticated endpoints
                self_user = await client.user.get_self()
                self.assertEqual(self_user["username"], user_fake.username)

            finally:
                await client.close()

    async def test_convenience_logout_method(self):
        """Test the convenience logout method on TxwtfClient."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register user
                user_fake = gen_user()
                await client.user.register(
                    username=user_fake.username,
                    password=user_fake.password,
                    verify_password=user_fake.password,
                    name=user_fake.name,
                    email=user_fake.email,
                )

                # Login
                await client.login(
                    username=user_fake.username, password=user_fake.password
                )
                self.assertIsNotNone(client.token)

                # Logout using convenience method
                await client.logout()

                # Token should be cleared
                self.assertIsNone(client.token)

            finally:
                await client.close()

    async def test_get_token_method(self):
        """Test the get_token method."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Initially no token
                self.assertIsNone(client.get_token())

                # Register user
                user_fake = gen_user()
                await client.user.register(
                    username=user_fake.username,
                    password=user_fake.password,
                    verify_password=user_fake.password,
                    name=user_fake.name,
                    email=user_fake.email,
                )

                # Login
                await client.login(
                    username=user_fake.username, password=user_fake.password
                )

                # Now get_token should return the token
                token = client.get_token()
                self.assertIsNotNone(token)
                self.assertEqual(token, client.token)

            finally:
                await client.close()

    async def test_clear_token_method(self):
        """Test the clear_token method."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register user
                user_fake = gen_user()
                await client.user.register(
                    username=user_fake.username,
                    password=user_fake.password,
                    verify_password=user_fake.password,
                    name=user_fake.name,
                    email=user_fake.email,
                )

                # Login
                await client.login(
                    username=user_fake.username, password=user_fake.password
                )
                self.assertIsNotNone(client.token)

                # Clear the token manually
                client.clear_token()
                self.assertIsNone(client.token)
                self.assertIsNone(client.get_token())

            finally:
                await client.close()

    async def test_token_reuse_across_multiple_requests(self):
        """Test that a pre-existing token works for multiple authenticated requests."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # First, get a token using normal login
            client1 = TxwtfClient("http://test")
            client1.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register admin user
                user_fake = gen_user()
                reg_resp = await client1.user.register(
                    username=user_fake.username,
                    password=user_fake.password,
                    verify_password=user_fake.password,
                    name=user_fake.name,
                    email=user_fake.email,
                    add_user_to_default_group=True,
                )

                # Make user admin (handles shared database state)
                await make_user_admin(self._app._engine, reg_resp["id"])

                # Login and get token
                login_resp = await client1.login(
                    username=user_fake.username, password=user_fake.password
                )
                saved_token = login_resp["token"]

                # Create new client with pre-existing token
                client2 = TxwtfClient("http://test", token=saved_token)
                client2.client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=manager.app),
                    base_url="http://test",
                )

                # Make multiple authenticated requests
                self_user = await client2.user.get_self()
                self.assertEqual(self_user["username"], user_fake.username)

                # Set timezone to a known value first (handles shared database state)
                await client2.site.set_timezone("Europe/Berlin")

                # Verify the timezone was set correctly
                tz = await client2.site.get_timezone()
                self.assertEqual(tz, "Europe/Berlin")

                # Get site logo
                logo = await client2.site.get_logo()
                self.assertIsNotNone(logo)

                await client2.close()
            finally:
                await client1.close()


if __name__ == "__main__":
    unittest.main()
