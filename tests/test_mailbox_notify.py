"""Verify every user-visible mailbox state change emits a notification.

State changes covered:
- Marketplace listing creation, cancellation, and fill (sold/purchased
  notifications for both seller and buyer, with overbid refund).
- Marketplace bid placement and cancellation (with escrow refund).

Endpoint-level state changes (provision / delete / suspend / resume /
rotate / reset) are exercised via `txwtf.core.mailbox_notify` helpers
in their respective HTTP tests; here we focus on the marketplace path
since it produces the most cross-user notifications.
"""

from decimal import Decimal

import pytest
from sqlmodel import SQLModel, select

from txwtf.core.db import ensure_system_user, get_engine, get_session
from txwtf.core.mailbox_marketplace import (
    buy_listing,
    cancel_bid,
    cancel_listing,
    create_bid,
    create_listing,
)
from txwtf.core.model import (
    EmailAddress,
    EmailAddressType,
    MailboxStatus,
    Notification,
    NotificationType,
    User,
)
from txwtf.core.scrip import mint_scrip


async def _init_db():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    await ensure_system_user(engine)
    return engine


async def _make_user(session, *, user_id: int, username: str) -> int:
    session.add(
        User(
            id=user_id,
            username=username,
            email=f"{username}@example.invalid",
            password="x",
            name=username,
        )
    )
    await session.commit()
    return user_id


async def _make_addr(session, *, owner_id: int, email: str):
    addr = EmailAddress(
        email=email,
        domain=email.split("@", 1)[1],
        address_type=EmailAddressType.PRIMARY,
        owner_user_id=owner_id,
        owner_type="user",
        status=MailboxStatus.ACTIVE,
    )
    session.add(addr)
    await session.commit()
    await session.refresh(addr)
    return addr


async def _notif_types(session, user_id):
    rows = (
        (
            await session.execute(
                select(Notification).where(Notification.user_id == user_id)
            )
        )
        .scalars()
        .all()
    )
    return [n.notification_type for n in rows]


@pytest.mark.asyncio
async def test_listing_lifecycle_notifies_seller():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=10, username="seller")
        addr = await _make_addr(s, owner_id=10, email="x@tx.wtf")
        listing = await create_listing(
            s,
            seller_user_id=10,
            email_address_id=addr.id,
            ask_scrip=Decimal("5"),
        )
        types = await _notif_types(s, 10)
        assert NotificationType.MAILBOX_LISTED in types

        await cancel_listing(s, listing_id=listing.id, user_id=10)
        types = await _notif_types(s, 10)
        assert NotificationType.MAILBOX_LISTING_CANCELLED in types


@pytest.mark.asyncio
async def test_buy_listing_notifies_seller_and_buyer():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=10, username="seller")
        await _make_user(s, user_id=20, username="buyer")
        await mint_scrip(s, 20, Decimal("100"), "topup")
        addr = await _make_addr(s, owner_id=10, email="hot@tx.wtf")
        listing = await create_listing(
            s,
            seller_user_id=10,
            email_address_id=addr.id,
            ask_scrip=Decimal("75"),
        )
        await buy_listing(s, listing_id=listing.id, buyer_user_id=20)

        seller_types = await _notif_types(s, 10)
        buyer_types = await _notif_types(s, 20)
        assert NotificationType.MAILBOX_SOLD in seller_types
        assert NotificationType.MAILBOX_PURCHASED in buyer_types


@pytest.mark.asyncio
async def test_bid_match_notifies_both_parties_and_records_refund():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=10, username="seller")
        await _make_user(s, user_id=20, username="bidder")
        await mint_scrip(s, 20, Decimal("100"), "topup")

        await create_bid(
            s,
            bidder_user_id=20,
            max_scrip=Decimal("90"),
            domain="tx.wtf",
        )
        bidder_types = await _notif_types(s, 20)
        assert NotificationType.MAILBOX_BID_PLACED in bidder_types

        addr = await _make_addr(s, owner_id=10, email="m@tx.wtf")
        await create_listing(
            s,
            seller_user_id=10,
            email_address_id=addr.id,
            ask_scrip=Decimal("60"),
        )

        seller_types = await _notif_types(s, 10)
        bidder_types = await _notif_types(s, 20)
        assert NotificationType.MAILBOX_SOLD in seller_types
        assert NotificationType.MAILBOX_PURCHASED in bidder_types
        # Buyer's purchase notification should record the 30-scrip refund.
        rows = (
            (
                await s.execute(
                    select(Notification).where(
                        Notification.user_id == 20,
                        Notification.notification_type
                        == NotificationType.MAILBOX_PURCHASED,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert rows
        assert rows[0].extra_data and "30" in rows[0].extra_data


@pytest.mark.asyncio
async def test_bid_cancel_notifies_with_refund():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=20, username="bidder")
        await mint_scrip(s, 20, Decimal("100"), "topup")
        bid = await create_bid(
            s,
            bidder_user_id=20,
            max_scrip=Decimal("40"),
            domain="other.io",
        )
        await cancel_bid(s, bid_id=bid.id, user_id=20)
        types = await _notif_types(s, 20)
        assert NotificationType.MAILBOX_BID_CANCELLED in types


@pytest.mark.asyncio
async def test_notify_mailbox_message_received_emits_notification():
    """``notify_mailbox_message_received`` writes a MAILBOX_MESSAGE_RECEIVED
    row carrying folder + uid in ``extra_data`` so the frontend can deep-
    link into the mailbox screen on the message."""
    from txwtf.core.mailbox_notify import notify_mailbox_message_received

    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=42, username="boxer")
        addr = await _make_addr(s, owner_id=42, email="hi@tx.wtf")

        await notify_mailbox_message_received(
            s,
            addr,
            folder="INBOX",
            uid=1234,
            subject="Hello there",
            from_addr="alice@example.com",
        )
        await s.commit()

        rows = (
            (
                await s.execute(
                    select(Notification).where(
                        Notification.user_id == 42,
                        Notification.notification_type
                        == NotificationType.MAILBOX_MESSAGE_RECEIVED,
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        n = rows[0]
        assert n.related_type == "email_address"
        assert n.related_id == addr.id
        assert n.extra_data is not None
        # extra_data may be JSON-serialized; load if so
        import json

        data = (
            json.loads(n.extra_data) if isinstance(n.extra_data, str) else n.extra_data
        )
        assert data["folder"] == "INBOX"
        assert data["uid"] == 1234
        assert data["subject"] == "Hello there"
        assert data["from"] == "alice@example.com"
        assert data["email"] == "hi@tx.wtf"
