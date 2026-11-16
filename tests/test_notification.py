"""
Tests for the notification system.

Tests cover:
- Notification creation and retrieval
- Notification filtering (by type, viewed status)
- Mark as viewed functionality
- Delete notification
- Permission checks
- Notification helper functions
"""

import pytest
from decimal import Decimal
from datetime import datetime, timezone

from sqlmodel import SQLModel

from txwtf.core.bank import Bank
from txwtf.core.codes import PermissionGroups, PermissionCode
from txwtf.core.notification import (
    create_notification,
    get_notifications,
    get_unviewed_count,
    mark_notification_viewed,
    mark_all_viewed,
    delete_notification,
    notify_transfer_sent,
    notify_transfer_received,
    notify_order_submitted,
    notify_order_cancelled,
    notify_order_filled,
    notify_order_complete,
    notify_loan_offer_submitted,
    notify_loan_offer_accepted,
    notify_loan_offer_cancelled,
    notify_loan_request_submitted,
    notify_loan_request_accepted,
    notify_direct_message,
)
from txwtf.core.model import NotificationType
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.errors import PermissionError
from txwtf.core import (
    gen_user,
    register_user,
    create_group,
    add_user_to_group,
    add_group_permission,
)


async def create_test_engine():
    """Create a fresh in-memory database engine."""
    db_url = "sqlite+aiosqlite:///:memory:"
    engine = get_engine(db_url)
    await init_db(engine)
    return engine


async def setup_test_users(engine):
    """Set up test users.

    Returns:
        Tuple of (user1_id, user2_id, user1_username, user2_username)
    """
    user1_fake = gen_user()
    user2_fake = gen_user()

    # Register first user (becomes admin with ID 1)
    async with get_session(engine) as session:
        user1 = await register_user(
            session,
            user1_fake.username,
            user1_fake.password,
            user1_fake.password,
            user1_fake.name,
            user1_fake.email,
            add_user_to_default_group=False,
        )
        user1_id = user1.id
        user1_username = user1.username

    # Register second user
    async with get_session(engine) as session:
        user2 = await register_user(
            session,
            user2_fake.username,
            user2_fake.password,
            user2_fake.password,
            user2_fake.name,
            user2_fake.email,
            add_user_to_default_group=False,
        )
        user2_id = user2.id
        user2_username = user2.username

    # Add notification permissions to user group
    async with get_session(engine, user_id=user1_id) as session:
        notif_group = await create_group(session, "notification_test_users")
        await add_user_to_group(session, notif_group.id, user1_id)
        await add_user_to_group(session, notif_group.id, user2_id)
        await add_group_permission(session, notif_group.id, list(PermissionGroups.user))

    return user1_id, user2_id, user1_username, user2_username


# =============================================================================
# Basic Notification Tests
# =============================================================================


@pytest.mark.asyncio
async def test_create_notification():
    """Test creating a basic notification."""
    engine = await create_test_engine()
    user1_id, user2_id, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_RECEIVED,
            message="You received 100 USD",
            extra_data={"amount": "100", "currency": "USD"},
        )

        assert notification.id is not None
        assert notification.user_id == user1_id
        assert notification.notification_type == NotificationType.TRANSFER_RECEIVED
        assert notification.message == "You received 100 USD"
        assert notification.viewed is False
        assert notification.created_at is not None


@pytest.mark.asyncio
async def test_get_notifications():
    """Test retrieving notifications."""
    engine = await create_test_engine()
    user1_id, user2_id, _, _ = await setup_test_users(engine)

    # Create some notifications
    async with get_session(engine) as session:
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_SENT,
            message="Notification 1",
        )
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_RECEIVED,
            message="Notification 2",
        )
        await create_notification(
            session=session,
            user_id=user2_id,
            notification_type=NotificationType.ORDER_SUBMITTED,
            message="User 2 notification",
        )
        await session.commit()

    # Get user1's notifications
    async with get_session(engine, user_id=user1_id) as session:
        notifications = await get_notifications(session, user_id=user1_id)

        assert len(notifications) == 2
        # Check that both notifications are present (order may vary due to same timestamp)
        messages = {n.message for n in notifications}
        assert "Notification 1" in messages
        assert "Notification 2" in messages


@pytest.mark.asyncio
async def test_get_notifications_filter_by_type():
    """Test filtering notifications by type."""
    engine = await create_test_engine()
    user1_id, user2_id, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_SENT,
            message="Sent notification",
        )
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_RECEIVED,
            message="Received notification",
        )
        await session.commit()

    async with get_session(engine, user_id=user1_id) as session:
        notifications = await get_notifications(
            session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_SENT,
        )

        assert len(notifications) == 1
        assert notifications[0].notification_type == NotificationType.TRANSFER_SENT


@pytest.mark.asyncio
async def test_get_notifications_filter_by_viewed():
    """Test filtering notifications by viewed status."""
    engine = await create_test_engine()
    user1_id, user2_id, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        n1 = await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_SENT,
            message="Unviewed notification",
        )
        n2 = await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_RECEIVED,
            message="Viewed notification",
        )
        await session.commit()

    # Mark one as viewed
    async with get_session(engine, user_id=user1_id) as session:
        await mark_notification_viewed(session, n2.id)

    # Get only unviewed
    async with get_session(engine, user_id=user1_id) as session:
        unviewed = await get_notifications(session, user_id=user1_id, viewed=False)
        assert len(unviewed) == 1
        assert unviewed[0].message == "Unviewed notification"

        viewed = await get_notifications(session, user_id=user1_id, viewed=True)
        assert len(viewed) == 1
        assert viewed[0].message == "Viewed notification"


@pytest.mark.asyncio
async def test_get_unviewed_count():
    """Test counting unviewed notifications."""
    engine = await create_test_engine()
    user1_id, user2_id, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        n1 = await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_SENT,
            message="Notification 1",
        )
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_RECEIVED,
            message="Notification 2",
        )
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.ORDER_SUBMITTED,
            message="Notification 3",
        )
        await session.commit()

    async with get_session(engine, user_id=user1_id) as session:
        count = await get_unviewed_count(session, user_id=user1_id)
        assert count == 3

    # Mark one as viewed
    async with get_session(engine, user_id=user1_id) as session:
        await mark_notification_viewed(session, n1.id)

    async with get_session(engine, user_id=user1_id) as session:
        count = await get_unviewed_count(session, user_id=user1_id)
        assert count == 2


@pytest.mark.asyncio
async def test_mark_notification_viewed():
    """Test marking a notification as viewed."""
    engine = await create_test_engine()
    user1_id, user2_id, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        n = await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_SENT,
            message="Test notification",
        )
        notification_id = n.id
        await session.commit()

    # Mark as viewed
    async with get_session(engine, user_id=user1_id) as session:
        notification = await mark_notification_viewed(session, notification_id)

        assert notification.viewed is True
        assert notification.viewed_at is not None


@pytest.mark.asyncio
async def test_mark_all_viewed():
    """Test marking all notifications as viewed."""
    engine = await create_test_engine()
    user1_id, user2_id, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        for i in range(5):
            await create_notification(
                session=session,
                user_id=user1_id,
                notification_type=NotificationType.TRANSFER_SENT,
                message=f"Notification {i}",
            )
        await session.commit()

    async with get_session(engine, user_id=user1_id) as session:
        count = await get_unviewed_count(session, user_id=user1_id)
        assert count == 5

    async with get_session(engine, user_id=user1_id) as session:
        updated_count = await mark_all_viewed(session, user_id=user1_id)
        assert updated_count == 5

    async with get_session(engine, user_id=user1_id) as session:
        count = await get_unviewed_count(session, user_id=user1_id)
        assert count == 0


@pytest.mark.asyncio
async def test_delete_notification():
    """Test deleting a notification."""
    engine = await create_test_engine()
    user1_id, user2_id, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        n = await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_SENT,
            message="To be deleted",
        )
        notification_id = n.id
        await session.commit()

    async with get_session(engine, user_id=user1_id) as session:
        result = await delete_notification(session, notification_id)
        assert result is True

    async with get_session(engine, user_id=user1_id) as session:
        notifications = await get_notifications(session, user_id=user1_id)
        assert len(notifications) == 0


# =============================================================================
# Permission Tests
# =============================================================================


@pytest.mark.asyncio
async def test_cannot_view_other_user_notifications():
    """Test that users cannot view other users' notifications without permission."""
    engine = await create_test_engine()
    user1_id, user2_id, _, _ = await setup_test_users(engine)

    # Create notification for user1
    async with get_session(engine) as session:
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_SENT,
            message="User 1 notification",
        )
        await session.commit()

    # User2 tries to view user1's notifications
    async with get_session(engine, user_id=user2_id) as session:
        with pytest.raises(PermissionError):
            await get_notifications(session, user_id=user1_id)


@pytest.mark.asyncio
async def test_cannot_mark_other_user_notification_viewed():
    """Test that users cannot mark other users' notifications as viewed."""
    engine = await create_test_engine()
    user1_id, user2_id, _, _ = await setup_test_users(engine)

    # Create notification for user1
    async with get_session(engine) as session:
        n = await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_SENT,
            message="User 1 notification",
        )
        notification_id = n.id
        await session.commit()

    # User2 tries to mark user1's notification as viewed
    async with get_session(engine, user_id=user2_id) as session:
        with pytest.raises(PermissionError):
            await mark_notification_viewed(session, notification_id)


@pytest.mark.asyncio
async def test_cannot_delete_other_user_notification():
    """Test that users cannot delete other users' notifications."""
    engine = await create_test_engine()
    user1_id, user2_id, _, _ = await setup_test_users(engine)

    # Create notification for user1
    async with get_session(engine) as session:
        n = await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_SENT,
            message="User 1 notification",
        )
        notification_id = n.id
        await session.commit()

    # User2 tries to delete user1's notification
    async with get_session(engine, user_id=user2_id) as session:
        with pytest.raises(PermissionError):
            await delete_notification(session, notification_id)


# =============================================================================
# Helper Function Tests
# =============================================================================


@pytest.mark.asyncio
async def test_notify_transfer_sent():
    """Test the transfer sent helper function."""
    engine = await create_test_engine()
    user1_id, user2_id, _, user2_username = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_transfer_sent(
            session=session,
            user_id=user1_id,
            to_account_id=2,
            amount="100.00",
            currency="USD",
            to_username=user2_username,
        )

        assert notification.notification_type == NotificationType.TRANSFER_SENT
        assert "100.00 USD" in notification.message
        assert user2_username in notification.message


@pytest.mark.asyncio
async def test_notify_transfer_received():
    """Test the transfer received helper function."""
    engine = await create_test_engine()
    user1_id, user2_id, user1_username, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_transfer_received(
            session=session,
            user_id=user2_id,
            from_account_id=1,
            amount="50.00",
            currency="EUR",
            from_username=user1_username,
        )

        assert notification.notification_type == NotificationType.TRANSFER_RECEIVED
        assert "50.00 EUR" in notification.message
        assert user1_username in notification.message


@pytest.mark.asyncio
async def test_notify_order_submitted():
    """Test the order submitted helper function."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_order_submitted(
            session=session,
            user_id=user1_id,
            order_id=1,
            order_type="limit",
            amount="10",
            currency="BTC",
            exchange_currency="USD",
            price="50000",
        )

        assert notification.notification_type == NotificationType.ORDER_SUBMITTED
        assert "limit" in notification.message
        assert "BTC" in notification.message
        assert notification.related_id == 1
        assert notification.related_type == "order"


@pytest.mark.asyncio
async def test_notify_order_cancelled():
    """Test the order cancelled helper function."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_order_cancelled(
            session=session,
            user_id=user1_id,
            order_id=1,
            currency="ETH",
            exchange_currency="USD",
        )

        assert notification.notification_type == NotificationType.ORDER_CANCELLED
        assert "ETH/USD" in notification.message
        assert notification.related_id == 1


@pytest.mark.asyncio
async def test_notify_order_filled():
    """Test the order filled helper function."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_order_filled(
            session=session,
            user_id=user1_id,
            order_id=1,
            filled_amount="5",
            currency="BTC",
            exchange_currency="USD",
            price="51000",
        )

        assert notification.notification_type == NotificationType.ORDER_FILLED
        assert "5" in notification.message
        assert "51000" in notification.message


@pytest.mark.asyncio
async def test_notify_order_complete():
    """Test the order complete helper function."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_order_complete(
            session=session,
            user_id=user1_id,
            order_id=1,
            total_amount="10",
            currency="BTC",
            exchange_currency="USD",
        )

        assert notification.notification_type == NotificationType.ORDER_COMPLETE
        assert "10" in notification.message
        assert "fully completed" in notification.message


@pytest.mark.asyncio
async def test_notify_loan_offer_submitted():
    """Test the loan offer submitted helper function."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_loan_offer_submitted(
            session=session,
            user_id=user1_id,
            offer_id=1,
            principal="1000",
            currency="USD",
            interest_rate="5",
            term_days=30,
        )

        assert notification.notification_type == NotificationType.LOAN_OFFER_SUBMITTED
        assert "1000 USD" in notification.message
        assert "5%" in notification.message
        assert "30 days" in notification.message
        assert notification.related_id == 1
        assert notification.related_type == "loan_offer"


@pytest.mark.asyncio
async def test_notify_loan_offer_accepted():
    """Test the loan offer accepted helper function."""
    engine = await create_test_engine()
    user1_id, user2_id, _, user2_username = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_loan_offer_accepted(
            session=session,
            user_id=user1_id,
            offer_id=1,
            loan_id=1,
            borrower_username=user2_username,
            principal="1000",
            currency="USD",
        )

        assert notification.notification_type == NotificationType.LOAN_OFFER_ACCEPTED
        assert user2_username in notification.message
        assert "accepted" in notification.message
        assert notification.related_id == 1
        assert notification.related_type == "loan"


@pytest.mark.asyncio
async def test_notify_loan_offer_cancelled():
    """Test the loan offer cancelled helper function."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_loan_offer_cancelled(
            session=session,
            user_id=user1_id,
            offer_id=1,
            principal="1000",
            currency="USD",
        )

        assert notification.notification_type == NotificationType.LOAN_OFFER_CANCELLED
        assert "cancelled" in notification.message
        assert "1000 USD" in notification.message


@pytest.mark.asyncio
async def test_notify_loan_request_submitted():
    """Test the loan request submitted helper function."""
    engine = await create_test_engine()
    user1_id, user2_id, user1_username, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_loan_request_submitted(
            session=session,
            user_id=user2_id,
            loan_id=1,
            principal="500",
            currency="USD",
            lender_username=user1_username,
        )

        assert notification.notification_type == NotificationType.LOAN_REQUEST_SUBMITTED
        assert "accepted" in notification.message
        assert "500 USD" in notification.message
        assert user1_username in notification.message


@pytest.mark.asyncio
async def test_notify_loan_request_accepted():
    """Test the loan request accepted helper function."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_loan_request_accepted(
            session=session,
            user_id=user1_id,
            loan_id=1,
            principal="500",
            currency="USD",
        )

        assert notification.notification_type == NotificationType.LOAN_REQUEST_ACCEPTED
        assert "funded" in notification.message
        assert "500 USD" in notification.message


# =============================================================================
# Pagination Tests
# =============================================================================


@pytest.mark.asyncio
async def test_get_notifications_pagination():
    """Test notification pagination."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    # Create 15 notifications
    async with get_session(engine) as session:
        for i in range(15):
            await create_notification(
                session=session,
                user_id=user1_id,
                notification_type=NotificationType.TRANSFER_SENT,
                message=f"Notification {i}",
            )
        await session.commit()

    # Get first page (limit 5)
    async with get_session(engine, user_id=user1_id) as session:
        page1 = await get_notifications(session, user_id=user1_id, limit=5, offset=0)
        assert len(page1) == 5

        # Get second page
        page2 = await get_notifications(session, user_id=user1_id, limit=5, offset=5)
        assert len(page2) == 5

        # Get third page
        page3 = await get_notifications(session, user_id=user1_id, limit=5, offset=10)
        assert len(page3) == 5

        # Get fourth page (should be empty)
        page4 = await get_notifications(session, user_id=user1_id, limit=5, offset=15)
        assert len(page4) == 0

        # Ensure no duplicates across pages
        all_ids = [n.id for n in page1 + page2 + page3]
        assert len(all_ids) == len(set(all_ids))


# =============================================================================
# Direct Message Notification Tests
# =============================================================================


@pytest.mark.asyncio
async def test_notify_direct_message():
    """Test the direct message notification helper function."""
    engine = await create_test_engine()
    user1_id, user2_id, _, user2_username = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_direct_message(
            session=session,
            user_id=user1_id,
            sender_id=user2_id,
            sender_username=user2_username,
            conversation_id=1,
            message_preview="Hello, this is a test message",
        )

        assert notification.id is not None
        assert notification.user_id == user1_id
        assert notification.notification_type == NotificationType.DIRECT_MESSAGE
        assert user2_username in notification.message
        assert "Hello, this is a test message" in notification.message
        assert notification.related_id == 1
        assert notification.related_type == "conversation"


@pytest.mark.asyncio
async def test_notify_direct_message_truncates_long_preview():
    """Test that long message previews are truncated."""
    engine = await create_test_engine()
    user1_id, user2_id, _, user2_username = await setup_test_users(engine)

    long_message = "A" * 100  # 100 character message

    async with get_session(engine) as session:
        notification = await notify_direct_message(
            session=session,
            user_id=user1_id,
            sender_id=user2_id,
            sender_username=user2_username,
            conversation_id=1,
            message_preview=long_message,
        )

        # Message should be truncated to 50 chars (47 + "...")
        assert len(notification.message) < len(long_message) + 50
        assert "..." in notification.message


@pytest.mark.asyncio
async def test_notify_direct_message_empty_preview():
    """Test DM notification with empty message preview."""
    engine = await create_test_engine()
    user1_id, user2_id, _, user2_username = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_direct_message(
            session=session,
            user_id=user1_id,
            sender_id=user2_id,
            sender_username=user2_username,
            conversation_id=1,
            message_preview="",
        )

        assert notification.notification_type == NotificationType.DIRECT_MESSAGE
        assert user2_username in notification.message
        # Should just say "New message from username" without content preview
        assert f"New message from {user2_username}" in notification.message


@pytest.mark.asyncio
async def test_notify_direct_message_extra_data():
    """Test that DM notification stores sender info in extra_data."""
    import json

    engine = await create_test_engine()
    user1_id, user2_id, _, user2_username = await setup_test_users(engine)

    async with get_session(engine) as session:
        notification = await notify_direct_message(
            session=session,
            user_id=user1_id,
            sender_id=user2_id,
            sender_username=user2_username,
            conversation_id=1,
            message_preview="Test",
        )

        assert notification.extra_data is not None
        extra_data = json.loads(notification.extra_data)
        assert extra_data["sender_id"] == user2_id
        assert extra_data["sender_username"] == user2_username
