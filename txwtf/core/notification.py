"""
Notification module for TX.WTF.

This module provides functionality for creating, managing, and delivering
user notifications for events such as transfers, orders, and loans.

Notifications are:
- Stored in the database for persistence
- Delivered via WebSocket to the user's notification channel
- Permission-controlled to ensure users can only see their own notifications

Notification types:
- TRANSFER_SENT: User sent a transfer
- TRANSFER_RECEIVED: User received a transfer
- ORDER_SUBMITTED: User submitted a market order
- ORDER_CANCELLED: User's order was cancelled
- ORDER_FILLED: User's order was (partially) filled
- ORDER_COMPLETE: User's order was fully completed
- LOAN_OFFER_SUBMITTED: User submitted a loan offer
- LOAN_OFFER_ACCEPTED: User's loan offer was accepted
- LOAN_OFFER_CANCELLED: User's loan offer was cancelled
- LOAN_REQUEST_SUBMITTED: User submitted a loan request (accepted an offer)
- LOAN_REQUEST_ACCEPTED: User's loan request was accepted (funded)
"""

from datetime import datetime, timezone
from typing import List, Optional, Dict, Any
import json
import logging

from sqlmodel import select, col
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.model import Notification, NotificationType
from txwtf.core.codes import PermissionCode
from txwtf.core.errors import PermissionError
from txwtf.core import authorize_database_session, _is_user_group_admin_of
from txwtf.core.events import emit_event, TxEvent, EventType, EventCategory

logger = logging.getLogger(__name__)


# =============================================================================
# Notification Event Type
# =============================================================================


# Add notification event type
class NotificationEventType:
    """Notification-specific event types for the event bus."""

    NOTIFICATION_CREATED = "notification.created"
    NOTIFICATION_VIEWED = "notification.viewed"
    NOTIFICATION_DELETED = "notification.deleted"


# =============================================================================
# Notification Functions
# =============================================================================


async def create_notification(
    session: AsyncSession,
    user_id: int,
    notification_type: NotificationType,
    message: str,
    related_id: Optional[int] = None,
    related_type: Optional[str] = None,
    extra_data: Optional[Dict[str, Any]] = None,
) -> Notification:
    """
    Create a notification for a user and emit an event.

    This function does NOT check permissions because notifications are
    typically created by the system in response to events, not by users.

    Args:
        session: Database session
        user_id: ID of the user to notify
        notification_type: Type of notification
        message: Human-readable notification message
        related_id: Optional ID of related object (order, loan, etc.)
        related_type: Optional type of related object
        extra_data: Optional additional data as a dictionary

    Returns:
        The created Notification object
    """
    notification = Notification(
        user_id=user_id,
        notification_type=notification_type,
        message=message,
        viewed=False,
        related_id=related_id,
        related_type=related_type,
        extra_data=json.dumps(extra_data) if extra_data else None,
        created_at=datetime.now(timezone.utc),
    )

    session.add(notification)
    # Use flush instead of commit to avoid conflicts with outer transactions
    # The caller is responsible for committing the session
    await session.flush()

    # After flush, the notification should have its ID from the database
    # Set created_at to now if not set by the database
    if notification.created_at is None:
        notification.created_at = datetime.now(timezone.utc)

    # Emit notification event to user's notification channel
    event = TxEvent(
        event_type=EventType.STREAM_MESSAGE,  # Reuse stream message type
        category=EventCategory.USER,
        channel=f"notifications.user.{user_id}",
        user_id=user_id,
        target_user_ids=[user_id],
        data={
            "notification_id": notification.id,
            "notification_type": notification_type.value,
            "message": message,
            "related_id": related_id,
            "related_type": related_type,
            "extra_data": extra_data,
            "created_at": (
                notification.created_at.isoformat() if notification.created_at else None
            ),
        },
        metadata={"event_subtype": NotificationEventType.NOTIFICATION_CREATED},
    )
    await emit_event(event)

    logger.debug(
        f"Created notification {notification.id} for user {user_id}: {notification_type.value}"
    )
    return notification


async def get_notifications(
    session: AsyncSession,
    user_id: Optional[int] = None,
    viewed: Optional[bool] = None,
    notification_type: Optional[NotificationType] = None,
    limit: int = 50,
    offset: int = 0,
) -> List[Notification]:
    """
    Get notifications with optional filtering.

    Permission levels:
    - Own notifications: NotificationReadAsUser
    - Any user's notifications: NotificationRead

    Args:
        session: Database session
        user_id: Filter by user ID (required unless admin)
        viewed: Filter by viewed status (None = all)
        notification_type: Filter by notification type
        limit: Maximum number of results
        offset: Number of results to skip

    Returns:
        List of Notification objects
    """
    session_user_id = getattr(session, "__user_id", None)

    # Determine which user's notifications we're accessing
    target_user_id = user_id
    if target_user_id is None:
        target_user_id = session_user_id

    if target_user_id is None:
        # No user context at all - return empty list
        return []

    # Check permissions
    if session_user_id is not None and session_user_id not in (0, 1):
        if target_user_id == session_user_id:
            # Reading own notifications
            await authorize_database_session(
                session, PermissionCode.NotificationReadAsUser
            )
        else:
            # Reading someone else's notifications - need admin permission
            await authorize_database_session(session, PermissionCode.NotificationRead)

    # Build query
    stmt = select(Notification).where(Notification.user_id == target_user_id)

    if viewed is not None:
        stmt = stmt.where(Notification.viewed == viewed)

    if notification_type is not None:
        stmt = stmt.where(Notification.notification_type == notification_type)

    stmt = stmt.order_by(col(Notification.created_at).desc())
    stmt = stmt.offset(offset).limit(limit)

    result = await session.exec(stmt)
    return list(result.all())


async def count_notifications(
    session: AsyncSession,
    user_id: Optional[int] = None,
    viewed: Optional[bool] = None,
    notification_type: Optional[NotificationType] = None,
) -> int:
    """
    Count the notifications :func:`get_notifications` would return without
    paging: the same user, permissions and filters, counted in the database.

    Returns:
        The number of matching notifications
    """
    from sqlalchemy import func

    session_user_id = getattr(session, "__user_id", None)
    target_user_id = user_id if user_id is not None else session_user_id

    if target_user_id is None:
        return 0

    if session_user_id is not None and session_user_id not in (0, 1):
        if target_user_id == session_user_id:
            await authorize_database_session(
                session, PermissionCode.NotificationReadAsUser
            )
        else:
            await authorize_database_session(session, PermissionCode.NotificationRead)

    stmt = select(func.count(Notification.id)).where(
        Notification.user_id == target_user_id
    )
    if viewed is not None:
        stmt = stmt.where(Notification.viewed == viewed)
    if notification_type is not None:
        stmt = stmt.where(Notification.notification_type == notification_type)
    return (await session.exec(stmt)).one()


async def get_unviewed_count(
    session: AsyncSession,
    user_id: Optional[int] = None,
) -> int:
    """
    Get the count of unviewed notifications for a user.

    Permission levels:
    - Own notifications: NotificationReadAsUser
    - Any user's notifications: NotificationRead

    Args:
        session: Database session
        user_id: User ID (defaults to current session user)

    Returns:
        Count of unviewed notifications
    """
    session_user_id = getattr(session, "__user_id", None)
    target_user_id = user_id if user_id is not None else session_user_id

    if target_user_id is None:
        return 0

    # Check permissions
    if session_user_id is not None and session_user_id not in (0, 1):
        if target_user_id == session_user_id:
            await authorize_database_session(
                session, PermissionCode.NotificationReadAsUser
            )
        else:
            await authorize_database_session(session, PermissionCode.NotificationRead)

    # Count unviewed notifications
    from sqlalchemy import func

    stmt = select(func.count(Notification.id)).where(
        Notification.user_id == target_user_id, Notification.viewed == False
    )
    result = await session.exec(stmt)
    return result.first() or 0


async def mark_notification_viewed(
    session: AsyncSession,
    notification_id: int,
) -> Optional[Notification]:
    """
    Mark a single notification as viewed.

    Permission levels:
    - Own notification: NotificationMarkViewedAsUser
    - Any notification: NotificationMarkViewed

    Args:
        session: Database session
        notification_id: ID of the notification to mark as viewed

    Returns:
        The updated Notification object, or None if not found
    """
    notification = await session.get(Notification, notification_id)
    if not notification:
        return None

    session_user_id = getattr(session, "__user_id", None)

    # Check permissions
    if session_user_id is not None and session_user_id not in (0, 1):
        if notification.user_id == session_user_id:
            await authorize_database_session(
                session, PermissionCode.NotificationMarkViewedAsUser
            )
        else:
            await authorize_database_session(
                session, PermissionCode.NotificationMarkViewed
            )

    if not notification.viewed:
        notification.viewed = True
        notification.viewed_at = datetime.now(timezone.utc)
        session.add(notification)
        await session.commit()

        # Try to refresh, but values are already set in memory with expire_on_commit=False
        try:
            await session.refresh(notification)
        except Exception:
            pass  # Object already has correct values in memory

        # Emit viewed event
        event = TxEvent(
            event_type=EventType.STREAM_MESSAGE,
            category=EventCategory.USER,
            channel=f"notifications.user.{notification.user_id}",
            user_id=notification.user_id,
            target_user_ids=[notification.user_id],
            data={
                "notification_id": notification.id,
                "viewed": True,
            },
            metadata={"event_subtype": NotificationEventType.NOTIFICATION_VIEWED},
        )
        await emit_event(event)

    return notification


async def mark_all_viewed(
    session: AsyncSession,
    user_id: Optional[int] = None,
) -> int:
    """
    Mark all notifications as viewed for a user.

    Permission levels:
    - Own notifications: NotificationMarkViewedAsUser
    - Any user's notifications: NotificationMarkViewed

    Args:
        session: Database session
        user_id: User ID (defaults to current session user)

    Returns:
        Number of notifications marked as viewed
    """
    session_user_id = getattr(session, "__user_id", None)
    target_user_id = user_id if user_id is not None else session_user_id

    if target_user_id is None:
        return 0

    # Check permissions
    if session_user_id is not None and session_user_id not in (0, 1):
        if target_user_id == session_user_id:
            await authorize_database_session(
                session, PermissionCode.NotificationMarkViewedAsUser
            )
        else:
            await authorize_database_session(
                session, PermissionCode.NotificationMarkViewed
            )

    # Get unviewed notifications
    stmt = select(Notification).where(
        Notification.user_id == target_user_id, Notification.viewed == False
    )
    result = await session.exec(stmt)
    notifications = list(result.all())

    now = datetime.now(timezone.utc)
    count = 0
    for notification in notifications:
        notification.viewed = True
        notification.viewed_at = now
        session.add(notification)
        count += 1

    if count > 0:
        await session.commit()

        # Emit event for bulk update
        event = TxEvent(
            event_type=EventType.STREAM_MESSAGE,
            category=EventCategory.USER,
            channel=f"notifications.user.{target_user_id}",
            user_id=target_user_id,
            target_user_ids=[target_user_id],
            data={
                "all_viewed": True,
                "count": count,
            },
            metadata={"event_subtype": NotificationEventType.NOTIFICATION_VIEWED},
        )
        await emit_event(event)

    return count


async def delete_notification(
    session: AsyncSession,
    notification_id: int,
) -> bool:
    """
    Delete a notification.

    Permission levels:
    - Own notification: NotificationDeleteAsUser
    - Any notification: NotificationDelete

    Args:
        session: Database session
        notification_id: ID of the notification to delete

    Returns:
        True if deleted, False if not found
    """
    notification = await session.get(Notification, notification_id)
    if not notification:
        return False

    session_user_id = getattr(session, "__user_id", None)
    user_id = notification.user_id

    # Check permissions
    if session_user_id is not None and session_user_id not in (0, 1):
        if notification.user_id == session_user_id:
            await authorize_database_session(
                session, PermissionCode.NotificationDeleteAsUser
            )
        else:
            await authorize_database_session(session, PermissionCode.NotificationDelete)

    await session.delete(notification)
    await session.commit()

    # Emit deleted event
    event = TxEvent(
        event_type=EventType.STREAM_MESSAGE,
        category=EventCategory.USER,
        channel=f"notifications.user.{user_id}",
        user_id=user_id,
        target_user_ids=[user_id],
        data={
            "notification_id": notification_id,
            "deleted": True,
        },
        metadata={"event_subtype": NotificationEventType.NOTIFICATION_DELETED},
    )
    await emit_event(event)

    return True


# =============================================================================
# Notification Helper Functions
# =============================================================================


async def notify_transfer_sent(
    session: AsyncSession,
    user_id: int,
    to_account_id: int,
    amount: str,
    currency: str,
    to_username: Optional[str] = None,
) -> Notification:
    """Create a notification for a sent transfer."""
    recipient = to_username or f"account {to_account_id}"
    message = f"You sent {amount} {currency} to {recipient}"
    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.TRANSFER_SENT,
        message=message,
        extra_data={
            "to_account_id": to_account_id,
            "amount": amount,
            "currency": currency,
            "to_username": to_username,
        },
    )


async def notify_transfer_received(
    session: AsyncSession,
    user_id: int,
    from_account_id: int,
    amount: str,
    currency: str,
    from_username: Optional[str] = None,
) -> Notification:
    """Create a notification for a received transfer."""
    sender = from_username or f"account {from_account_id}"
    message = f"You received {amount} {currency} from {sender}"
    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.TRANSFER_RECEIVED,
        message=message,
        extra_data={
            "from_account_id": from_account_id,
            "amount": amount,
            "currency": currency,
            "from_username": from_username,
        },
    )


async def notify_order_submitted(
    session: AsyncSession,
    user_id: int,
    order_id: int,
    order_type: str,
    amount: str,
    currency: str,
    exchange_currency: str,
    price: str,
) -> Notification:
    """Create a notification for a submitted order."""
    message = f"Your {order_type} order for {amount} {currency}/{exchange_currency} at {price} was submitted"
    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.ORDER_SUBMITTED,
        message=message,
        related_id=order_id,
        related_type="order",
        extra_data={
            "order_type": order_type,
            "amount": amount,
            "currency": currency,
            "exchange_currency": exchange_currency,
            "price": price,
        },
    )


async def notify_order_cancelled(
    session: AsyncSession,
    user_id: int,
    order_id: int,
    currency: str,
    exchange_currency: str,
) -> Notification:
    """Create a notification for a cancelled order."""
    message = f"Your order for {currency}/{exchange_currency} was cancelled"
    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.ORDER_CANCELLED,
        message=message,
        related_id=order_id,
        related_type="order",
        extra_data={
            "currency": currency,
            "exchange_currency": exchange_currency,
        },
    )


async def notify_order_filled(
    session: AsyncSession,
    user_id: int,
    order_id: int,
    filled_amount: str,
    currency: str,
    exchange_currency: str,
    price: str,
) -> Notification:
    """Create a notification for a filled order."""
    message = f"Your order was filled: {filled_amount} {currency}/{exchange_currency} at {price}"
    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.ORDER_FILLED,
        message=message,
        related_id=order_id,
        related_type="order",
        extra_data={
            "filled_amount": filled_amount,
            "currency": currency,
            "exchange_currency": exchange_currency,
            "price": price,
        },
    )


async def notify_order_complete(
    session: AsyncSession,
    user_id: int,
    order_id: int,
    total_amount: str,
    currency: str,
    exchange_currency: str,
) -> Notification:
    """Create a notification for a fully completed order."""
    message = f"Your order for {total_amount} {currency}/{exchange_currency} was fully completed"
    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.ORDER_COMPLETE,
        message=message,
        related_id=order_id,
        related_type="order",
        extra_data={
            "total_amount": total_amount,
            "currency": currency,
            "exchange_currency": exchange_currency,
        },
    )


async def notify_loan_offer_submitted(
    session: AsyncSession,
    user_id: int,
    offer_id: int,
    principal: str,
    currency: str,
    interest_rate: str,
    term_days: int,
) -> Notification:
    """Create a notification for a submitted loan offer."""
    message = f"Your loan offer of {principal} {currency} at {interest_rate}% for {term_days} days was submitted"
    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.LOAN_OFFER_SUBMITTED,
        message=message,
        related_id=offer_id,
        related_type="loan_offer",
        extra_data={
            "principal": principal,
            "currency": currency,
            "interest_rate": interest_rate,
            "term_days": term_days,
        },
    )


async def notify_loan_offer_accepted(
    session: AsyncSession,
    user_id: int,
    offer_id: int,
    loan_id: int,
    borrower_username: str,
    principal: str,
    currency: str,
) -> Notification:
    """Create a notification when someone accepts your loan offer."""
    message = f"{borrower_username} accepted your loan offer of {principal} {currency}"
    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.LOAN_OFFER_ACCEPTED,
        message=message,
        related_id=loan_id,
        related_type="loan",
        extra_data={
            "offer_id": offer_id,
            "borrower_username": borrower_username,
            "principal": principal,
            "currency": currency,
        },
    )


async def notify_loan_offer_cancelled(
    session: AsyncSession,
    user_id: int,
    offer_id: int,
    principal: str,
    currency: str,
) -> Notification:
    """Create a notification for a cancelled loan offer."""
    message = f"Your loan offer of {principal} {currency} was cancelled"
    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.LOAN_OFFER_CANCELLED,
        message=message,
        related_id=offer_id,
        related_type="loan_offer",
        extra_data={
            "principal": principal,
            "currency": currency,
        },
    )


async def notify_loan_request_submitted(
    session: AsyncSession,
    user_id: int,
    loan_id: int,
    principal: str,
    currency: str,
    lender_username: str,
) -> Notification:
    """Create a notification when you accept a loan offer (request a loan)."""
    message = f"You accepted a loan of {principal} {currency} from {lender_username}"
    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.LOAN_REQUEST_SUBMITTED,
        message=message,
        related_id=loan_id,
        related_type="loan",
        extra_data={
            "principal": principal,
            "currency": currency,
            "lender_username": lender_username,
        },
    )


async def notify_loan_request_accepted(
    session: AsyncSession,
    user_id: int,
    loan_id: int,
    principal: str,
    currency: str,
) -> Notification:
    """Create a notification when your loan is funded."""
    message = f"Your loan of {principal} {currency} has been funded"
    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.LOAN_REQUEST_ACCEPTED,
        message=message,
        related_id=loan_id,
        related_type="loan",
        extra_data={
            "principal": principal,
            "currency": currency,
        },
    )


async def notify_direct_message(
    session: AsyncSession,
    user_id: int,
    sender_id: int,
    sender_username: str,
    conversation_id: int,
    message_preview: str,
) -> Notification:
    """Create a notification when user receives a direct message."""
    # Truncate message preview
    if len(message_preview) > 50:
        message_preview = message_preview[:47] + "..."

    if message_preview:
        message = f"New message from {sender_username}: {message_preview}"
    else:
        message = f"New message from {sender_username}"

    return await create_notification(
        session=session,
        user_id=user_id,
        notification_type=NotificationType.DIRECT_MESSAGE,
        message=message,
        related_id=conversation_id,
        related_type="conversation",
        extra_data={
            "sender_id": sender_id,
            "sender_username": sender_username,
        },
    )
