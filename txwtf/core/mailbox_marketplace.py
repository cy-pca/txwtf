"""
Mailbox marketplace — limit-order-style scrip-priced mailbox sales.

A seller posts a :class:`MailboxListing` (ASK) for one of their
mailboxes at a chosen SCRIP price. A buyer either:

  * places a :class:`MailboxBid` (BID) — optionally domain-filtered
    — escrowing ``max_scrip`` from their own scrip account into the
    admin reserve, or
  * directly buys an open listing via ``buy_listing`` (immediate
    market-buy).

When a new listing or bid is placed, the matching engine looks for
the best counter-party of the same (or any) domain and fills if
``ask <= bid_max``. Fill price is the listing ASK; any escrowed bid
amount above the ASK is refunded to the bidder. On fill, mailbox
ownership transfers to the buyer, the seller's existing
:class:`QuotaContract` (if any) is cancelled, and an event is logged.

Domain demand: ``domain_demand`` returns a per-domain count of open
bids so the seller-facing UI can promote pricing for high-demand
domains.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.errors import TXWTFError
from txwtf.core.model import (
    ContractStatus,
    EmailAddress,
    MailboxBid,
    MailboxBidStatus,
    MailboxListing,
    MailboxListingStatus,
    MailboxStatus,
    QuotaContract,
)
from txwtf.core.scrip import (
    credit_user_from_reserve,
    debit_user_to_reserve,
    get_scrip_balance,
)
from txwtf.core.mailbox_notify import (
    notify_mailbox_bid_cancelled,
    notify_mailbox_bid_placed,
    notify_mailbox_listed,
    notify_mailbox_listing_cancelled,
    notify_mailbox_purchased,
    notify_mailbox_sold,
)

logger = logging.getLogger(__name__)


# Smallest SCRIP increment (matches DECIMAL(20,4)).
_SCRIP_QUANT = Decimal("0.0001")


def _get_authorize():
    from txwtf.core import authorize_database_session

    return authorize_database_session


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _q(amount: Decimal) -> Decimal:
    # Use a local decimal context with sufficient precision so this helper
    # is not affected by other tests/modules that mutate the global
    # decimal context (e.g. tests that lower prec to 5 or 6 for exchange
    # rate calculations).
    with localcontext() as ctx:
        ctx.prec = 28
        return Decimal(amount).quantize(_SCRIP_QUANT)


# ---------------------------------------------------------------------------
# Listing operations
# ---------------------------------------------------------------------------


async def create_listing(
    session: AsyncSession,
    *,
    seller_user_id: int,
    email_address_id: int,
    ask_scrip: Decimal,
) -> MailboxListing:
    """Create an OPEN listing and immediately attempt to match against
    open bids."""
    authorize = _get_authorize()
    await authorize(session, PermissionCode.MailboxListingCreate)

    if Decimal(ask_scrip) <= 0:
        raise TXWTFError(ErrorCode.GenericError, "ask_scrip must be > 0")

    addr = await session.get(EmailAddress, email_address_id)
    if addr is None:
        raise TXWTFError(ErrorCode.GenericError, "Mailbox not found")
    if addr.owner_user_id != seller_user_id:
        raise TXWTFError(
            ErrorCode.AccessDenied,
            "Cannot list a mailbox you do not own",
        )
    if addr.status != MailboxStatus.ACTIVE:
        raise TXWTFError(
            ErrorCode.GenericError,
            "Only active mailboxes may be listed",
        )

    # Reject duplicates: one OPEN listing per address.
    existing = (
        (
            await session.execute(
                select(MailboxListing).where(
                    MailboxListing.email_address_id == email_address_id,
                    MailboxListing.status == MailboxListingStatus.OPEN,
                )
            )
        )
        .scalars()
        .first()
    )
    if existing is not None:
        raise TXWTFError(
            ErrorCode.GenericError,
            "Mailbox already has an open listing",
        )

    listing = MailboxListing(
        seller_user_id=seller_user_id,
        email_address_id=email_address_id,
        domain=addr.domain,
        ask_scrip=_q(ask_scrip),
        status=MailboxListingStatus.OPEN,
    )
    session.add(listing)
    await session.commit()
    await session.refresh(listing)

    await notify_mailbox_listed(
        session,
        seller_user_id=seller_user_id,
        addr=addr,
        listing_id=listing.id,
        ask_scrip=listing.ask_scrip,
    )
    await session.commit()

    await _try_match_listing(session, listing)
    await session.refresh(listing)
    return listing


async def cancel_listing(
    session: AsyncSession,
    *,
    listing_id: int,
    user_id: int,
) -> MailboxListing:
    authorize = _get_authorize()
    await authorize(session, PermissionCode.MailboxListingCancel)

    listing = await session.get(MailboxListing, listing_id)
    if listing is None:
        raise TXWTFError(ErrorCode.GenericError, "Listing not found")
    if listing.seller_user_id != user_id:
        raise TXWTFError(
            ErrorCode.AccessDenied,
            "Cannot cancel another user's listing",
        )
    if listing.status != MailboxListingStatus.OPEN:
        raise TXWTFError(
            ErrorCode.GenericError,
            f"Listing already {listing.status.value}",
        )

    listing.status = MailboxListingStatus.CANCELLED
    listing.cancelled_time = _now()
    session.add(listing)
    addr_obj = await session.get(EmailAddress, listing.email_address_id)
    await notify_mailbox_listing_cancelled(
        session,
        user_id=user_id,
        addr=addr_obj,
        listing_id=listing.id,
    )
    await session.commit()
    await session.refresh(listing)
    return listing


async def buy_listing(
    session: AsyncSession,
    *,
    listing_id: int,
    buyer_user_id: int,
) -> MailboxListing:
    """Immediate market-buy of an open listing. Buyer's primary scrip
    account must hold at least ``ask_scrip``."""
    authorize = _get_authorize()
    await authorize(session, PermissionCode.MailboxListingBuy)

    listing = await session.get(MailboxListing, listing_id)
    if listing is None:
        raise TXWTFError(ErrorCode.GenericError, "Listing not found")
    if listing.status != MailboxListingStatus.OPEN:
        raise TXWTFError(
            ErrorCode.GenericError,
            f"Listing is {listing.status.value}",
        )
    if listing.seller_user_id == buyer_user_id:
        raise TXWTFError(ErrorCode.GenericError, "Cannot buy your own listing")

    bal = await get_scrip_balance(session, buyer_user_id)
    if bal < listing.ask_scrip:
        raise TXWTFError(
            ErrorCode.GenericError,
            f"Insufficient scrip: need {listing.ask_scrip}, have {bal}",
        )

    # Move scrip from buyer to reserve and pay seller from reserve.
    await debit_user_to_reserve(
        session,
        buyer_user_id,
        listing.ask_scrip,
        reason="mailbox-listing-buy",
        related_id=listing.id,
    )
    await credit_user_from_reserve(
        session,
        listing.seller_user_id,
        listing.ask_scrip,
        reason="mailbox-listing-sell",
        related_id=listing.id,
    )

    await _transfer_mailbox_ownership(session, listing.email_address_id, buyer_user_id)
    await _cancel_seller_contracts(
        session, listing.email_address_id, listing.seller_user_id
    )

    listing.status = MailboxListingStatus.FILLED
    listing.buyer_user_id = buyer_user_id
    listing.fill_price_scrip = listing.ask_scrip
    listing.filled_time = _now()
    session.add(listing)
    addr_obj = await session.get(EmailAddress, listing.email_address_id)
    if addr_obj is not None:
        await notify_mailbox_sold(
            session,
            seller_user_id=listing.seller_user_id,
            addr=addr_obj,
            listing_id=listing.id,
            fill_price_scrip=listing.ask_scrip,
            buyer_user_id=buyer_user_id,
        )
        await notify_mailbox_purchased(
            session,
            buyer_user_id=buyer_user_id,
            addr=addr_obj,
            listing_id=listing.id,
            fill_price_scrip=listing.ask_scrip,
            seller_user_id=listing.seller_user_id,
        )
    await session.commit()
    await session.refresh(listing)
    logger.info(
        "mailbox listing %s bought by user=%s seller=%s price=%s",
        listing.id,
        buyer_user_id,
        listing.seller_user_id,
        listing.ask_scrip,
    )
    return listing


# ---------------------------------------------------------------------------
# Bid operations
# ---------------------------------------------------------------------------


async def create_bid(
    session: AsyncSession,
    *,
    bidder_user_id: int,
    max_scrip: Decimal,
    domain: Optional[str] = None,
) -> MailboxBid:
    """Place an open bid. Escrows ``max_scrip`` from the bidder."""
    authorize = _get_authorize()
    await authorize(session, PermissionCode.MailboxBidCreate)

    if Decimal(max_scrip) <= 0:
        raise TXWTFError(ErrorCode.GenericError, "max_scrip must be > 0")

    bal = await get_scrip_balance(session, bidder_user_id)
    if bal < max_scrip:
        raise TXWTFError(
            ErrorCode.GenericError,
            f"Insufficient scrip to escrow: need {max_scrip}, have {bal}",
        )

    bid = MailboxBid(
        bidder_user_id=bidder_user_id,
        domain=domain,
        max_scrip=_q(max_scrip),
        escrowed_scrip=_q(max_scrip),
        status=MailboxBidStatus.OPEN,
    )
    session.add(bid)
    await session.commit()
    await session.refresh(bid)

    # Move bidder scrip into reserve as escrow.
    await debit_user_to_reserve(
        session,
        bidder_user_id,
        _q(max_scrip),
        reason="mailbox-bid-escrow",
        related_id=bid.id,
    )

    await notify_mailbox_bid_placed(
        session,
        bidder_user_id=bidder_user_id,
        bid_id=bid.id,
        max_scrip=bid.max_scrip,
        domain=domain,
    )
    await session.commit()

    await _try_match_bid(session, bid)
    await session.refresh(bid)
    return bid


async def cancel_bid(
    session: AsyncSession,
    *,
    bid_id: int,
    user_id: int,
) -> MailboxBid:
    authorize = _get_authorize()
    await authorize(session, PermissionCode.MailboxBidCancel)

    bid = await session.get(MailboxBid, bid_id)
    if bid is None:
        raise TXWTFError(ErrorCode.GenericError, "Bid not found")
    if bid.bidder_user_id != user_id:
        raise TXWTFError(ErrorCode.AccessDenied, "Cannot cancel another user's bid")
    if bid.status != MailboxBidStatus.OPEN:
        raise TXWTFError(
            ErrorCode.GenericError,
            f"Bid already {bid.status.value}",
        )

    # Refund escrow.
    refund = bid.escrowed_scrip
    if bid.escrowed_scrip > 0:
        await credit_user_from_reserve(
            session,
            user_id,
            bid.escrowed_scrip,
            reason="mailbox-bid-cancel-refund",
            related_id=bid.id,
        )
    bid.escrowed_scrip = Decimal("0")
    bid.status = MailboxBidStatus.CANCELLED
    bid.cancelled_time = _now()
    session.add(bid)
    await notify_mailbox_bid_cancelled(
        session,
        bidder_user_id=user_id,
        bid_id=bid.id,
        refund_scrip=refund,
    )
    await session.commit()
    await session.refresh(bid)
    return bid


# ---------------------------------------------------------------------------
# Browse helpers
# ---------------------------------------------------------------------------


async def list_open_listings(
    session: AsyncSession,
    *,
    domain: Optional[str] = None,
    limit: int = 100,
) -> List[MailboxListing]:
    authorize = _get_authorize()
    await authorize(session, PermissionCode.MailboxListingList)

    stmt = select(MailboxListing).where(
        MailboxListing.status == MailboxListingStatus.OPEN
    )
    if domain is not None:
        stmt = stmt.where(MailboxListing.domain == domain)
    stmt = stmt.order_by(MailboxListing.ask_scrip.asc()).limit(limit)
    rows = (await session.execute(stmt)).scalars().all()
    return list(rows)


async def list_open_bids(
    session: AsyncSession,
    *,
    domain: Optional[str] = None,
    limit: int = 100,
) -> List[MailboxBid]:
    authorize = _get_authorize()
    await authorize(session, PermissionCode.MailboxBidList)

    stmt = select(MailboxBid).where(MailboxBid.status == MailboxBidStatus.OPEN)
    if domain is not None:
        # Match either a same-domain bid or an any-domain bid.
        from sqlalchemy import or_

        stmt = stmt.where(or_(MailboxBid.domain == domain, MailboxBid.domain.is_(None)))
    stmt = stmt.order_by(MailboxBid.max_scrip.desc()).limit(limit)
    rows = (await session.execute(stmt)).scalars().all()
    return list(rows)


async def domain_demand(
    session: AsyncSession,
) -> Dict[str, int]:
    """Return a {domain: open_bid_count} map. ``None``-domain bids are
    aggregated under the key ``"*"``."""
    authorize = _get_authorize()
    await authorize(session, PermissionCode.MailboxBidList)

    rows = (
        (
            await session.execute(
                select(MailboxBid).where(MailboxBid.status == MailboxBidStatus.OPEN)
            )
        )
        .scalars()
        .all()
    )
    counts: Dict[str, int] = {}
    for b in rows:
        key = b.domain or "*"
        counts[key] = counts.get(key, 0) + 1
    return counts


# ---------------------------------------------------------------------------
# Matching engine
# ---------------------------------------------------------------------------


async def _try_match_listing(session: AsyncSession, listing: MailboxListing) -> bool:
    """Attempt to fill ``listing`` against the highest-priced compatible
    open bid. Returns True if filled."""
    if listing.status != MailboxListingStatus.OPEN:
        return False

    from sqlalchemy import or_

    stmt = (
        select(MailboxBid)
        .where(
            MailboxBid.status == MailboxBidStatus.OPEN,
            MailboxBid.bidder_user_id != listing.seller_user_id,
            MailboxBid.max_scrip >= listing.ask_scrip,
            or_(
                MailboxBid.domain == listing.domain,
                MailboxBid.domain.is_(None),
            ),
        )
        .order_by(MailboxBid.max_scrip.desc(), MailboxBid.created_time.asc())
        .limit(1)
    )
    bid = (await session.execute(stmt)).scalars().first()
    if bid is None:
        return False
    await _execute_fill(session, listing, bid)
    return True


async def _try_match_bid(session: AsyncSession, bid: MailboxBid) -> bool:
    """Attempt to fill ``bid`` against the lowest-asking compatible
    open listing."""
    if bid.status != MailboxBidStatus.OPEN:
        return False

    stmt = select(MailboxListing).where(
        MailboxListing.status == MailboxListingStatus.OPEN,
        MailboxListing.seller_user_id != bid.bidder_user_id,
        MailboxListing.ask_scrip <= bid.max_scrip,
    )
    if bid.domain is not None:
        stmt = stmt.where(MailboxListing.domain == bid.domain)
    stmt = stmt.order_by(
        MailboxListing.ask_scrip.asc(), MailboxListing.created_time.asc()
    ).limit(1)
    listing = (await session.execute(stmt)).scalars().first()
    if listing is None:
        return False
    await _execute_fill(session, listing, bid)
    return True


async def _execute_fill(
    session: AsyncSession,
    listing: MailboxListing,
    bid: MailboxBid,
) -> None:
    """Match price = listing ASK. Bidder's escrow holds ``max_scrip``;
    pay seller the ASK and refund the difference back to the bidder."""
    if listing.status != MailboxListingStatus.OPEN:
        return
    if bid.status != MailboxBidStatus.OPEN:
        return

    fill_price = listing.ask_scrip
    refund = _q(bid.escrowed_scrip - fill_price)

    # Pay seller from reserve (where the bid's escrow was held).
    await credit_user_from_reserve(
        session,
        listing.seller_user_id,
        fill_price,
        reason="mailbox-listing-match-sell",
        related_id=listing.id,
    )
    if refund > 0:
        await credit_user_from_reserve(
            session,
            bid.bidder_user_id,
            refund,
            reason="mailbox-bid-overbid-refund",
            related_id=bid.id,
        )

    await _transfer_mailbox_ownership(
        session, listing.email_address_id, bid.bidder_user_id
    )
    await _cancel_seller_contracts(
        session, listing.email_address_id, listing.seller_user_id
    )

    now = _now()
    listing.status = MailboxListingStatus.FILLED
    listing.buyer_user_id = bid.bidder_user_id
    listing.fill_price_scrip = fill_price
    listing.matched_bid_id = bid.id
    listing.filled_time = now
    bid.status = MailboxBidStatus.FILLED
    bid.matched_listing_id = listing.id
    bid.fill_price_scrip = fill_price
    bid.escrowed_scrip = Decimal("0")
    bid.filled_time = now
    session.add(listing)
    session.add(bid)
    addr_obj = await session.get(EmailAddress, listing.email_address_id)
    if addr_obj is not None:
        await notify_mailbox_sold(
            session,
            seller_user_id=listing.seller_user_id,
            addr=addr_obj,
            listing_id=listing.id,
            fill_price_scrip=fill_price,
            buyer_user_id=bid.bidder_user_id,
        )
        await notify_mailbox_purchased(
            session,
            buyer_user_id=bid.bidder_user_id,
            addr=addr_obj,
            listing_id=listing.id,
            fill_price_scrip=fill_price,
            seller_user_id=listing.seller_user_id,
            refund_scrip=refund,
        )
    await session.commit()

    logger.info(
        "mailbox match listing=%s bid=%s seller=%s buyer=%s price=%s " "refund=%s",
        listing.id,
        bid.id,
        listing.seller_user_id,
        bid.bidder_user_id,
        fill_price,
        refund,
    )


# ---------------------------------------------------------------------------
# Side-effects on fill
# ---------------------------------------------------------------------------


async def _transfer_mailbox_ownership(
    session: AsyncSession, email_address_id: int, new_owner_user_id: int
) -> None:
    addr = await session.get(EmailAddress, email_address_id)
    if addr is None:
        raise TXWTFError(ErrorCode.GenericError, "Mailbox vanished mid-fill")
    addr.owner_user_id = new_owner_user_id
    addr.owner_type = "user"
    session.add(addr)
    # Cascade ownership of all aliases linked to this mailbox via
    # ``parent_address_id``. Aliases without a parent link (typically
    # admin-created system aliases) are left untouched.
    alias_rows = (
        (
            await session.execute(
                select(EmailAddress).where(
                    EmailAddress.parent_address_id == email_address_id
                )
            )
        )
        .scalars()
        .all()
    )
    for alias in alias_rows:
        alias.owner_user_id = new_owner_user_id
        alias.owner_type = "user"
        session.add(alias)


async def _cancel_seller_contracts(
    session: AsyncSession,
    email_address_id: int,
    seller_user_id: int,
) -> None:
    """When ownership transfers, cancel any of the seller's quota
    contracts that were paying for this mailbox."""
    rows = (
        (
            await session.execute(
                select(QuotaContract).where(
                    QuotaContract.email_address_id == email_address_id,
                    QuotaContract.user_id == seller_user_id,
                    QuotaContract.status != ContractStatus.CANCELLED,
                )
            )
        )
        .scalars()
        .all()
    )
    now = _now()
    for c in rows:
        c.status = ContractStatus.CANCELLED
        c.cancelled_time = now
        session.add(c)
