"""Convenience helpers for emitting mailbox-lifecycle notifications.

Every user-visible mailbox state change (provision, suspend, resume,
delete, password rotate, reset, marketplace list/bid/fill) routes
through one of these helpers so we get a uniform message format and
consistent ``related_id`` / ``related_type`` metadata.

The notifications themselves are stored in the DB and emitted on the
user's WebSocket channel by ``create_notification``; the periodic
``NotificationEmailJobManager`` then bundles unread notifications into a
digest email for users with verified email addresses who have
``notification_email_enabled`` set, so calling ``create_notification``
is automatically sufficient to trigger an email as well.
"""

from decimal import Decimal
from typing import Any, Dict, Optional

from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.model import EmailAddress, NotificationType
from txwtf.core.notification import create_notification


async def _notify_mailbox(
    session: AsyncSession,
    *,
    user_id: int,
    ntype: NotificationType,
    addr: Optional[EmailAddress],
    message: str,
    extra: Optional[Dict[str, Any]] = None,
) -> None:
    data: Dict[str, Any] = {}
    if addr is not None:
        data.update(
            {
                "email": addr.email,
                "domain": addr.domain,
                "status": (
                    addr.status.value
                    if hasattr(addr.status, "value")
                    else str(addr.status)
                ),
            }
        )
    if extra:
        data.update(extra)
    await create_notification(
        session,
        user_id=user_id,
        notification_type=ntype,
        message=message,
        related_id=addr.id if addr is not None else None,
        related_type="email_address" if addr is not None else None,
        extra_data=data or None,
    )


async def notify_mailbox_provisioned(session: AsyncSession, addr: EmailAddress) -> None:
    await _notify_mailbox(
        session,
        user_id=addr.owner_user_id,
        ntype=NotificationType.MAILBOX_PROVISIONED,
        addr=addr,
        message=f"Your mailbox {addr.email} has been provisioned and is ready.",
    )


async def notify_mailbox_deleted(
    session: AsyncSession, addr: EmailAddress, *, user_id: Optional[int] = None
) -> None:
    target = user_id if user_id is not None else addr.owner_user_id
    if target is None:
        return
    await _notify_mailbox(
        session,
        user_id=target,
        ntype=NotificationType.MAILBOX_DELETED,
        addr=addr,
        message=(
            f"Your mailbox {addr.email} has been permanently deleted. "
            "All messages were destroyed and any quota contract paying "
            "for it was cancelled."
        ),
    )


async def notify_mailbox_suspended(
    session: AsyncSession, addr: EmailAddress, *, reason: Optional[str] = None
) -> None:
    msg = f"Your mailbox {addr.email} has been suspended."
    if reason:
        msg += f" Reason: {reason}"
    await _notify_mailbox(
        session,
        user_id=addr.owner_user_id,
        ntype=NotificationType.MAILBOX_SUSPENDED,
        addr=addr,
        message=msg,
        extra={"reason": reason} if reason else None,
    )


async def notify_mailbox_resumed(session: AsyncSession, addr: EmailAddress) -> None:
    await _notify_mailbox(
        session,
        user_id=addr.owner_user_id,
        ntype=NotificationType.MAILBOX_RESUMED,
        addr=addr,
        message=f"Your mailbox {addr.email} is active again.",
    )


async def notify_mailbox_password_rotated(
    session: AsyncSession, addr: EmailAddress
) -> None:
    await _notify_mailbox(
        session,
        user_id=addr.owner_user_id,
        ntype=NotificationType.MAILBOX_PASSWORD_ROTATED,
        addr=addr,
        message=(
            f"The password for {addr.email} was rotated. If this was not "
            "you, contact support immediately."
        ),
    )


async def notify_mailbox_reset(
    session: AsyncSession,
    addr: EmailAddress,
    *,
    total_deleted: int,
) -> None:
    await _notify_mailbox(
        session,
        user_id=addr.owner_user_id,
        ntype=NotificationType.MAILBOX_RESET,
        addr=addr,
        message=(
            f"Mailbox {addr.email} was reset. "
            f"{total_deleted} message(s) were permanently deleted; "
            "the account and any quota contract are intact."
        ),
        extra={"total_deleted": total_deleted},
    )


async def notify_mailbox_exported(
    session: AsyncSession,
    addr: EmailAddress,
    *,
    total_messages: int,
    folders: int,
    bytes_written: int,
    user_file_id: Optional[int] = None,
) -> None:
    extra: Dict[str, Any] = {
        "total_messages": total_messages,
        "folders": folders,
        "bytes_written": bytes_written,
    }
    if user_file_id is not None:
        extra["user_file_id"] = user_file_id
    await _notify_mailbox(
        session,
        user_id=addr.owner_user_id,
        ntype=NotificationType.MAILBOX_EXPORTED,
        addr=addr,
        message=(
            f"Exported {total_messages} message(s) from {addr.email} "
            f"across {folders} folder(s) "
            f"({bytes_written} bytes)."
            + (
                f" A copy was saved to your files (id={user_file_id})."
                if user_file_id is not None
                else ""
            )
        ),
        extra=extra,
    )


async def notify_mailbox_restored(
    session: AsyncSession,
    addr: EmailAddress,
    *,
    appended: int,
    folders: int,
    failed: int,
) -> None:
    await _notify_mailbox(
        session,
        user_id=addr.owner_user_id,
        ntype=NotificationType.MAILBOX_RESTORED,
        addr=addr,
        message=(
            f"Restored {appended} message(s) into {addr.email} "
            f"across {folders} folder(s)"
            + (f"; {failed} message(s) failed to APPEND." if failed else ".")
        ),
        extra={
            "appended": appended,
            "folders": folders,
            "failed": failed,
        },
    )


async def notify_mailbox_username_generated(
    session: AsyncSession,
    addr: EmailAddress,
    *,
    requested_local: str,
) -> None:
    """Notify the user that we picked a different local-part than they
    asked for (e.g., during auto-provisioning on registration) because
    their preferred name was already taken on the mail server."""
    await _notify_mailbox(
        session,
        user_id=addr.owner_user_id,
        ntype=NotificationType.MAILBOX_USERNAME_GENERATED,
        addr=addr,
        message=(
            f"The mailbox name '{requested_local}' was already taken, "
            f"so we provisioned {addr.email} for you instead. You can "
            "change or delete this address from your account settings."
        ),
        extra={"requested_local": requested_local},
    )


async def notify_mailbox_transferred(
    session: AsyncSession,
    addr: EmailAddress,
    *,
    from_user_id: Optional[int],
    to_user_id: int,
) -> None:
    """Notify the new owner that an admin transferred a mailbox to them."""
    await _notify_mailbox(
        session,
        user_id=to_user_id,
        ntype=NotificationType.MAILBOX_TRANSFERRED,
        addr=addr,
        message=(
            f"An administrator transferred ownership of {addr.email} "
            "to your account."
        ),
        extra={
            "from_user_id": from_user_id,
            "to_user_id": to_user_id,
        },
    )


async def notify_mailbox_listed(
    session: AsyncSession,
    *,
    seller_user_id: int,
    addr: EmailAddress,
    listing_id: int,
    ask_scrip: Decimal,
) -> None:
    await _notify_mailbox(
        session,
        user_id=seller_user_id,
        ntype=NotificationType.MAILBOX_LISTED,
        addr=addr,
        message=(f"Listed {addr.email} for sale at {ask_scrip} scrip."),
        extra={
            "listing_id": listing_id,
            "ask_scrip": str(ask_scrip),
        },
    )


async def notify_mailbox_listing_cancelled(
    session: AsyncSession,
    *,
    user_id: int,
    addr: Optional[EmailAddress],
    listing_id: int,
) -> None:
    email = addr.email if addr is not None else "<unknown>"
    await _notify_mailbox(
        session,
        user_id=user_id,
        ntype=NotificationType.MAILBOX_LISTING_CANCELLED,
        addr=addr,
        message=f"Your listing for {email} was cancelled.",
        extra={"listing_id": listing_id},
    )


async def notify_mailbox_bid_placed(
    session: AsyncSession,
    *,
    bidder_user_id: int,
    bid_id: int,
    max_scrip: Decimal,
    domain: Optional[str],
) -> None:
    target = domain or "any domain"
    await create_notification(
        session,
        user_id=bidder_user_id,
        notification_type=NotificationType.MAILBOX_BID_PLACED,
        message=(
            f"Bid placed: up to {max_scrip} scrip for a mailbox on "
            f"{target}. {max_scrip} scrip is held in escrow until the "
            "bid is filled or cancelled."
        ),
        related_id=bid_id,
        related_type="mailbox_bid",
        extra_data={
            "bid_id": bid_id,
            "max_scrip": str(max_scrip),
            "domain": domain,
        },
    )


async def notify_mailbox_bid_cancelled(
    session: AsyncSession,
    *,
    bidder_user_id: int,
    bid_id: int,
    refund_scrip: Decimal,
) -> None:
    await create_notification(
        session,
        user_id=bidder_user_id,
        notification_type=NotificationType.MAILBOX_BID_CANCELLED,
        message=(f"Bid cancelled. {refund_scrip} scrip refunded from escrow."),
        related_id=bid_id,
        related_type="mailbox_bid",
        extra_data={
            "bid_id": bid_id,
            "refund_scrip": str(refund_scrip),
        },
    )


async def notify_mailbox_sold(
    session: AsyncSession,
    *,
    seller_user_id: int,
    addr: EmailAddress,
    listing_id: int,
    fill_price_scrip: Decimal,
    buyer_user_id: int,
) -> None:
    await _notify_mailbox(
        session,
        user_id=seller_user_id,
        ntype=NotificationType.MAILBOX_SOLD,
        addr=addr,
        message=(
            f"Sold mailbox {addr.email} for {fill_price_scrip} scrip. "
            "Ownership transferred and any related quota contract was "
            "cancelled."
        ),
        extra={
            "listing_id": listing_id,
            "fill_price_scrip": str(fill_price_scrip),
            "buyer_user_id": buyer_user_id,
        },
    )


async def notify_mailbox_purchased(
    session: AsyncSession,
    *,
    buyer_user_id: int,
    addr: EmailAddress,
    listing_id: int,
    fill_price_scrip: Decimal,
    seller_user_id: int,
    refund_scrip: Optional[Decimal] = None,
) -> None:
    msg = (
        f"Acquired mailbox {addr.email} for {fill_price_scrip} scrip. "
        "Set a new password before sending or receiving mail."
    )
    if refund_scrip is not None and refund_scrip > 0:
        msg += f" Bid surplus of {refund_scrip} scrip was refunded."
    extra = {
        "listing_id": listing_id,
        "fill_price_scrip": str(fill_price_scrip),
        "seller_user_id": seller_user_id,
    }
    if refund_scrip is not None:
        extra["refund_scrip"] = str(refund_scrip)
    await _notify_mailbox(
        session,
        user_id=buyer_user_id,
        ntype=NotificationType.MAILBOX_PURCHASED,
        addr=addr,
        message=msg,
        extra=extra,
    )


async def notify_mailbox_message_received(
    session: AsyncSession,
    addr: EmailAddress,
    *,
    folder: str,
    uid: int,
    subject: Optional[str],
    from_addr: Optional[str],
) -> None:
    """Emit a ``MAILBOX_MESSAGE_RECEIVED`` notification for a newly
    arrived IMAP message. ``extra_data`` carries ``folder`` + ``uid`` so
    the frontend can deep-link into the mailbox screen on the message.
    """
    if addr.owner_user_id is None:
        return
    subj = subject or "(no subject)"
    await _notify_mailbox(
        session,
        user_id=addr.owner_user_id,
        ntype=NotificationType.MAILBOX_MESSAGE_RECEIVED,
        addr=addr,
        message=f"New message in {addr.email}: {subj}",
        extra={
            "folder": folder,
            "uid": int(uid),
            "subject": subject or "",
            "from": from_addr or "",
        },
    )
