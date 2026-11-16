"""
Billing API — user-facing endpoints for scrip balances, scrip-pack
orders, and quota-contract subscriptions.

Mounted at ``/billing``.  Admin-only operations (SKU CRUD, scrip-rate
control, refunds with claw-back, force-cancel/charge contracts) live in
:mod:`txwtf.api.admin_billing` mounted at ``/admin/billing``.

The Square webhook endpoint (``POST /webhooks/square``) is registered
on the FastAPI app directly in :mod:`txwtf.api.__init__`.
"""

import logging
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core.billing import (
    BillingError,
    cancel_contract,
    change_contract_sku,
    create_contract,
    create_order,
    credit_order,
    get_order,
    list_contracts,
    list_skus,
    mark_order_paid,
    mark_order_pending,
    resume_contract,
)
from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.model import OrderStatus, SKUKind
from txwtf.core.scrip import (
    SCRIP_SYMBOL,
    ensure_scrip_currency,
    get_scrip_balance,
    get_scrip_runway_days,
    scrip_to_usd_cents,
)
from txwtf.core.square import SquareClient, get_square_config_from_settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Response/request models
# ---------------------------------------------------------------------------


class ScripBalanceResponse(BaseModel):
    symbol: str = SCRIP_SYMBOL
    balance: str
    runway_days: Optional[int] = None
    cents_equivalent: int


class SKUOut(BaseModel):
    code: str
    kind: str
    name: str
    description: Optional[str] = None
    price_cents: Optional[int] = None
    currency: str = "USD"
    daily_scrip_cost: Optional[str] = None
    scrip_amount: Optional[str] = None


class SKUListResponse(BaseModel):
    skus: List[SKUOut]


class CreateOrderRequest(BaseModel):
    sku_code: str


class OrderOut(BaseModel):
    id: int
    user_id: int
    sku_code: str
    sku_kind: str
    price_cents: int
    currency: str
    scrip_amount: str
    status: str
    idempotency_key: str
    square_order_id: Optional[str] = None
    paid_time: Optional[datetime] = None
    credited_time: Optional[datetime] = None


class PayOrderRequest(BaseModel):
    source_id: str = Field(
        ..., description="Square nonce / source token from the Web Payments SDK"
    )
    note: Optional[str] = None


class PayOrderResponse(BaseModel):
    order: OrderOut
    square_payment_id: str


class CreateContractRequest(BaseModel):
    sku_code: str
    email_address_id: Optional[int] = None
    params: Optional[Dict[str, Any]] = None


class ChangeContractSKURequest(BaseModel):
    sku_code: str


class ContractOut(BaseModel):
    id: int
    user_id: int
    sku_code: str
    sku_kind: str
    daily_scrip_cost: str
    email_address_id: Optional[int] = None
    status: str
    started_time: Optional[datetime] = None
    last_charged_date: Optional[datetime] = None
    lapsed_since: Optional[datetime] = None
    cancelled_time: Optional[datetime] = None


class ContractListResponse(BaseModel):
    contracts: List[ContractOut]


class AttachmentUsageResponse(BaseModel):
    """Caller's current attachment storage usage and projected daily
    SCRIP charge."""

    used_bytes: int
    used_gb: str
    included_gb: str
    overage_per_gb_scrip: str
    base_daily_scrip: str
    projected_daily_scrip: str
    contract_id: Optional[int] = None
    contract_status: Optional[str] = None
    sku_code: Optional[str] = None


class AttachmentUpgradeRequest(BaseModel):
    sku_code: str


class SquarePublicConfigResponse(BaseModel):
    """Public, browser-safe Square configuration used to bootstrap the
    Web Payments SDK.  Never includes the access token or webhook
    signing key.
    """

    enabled: bool
    configured: bool
    application_id: str = ""
    location_id: str = ""
    environment: str = "sandbox"
    currency: str = "USD"


# ---------------------------------------------------------------------------
# Marshalling helpers
# ---------------------------------------------------------------------------


def _sku_to_out(sku) -> SKUOut:
    return SKUOut(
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
    )


def _order_to_out(o) -> OrderOut:
    return OrderOut(
        id=o.id,
        user_id=o.user_id,
        sku_code=o.sku_code,
        sku_kind=o.sku_kind.value if hasattr(o.sku_kind, "value") else str(o.sku_kind),
        price_cents=int(o.price_cents),
        currency=o.currency,
        scrip_amount=str(o.scrip_amount or 0),
        status=o.status.value if hasattr(o.status, "value") else str(o.status),
        idempotency_key=o.idempotency_key,
        square_order_id=o.square_order_id,
        paid_time=o.paid_time,
        credited_time=o.credited_time,
    )


def _contract_to_out(c) -> ContractOut:
    return ContractOut(
        id=c.id,
        user_id=c.user_id,
        sku_code=c.sku_code,
        sku_kind=c.sku_kind.value if hasattr(c.sku_kind, "value") else str(c.sku_kind),
        daily_scrip_cost=str(c.daily_scrip_cost),
        email_address_id=c.email_address_id,
        status=c.status.value if hasattr(c.status, "value") else str(c.status),
        started_time=c.started_time,
        last_charged_date=c.last_charged_date,
        lapsed_since=c.lapsed_since,
        cancelled_time=c.cancelled_time,
    )


def _map_billing_errors(exc: BillingError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(exc))


_BYTES_PER_GB = Decimal(1024 * 1024 * 1024)


def _bytes_to_gb_str(b: int) -> str:
    """Format bytes as GB with 4 decimal places of precision (matches
    the SCRIP ledger's DECIMAL(20,4))."""
    return str((Decimal(int(b)) / _BYTES_PER_GB).quantize(Decimal("0.0001")))


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


def get_billing_router(
    engine: AsyncEngine,
    jwt_secret: Optional[str] = None,
    jwt_algorithm: Optional[str] = None,
) -> APIRouter:
    """User-facing billing router. Mount at ``/billing``."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(
        tags=["billing"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
        },
    )

    # ------------------------------------------------------------------
    # Scrip balance
    # ------------------------------------------------------------------

    @router.get("/square/public-config", response_model=SquarePublicConfigResponse)
    async def square_public_config(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> SquarePublicConfigResponse:
        """Return the browser-safe Square config needed by the Web
        Payments SDK (application id, location id, environment).

        Returns ``configured=false`` when no credentials are present and
        ``enabled=false`` when the master kill-switch is off, so the
        frontend can hide the Top-Up UI gracefully.
        """
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
            ) as session:
                cfg = await get_square_config_from_settings(session)
                return SquarePublicConfigResponse(
                    enabled=cfg.enabled,
                    configured=cfg.credentials_present and cfg.enabled,
                    application_id=cfg.application_id,
                    location_id=cfg.location_id,
                    environment=cfg.environment,
                    currency="USD",
                )

    @router.get("/scrip/balance", response_model=ScripBalanceResponse)
    async def scrip_balance(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ScripBalanceResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingScripBalanceGet],
            ) as session:
                await ensure_scrip_currency(session)
                balance = await get_scrip_balance(session, token_payload["user_id"])
                runway = await get_scrip_runway_days(session, token_payload["user_id"])
                cents = await scrip_to_usd_cents(session, balance)
                return ScripBalanceResponse(
                    balance=str(balance),
                    runway_days=runway,
                    cents_equivalent=int(cents),
                )

    # ------------------------------------------------------------------
    # SKU listing
    # ------------------------------------------------------------------

    @router.get("/skus", response_model=SKUListResponse)
    async def list_skus_endpoint(
        request: Request,
        kind: Optional[str] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> SKUListResponse:
        kind_enum: Optional[SKUKind] = None
        if kind:
            try:
                kind_enum = SKUKind(kind)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"unknown SKU kind: {kind}")
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingSkuList],
            ) as session:
                skus = await list_skus(session, kind=kind_enum, enabled_only=True)
                return SKUListResponse(skus=[_sku_to_out(s) for s in skus])

    # ------------------------------------------------------------------
    # Orders (scrip-pack purchases)
    # ------------------------------------------------------------------

    @router.post("/orders", response_model=OrderOut, status_code=201)
    async def create_order_endpoint(
        request: Request,
        body: CreateOrderRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> OrderOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingOrderCreate],
            ) as session:
                try:
                    order = await create_order(
                        session,
                        user_id=token_payload["user_id"],
                        sku_code=body.sku_code,
                    )
                except BillingError as exc:
                    raise _map_billing_errors(exc)
                await session.commit()
                return _order_to_out(order)

    @router.post("/orders/{order_id}/pay", response_model=PayOrderResponse)
    async def pay_order_endpoint(
        request: Request,
        order_id: int,
        body: PayOrderRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> PayOrderResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingOrderPay],
            ) as session:
                try:
                    order = await get_order(session, order_id)
                except BillingError as exc:
                    raise _map_billing_errors(exc)
                if order.user_id != token_payload["user_id"]:
                    raise HTTPException(status_code=403, detail="not your order")
                if order.status not in (OrderStatus.DRAFT, OrderStatus.PENDING_PAYMENT):
                    raise HTTPException(
                        status_code=400,
                        detail=f"order is in state {order.status.value} and cannot be paid",
                    )

                cfg = await get_square_config_from_settings(session)
                if not cfg.credentials_present:
                    raise HTTPException(
                        status_code=503, detail="Square is not configured"
                    )
                if not cfg.enabled:
                    raise HTTPException(
                        status_code=503,
                        detail="Square payments are currently disabled",
                    )

                await mark_order_pending(session, order.id)
                await session.commit()

                try:
                    async with SquareClient(cfg) as sq:
                        sq_resp = await sq.create_payment(
                            source_id=body.source_id,
                            amount_cents=order.price_cents,
                            currency=order.currency,
                            idempotency_key=order.idempotency_key,
                            reference_id=str(order.id),
                            note=body.note or f"TX.WTF order #{order.id}",
                        )
                except Exception as exc:
                    logger.exception("square payment failed order_id=%s", order.id)
                    raise HTTPException(
                        status_code=502, detail=f"Square payment failed: {exc}"
                    )

                payment_obj = sq_resp.get("payment") or {}
                payment_id = payment_obj.get("id")
                if not payment_id:
                    raise HTTPException(
                        status_code=502, detail="Square response missing payment.id"
                    )
                amount_money = payment_obj.get("amount_money") or {}
                amount_cents = int(amount_money.get("amount") or order.price_cents)
                currency = amount_money.get("currency") or order.currency

                try:
                    await mark_order_paid(
                        session,
                        order.id,
                        square_payment_id=payment_id,
                        amount_cents=amount_cents,
                        currency=currency,
                        status=str(payment_obj.get("status", "COMPLETED")),
                        receipt_url=payment_obj.get("receipt_url"),
                        raw_json=payment_obj,
                    )
                    await session.commit()
                except BillingError as exc:
                    raise _map_billing_errors(exc)

            # Credit scrip in an admin session — bank.transfer between
            # __bank__ / __scrip_reserve__ requires elevated bank perms.
            async with get_session(engine, user_id=SYSTEM_USER_ID) as admin_session:
                try:
                    await credit_order(admin_session, order.id)
                except BillingError as exc:
                    raise _map_billing_errors(exc)
                await admin_session.commit()

            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                fresh = await get_order(session, order.id)
                return PayOrderResponse(
                    order=_order_to_out(fresh),
                    square_payment_id=payment_id,
                )

    # ------------------------------------------------------------------
    # Quota contracts
    # ------------------------------------------------------------------

    @router.get("/contracts", response_model=ContractListResponse)
    async def list_contracts_endpoint(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ContractListResponse:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingContractList],
            ) as session:
                rows = await list_contracts(session, user_id=token_payload["user_id"])
                return ContractListResponse(
                    contracts=[_contract_to_out(c) for c in rows]
                )

    @router.post("/contracts", response_model=ContractOut, status_code=201)
    async def create_contract_endpoint(
        request: Request,
        body: CreateContractRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ContractOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingContractCreate],
            ) as session:
                # SECURITY (item #7): a contract may only be attached to a
                # mailbox the caller actually owns. Without this check a user
                # could pass an arbitrary email_address_id and bind a billing
                # contract to someone else's mailbox.
                if body.email_address_id is not None:
                    from txwtf.core.model import EmailAddress

                    addr = await session.get(EmailAddress, body.email_address_id)
                    if addr is None:
                        raise HTTPException(status_code=404, detail="mailbox not found")
                    if addr.owner_user_id != token_payload["user_id"]:
                        raise HTTPException(status_code=403, detail="not your mailbox")
                try:
                    contract = await create_contract(
                        session,
                        user_id=token_payload["user_id"],
                        sku_code=body.sku_code,
                        email_address_id=body.email_address_id,
                        params=body.params,
                        charge_today=False,
                    )
                except BillingError as exc:
                    raise _map_billing_errors(exc)
                await session.commit()
                return _contract_to_out(contract)

    @router.post("/contracts/{contract_id}/cancel", response_model=ContractOut)
    async def cancel_contract_endpoint(
        request: Request,
        contract_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ContractOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingContractCancel],
            ) as session:
                from txwtf.core.model import QuotaContract

                contract = await session.get(QuotaContract, contract_id)
                if contract is None:
                    raise HTTPException(status_code=404, detail="contract not found")
                if contract.user_id != token_payload["user_id"]:
                    raise HTTPException(status_code=403, detail="not your contract")
                try:
                    contract = await cancel_contract(session, contract_id)
                except BillingError as exc:
                    raise _map_billing_errors(exc)
                await session.commit()
                return _contract_to_out(contract)

    @router.post("/contracts/{contract_id}/resume", response_model=ContractOut)
    async def resume_contract_endpoint(
        request: Request,
        contract_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ContractOut:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingContractResume],
            ) as session:
                from txwtf.core.model import QuotaContract

                contract = await session.get(QuotaContract, contract_id)
                if contract is None:
                    raise HTTPException(status_code=404, detail="contract not found")
                if contract.user_id != token_payload["user_id"]:
                    raise HTTPException(status_code=403, detail="not your contract")
                try:
                    contract = await resume_contract(session, contract_id)
                except BillingError as exc:
                    raise _map_billing_errors(exc)
                await session.commit()
                return _contract_to_out(contract)

    @router.post("/contracts/{contract_id}/change-sku", response_model=ContractOut)
    async def change_contract_sku_endpoint(
        request: Request,
        contract_id: int,
        body: ChangeContractSKURequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ContractOut:
        """Re-price an existing contract to a different SKU of the same
        kind.  Used to upgrade or **downgrade** quota — no further
        charges happen at the old rate."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingContractCreate],
            ) as session:
                from txwtf.core.model import QuotaContract

                contract = await session.get(QuotaContract, contract_id)
                if contract is None:
                    raise HTTPException(status_code=404, detail="contract not found")
                if contract.user_id != token_payload["user_id"]:
                    raise HTTPException(status_code=403, detail="not your contract")
                try:
                    contract = await change_contract_sku(
                        session,
                        contract_id,
                        new_sku_code=body.sku_code,
                    )
                except BillingError as exc:
                    raise _map_billing_errors(exc)
                await session.commit()
                return _contract_to_out(contract)

    # ------------------------------------------------------------------
    # Attachment storage — usage + tier upgrade
    # ------------------------------------------------------------------

    @router.get("/attachments/usage", response_model=AttachmentUsageResponse)
    async def attachments_usage(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> AttachmentUsageResponse:
        """Report the caller's current attachment storage usage and the
        projected daily SCRIP charge under their attachment quota
        contract. If they have no contract yet, ``contract_id`` is null
        and ``projected_daily_scrip`` is ``"0"`` — no overage is
        billed until enrollment."""
        from txwtf.core.billing import get_user_attachment_contract
        from txwtf.core.scrip import (
            _attachment_overage_charge,
            _contract_params,
            compute_user_attachment_usage_bytes,
        )

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingScripBalanceGet],
            ) as session:
                user_id = token_payload["user_id"]
                used = await compute_user_attachment_usage_bytes(session, user_id)
                contract = await get_user_attachment_contract(session, user_id)
                if contract is None:
                    return AttachmentUsageResponse(
                        used_bytes=used,
                        used_gb=str(_bytes_to_gb_str(used)),
                        included_gb="0",
                        overage_per_gb_scrip="0",
                        base_daily_scrip="0",
                        projected_daily_scrip="0",
                        contract_id=None,
                        contract_status=None,
                        sku_code=None,
                    )
                params = _contract_params(contract)
                included_gb = Decimal(str(params.get("included_gb", "0")))
                overage_per_gb = Decimal(str(params.get("overage_per_gb", "0")))
                base = Decimal(contract.daily_scrip_cost or 0)
                projected = _attachment_overage_charge(
                    used,
                    base_daily=base,
                    included_gb=included_gb,
                    overage_per_gb=overage_per_gb,
                )
                return AttachmentUsageResponse(
                    used_bytes=used,
                    used_gb=str(_bytes_to_gb_str(used)),
                    included_gb=str(included_gb),
                    overage_per_gb_scrip=str(overage_per_gb),
                    base_daily_scrip=str(base),
                    projected_daily_scrip=str(projected),
                    contract_id=contract.id,
                    contract_status=(
                        contract.status.value
                        if hasattr(contract.status, "value")
                        else str(contract.status)
                    ),
                    sku_code=contract.sku_code,
                )

    @router.post("/attachments/upgrade", response_model=ContractOut)
    async def attachments_upgrade(
        request: Request,
        body: AttachmentUpgradeRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ContractOut:
        """Switch the caller's attachment quota contract to a different
        ``QUOTA_USER_ATTACHMENT`` SKU (e.g. upgrade from the free tier
        to a paid tier with more included storage and lower overage).

        If the user has no attachment contract yet (older accounts that
        existed before auto-enrollment), one is created on the fly
        using the requested SKU.
        """
        from txwtf.core.billing import (
            ensure_user_attachment_contract,
            get_user_attachment_contract,
        )

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.BillingContractCreate],
            ) as session:
                user_id = token_payload["user_id"]
                contract = await get_user_attachment_contract(session, user_id)
                try:
                    if contract is None:
                        contract = await ensure_user_attachment_contract(
                            session,
                            user_id,
                            sku_code=body.sku_code,
                        )
                    else:
                        contract = await change_contract_sku(
                            session,
                            contract.id,
                            new_sku_code=body.sku_code,
                        )
                except BillingError as exc:
                    raise _map_billing_errors(exc)
                await session.commit()
                return _contract_to_out(contract)

    return router
