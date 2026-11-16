"""
Admin Billing API — SKU CRUD, scrip pricing control, refunds with
claw-back, force-cancel/resume contracts, run-now charges.

Mounted at ``/admin/billing``.  Required permission: ``BillingAdmin``.
"""

import logging
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import get_setting, set_setting
from txwtf.core.billing import (
    BillingError,
    cancel_contract,
    get_order,
    get_sku,
    list_contracts,
    list_skus,
    refund_order,
    resume_contract,
    upsert_sku,
)
from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session
from txwtf.core.model import (
    BillingPayment,
    OrderStatus,
    QuotaContract,
    SKUKind,
)
from txwtf.core.scrip import (
    DEFAULT_CENTS_PER_SCRIP,
    DEFAULT_GRACE_DAYS,
    _charge_one_contract,
    _midnight_utc,
    ensure_scrip_currency,
    get_monetization_settings,
    get_scrip_reserve_balance,
    get_treasury_balance,
    get_treasury_revenue_breakdown,
    run_quota_contract_charges,
    scrip_to_usd_cents,
    update_monetization_settings,
)
from txwtf.core.square import (
    SquareClient,
    SquareConfig,
    SquareError,
    get_square_config_from_settings,
    save_square_config_to_settings,
)
from sqlmodel import select

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Pydantic request/response models
# ---------------------------------------------------------------------------


class SKUUpsertRequest(BaseModel):
    code: str
    kind: str
    name: str
    description: Optional[str] = None
    price_cents: Optional[int] = None
    currency: str = "USD"
    daily_scrip_cost: Optional[str] = None
    scrip_amount: Optional[str] = None
    config: Optional[Dict[str, Any]] = None
    enabled: bool = True


class SKUOut(BaseModel):
    id: int
    code: str
    kind: str
    name: str
    description: Optional[str] = None
    price_cents: Optional[int] = None
    currency: str
    daily_scrip_cost: Optional[str] = None
    scrip_amount: Optional[str] = None
    enabled: bool
    square_catalog_object_id: Optional[str] = None
    square_variation_id: Optional[str] = None
    square_synced_time: Optional[datetime] = None


class SKUListResponse(BaseModel):
    skus: List[SKUOut]


class SquareImportRequest(BaseModel):
    create_missing: bool = False


class SquareImportResponse(BaseModel):
    examined: int
    linked: int
    created: int
    skipped: int


class AttachmentUsageRow(BaseModel):
    user_id: int
    username: Optional[str] = None
    used_bytes: int
    used_gb: str
    contract_id: Optional[int] = None
    contract_status: Optional[str] = None
    sku_code: Optional[str] = None
    daily_scrip_cost_base: Optional[str] = None
    projected_daily_scrip: Optional[str] = None


class AttachmentUsageListResponse(BaseModel):
    rows: List[AttachmentUsageRow]
    total_users: int
    total_bytes: int


class ScripRateResponse(BaseModel):
    cents_per_scrip: int
    grace_days: int


class ScripReserveResponse(BaseModel):
    balance: str
    cents_equivalent: int


class ScripRateUpdateRequest(BaseModel):
    cents_per_scrip: Optional[int] = Field(default=None, ge=1)
    grace_days: Optional[int] = Field(default=None, ge=0)


class TreasuryBalanceResponse(BaseModel):
    balance: str
    cents_equivalent: int


class TreasuryRevenueResponse(BaseModel):
    hours: int
    tip_fees: str
    unlock_fees: str
    dm_unlock_fees: str
    promotions: str
    total: str


class MonetizationSettingsResponse(BaseModel):
    settings: Dict[str, str]


class MonetizationSettingsUpdateRequest(BaseModel):
    platform_tip_fee_percent: Optional[str] = None
    platform_unlock_fee_percent: Optional[str] = None
    platform_dm_unlock_fee_percent: Optional[str] = None
    revenue_share_percent: Optional[str] = None
    revenue_share_interval_hours: Optional[int] = None
    default_monetized: Optional[bool] = None
    payout_min_score: Optional[str] = None
    payout_tiers: Optional[Any] = None


class RefundRequest(BaseModel):
    order_id: int
    amount_cents: int = Field(..., ge=1)
    reason: Optional[str] = None
    claw_back_scrip: bool = True


class RefundResponse(BaseModel):
    order_id: int
    square_refund_id: str
    amount_cents: int
    scrip_clawed_back: str


class ContractAdminOut(BaseModel):
    id: int
    user_id: int
    sku_code: str
    daily_scrip_cost: str
    status: str
    last_charged_date: Optional[datetime] = None
    lapsed_since: Optional[datetime] = None


class ContractListResponse(BaseModel):
    contracts: List[ContractAdminOut]


class ChargeNowResponse(BaseModel):
    examined: int
    charged: int
    skipped: int
    lapsed: int
    suspended: int
    errors: int


class SquareConfigOut(BaseModel):
    application_id: str
    location_id: str
    environment: str
    configured: bool
    has_access_token: bool
    has_webhook_signature_key: bool


class SquareConfigUpdateRequest(BaseModel):
    application_id: Optional[str] = None
    access_token: Optional[str] = None
    location_id: Optional[str] = None
    webhook_signature_key: Optional[str] = None
    environment: Optional[str] = None


class SquareLocationsResponse(BaseModel):
    locations: List[Dict[str, Any]]


class SquareHealthResponse(BaseModel):
    configured: bool
    success: bool
    error: Optional[str] = None
    application_id: Optional[str] = None


# ---------------------------------------------------------------------------
# Marshalling helpers
# ---------------------------------------------------------------------------


_BYTES_PER_GB_ADMIN = Decimal(1024 * 1024 * 1024)


def _bytes_to_gb_str(b: int) -> str:
    return str((Decimal(int(b)) / _BYTES_PER_GB_ADMIN).quantize(Decimal("0.0001")))


def _sku_to_out(sku) -> SKUOut:
    return SKUOut(
        id=sku.id,
        code=sku.code,
        kind=sku.kind.value if hasattr(sku.kind, "value") else str(sku.kind),
        name=sku.name,
        description=sku.description,
        price_cents=sku.price_cents,
        currency=sku.currency,
        daily_scrip_cost=(
            str(sku.daily_scrip_cost) if sku.daily_scrip_cost is not None else None
        ),
        scrip_amount=str(sku.scrip_amount) if sku.scrip_amount is not None else None,
        enabled=sku.enabled,
        square_catalog_object_id=getattr(sku, "square_catalog_object_id", None),
        square_variation_id=getattr(sku, "square_variation_id", None),
        square_synced_time=getattr(sku, "square_synced_time", None),
    )


def _contract_to_out(c) -> ContractAdminOut:
    return ContractAdminOut(
        id=c.id,
        user_id=c.user_id,
        sku_code=c.sku_code,
        daily_scrip_cost=str(c.daily_scrip_cost),
        status=c.status.value if hasattr(c.status, "value") else str(c.status),
        last_charged_date=c.last_charged_date,
        lapsed_since=c.lapsed_since,
    )


def _bad(exc: BillingError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


def get_admin_billing_router(
    engine: AsyncEngine,
    jwt_secret: Optional[str] = None,
    jwt_algorithm: Optional[str] = None,
) -> APIRouter:
    """Admin billing router.  Mount at ``/admin/billing``."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(
        tags=["admin-billing"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
        },
    )

    # ------------------------------------------------------------------
    # SKU CRUD
    # ------------------------------------------------------------------

    @router.get("/skus", response_model=SKUListResponse)
    async def list_skus_endpoint(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> SKUListResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                rows = await list_skus(session, enabled_only=False)
                return SKUListResponse(skus=[_sku_to_out(s) for s in rows])

    @router.put("/skus/{code}", response_model=SKUOut)
    async def upsert_sku_endpoint(
        request: Request,
        code: str,
        body: SKUUpsertRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> SKUOut:
        if body.code != code:
            raise HTTPException(status_code=400, detail="path code != body code")
        try:
            kind_enum = SKUKind(body.kind)
        except ValueError:
            raise HTTPException(
                status_code=400, detail=f"unknown SKU kind: {body.kind}"
            )

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                try:
                    sku = await upsert_sku(
                        session,
                        code=body.code,
                        kind=kind_enum,
                        name=body.name,
                        description=body.description,
                        price_cents=body.price_cents,
                        currency=body.currency,
                        daily_scrip_cost=(
                            Decimal(body.daily_scrip_cost)
                            if body.daily_scrip_cost
                            else None
                        ),
                        scrip_amount=(
                            Decimal(body.scrip_amount) if body.scrip_amount else None
                        ),
                        config=body.config,
                        enabled=body.enabled,
                    )
                except BillingError as exc:
                    raise _bad(exc)
                await session.commit()
                return _sku_to_out(sku)

    @router.delete("/skus/{code}", status_code=204)
    async def disable_sku_endpoint(
        request: Request,
        code: str,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> None:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                try:
                    sku = await get_sku(session, code)
                except BillingError as exc:
                    raise HTTPException(status_code=404, detail=str(exc))
                sku.enabled = False
                session.add(sku)
                await session.commit()

    # ------------------------------------------------------------------
    # Scrip pricing
    # ------------------------------------------------------------------

    @router.get("/scrip-rate", response_model=ScripRateResponse)
    async def get_scrip_rate(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ScripRateResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                cents = int(
                    await get_setting(
                        session,
                        "scrip",
                        "cents_per_scrip",
                        default=str(DEFAULT_CENTS_PER_SCRIP),
                    )
                    or DEFAULT_CENTS_PER_SCRIP
                )
                grace = int(
                    await get_setting(
                        session,
                        "scrip",
                        "grace_days",
                        default=str(DEFAULT_GRACE_DAYS),
                    )
                    or DEFAULT_GRACE_DAYS
                )
                return ScripRateResponse(cents_per_scrip=cents, grace_days=grace)

    @router.put("/scrip-rate", response_model=ScripRateResponse)
    async def set_scrip_rate(
        request: Request,
        body: ScripRateUpdateRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ScripRateResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                if body.cents_per_scrip is not None:
                    await set_setting(
                        session,
                        "scrip",
                        "cents_per_scrip",
                        str(int(body.cents_per_scrip)),
                    )
                if body.grace_days is not None:
                    await set_setting(
                        session,
                        "scrip",
                        "grace_days",
                        str(int(body.grace_days)),
                    )
                await session.commit()
                cents = int(
                    await get_setting(
                        session,
                        "scrip",
                        "cents_per_scrip",
                        default=str(DEFAULT_CENTS_PER_SCRIP),
                    )
                    or DEFAULT_CENTS_PER_SCRIP
                )
                grace = int(
                    await get_setting(
                        session,
                        "scrip",
                        "grace_days",
                        default=str(DEFAULT_GRACE_DAYS),
                    )
                    or DEFAULT_GRACE_DAYS
                )
                return ScripRateResponse(cents_per_scrip=cents, grace_days=grace)

    # ------------------------------------------------------------------
    # Scrip reserve (admin-controlled __scrip_reserve__ account)
    # ------------------------------------------------------------------

    @router.get("/scrip-reserve", response_model=ScripReserveResponse)
    async def get_scrip_reserve(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ScripReserveResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                bal = await get_scrip_reserve_balance(session)
                cents = await scrip_to_usd_cents(session, bal)
                return ScripReserveResponse(
                    balance=str(bal),
                    cents_equivalent=int(cents),
                )

    # ------------------------------------------------------------------
    # Platform treasury & monetization/fee settings (POST_TYPES feature 15)
    # ------------------------------------------------------------------

    @router.get("/treasury/balance", response_model=TreasuryBalanceResponse)
    async def get_treasury_balance_endpoint(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> TreasuryBalanceResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                bal = await get_treasury_balance(session)
                cents = await scrip_to_usd_cents(session, bal)
                return TreasuryBalanceResponse(
                    balance=str(bal),
                    cents_equivalent=int(cents),
                )

    @router.get("/treasury/revenue", response_model=TreasuryRevenueResponse)
    async def get_treasury_revenue_endpoint(
        request: Request,
        hours: int = 720,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> TreasuryRevenueResponse:
        if hours < 1 or hours > 8760:
            raise HTTPException(
                status_code=400, detail="hours must be between 1 and 8760"
            )
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                data = await get_treasury_revenue_breakdown(session, hours=hours)
                return TreasuryRevenueResponse(**data)

    @router.get("/treasury/settings", response_model=MonetizationSettingsResponse)
    async def get_monetization_settings_endpoint(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> MonetizationSettingsResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                settings = await get_monetization_settings(session)
                return MonetizationSettingsResponse(settings=settings)

    @router.put("/treasury/settings", response_model=MonetizationSettingsResponse)
    async def update_monetization_settings_endpoint(
        request: Request,
        body: MonetizationSettingsUpdateRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> MonetizationSettingsResponse:
        updates = {
            k: v
            for k, v in body.model_dump(exclude_unset=True).items()
            if v is not None
        }
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                try:
                    settings = await update_monetization_settings(session, updates)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                await session.commit()
                return MonetizationSettingsResponse(settings=settings)

    # ------------------------------------------------------------------
    # Refunds (with optional scrip claw-back)
    # ------------------------------------------------------------------

    @router.post("/refund", response_model=RefundResponse)
    async def refund_order_endpoint(
        request: Request,
        body: RefundRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RefundResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                try:
                    order = await get_order(session, body.order_id)
                except BillingError as exc:
                    raise HTTPException(status_code=404, detail=str(exc))
                payment = (
                    await session.exec(
                        select(BillingPayment).where(
                            BillingPayment.order_id == order.id
                        )
                    )
                ).first()
                if payment is None:
                    raise HTTPException(
                        status_code=400, detail="order has no payment to refund"
                    )

                cfg = await get_square_config_from_settings(session)
                if not cfg.configured:
                    raise HTTPException(
                        status_code=503, detail="Square is not configured"
                    )

                refund_idem = f"refund-{order.id}-{payment.id}-{body.amount_cents}"
                try:
                    async with SquareClient(cfg) as sq:
                        sq_resp = await sq.refund_payment(
                            payment_id=payment.square_payment_id,
                            amount_cents=body.amount_cents,
                            currency=payment.currency,
                            idempotency_key=refund_idem,
                            reason=body.reason,
                        )
                except SquareError as exc:
                    raise HTTPException(status_code=502, detail=str(exc))

                refund_obj = sq_resp.get("refund") or {}
                square_refund_id = refund_obj.get("id")
                if not square_refund_id:
                    raise HTTPException(
                        status_code=502, detail="Square response missing refund.id"
                    )

                try:
                    refund = await refund_order(
                        session,
                        order.id,
                        payment_id=payment.id,
                        square_refund_id=square_refund_id,
                        amount_cents=body.amount_cents,
                        reason=body.reason,
                        status=str(refund_obj.get("status", "PENDING")),
                        raw_json=refund_obj,
                        claw_back_scrip=body.claw_back_scrip,
                    )
                except BillingError as exc:
                    raise _bad(exc)
                await session.commit()
                return RefundResponse(
                    order_id=order.id,
                    square_refund_id=square_refund_id,
                    amount_cents=body.amount_cents,
                    scrip_clawed_back=str(refund.scrip_clawed_back),
                )

    # ------------------------------------------------------------------
    # Contracts (admin override)
    # ------------------------------------------------------------------

    @router.get("/contracts", response_model=ContractListResponse)
    async def list_contracts_endpoint(
        request: Request,
        user_id: Optional[int] = None,
        status: Optional[str] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ContractListResponse:
        from txwtf.core.model import ContractStatus

        st_enum: Optional[ContractStatus] = None
        if status:
            try:
                st_enum = ContractStatus(status)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"unknown status: {status}")
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                rows = await list_contracts(session, user_id=user_id, status=st_enum)
                return ContractListResponse(
                    contracts=[_contract_to_out(c) for c in rows]
                )

    @router.post("/contracts/{contract_id}/cancel", response_model=ContractAdminOut)
    async def admin_cancel_contract(
        request: Request,
        contract_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ContractAdminOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                try:
                    contract = await cancel_contract(session, contract_id)
                except BillingError as exc:
                    raise _bad(exc)
                await session.commit()
                return _contract_to_out(contract)

    @router.post("/contracts/{contract_id}/resume", response_model=ContractAdminOut)
    async def admin_resume_contract(
        request: Request,
        contract_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ContractAdminOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                try:
                    contract = await resume_contract(session, contract_id)
                except BillingError as exc:
                    raise _bad(exc)
                await session.commit()
                return _contract_to_out(contract)

    @router.post("/contracts/{contract_id}/charge-now", response_model=ContractAdminOut)
    async def admin_charge_contract_now(
        request: Request,
        contract_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ContractAdminOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                contract = await session.get(QuotaContract, contract_id)
                if contract is None:
                    raise HTTPException(status_code=404, detail="contract not found")
                await ensure_scrip_currency(session)
                await _charge_one_contract(session, contract, _midnight_utc())
                await session.commit()
                return _contract_to_out(contract)

    @router.post("/contracts/charge-all", response_model=ChargeNowResponse)
    async def admin_run_daily_charges(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ChargeNowResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                summary = await run_quota_contract_charges(session)
                return ChargeNowResponse(**summary)

    # ------------------------------------------------------------------
    # Square config + health
    # ------------------------------------------------------------------

    @router.get("/square/config", response_model=SquareConfigOut)
    async def get_square_config_endpoint(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> SquareConfigOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                cfg = await get_square_config_from_settings(session)
                return SquareConfigOut(
                    application_id=cfg.application_id,
                    location_id=cfg.location_id,
                    environment=cfg.environment,
                    configured=cfg.configured,
                    has_access_token=bool(cfg.access_token),
                    has_webhook_signature_key=bool(cfg.webhook_signature_key),
                )

    @router.put("/square/config", response_model=SquareConfigOut)
    async def update_square_config(
        request: Request,
        body: SquareConfigUpdateRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> SquareConfigOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                cfg = await get_square_config_from_settings(session)
                if body.application_id is not None:
                    cfg.application_id = body.application_id
                if body.access_token is not None:
                    cfg.access_token = body.access_token
                if body.location_id is not None:
                    cfg.location_id = body.location_id
                if body.webhook_signature_key is not None:
                    cfg.webhook_signature_key = body.webhook_signature_key
                if body.environment is not None:
                    cfg.environment = body.environment
                await save_square_config_to_settings(session, cfg)
                await session.commit()
                return SquareConfigOut(
                    application_id=cfg.application_id,
                    location_id=cfg.location_id,
                    environment=cfg.environment,
                    configured=cfg.configured,
                    has_access_token=bool(cfg.access_token),
                    has_webhook_signature_key=bool(cfg.webhook_signature_key),
                )

    @router.get("/square/locations", response_model=SquareLocationsResponse)
    async def list_square_locations(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> SquareLocationsResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                cfg = await get_square_config_from_settings(session)
                if not cfg.access_token:
                    raise HTTPException(
                        status_code=503, detail="Square access_token not set"
                    )
                try:
                    async with SquareClient(cfg) as sq:
                        data = await sq.list_locations()
                except SquareError as exc:
                    raise HTTPException(status_code=502, detail=str(exc))
                return SquareLocationsResponse(
                    locations=list(data.get("locations") or []),
                )

    @router.get("/square/health", response_model=SquareHealthResponse)
    async def square_health(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> SquareHealthResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                cfg = await get_square_config_from_settings(session)
                if not cfg.configured:
                    return SquareHealthResponse(
                        configured=False,
                        success=False,
                        error="Square is not configured",
                    )
                try:
                    async with SquareClient(cfg) as sq:
                        await sq.list_locations()
                except SquareError as exc:
                    return SquareHealthResponse(
                        configured=True,
                        success=False,
                        error=str(exc),
                        application_id=cfg.application_id,
                    )
                return SquareHealthResponse(
                    configured=True,
                    success=True,
                    application_id=cfg.application_id,
                )

    # ------------------------------------------------------------------
    # Square catalog sync
    # ------------------------------------------------------------------

    @router.post("/skus/{code}/square/sync", response_model=SKUOut)
    async def sync_sku_to_square_endpoint(
        request: Request,
        code: str,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> SKUOut:
        """Push the local SKU at ``code`` to Square's catalog. Creates
        the catalog item the first time, updates it on subsequent calls.
        Persists ``square_catalog_object_id`` / ``square_variation_id``
        / ``square_synced_time`` on the row so future pushes are
        idempotent."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                from txwtf.core.square_catalog import sync_sku_to_square

                sku = await get_sku(session, code)
                try:
                    sku = await sync_sku_to_square(session, sku)
                except SquareError as exc:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Square sync failed: {exc}",
                    )
                except BillingError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                await session.commit()
                return _sku_to_out(sku)

    @router.post("/square/import", response_model=SquareImportResponse)
    async def import_skus_from_square_endpoint(
        request: Request,
        body: SquareImportRequest = SquareImportRequest(),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> SquareImportResponse:
        """Pull catalog items from Square and reconcile against local
        ``BillingSKU`` rows. Items whose SKU code matches a local row
        get their ``square_catalog_object_id`` /
        ``square_variation_id`` populated. Items without a match are
        skipped unless ``create_missing`` is true, in which case they
        are inserted as disabled SCRIP_PACK SKUs for an admin to
        review."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                from txwtf.core.square_catalog import (
                    import_skus_from_square,
                )

                try:
                    summary = await import_skus_from_square(
                        session,
                        create_missing=body.create_missing,
                    )
                except SquareError as exc:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Square import failed: {exc}",
                    )
                except BillingError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                await session.commit()
                return SquareImportResponse(**summary)

    # ------------------------------------------------------------------
    # Attachment storage usage report
    # ------------------------------------------------------------------

    @router.get("/attachments/usage", response_model=AttachmentUsageListResponse)
    async def admin_attachments_usage(
        request: Request,
        user_id: Optional[int] = None,
        limit: int = 50,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> AttachmentUsageListResponse:
        """Per-user attachment storage report. With no ``user_id``,
        returns the top ``limit`` users by total non-deleted UserFile
        bytes, joined with their attachment quota contract (if any) and
        the projected daily SCRIP charge under that contract. With a
        ``user_id`` query parameter, returns just that user."""
        from sqlalchemy import desc, func as sa_func
        from txwtf.core.billing import get_user_attachment_contract
        from txwtf.core.model import User, UserFile
        from txwtf.core.scrip import (
            _attachment_overage_charge,
            _contract_params,
        )

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingAdmin],
            ) as session:
                if limit <= 0 or limit > 500:
                    limit = 50

                # Aggregate UserFile bytes per user_id, excluding
                # deleted rows and the system user (id=0) whose global
                # files are not billed against any account.
                stmt = (
                    select(
                        UserFile.user_id,
                        sa_func.coalesce(sa_func.sum(UserFile.file_size), 0).label(
                            "total_bytes"
                        ),
                    )
                    .where(
                        UserFile.deleted == False,  # noqa: E712
                        UserFile.user_id != 0,
                    )
                    .group_by(UserFile.user_id)
                )
                if user_id is not None:
                    stmt = stmt.where(UserFile.user_id == user_id)
                else:
                    stmt = stmt.order_by(desc("total_bytes")).limit(limit)
                results = list((await session.exec(stmt)).all())

                rows: List[AttachmentUsageRow] = []
                grand_total_bytes = 0
                for row in results:
                    uid = row[0] if not isinstance(row, int) else row
                    used = int(row[1] or 0) if not isinstance(row, int) else 0
                    grand_total_bytes += used
                    user = await session.get(User, uid)
                    contract = await get_user_attachment_contract(session, uid)
                    if contract is not None:
                        params = _contract_params(contract)
                        included = Decimal(str(params.get("included_gb", "0")))
                        overage = Decimal(str(params.get("overage_per_gb", "0")))
                        base = Decimal(contract.daily_scrip_cost or 0)
                        projected = _attachment_overage_charge(
                            used,
                            base_daily=base,
                            included_gb=included,
                            overage_per_gb=overage,
                        )
                        rows.append(
                            AttachmentUsageRow(
                                user_id=uid,
                                username=getattr(user, "username", None),
                                used_bytes=used,
                                used_gb=_bytes_to_gb_str(used),
                                contract_id=contract.id,
                                contract_status=(
                                    contract.status.value
                                    if hasattr(contract.status, "value")
                                    else str(contract.status)
                                ),
                                sku_code=contract.sku_code,
                                daily_scrip_cost_base=str(base),
                                projected_daily_scrip=str(projected),
                            )
                        )
                    else:
                        rows.append(
                            AttachmentUsageRow(
                                user_id=uid,
                                username=getattr(user, "username", None),
                                used_bytes=used,
                                used_gb=_bytes_to_gb_str(used),
                            )
                        )
                return AttachmentUsageListResponse(
                    rows=rows,
                    total_users=len(rows),
                    total_bytes=grand_total_bytes,
                )

    return router
