"""
Account monetization & revenue sharing API (POST_TYPES feature 16).

Two surfaces, mounted with no prefix:

- ``/admin/monetization/...`` — admin controls (require ``MonetizationAdmin``):
  toggle account monetization, list accounts, view payouts/analytics/events,
  set the new-account default, and trigger a payout cycle on demand.
- ``/social/monetization/...`` — self-service (require
  ``SocialMonetizationReadAsUser``): the current user's monetization status,
  engagement-score breakdown and payout history.
"""

import logging
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session
from txwtf.core.monetization import (
    compute_engagement_score,
    get_engagement_breakdown,
    get_monetization_analytics,
    get_monetization_events,
    get_monetized_accounts,
    get_payout_history,
    get_user_payouts,
    run_payout_cycle,
    set_user_monetization,
)
from txwtf.core.scrip import (
    get_monetization_settings,
    update_monetization_settings,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Request/response models
# ---------------------------------------------------------------------------


class MonetizationToggleRequest(BaseModel):
    is_monetized: bool
    reason: Optional[str] = Field(default=None, max_length=256)


class MonetizationAccountOut(BaseModel):
    user_id: int
    username: str
    name: Optional[str] = None
    is_monetized: bool
    engagement_score: str
    monetized_at: Optional[str] = None
    demonetized_at: Optional[str] = None


class MonetizationAccountsResponse(BaseModel):
    accounts: List[MonetizationAccountOut]


class PayoutOut(BaseModel):
    id: Optional[int] = None
    user_id: int
    amount: str
    engagement_score: str
    window_revenue: str
    pool_total: str
    share_percent: str
    cycle_start: Optional[str] = None
    cycle_end: Optional[str] = None
    created_at: Optional[str] = None


class PayoutHistoryResponse(BaseModel):
    payouts: List[PayoutOut]


class MonetizationEventOut(BaseModel):
    id: Optional[int] = None
    user_id: int
    action: str
    set_by_user_id: int
    reason: Optional[str] = None
    created_at: Optional[str] = None


class MonetizationEventsResponse(BaseModel):
    events: List[MonetizationEventOut]


class DefaultMonetizedRequest(BaseModel):
    default_monetized: bool


class TriggerPayoutRequest(BaseModel):
    cycle_hours: Optional[int] = Field(default=None, ge=1, le=8760)


class MonetizationStatusResponse(BaseModel):
    user_id: int
    is_monetized: bool
    engagement_score: str
    revenue_share_percent: Optional[str] = None
    show_share_percent: bool
    breakdown: Dict[str, Any]
    recent_payouts: List[PayoutOut]


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


def get_monetization_router(
    engine: AsyncEngine,
    jwt_secret: Optional[str] = None,
    jwt_algorithm: Optional[str] = None,
) -> APIRouter:
    """Monetization router. Mount with no prefix (paths are absolute)."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(
        tags=["monetization"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
        },
    )

    # ------------------------------------------------------------------
    # Admin surface
    # ------------------------------------------------------------------

    @router.put(
        "/admin/users/{user_id}/monetization",
        response_model=MonetizationAccountOut,
    )
    async def set_monetization(
        request: Request,
        user_id: int,
        body: MonetizationToggleRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> MonetizationAccountOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MonetizationAdmin],
            ) as session:
                try:
                    user = await set_user_monetization(
                        session,
                        user_id=user_id,
                        is_monetized=body.is_monetized,
                        set_by_user_id=token_payload["user_id"],
                        reason=body.reason,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=404, detail=str(exc))
                await session.commit()
                return MonetizationAccountOut(
                    user_id=user.id,
                    username=user.username,
                    name=user.name,
                    is_monetized=bool(user.is_monetized),
                    engagement_score=str(user.engagement_score or 0),
                    monetized_at=(
                        user.monetized_at.isoformat() if user.monetized_at else None
                    ),
                    demonetized_at=(
                        user.demonetized_at.isoformat() if user.demonetized_at else None
                    ),
                )

    @router.get(
        "/admin/monetization/accounts",
        response_model=MonetizationAccountsResponse,
    )
    async def list_monetization_accounts(
        request: Request,
        status: str = "monetized",
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> MonetizationAccountsResponse:
        if status not in ("monetized", "unmonetized", "all"):
            raise HTTPException(
                status_code=400,
                detail="status must be one of: monetized, unmonetized, all",
            )
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MonetizationAdmin],
            ) as session:
                rows = await get_monetized_accounts(session, status=status)
                return MonetizationAccountsResponse(
                    accounts=[MonetizationAccountOut(**r) for r in rows]
                )

    @router.get(
        "/admin/monetization/payouts",
        response_model=PayoutHistoryResponse,
    )
    async def list_payouts(
        request: Request,
        hours: int = 720,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> PayoutHistoryResponse:
        if hours < 1 or hours > 8760:
            raise HTTPException(
                status_code=400, detail="hours must be between 1 and 8760"
            )
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MonetizationAdmin],
            ) as session:
                rows = await get_payout_history(session, hours=hours)
                return PayoutHistoryResponse(payouts=[PayoutOut(**r) for r in rows])

    @router.get("/admin/monetization/analytics")
    async def monetization_analytics(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MonetizationAdmin],
            ) as session:
                return await get_monetization_analytics(session)

    @router.get(
        "/admin/monetization/events",
        response_model=MonetizationEventsResponse,
    )
    async def list_monetization_events(
        request: Request,
        limit: int = 100,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> MonetizationEventsResponse:
        limit = max(1, min(limit, 500))
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MonetizationAdmin],
            ) as session:
                rows = await get_monetization_events(session, limit=limit)
                return MonetizationEventsResponse(
                    events=[MonetizationEventOut(**r) for r in rows]
                )

    @router.put("/admin/settings/monetization/default")
    async def set_default_monetized(
        request: Request,
        body: DefaultMonetizedRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MonetizationAdmin],
            ) as session:
                try:
                    settings = await update_monetization_settings(
                        session, {"default_monetized": body.default_monetized}
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                await session.commit()
                return {"default_monetized": settings.get("default_monetized")}

    @router.post("/admin/monetization/payout/trigger")
    async def trigger_payout(
        request: Request,
        body: Optional[TriggerPayoutRequest] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        cycle_hours = body.cycle_hours if body else None
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.MonetizationAdmin],
            ) as session:
                summary = await run_payout_cycle(
                    session,
                    cycle_hours=cycle_hours,
                    triggered_by=token_payload["user_id"],
                )
                await session.commit()
                return summary

    # ------------------------------------------------------------------
    # Self-service surface
    # ------------------------------------------------------------------

    @router.get(
        "/social/monetization/me",
        response_model=MonetizationStatusResponse,
    )
    async def my_monetization_status(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> MonetizationStatusResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.SocialMonetizationReadAsUser],
            ) as session:
                uid = token_payload["user_id"]
                settings = await get_monetization_settings(session)
                from txwtf.core.model import User

                user = await session.get(User, uid)
                score, breakdown = await compute_engagement_score(
                    session, uid, settings=settings
                )
                show_share = (
                    str(settings.get("show_share_percent", "true")).lower() == "true"
                )
                payouts = await get_user_payouts(session, uid, limit=20)
                return MonetizationStatusResponse(
                    user_id=uid,
                    is_monetized=bool(user.is_monetized) if user else False,
                    engagement_score=str(score),
                    revenue_share_percent=(
                        settings.get("revenue_share_percent") if show_share else None
                    ),
                    show_share_percent=show_share,
                    breakdown=breakdown,
                    recent_payouts=[PayoutOut(**p) for p in payouts],
                )

    @router.get("/social/monetization/me/score")
    async def my_engagement_breakdown(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.SocialMonetizationReadAsUser],
            ) as session:
                return await get_engagement_breakdown(session, token_payload["user_id"])

    return router
