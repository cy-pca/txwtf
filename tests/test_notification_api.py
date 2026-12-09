"""
Tests for the txwtf.api notification endpoints.

Tests cover:
- Listing notifications
- Getting notification count
- Marking notifications as viewed
- Deleting notifications
- Permission checks
"""

import unittest
from decimal import Decimal

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core.codes import PermissionGroups
from txwtf.core import gen_user, register_user
from txwtf.core.db import get_session
from txwtf.core.notification import create_notification
from txwtf.core.model import NotificationType


class TestNotificationAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _setup_test_user(self, manager):
        """
        Set up a test user with notifications.
        Returns dict with token and user info.
        """
        # Register user (first user is admin)
        user_fake = gen_user()
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                user_fake.username,
                user_fake.password,
                user_fake.password,
                user_fake.name,
                user_fake.email,
                add_user_to_default_group=True,
            )
            user_id = user.id

        # Login as user
        async with AsyncClient(
            transport=ASGITransport(app=manager.app), base_url="http://localhost"
        ) as ac:
            response = await ac.post(
                "/user/login",
                json={
                    "username": user_fake.username,
                    "password": user_fake.password,
                },
            )
            self.assertEqual(response.status_code, 200)
            token = response.json()["token"]

        return {
            "token": token,
            "user_id": user_id,
            "username": user_fake.username,
        }

    async def _create_test_notifications(self, engine, user_id, count=5):
        """Create test notifications for a user."""
        notification_ids = []
        async with get_session(engine) as session:
            for i in range(count):
                n = await create_notification(
                    session=session,
                    user_id=user_id,
                    notification_type=NotificationType.TRANSFER_RECEIVED,
                    message=f"Test notification {i}",
                    extra_data={"test": i},
                )
                notification_ids.append(n.id)
            await session.commit()
        return notification_ids

    async def test_list_notifications(self):
        """Test listing notifications endpoint."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user_info = await self._setup_test_user(manager)

            # Create some notifications
            await self._create_test_notifications(
                self._app._engine, user_info["user_id"], count=5
            )

            # List notifications
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user_info['token']}"},
            ) as ac:
                response = await ac.get("/notifications/")
                self.assertEqual(response.status_code, 200)

                data = response.json()
                self.assertIn("notifications", data)
                self.assertEqual(len(data["notifications"]), 5)
                self.assertIn("total_count", data)

    async def test_list_notifications_pagination(self):
        """Test notification pagination."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user_info = await self._setup_test_user(manager)

            # Create 15 notifications
            await self._create_test_notifications(
                self._app._engine, user_info["user_id"], count=15
            )

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user_info['token']}"},
            ) as ac:
                # Get first page
                response = await ac.get("/notifications/?limit=5&offset=0")
                self.assertEqual(response.status_code, 200)
                page1 = response.json()["notifications"]
                self.assertEqual(len(page1), 5)
                # The total counts every match, not just this page.
                self.assertEqual(response.json()["total_count"], 15)

                # Get second page
                response = await ac.get("/notifications/?limit=5&offset=5")
                self.assertEqual(response.status_code, 200)
                page2 = response.json()["notifications"]
                self.assertEqual(len(page2), 5)
                self.assertEqual(response.json()["total_count"], 15)

                # Ensure no duplicates
                ids1 = {n["id"] for n in page1}
                ids2 = {n["id"] for n in page2}
                self.assertEqual(len(ids1.intersection(ids2)), 0)

    async def test_list_notifications_filter_by_viewed(self):
        """Test filtering notifications by viewed status."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user_info = await self._setup_test_user(manager)
            notification_ids = await self._create_test_notifications(
                self._app._engine, user_info["user_id"], count=5
            )

            # Mark one as viewed
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user_info['token']}"},
            ) as ac:
                response = await ac.post(f"/notifications/{notification_ids[0]}/viewed")
                self.assertEqual(response.status_code, 200)

                # Get only unviewed
                response = await ac.get("/notifications/?viewed=false")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(len(data["notifications"]), 4)
                self.assertEqual(data["total_count"], 4)

                # Get only viewed
                response = await ac.get("/notifications/?viewed=true")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(len(data["notifications"]), 1)
                self.assertEqual(data["total_count"], 1)

    async def test_get_notification_count(self):
        """Test getting unviewed notification count."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user_info = await self._setup_test_user(manager)
            notification_ids = await self._create_test_notifications(
                self._app._engine, user_info["user_id"], count=5
            )

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user_info['token']}"},
            ) as ac:
                response = await ac.get("/notifications/count")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["unviewed_count"], 5)

                # Mark one as viewed
                response = await ac.post(f"/notifications/{notification_ids[0]}/viewed")
                self.assertEqual(response.status_code, 200)

                # Count should decrease
                response = await ac.get("/notifications/count")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["unviewed_count"], 4)

    async def test_mark_notification_viewed(self):
        """Test marking a single notification as viewed."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user_info = await self._setup_test_user(manager)
            notification_ids = await self._create_test_notifications(
                self._app._engine, user_info["user_id"], count=1
            )

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user_info['token']}"},
            ) as ac:
                # Mark as viewed
                response = await ac.post(f"/notifications/{notification_ids[0]}/viewed")
                self.assertEqual(response.status_code, 200)

                data = response.json()
                self.assertTrue(data["viewed"])
                self.assertIsNotNone(data.get("viewed_at"))

    async def test_mark_all_notifications_viewed(self):
        """Test marking all notifications as viewed."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user_info = await self._setup_test_user(manager)
            await self._create_test_notifications(
                self._app._engine, user_info["user_id"], count=5
            )

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user_info['token']}"},
            ) as ac:
                # Verify count is 5
                response = await ac.get("/notifications/count")
                self.assertEqual(response.json()["unviewed_count"], 5)

                # Mark all as viewed
                response = await ac.post("/notifications/viewed", json={})
                self.assertEqual(response.status_code, 200)
                self.assertIn(
                    "5", response.json()["message"]
                )  # Should say "Marked 5 notification(s) as viewed"

                # Verify count is now 0
                response = await ac.get("/notifications/count")
                self.assertEqual(response.json()["unviewed_count"], 0)

    async def test_delete_notification(self):
        """Test deleting a notification."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user_info = await self._setup_test_user(manager)
            notification_ids = await self._create_test_notifications(
                self._app._engine, user_info["user_id"], count=1
            )

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user_info['token']}"},
            ) as ac:
                # Delete notification
                response = await ac.delete(f"/notifications/{notification_ids[0]}")
                self.assertEqual(response.status_code, 200)
                self.assertIn("message", response.json())

                # Verify it's gone
                response = await ac.get("/notifications/")
                self.assertEqual(len(response.json()["notifications"]), 0)

    async def test_unauthorized_access(self):
        """Test that endpoints require authentication."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app), base_url="http://localhost"
            ) as ac:
                # List notifications without auth
                response = await ac.get("/notifications/")
                self.assertEqual(response.status_code, 401)

                # Get count without auth
                response = await ac.get("/notifications/count")
                self.assertEqual(response.status_code, 401)

                # Mark viewed without auth
                response = await ac.post("/notifications/viewed", json={})
                self.assertEqual(response.status_code, 401)

                # Delete without auth
                response = await ac.delete("/notifications/1")
                self.assertEqual(response.status_code, 401)

    async def test_cannot_access_other_user_notifications(self):
        """Test that users cannot access other users' notifications."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up first user
            user1_info = await self._setup_test_user(manager)

            # Set up second user
            user2_fake = gen_user()
            async with get_session(self._app._engine) as session:
                user2 = await register_user(
                    session,
                    user2_fake.username,
                    user2_fake.password,
                    user2_fake.password,
                    user2_fake.name,
                    user2_fake.email,
                    add_user_to_default_group=True,
                )
                user2_id = user2.id

            # Login as user2
            async with AsyncClient(
                transport=ASGITransport(app=manager.app), base_url="http://localhost"
            ) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user2_fake.username,
                        "password": user2_fake.password,
                    },
                )
                user2_token = response.json()["token"]

            # Create notifications for user1
            notification_ids = await self._create_test_notifications(
                self._app._engine, user1_info["user_id"], count=3
            )

            # User2 tries to mark user1's notification as viewed
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user2_token}"},
            ) as ac:
                response = await ac.post(f"/notifications/{notification_ids[0]}/viewed")
                # Should fail with permission error (401, 403, or 404)
                self.assertIn(response.status_code, [401, 403, 404])

            # User2 tries to delete user1's notification
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user2_token}"},
            ) as ac:
                response = await ac.delete(f"/notifications/{notification_ids[0]}")
                # Should fail with permission error (401, 403, or 404)
                self.assertIn(response.status_code, [401, 403, 404])

    async def test_notification_response_format(self):
        """Test that notification responses have the correct format."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user_info = await self._setup_test_user(manager)

            # Create a notification
            async with get_session(self._app._engine) as session:
                await create_notification(
                    session=session,
                    user_id=user_info["user_id"],
                    notification_type=NotificationType.TRANSFER_RECEIVED,
                    message="You received 100 USD",
                    related_id=123,
                    related_type="transfer",
                    extra_data={"amount": "100", "currency": "USD"},
                )
                await session.commit()

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user_info['token']}"},
            ) as ac:
                response = await ac.get("/notifications/")
                self.assertEqual(response.status_code, 200)

                notifications = response.json()["notifications"]
                self.assertEqual(len(notifications), 1)

                n = notifications[0]
                # Check required fields
                self.assertIn("id", n)
                self.assertIn("user_id", n)
                self.assertIn("notification_type", n)
                self.assertIn("message", n)
                self.assertIn("viewed", n)
                self.assertIn("created_at", n)

                # Check optional fields
                self.assertEqual(n["related_id"], 123)
                self.assertEqual(n["related_type"], "transfer")
                self.assertIsNotNone(n.get("extra_data"))

    async def test_mark_viewed_specific_ids(self):
        """Test marking specific notification IDs as viewed."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user_info = await self._setup_test_user(manager)
            notification_ids = await self._create_test_notifications(
                self._app._engine, user_info["user_id"], count=5
            )

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user_info['token']}"},
            ) as ac:
                # Mark first 2 as viewed
                response = await ac.post(
                    "/notifications/viewed",
                    json={"notification_ids": notification_ids[:2]},
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn(
                    "2", response.json()["message"]
                )  # Should say "Marked 2 notification(s) as viewed"

                # Verify count is now 3
                response = await ac.get("/notifications/count")
                self.assertEqual(response.json()["unviewed_count"], 3)


if __name__ == "__main__":
    unittest.main()
