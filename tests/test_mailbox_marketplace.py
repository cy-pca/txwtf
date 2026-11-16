"""Tests for the mailbox marketplace (item 2 of the MIAB billing branch).

Covers limit-order-style listings + bids priced in SCRIP, automatic
matching with refund of overbid, ownership transfer on fill, and
domain-demand reporting.
"""

from decimal import Decimal

import pytest
from sqlmodel import SQLModel, select

from txwtf.core.db import get_engine, get_session, ensure_system_user
from txwtf.core.errors import TXWTFError
from txwtf.core.mailbox_marketplace import (
    buy_listing,
    cancel_bid,
    cancel_listing,
    create_bid,
    create_listing,
    domain_demand,
    list_open_bids,
    list_open_listings,
)
from txwtf.core.model import (
    BillingSKU,
    ContractStatus,
    EmailAddress,
    EmailAddressType,
    MailboxBid,
    MailboxBidStatus,
    MailboxListing,
    MailboxListingStatus,
    MailboxStatus,
    QuotaContract,
    SKUKind,
    User,
)
from txwtf.core.scrip import get_scrip_balance, mint_scrip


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


async def _make_addr(
    session,
    *,
    owner_id: int,
    email: str,
    status: MailboxStatus = MailboxStatus.ACTIVE,
):
    addr = EmailAddress(
        email=email,
        domain=email.split("@", 1)[1],
        address_type=EmailAddressType.PRIMARY,
        owner_user_id=owner_id,
        owner_type="user",
        status=status,
    )
    session.add(addr)
    await session.commit()
    await session.refresh(addr)
    return addr


async def _make_contract(session, *, user_id: int, addr_id: int):
    sku = BillingSKU(
        code=f"sku-{addr_id}",
        kind=SKUKind.QUOTA_MAILBOX,
        name="t",
        daily_scrip_cost=Decimal("1"),
    )
    session.add(sku)
    await session.commit()
    await session.refresh(sku)
    c = QuotaContract(
        user_id=user_id,
        sku_id=sku.id,
        sku_code=sku.code,
        sku_kind=SKUKind.QUOTA_MAILBOX,
        daily_scrip_cost=Decimal("1"),
        email_address_id=addr_id,
        status=ContractStatus.ACTIVE,
    )
    session.add(c)
    await session.commit()
    await session.refresh(c)
    return c


@pytest.mark.asyncio
async def test_buy_listing_transfers_ownership_and_pays_seller():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=10, username="seller")
        await _make_user(s, user_id=20, username="buyer")
        await mint_scrip(s, 20, Decimal("100"), "topup")
        addr = await _make_addr(s, owner_id=10, email="hot@tx.wtf")
        contract = await _make_contract(s, user_id=10, addr_id=addr.id)

        listing = await create_listing(
            s,
            seller_user_id=10,
            email_address_id=addr.id,
            ask_scrip=Decimal("75"),
        )
        assert listing.status == MailboxListingStatus.OPEN

        filled = await buy_listing(s, listing_id=listing.id, buyer_user_id=20)
        assert filled.status == MailboxListingStatus.FILLED
        assert filled.buyer_user_id == 20
        assert filled.fill_price_scrip == Decimal("75.0000")

        # Balances moved.
        assert await get_scrip_balance(s, 10) == Decimal("75.0000")
        assert await get_scrip_balance(s, 20) == Decimal("25.0000")

        # Ownership flipped.
        await s.refresh(addr)
        assert addr.owner_user_id == 20

        # Seller's old contract was cancelled.
        await s.refresh(contract)
        assert contract.status == ContractStatus.CANCELLED


@pytest.mark.asyncio
async def test_buy_rejected_when_underfunded():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=10, username="seller")
        await _make_user(s, user_id=20, username="poorbuyer")
        await mint_scrip(s, 20, Decimal("5"), "topup")
        addr = await _make_addr(s, owner_id=10, email="x@tx.wtf")
        listing = await create_listing(
            s,
            seller_user_id=10,
            email_address_id=addr.id,
            ask_scrip=Decimal("10"),
        )
        with pytest.raises(TXWTFError):
            await buy_listing(s, listing_id=listing.id, buyer_user_id=20)


@pytest.mark.asyncio
async def test_bid_match_refunds_overbid_and_transfers():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=10, username="seller")
        await _make_user(s, user_id=20, username="bidder")
        await mint_scrip(s, 20, Decimal("100"), "topup")

        # Bidder posts a 90-scrip bid first (escrow=90).
        bid = await create_bid(
            s,
            bidder_user_id=20,
            max_scrip=Decimal("90"),
            domain="tx.wtf",
        )
        assert bid.status == MailboxBidStatus.OPEN
        # Bidder's spendable balance reduced by escrow.
        assert await get_scrip_balance(s, 20) == Decimal("10.0000")

        # Seller then posts an ASK at 60 → match at 60, refund 30.
        addr = await _make_addr(s, owner_id=10, email="match@tx.wtf")
        listing = await create_listing(
            s,
            seller_user_id=10,
            email_address_id=addr.id,
            ask_scrip=Decimal("60"),
        )

        await s.refresh(listing)
        await s.refresh(bid)
        assert listing.status == MailboxListingStatus.FILLED
        assert bid.status == MailboxBidStatus.FILLED
        assert listing.fill_price_scrip == Decimal("60.0000")

        # Seller paid 60.
        assert await get_scrip_balance(s, 10) == Decimal("60.0000")
        # Bidder refunded the 30 overbid → balance back to 40.
        assert await get_scrip_balance(s, 20) == Decimal("40.0000")
        await s.refresh(addr)
        assert addr.owner_user_id == 20


@pytest.mark.asyncio
async def test_domain_filter_and_demand():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=10, username="seller1")
        await _make_user(s, user_id=11, username="seller2")
        await _make_user(s, user_id=20, username="bidder")
        await mint_scrip(s, 20, Decimal("100"), "topup")

        # Two open bids: one tx.wtf, one any-domain.
        await create_bid(
            s,
            bidder_user_id=20,
            max_scrip=Decimal("5"),
            domain="tx.wtf",
        )
        await create_bid(
            s,
            bidder_user_id=20,
            max_scrip=Decimal("5"),
            domain=None,
        )
        demand = await domain_demand(s)
        assert demand.get("tx.wtf") == 1
        assert demand.get("*") == 1

        # Listing on a different domain shouldn't match the tx.wtf bid
        # but CAN match the wildcard one.
        addr = await _make_addr(s, owner_id=11, email="other@example.io")
        listing = await create_listing(
            s,
            seller_user_id=11,
            email_address_id=addr.id,
            ask_scrip=Decimal("4"),
        )
        await s.refresh(listing)
        assert listing.status == MailboxListingStatus.FILLED


@pytest.mark.asyncio
async def test_cancel_listing_and_bid_refunds_escrow():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=10, username="seller")
        await _make_user(s, user_id=20, username="bidder")
        await mint_scrip(s, 20, Decimal("100"), "topup")
        addr = await _make_addr(s, owner_id=10, email="c@tx.wtf")

        listing = await create_listing(
            s,
            seller_user_id=10,
            email_address_id=addr.id,
            ask_scrip=Decimal("50"),
        )
        cancelled = await cancel_listing(s, listing_id=listing.id, user_id=10)
        assert cancelled.status == MailboxListingStatus.CANCELLED
        assert cancelled.cancelled_time is not None

        bid = await create_bid(
            s,
            bidder_user_id=20,
            max_scrip=Decimal("70"),
            domain="example.org",  # no listing in this domain
        )
        assert await get_scrip_balance(s, 20) == Decimal("30.0000")
        cancelled_bid = await cancel_bid(s, bid_id=bid.id, user_id=20)
        assert cancelled_bid.status == MailboxBidStatus.CANCELLED
        assert cancelled_bid.escrowed_scrip == Decimal("0")
        # Refunded.
        assert await get_scrip_balance(s, 20) == Decimal("100.0000")


@pytest.mark.asyncio
async def test_cannot_buy_own_listing_or_double_list():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=10, username="seller")
        addr = await _make_addr(s, owner_id=10, email="self@tx.wtf")
        listing = await create_listing(
            s,
            seller_user_id=10,
            email_address_id=addr.id,
            ask_scrip=Decimal("1"),
        )
        with pytest.raises(TXWTFError):
            await buy_listing(s, listing_id=listing.id, buyer_user_id=10)
        with pytest.raises(TXWTFError):
            await create_listing(
                s,
                seller_user_id=10,
                email_address_id=addr.id,
                ask_scrip=Decimal("2"),
            )


@pytest.mark.asyncio
async def test_browse_helpers_filter_and_sort():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=10, username="seller")
        await _make_user(s, user_id=20, username="bidder")
        await mint_scrip(s, 20, Decimal("100"), "topup")
        a1 = await _make_addr(s, owner_id=10, email="a1@tx.wtf")
        a2 = await _make_addr(s, owner_id=10, email="a2@tx.wtf")
        a3 = await _make_addr(s, owner_id=10, email="b@example.org")
        await create_listing(
            s,
            seller_user_id=10,
            email_address_id=a1.id,
            ask_scrip=Decimal("100"),
        )
        await create_listing(
            s,
            seller_user_id=10,
            email_address_id=a2.id,
            ask_scrip=Decimal("50"),
        )
        await create_listing(
            s,
            seller_user_id=10,
            email_address_id=a3.id,
            ask_scrip=Decimal("75"),
        )
        all_open = await list_open_listings(s)
        # Sorted ascending by ask.
        prices = [x.ask_scrip for x in all_open]
        assert prices == sorted(prices)

        twf_only = await list_open_listings(s, domain="tx.wtf")
        assert {x.email_address_id for x in twf_only} == {a1.id, a2.id}

        # Bids browse filters wildcard inclusively.
        await create_bid(
            s,
            bidder_user_id=20,
            max_scrip=Decimal("1"),
            domain="other.io",
        )
        await create_bid(
            s,
            bidder_user_id=20,
            max_scrip=Decimal("1"),
            domain=None,
        )
        for_other = await list_open_bids(s, domain="other.io")
        # Should include both the matching-domain and the wildcard.
        assert len(for_other) == 2


@pytest.mark.asyncio
async def test_buy_listing_cascades_alias_ownership():
    """When a mailbox is sold via the marketplace, any aliases that
    point to it via ``parent_address_id`` must follow the new owner.
    Aliases without a parent link (admin-owned system aliases) are
    left untouched.
    """
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=10, username="seller")
        await _make_user(s, user_id=20, username="buyer")
        await mint_scrip(s, 20, Decimal("100"), "topup")
        parent = await _make_addr(s, owner_id=10, email="hub@tx.wtf")
        await _make_contract(s, user_id=10, addr_id=parent.id)

        # Two aliases owned by seller and linked to parent mailbox.
        alias_a = EmailAddress(
            email="news@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.ALIAS,
            owner_user_id=10,
            owner_type="user",
            parent_address_id=parent.id,
            forward_targets=parent.email,
            status=MailboxStatus.ACTIVE,
        )
        alias_b = EmailAddress(
            email="orders@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.ALIAS,
            owner_user_id=10,
            owner_type="user",
            parent_address_id=parent.id,
            forward_targets=parent.email,
            status=MailboxStatus.ACTIVE,
        )
        # Orphan system alias not linked to any parent.
        orphan = EmailAddress(
            email="admin@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.ALIAS,
            owner_type="system",
            forward_targets="root@tx.wtf",
            status=MailboxStatus.ACTIVE,
        )
        s.add_all([alias_a, alias_b, orphan])
        await s.commit()
        for a in (alias_a, alias_b, orphan):
            await s.refresh(a)

        listing = await create_listing(
            s,
            seller_user_id=10,
            email_address_id=parent.id,
            ask_scrip=Decimal("50"),
        )
        await buy_listing(s, listing_id=listing.id, buyer_user_id=20)

        await s.refresh(parent)
        await s.refresh(alias_a)
        await s.refresh(alias_b)
        await s.refresh(orphan)

        assert parent.owner_user_id == 20
        assert alias_a.owner_user_id == 20
        assert alias_a.owner_type == "user"
        assert alias_b.owner_user_id == 20
        assert alias_b.owner_type == "user"
        # Orphan alias untouched.
        assert orphan.owner_user_id is None
        assert orphan.owner_type == "system"
