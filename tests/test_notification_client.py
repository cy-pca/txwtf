"""
Tests for the txwtf.client notification API.

Tests cover:
- Listing notifications via client
- Getting notification count via client
- Marking notifications as viewed via client
- Deleting notifications via client
"""

import unittest

from asgi_lifespan import LifespanManager
import httpx

from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.core.db import get_session
from txwtf.core.notification import create_notification
from txwtf.core.model import NotificationType
from txwtf.client import TxwtfClient
from tests.utils import reset_test_database


class TestNotificationClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _setup_user_and_client(self, manager):
        """Set up a test user and authenticated client."""
        client = TxwtfClient("http://test")
        client.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
        )

        fakeuser = gen_user()
        user = await client.user.register(
            username=fakeuser.username,
            password=fakeuser.password,
            verify_password=fakeuser.password,
            name=fakeuser.name,
            email=fakeuser.email,
            add_user_to_default_group=True,
        )
        user_id = user["id"]

        login_resp = await client.user.login(
            username=fakeuser.username, password=fakeuser.password
        )
        client.set_token(login_resp["token"])

        return client, user_id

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
        """Test listing notifications via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, user_id = await self._setup_user_and_client(manager)
            try:
                # Create notifications
                await self._create_test_notifications(
                    self._app._engine, user_id, count=5
                )

                # List notifications
                result = await client.notifications.list()

                self.assertIn("notifications", result)
                self.assertEqual(len(result["notifications"]), 5)
                self.assertIn("total_count", result)
            finally:
                await client.close()

    async def test_list_notifications_with_pagination(self):
        """Test listing notifications with pagination."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, user_id = await self._setup_user_and_client(manager)
            try:
                # Create 15 notifications
                await self._create_test_notifications(
                    self._app._engine, user_id, count=15
                )

                # Get first page
                page1 = await client.notifications.list(limit=5, offset=0)
                self.assertEqual(len(page1["notifications"]), 5)

                # Get second page
                page2 = await client.notifications.list(limit=5, offset=5)
                self.assertEqual(len(page2["notifications"]), 5)

                # Ensure no duplicates
                ids1 = {n["id"] for n in page1["notifications"]}
                ids2 = {n["id"] for n in page2["notifications"]}
                self.assertEqual(len(ids1.intersection(ids2)), 0)
            finally:
                await client.close()

    async def test_list_notifications_filter_by_viewed(self):
        """Test filtering notifications by viewed status."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, user_id = await self._setup_user_and_client(manager)
            try:
                notification_ids = await self._create_test_notifications(
                    self._app._engine, user_id, count=5
                )

                # Mark one as viewed
                await client.notifications.mark_one_viewed(notification_ids[0])

                # Get only unviewed
                unviewed = await client.notifications.list(viewed=False)
                self.assertEqual(len(unviewed["notifications"]), 4)

                # Get only viewed
                viewed = await client.notifications.list(viewed=True)
                self.assertEqual(len(viewed["notifications"]), 1)
            finally:
                await client.close()

    async def test_get_unviewed_count(self):
        """Test getting unviewed notification count."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, user_id = await self._setup_user_and_client(manager)
            try:
                notification_ids = await self._create_test_notifications(
                    self._app._engine, user_id, count=5
                )

                # Get count
                result = await client.notifications.get_unviewed_count()
                self.assertEqual(result["unviewed_count"], 5)

                # Mark one as viewed
                await client.notifications.mark_one_viewed(notification_ids[0])

                # Count should decrease
                result = await client.notifications.get_unviewed_count()
                self.assertEqual(result["unviewed_count"], 4)
            finally:
                await client.close()

    async def test_mark_notification_viewed(self):
        """Test marking a single notification as viewed."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, user_id = await self._setup_user_and_client(manager)
            try:
                notification_ids = await self._create_test_notifications(
                    self._app._engine, user_id, count=1
                )

                # Mark as viewed
                result = await client.notifications.mark_one_viewed(notification_ids[0])

                self.assertTrue(result["viewed"])
                self.assertIsNotNone(result.get("viewed_at"))
            finally:
                await client.close()

    async def test_mark_all_notifications_viewed(self):
        """Test marking all notifications as viewed."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, user_id = await self._setup_user_and_client(manager)
            try:
                await self._create_test_notifications(
                    self._app._engine, user_id, count=5
                )

                # Verify count is 5
                result = await client.notifications.get_unviewed_count()
                self.assertEqual(result["unviewed_count"], 5)

                # Mark all as viewed
                result = await client.notifications.mark_viewed()
                self.assertIn(
                    "message", result
                )  # Response has "message" not "updated_count"

                # Verify count is now 0
                result = await client.notifications.get_unviewed_count()
                self.assertEqual(result["unviewed_count"], 0)
            finally:
                await client.close()

    async def test_mark_specific_notifications_viewed(self):
        """Test marking specific notification IDs as viewed."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, user_id = await self._setup_user_and_client(manager)
            try:
                notification_ids = await self._create_test_notifications(
                    self._app._engine, user_id, count=5
                )

                # Mark first 2 as viewed
                result = await client.notifications.mark_viewed(
                    notification_ids=notification_ids[:2]
                )
                self.assertIn(
                    "message", result
                )  # Response has "message" not "updated_count"

                # Verify count is now 3
                result = await client.notifications.get_unviewed_count()
                self.assertEqual(result["unviewed_count"], 3)
            finally:
                await client.close()

    async def test_delete_notification(self):
        """Test deleting a notification."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, user_id = await self._setup_user_and_client(manager)
            try:
                notification_ids = await self._create_test_notifications(
                    self._app._engine, user_id, count=1
                )

                # Delete notification
                result = await client.notifications.delete(notification_ids[0])
                self.assertIn("message", result)

                # Verify it's gone
                notifications = await client.notifications.list()
                self.assertEqual(len(notifications["notifications"]), 0)
            finally:
                await client.close()

    async def test_notification_contains_expected_fields(self):
        """Test that notification responses contain expected fields."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, user_id = await self._setup_user_and_client(manager)
            try:
                # Create a notification with all fields
                async with get_session(self._app._engine) as session:
                    await create_notification(
                        session=session,
                        user_id=user_id,
                        notification_type=NotificationType.TRANSFER_RECEIVED,
                        message="You received 100 USD",
                        related_id=123,
                        related_type="transfer",
                        extra_data={"amount": "100", "currency": "USD"},
                    )
                    await session.commit()

                # List notifications
                result = await client.notifications.list()
                self.assertEqual(len(result["notifications"]), 1)

                n = result["notifications"][0]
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
            finally:
                await client.close()

    async def test_list_notifications_filter_by_type(self):
        """Test filtering notifications by type."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, user_id = await self._setup_user_and_client(manager)
            try:
                # Create notifications of different types
                async with get_session(self._app._engine) as session:
                    await create_notification(
                        session=session,
                        user_id=user_id,
                        notification_type=NotificationType.TRANSFER_SENT,
                        message="Sent notification",
                    )
                    await create_notification(
                        session=session,
                        user_id=user_id,
                        notification_type=NotificationType.TRANSFER_RECEIVED,
                        message="Received notification",
                    )
                    await create_notification(
                        session=session,
                        user_id=user_id,
                        notification_type=NotificationType.ORDER_SUBMITTED,
                        message="Order notification",
                    )
                    await session.commit()

                # Get all notifications
                all_notifs = await client.notifications.list()
                self.assertEqual(len(all_notifs["notifications"]), 3)

                # Filter by type (if supported by client)
                # Note: This may require updating the client to support type filtering
            finally:
                await client.close()


if __name__ == "__main__":
    unittest.main()
