"""Mailbox marketplace HTTP API.

Mounted at ``/mail`` (alongside :mod:`txwtf.api.mailbox`). Implements
the limit-order-style scrip-priced mailbox marketplace from item 2 of
the MIAB billing branch:

* Sellers post a scrip-priced ASK for one of their mailboxes.
* Buyers either buy immediately or place a BID (escrowing scrip);
  bids match openly against listings on the same domain, with any
  overbid refunded and surplus deductions performed via the bank
  reserve.
* Domain-demand reporting helps sellers price highly-requested
  domains.

Bank-reserve transfers performed by the marketplace require admin
context, so each endpoint validates user permissions in a
user-scoped session and then runs the operation through a root
session (mirroring the pattern in ``/billing/orders/{id}/pay``).
"""

from decimal import Decimal
from typing import Annotated, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session, SYSTEM_USER_ID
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
from txwtf.core.model import MailboxBid, MailboxListing

# ============================================================================
# Pydantic models
# ============================================================================


class ListingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    seller_user_id: int
    email_address_id: int
    domain: str
    ask_scrip: Decimal
    status: str
    buyer_user_id: Optional[int] = None
    fill_price_scrip: Optional[Decimal] = None
    matched_bid_id: Optional[int] = None


class ListingCreateRequest(BaseModel):
    email_address_id: int
    ask_scrip: Decimal = Field(gt=0)


class ListingListResponse(BaseModel):
    listings: List[ListingOut]


class BidOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    bidder_user_id: int
    domain: Optional[str] = None
    max_scrip: Decimal
    escrowed_scrip: Decimal
    status: str
    matched_listing_id: Optional[int] = None
    fill_price_scrip: Optional[Decimal] = None


class BidCreateRequest(BaseModel):
    max_scrip: Decimal = Field(gt=0)
    domain: Optional[str] = None


class BidListResponse(BaseModel):
    bids: List[BidOut]


class DemandResponse(BaseModel):
    demand: Dict[str, int]


# ============================================================================
# Helpers
# ============================================================================


def _listing_to_out(row: MailboxListing) -> ListingOut:
    return ListingOut(
        id=row.id,
        seller_user_id=row.seller_user_id,
        email_address_id=row.email_address_id,
        domain=row.domain,
        ask_scrip=row.ask_scrip,
        status=row.status.value if hasattr(row.status, "value") else str(row.status),
        buyer_user_id=row.buyer_user_id,
        fill_price_scrip=row.fill_price_scrip,
        matched_bid_id=row.matched_bid_id,
    )


def _bid_to_out(row: MailboxBid) -> BidOut:
    return BidOut(
        id=row.id,
        bidder_user_id=row.bidder_user_id,
        domain=row.domain,
        max_scrip=row.max_scrip,
        escrowed_scrip=row.escrowed_scrip,
        status=row.status.value if hasattr(row.status, "value") else str(row.status),
        matched_listing_id=row.matched_listing_id,
        fill_price_scrip=row.fill_price_scrip,
    )


# ============================================================================
# Router
# ============================================================================


def get_marketplace_router(
    engine: AsyncEngine,
    jwt_secret: str = None,
    jwt_algorithm: str = None,
) -> APIRouter:
    """Mount under ``/mail`` so the user-facing path is
    ``/mail/listings`` etc."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(
        tags=["mailbox-marketplace"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
            404: {"description": "Not Found"},
        },
    )
    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)

    async def _check(user_id: int, perm: PermissionCode) -> None:
        # Validate the caller has the permission in their own session;
        # the actual op will run in an admin session because it moves
        # scrip via the bank reserve.
        async with get_session(engine, user_id=user_id, required_perms=[perm]):
            pass

    # ------------------------------------------------------------------
    # Listings
    # ------------------------------------------------------------------

    @router.post("/listings", response_model=ListingOut, status_code=201)
    async def create_listing_endpoint(
        body: ListingCreateRequest,
        request: Request,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ) -> ListingOut:
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            await _check(user_id, PermissionCode.MailboxListingCreate)
            async with get_session(engine, user_id=SYSTEM_USER_ID) as admin:
                listing = await create_listing(
                    admin,
                    seller_user_id=user_id,
                    email_address_id=body.email_address_id,
                    ask_scrip=body.ask_scrip,
                )
                await admin.commit()
                return _listing_to_out(listing)

    @router.delete("/listings/{listing_id}", response_model=ListingOut)
    async def cancel_listing_endpoint(
        listing_id: int,
        request: Request,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ) -> ListingOut:
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            await _check(user_id, PermissionCode.MailboxListingCancel)
            async with get_session(engine, user_id=SYSTEM_USER_ID) as admin:
                listing = await cancel_listing(
                    admin, listing_id=listing_id, user_id=user_id
                )
                await admin.commit()
                return _listing_to_out(listing)

    @router.get("/listings", response_model=ListingListResponse)
    async def list_listings_endpoint(
        request: Request,
        domain: Optional[str] = Query(None),
        limit: int = Query(100, ge=1, le=500),
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ) -> ListingListResponse:
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MailboxListingList],
            ) as session:
                rows = await list_open_listings(session, domain=domain, limit=limit)
                return ListingListResponse(listings=[_listing_to_out(r) for r in rows])

    @router.post("/listings/{listing_id}/buy", response_model=ListingOut)
    async def buy_listing_endpoint(
        listing_id: int,
        request: Request,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ) -> ListingOut:
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            await _check(user_id, PermissionCode.MailboxListingBuy)
            async with get_session(engine, user_id=SYSTEM_USER_ID) as admin:
                listing = await buy_listing(
                    admin, listing_id=listing_id, buyer_user_id=user_id
                )
                await admin.commit()
                return _listing_to_out(listing)

    # ------------------------------------------------------------------
    # Bids
    # ------------------------------------------------------------------

    @router.post("/bids", response_model=BidOut, status_code=201)
    async def create_bid_endpoint(
        body: BidCreateRequest,
        request: Request,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ) -> BidOut:
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            await _check(user_id, PermissionCode.MailboxBidCreate)
            async with get_session(engine, user_id=SYSTEM_USER_ID) as admin:
                bid = await create_bid(
                    admin,
                    bidder_user_id=user_id,
                    max_scrip=body.max_scrip,
                    domain=body.domain,
                )
                await admin.commit()
                return _bid_to_out(bid)

    @router.delete("/bids/{bid_id}", response_model=BidOut)
    async def cancel_bid_endpoint(
        bid_id: int,
        request: Request,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ) -> BidOut:
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            await _check(user_id, PermissionCode.MailboxBidCancel)
            async with get_session(engine, user_id=SYSTEM_USER_ID) as admin:
                bid = await cancel_bid(admin, bid_id=bid_id, user_id=user_id)
                await admin.commit()
                return _bid_to_out(bid)

    @router.get("/bids", response_model=BidListResponse)
    async def list_bids_endpoint(
        request: Request,
        domain: Optional[str] = Query(None),
        limit: int = Query(100, ge=1, le=500),
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ) -> BidListResponse:
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MailboxBidList],
            ) as session:
                rows = await list_open_bids(session, domain=domain, limit=limit)
                return BidListResponse(bids=[_bid_to_out(r) for r in rows])

    @router.get("/demand", response_model=DemandResponse)
    async def demand_endpoint(
        request: Request,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ) -> DemandResponse:
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MailboxBidList],
            ) as session:
                d = await domain_demand(session)
                return DemandResponse(demand=d)

    return router
