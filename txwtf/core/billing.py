"""
Billing — SKU registry, scrip-pack orders/payments, and quota-contract
lifecycle helpers for Item 7 (Square -> scrip -> quota contracts).

This module is the *core* (DB-only) layer.  It does not depend on
FastAPI, the Square HTTP client, or Mail-in-a-Box.  The API and
webhook layers are responsible for:

  * generating Square payments / handling webhooks, then calling
    :func:`mark_order_paid` / :func:`credit_order` here;
  * provisioning MiaB resources before/after :func:`create_contract`
    and tearing them down on :func:`cancel_contract`.

All scrip movement goes through :mod:`txwtf.core.scrip`, which in turn
uses the :class:`txwtf.core.bank.Bank` API exclusively.  The
``__bank__`` account is the sole source of currency in the system.
"""

from __future__ import annotations

import json
import logging
import secrets
from datetime import datetime, timezone
from decimal import Decimal, localcontext
from typing import Any, Dict, List, Optional

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.model import (
    BillingOrder,
    BillingPayment,
    BillingRefund,
    BillingSKU,
    ContractStatus,
    OrderStatus,
    QuotaContract,
    SKUKind,
)
from txwtf.core.scrip import (
    credit_user_from_reserve,
    debit_scrip,
    debit_user_to_reserve,
    ensure_scrip_currency,
    get_scrip_balance,
    mint_scrip,
    usd_cents_to_scrip,
    _charge_one_contract,
    _midnight_utc,
)

logger = logging.getLogger(__name__)


class BillingError(Exception):
    """Raised for invalid billing state transitions or bad input."""


# ---------------------------------------------------------------------------
# SKU registry
# ---------------------------------------------------------------------------


async def upsert_sku(
    session: AsyncSession,
    *,
    code: str,
    kind: SKUKind,
    name: str,
    description: Optional[str] = None,
    price_cents: Optional[int] = None,
    currency: str = "USD",
    daily_scrip_cost: Optional[Decimal] = None,
    scrip_amount: Optional[Decimal] = None,
    config: Optional[Dict[str, Any]] = None,
    enabled: bool = True,
) -> BillingSKU:
    """Create or update a SKU by ``code``.

    SCRIP_PACK SKUs require ``price_cents`` and ``scrip_amount``.
    QUOTA_* SKUs require ``daily_scrip_cost``.
    """
    if kind == SKUKind.SCRIP_PACK:
        if not price_cents or price_cents <= 0:
            raise BillingError("SCRIP_PACK SKU requires positive price_cents")
        if scrip_amount is None or Decimal(scrip_amount) <= 0:
            raise BillingError("SCRIP_PACK SKU requires positive scrip_amount")
    elif kind == SKUKind.QUOTA_USER_ATTACHMENT:
        # Attachment SKUs may have a zero base ``daily_scrip_cost`` (a
        # free tier with metered overage charged via the contract's
        # ``params_json``).
        if daily_scrip_cost is None or Decimal(daily_scrip_cost) < 0:
            raise BillingError(
                "QUOTA_USER_ATTACHMENT SKU requires a non-negative " "daily_scrip_cost"
            )
    else:
        if daily_scrip_cost is None or Decimal(daily_scrip_cost) <= 0:
            raise BillingError("QUOTA_* SKU requires positive daily_scrip_cost")

    stmt = select(BillingSKU).where(BillingSKU.code == code)
    sku = (await session.exec(stmt)).first()
    cfg = json.dumps(config or {})

    if sku is None:
        sku = BillingSKU(
            code=code,
            kind=kind,
            name=name,
            description=description,
            price_cents=price_cents,
            currency=currency,
            daily_scrip_cost=(
                Decimal(daily_scrip_cost) if daily_scrip_cost is not None else None
            ),
            scrip_amount=Decimal(scrip_amount) if scrip_amount is not None else None,
            config_json=cfg,
            enabled=enabled,
        )
        session.add(sku)
    else:
        sku.kind = kind
        sku.name = name
        sku.description = description
        sku.price_cents = price_cents
        sku.currency = currency
        sku.daily_scrip_cost = (
            Decimal(daily_scrip_cost) if daily_scrip_cost is not None else None
        )
        sku.scrip_amount = Decimal(scrip_amount) if scrip_amount is not None else None
        sku.config_json = cfg
        sku.enabled = enabled
        session.add(sku)
    await session.flush()
    return sku


async def list_skus(
    session: AsyncSession,
    *,
    kind: Optional[SKUKind] = None,
    enabled_only: bool = True,
) -> List[BillingSKU]:
    stmt = select(BillingSKU)
    if kind is not None:
        stmt = stmt.where(BillingSKU.kind == kind)
    if enabled_only:
        stmt = stmt.where(BillingSKU.enabled == True)  # noqa: E712
    stmt = stmt.order_by(BillingSKU.kind, BillingSKU.code)
    return list((await session.exec(stmt)).all())


async def get_sku(session: AsyncSession, code: str) -> BillingSKU:
    stmt = select(BillingSKU).where(BillingSKU.code == code)
    sku = (await session.exec(stmt)).first()
    if sku is None:
        raise BillingError(f"unknown SKU code: {code}")
    return sku


# ---------------------------------------------------------------------------
# Scrip-pack order lifecycle
# ---------------------------------------------------------------------------


def _new_idempotency_key() -> str:
    return f"txwtf-{secrets.token_urlsafe(24)}"


async def create_order(
    session: AsyncSession,
    *,
    user_id: int,
    sku_code: str,
    idempotency_key: Optional[str] = None,
) -> BillingOrder:
    """Create a DRAFT order for a SCRIP_PACK SKU.  QUOTA_* SKUs are not
    purchased through orders — use :func:`create_contract`."""
    sku = await get_sku(session, sku_code)
    if sku.kind != SKUKind.SCRIP_PACK:
        raise BillingError(
            f"SKU {sku_code!r} is not a SCRIP_PACK; use create_contract instead"
        )
    if not sku.enabled:
        raise BillingError(f"SKU {sku_code!r} is disabled")

    order = BillingOrder(
        user_id=user_id,
        sku_id=sku.id,
        sku_code=sku.code,
        sku_kind=sku.kind,
        price_cents=int(sku.price_cents or 0),
        currency=sku.currency,
        scrip_amount=Decimal(sku.scrip_amount or 0),
        status=OrderStatus.DRAFT,
        idempotency_key=idempotency_key or _new_idempotency_key(),
    )
    session.add(order)
    await session.flush()
    return order


async def get_order(session: AsyncSession, order_id: int) -> BillingOrder:
    order = await session.get(BillingOrder, order_id)
    if order is None:
        raise BillingError(f"unknown order id={order_id}")
    return order


async def mark_order_pending(
    session: AsyncSession, order_id: int, square_order_id: Optional[str] = None
) -> BillingOrder:
    order = await get_order(session, order_id)
    if order.status not in (OrderStatus.DRAFT, OrderStatus.PENDING_PAYMENT):
        raise BillingError(
            f"order {order_id} cannot transition {order.status} -> PENDING_PAYMENT"
        )
    order.status = OrderStatus.PENDING_PAYMENT
    if square_order_id:
        order.square_order_id = square_order_id
    session.add(order)
    await session.flush()
    return order


async def mark_order_paid(
    session: AsyncSession,
    order_id: int,
    *,
    square_payment_id: str,
    amount_cents: int,
    currency: str,
    status: str = "COMPLETED",
    receipt_url: Optional[str] = None,
    raw_json: Optional[Dict[str, Any]] = None,
) -> BillingPayment:
    """Record a Square Payment row and transition the order to PAID.

    Idempotent on ``square_payment_id`` — a duplicate webhook/replay returns
    the existing :class:`BillingPayment` without double-crediting.
    """
    order = await get_order(session, order_id)

    existing = (
        await session.exec(
            select(BillingPayment).where(
                BillingPayment.square_payment_id == square_payment_id
            )
        )
    ).first()
    if existing is not None:
        return existing

    if order.status not in (
        OrderStatus.DRAFT,
        OrderStatus.PENDING_PAYMENT,
        OrderStatus.PAID,
        OrderStatus.CREDITED,
    ):
        raise BillingError(
            f"order {order_id} cannot accept payment in state {order.status}"
        )

    payment = BillingPayment(
        order_id=order.id,
        square_payment_id=square_payment_id,
        amount_cents=int(amount_cents),
        currency=currency,
        status=status,
        receipt_url=receipt_url,
        raw_json=json.dumps(raw_json) if raw_json is not None else "",
    )
    session.add(payment)

    if order.status in (OrderStatus.DRAFT, OrderStatus.PENDING_PAYMENT):
        order.status = OrderStatus.PAID
        order.paid_time = datetime.now(timezone.utc)
        session.add(order)

    await session.flush()
    return payment


async def mark_order_failed(
    session: AsyncSession, order_id: int, error: str
) -> BillingOrder:
    order = await get_order(session, order_id)
    if order.status not in (OrderStatus.DRAFT, OrderStatus.PENDING_PAYMENT):
        raise BillingError(
            f"order {order_id} cannot transition {order.status} -> FAILED"
        )
    order.status = OrderStatus.FAILED
    order.fulfillment_error = error[:2048] if error else None
    session.add(order)
    await session.flush()
    return order


async def credit_order(session: AsyncSession, order_id: int) -> BillingOrder:
    """Mint scrip for a PAID order and transition it to CREDITED.

    Idempotent: if the order is already CREDITED, returns it unchanged.
    """
    order = await get_order(session, order_id)
    if order.status == OrderStatus.CREDITED:
        return order
    if order.status != OrderStatus.PAID:
        raise BillingError(
            f"order {order_id} cannot transition {order.status} -> CREDITED"
        )
    if order.scrip_amount is None or Decimal(order.scrip_amount) <= 0:
        raise BillingError(f"order {order_id} has non-positive scrip_amount")

    await ensure_scrip_currency(session)
    await credit_user_from_reserve(
        session,
        user_id=order.user_id,
        amount=Decimal(order.scrip_amount),
        reason="scrip_pack_purchase",
        related_id=order.id,
    )
    order.status = OrderStatus.CREDITED
    order.credited_time = datetime.now(timezone.utc)
    # credited_ledger_entry_id is intentionally None — the v2 Bank.transfer
    # API does not return a ledger entry id; the audit trail is in the
    # ledger_entry table linked by user_id+symbol+timestamp.
    session.add(order)
    await session.flush()
    return order


async def refund_order(
    session: AsyncSession,
    order_id: int,
    *,
    payment_id: int,
    square_refund_id: str,
    amount_cents: int,
    reason: Optional[str] = None,
    status: str = "COMPLETED",
    raw_json: Optional[Dict[str, Any]] = None,
    claw_back_scrip: bool = True,
) -> BillingRefund:
    """Record a Square refund and (optionally) burn back the scrip.

    Idempotent on ``square_refund_id``.
    """
    existing = (
        await session.exec(
            select(BillingRefund).where(
                BillingRefund.square_refund_id == square_refund_id
            )
        )
    ).first()
    if existing is not None:
        return existing

    order = await get_order(session, order_id)

    clawed_back = Decimal("0")
    if claw_back_scrip and order.status == OrderStatus.CREDITED:
        # Pro-rate the claw-back to the refunded fraction so partial
        # refunds work correctly.
        if order.price_cents and order.price_cents > 0:
            ratio = Decimal(int(amount_cents)) / Decimal(int(order.price_cents))
        else:
            ratio = Decimal("1")
        with localcontext() as ctx:
            ctx.prec = 28
            target = (Decimal(order.scrip_amount or 0) * ratio).quantize(
                Decimal("0.0001")
            )
        balance = await get_scrip_balance(session, order.user_id)
        clawed_back = min(target, balance)
        if clawed_back > 0:
            await debit_user_to_reserve(
                session,
                user_id=order.user_id,
                amount=clawed_back,
                reason="scrip_pack_refund_clawback",
                related_id=order.id,
            )

    refund = BillingRefund(
        payment_id=payment_id,
        square_refund_id=square_refund_id,
        amount_cents=int(amount_cents),
        reason=reason,
        status=status,
        raw_json=json.dumps(raw_json) if raw_json is not None else "",
        scrip_clawed_back=clawed_back,
    )
    session.add(refund)

    if order.status in (OrderStatus.PAID, OrderStatus.CREDITED):
        order.status = OrderStatus.REFUNDED
        session.add(order)

    await session.flush()
    return refund


# ---------------------------------------------------------------------------
# Pricing helper for arbitrary scrip top-ups (admin-only ad hoc charges)
# ---------------------------------------------------------------------------


async def quote_scrip_for_cents(session: AsyncSession, cents: int) -> Decimal:
    return await usd_cents_to_scrip(session, cents)


# ---------------------------------------------------------------------------
# Quota contract lifecycle
# ---------------------------------------------------------------------------


async def create_contract(
    session: AsyncSession,
    *,
    user_id: int,
    sku_code: str,
    email_address_id: Optional[int] = None,
    params: Optional[Dict[str, Any]] = None,
    charge_today: bool = True,
    today: Optional[datetime] = None,
) -> QuotaContract:
    """Create a daily-debit QuotaContract.

    The caller is responsible for provisioning the underlying resource
    (mailbox/alias/quota upgrade) before calling this and passing the
    resulting ``email_address_id`` (where applicable).  If
    ``charge_today`` is True the day-zero charge is attempted
    immediately; if the user can't afford it the contract is created in
    LAPSED status and the caller can decide whether to roll back the
    provisioning.
    """
    sku = await get_sku(session, sku_code)
    if sku.kind == SKUKind.SCRIP_PACK:
        raise BillingError(
            f"SKU {sku_code!r} is a SCRIP_PACK; use create_order instead"
        )
    if not sku.enabled:
        raise BillingError(f"SKU {sku_code!r} is disabled")
    if sku.kind == SKUKind.QUOTA_USER_ATTACHMENT:
        if sku.daily_scrip_cost is None or Decimal(sku.daily_scrip_cost) < 0:
            raise BillingError(f"SKU {sku_code!r} has invalid daily_scrip_cost")
    elif sku.daily_scrip_cost is None or Decimal(sku.daily_scrip_cost) <= 0:
        raise BillingError(f"SKU {sku_code!r} has no daily_scrip_cost")

    # SECURITY (item #6): never persist client-supplied pricing/quota params
    # verbatim. ``params_json`` is read back by scrip billing to compute
    # metered overage (included_gb / overage_per_gb), so trusting a
    # caller-provided ``params`` dict would let a client set favorable rates on
    # their own contract. Derive the metered-billing knobs server-side from the
    # SKU's config instead of from ``params`` (mirrors change_contract_sku).
    # Any client-supplied ``params`` is ignored for pricing.
    contract_params: Dict[str, Any] = {}
    if sku.kind == SKUKind.QUOTA_USER_ATTACHMENT:
        try:
            sku_cfg = json.loads(sku.config_json or "{}")
            if not isinstance(sku_cfg, dict):
                sku_cfg = {}
        except (ValueError, TypeError):
            sku_cfg = {}
        contract_params["included_gb"] = str(
            sku_cfg.get("default_included_gb", DEFAULT_ATTACHMENT_INCLUDED_GB)
        )
        contract_params["overage_per_gb"] = str(
            sku_cfg.get("default_overage_per_gb", DEFAULT_ATTACHMENT_OVERAGE_PER_GB)
        )

    contract = QuotaContract(
        user_id=user_id,
        sku_id=sku.id,
        sku_code=sku.code,
        sku_kind=sku.kind,
        daily_scrip_cost=Decimal(sku.daily_scrip_cost),
        email_address_id=email_address_id,
        params_json=json.dumps(contract_params),
        status=ContractStatus.ACTIVE,
        started_time=datetime.now(timezone.utc),
    )
    session.add(contract)
    await session.flush()

    if charge_today:
        await ensure_scrip_currency(session)
        charge_date = _midnight_utc(today)
        try:
            await _charge_one_contract(session, contract, charge_date)
        except Exception:
            logger.exception(
                "create_contract day-zero charge failed contract_id=%s", contract.id
            )
        await session.flush()

    return contract


async def change_contract_sku(
    session: AsyncSession,
    contract_id: int,
    *,
    new_sku_code: str,
    today: Optional[datetime] = None,
) -> QuotaContract:
    """Switch an existing QuotaContract to a different SKU (e.g. change
    quota tier).  The new ``daily_scrip_cost`` takes effect at the next
    daily charge — the user is **not** retro-billed for the old amount
    on subsequent days.

    Cancelled contracts cannot be re-priced (use ``create_contract``).
    SKU kinds must match (a mailbox contract may only be re-priced to
    another QUOTA_MAILBOX SKU, etc.) so the linked resource semantics
    stay consistent.
    """
    contract = await session.get(QuotaContract, contract_id)
    if contract is None:
        raise BillingError(f"unknown contract id={contract_id}")
    if contract.status == ContractStatus.CANCELLED:
        raise BillingError(f"contract {contract_id} is cancelled; cannot change SKU")
    new_sku = await get_sku(session, new_sku_code)
    if new_sku.kind == SKUKind.SCRIP_PACK:
        raise BillingError(
            f"SKU {new_sku_code!r} is a SCRIP_PACK and cannot back a contract"
        )
    if new_sku.kind != contract.sku_kind:
        raise BillingError(
            f"SKU kind mismatch: contract is {contract.sku_kind.value}, "
            f"new SKU {new_sku_code!r} is {new_sku.kind.value}"
        )
    if not new_sku.enabled:
        raise BillingError(f"SKU {new_sku_code!r} is disabled")
    if new_sku.kind == SKUKind.QUOTA_USER_ATTACHMENT:
        if new_sku.daily_scrip_cost is None or Decimal(new_sku.daily_scrip_cost) < 0:
            raise BillingError(f"SKU {new_sku_code!r} has invalid daily_scrip_cost")
    elif new_sku.daily_scrip_cost is None or Decimal(new_sku.daily_scrip_cost) <= 0:
        raise BillingError(f"SKU {new_sku_code!r} has no daily_scrip_cost")

    contract.sku_id = new_sku.id
    contract.sku_code = new_sku.code
    contract.daily_scrip_cost = Decimal(new_sku.daily_scrip_cost)
    # For attachment quota contracts, refresh the per-contract params
    # (included_gb / overage_per_gb) from the new SKU's config so the
    # tier change actually changes the metered rate. Other SKU kinds
    # have no contract-level params today.
    if new_sku.kind == SKUKind.QUOTA_USER_ATTACHMENT:
        try:
            cfg = json.loads(new_sku.config_json or "{}")
        except (ValueError, TypeError):
            cfg = {}
        try:
            existing_params = json.loads(contract.params_json or "{}")
            if not isinstance(existing_params, dict):
                existing_params = {}
        except (ValueError, TypeError):
            existing_params = {}
        if isinstance(cfg, dict):
            if "default_included_gb" in cfg:
                existing_params["included_gb"] = str(cfg["default_included_gb"])
            if "default_overage_per_gb" in cfg:
                existing_params["overage_per_gb"] = str(cfg["default_overage_per_gb"])
        contract.params_json = json.dumps(existing_params)
    session.add(contract)
    await session.flush()
    return contract


async def cancel_contract(
    session: AsyncSession,
    contract_id: int,
    *,
    immediate: bool = True,
) -> QuotaContract:
    """Cancel a contract.  When ``immediate`` is True the resource is
    expected to be torn down by the caller; this only flips the DB row."""
    contract = await session.get(QuotaContract, contract_id)
    if contract is None:
        raise BillingError(f"unknown contract id={contract_id}")
    if contract.status == ContractStatus.CANCELLED:
        return contract
    contract.status = ContractStatus.CANCELLED
    contract.cancelled_time = datetime.now(timezone.utc)
    session.add(contract)
    await session.flush()
    return contract


async def resume_contract(
    session: AsyncSession,
    contract_id: int,
    *,
    today: Optional[datetime] = None,
) -> QuotaContract:
    """Attempt to bring a SUSPENDED/LAPSED contract back to ACTIVE by
    running an immediate charge.  The contract will end up ACTIVE if the
    charge succeeded, LAPSED if not."""
    contract = await session.get(QuotaContract, contract_id)
    if contract is None:
        raise BillingError(f"unknown contract id={contract_id}")
    if contract.status == ContractStatus.CANCELLED:
        raise BillingError(f"contract {contract_id} is cancelled and cannot be resumed")
    if contract.status == ContractStatus.SUSPENDED:
        # Allow the daily charger to pick it back up.
        contract.status = ContractStatus.LAPSED
        contract.suspended_time = None
        session.add(contract)
        await session.flush()
    await ensure_scrip_currency(session)
    charge_date = _midnight_utc(today)
    await _charge_one_contract(session, contract, charge_date)
    await session.flush()
    return contract


async def list_contracts(
    session: AsyncSession,
    *,
    user_id: Optional[int] = None,
    status: Optional[ContractStatus] = None,
) -> List[QuotaContract]:
    stmt = select(QuotaContract)
    if user_id is not None:
        stmt = stmt.where(QuotaContract.user_id == user_id)
    if status is not None:
        stmt = stmt.where(QuotaContract.status == status)
    stmt = stmt.order_by(QuotaContract.id)
    return list((await session.exec(stmt)).all())


# ---------------------------------------------------------------------------
# User attachment storage — default SKU + auto-enrollment helpers
# ---------------------------------------------------------------------------


# Default user attachment storage SKU. A free tier with 1 GB included
# and zero overage. Admins can create additional paid tiers (e.g.
# ``attachment-storage-100gb``) via the SKU CRUD admin endpoints.
DEFAULT_ATTACHMENT_SKU_CODE = "attachment-storage-free"
DEFAULT_ATTACHMENT_INCLUDED_GB = Decimal("1")
DEFAULT_ATTACHMENT_OVERAGE_PER_GB = Decimal("0.5")


async def ensure_default_attachment_sku(
    session: AsyncSession,
) -> BillingSKU:
    """Create the canonical free-tier attachment storage SKU if it does
    not already exist. Idempotent — safe to call from migrations or at
    user-signup time."""
    stmt = select(BillingSKU).where(BillingSKU.code == DEFAULT_ATTACHMENT_SKU_CODE)
    existing = (await session.exec(stmt)).first()
    if existing is not None:
        return existing
    return await upsert_sku(
        session,
        code=DEFAULT_ATTACHMENT_SKU_CODE,
        kind=SKUKind.QUOTA_USER_ATTACHMENT,
        name="Attachment Storage (Free Tier)",
        description=(
            f"Includes {DEFAULT_ATTACHMENT_INCLUDED_GB} GB at no daily "
            f"cost. Storage above the included allowance is billed at "
            f"{DEFAULT_ATTACHMENT_OVERAGE_PER_GB} SCRIP per GB per day, "
            f"rounded up to the next whole GB."
        ),
        daily_scrip_cost=Decimal("0"),
        config={
            "default_included_gb": str(DEFAULT_ATTACHMENT_INCLUDED_GB),
            "default_overage_per_gb": str(DEFAULT_ATTACHMENT_OVERAGE_PER_GB),
        },
        enabled=True,
    )


async def get_user_attachment_contract(
    session: AsyncSession, user_id: int
) -> Optional[QuotaContract]:
    """Return the user's existing attachment storage contract (in any
    non-cancelled state) if one exists, else ``None``."""
    stmt = (
        select(QuotaContract)
        .where(
            QuotaContract.user_id == user_id,
            QuotaContract.sku_kind == SKUKind.QUOTA_USER_ATTACHMENT,
            QuotaContract.status != ContractStatus.CANCELLED,
        )
        .order_by(QuotaContract.id.desc())
    )
    return (await session.exec(stmt)).first()


async def ensure_user_attachment_contract(
    session: AsyncSession,
    user_id: int,
    *,
    sku_code: Optional[str] = None,
    included_gb: Optional[Decimal] = None,
    overage_per_gb: Optional[Decimal] = None,
) -> QuotaContract:
    """Idempotently enroll ``user_id`` in an attachment-storage quota
    contract. If one already exists (in any status other than
    CANCELLED) it is returned unchanged; otherwise the canonical free
    tier SKU is used.

    Designed to be safe to call from user signup, the user-files API,
    and tests. Never raises on missing-SKU — it auto-seeds the default
    if needed.
    """
    existing = await get_user_attachment_contract(session, user_id)
    if existing is not None:
        return existing

    if sku_code is None:
        sku = await ensure_default_attachment_sku(session)
        sku_code = sku.code
    else:
        sku = await get_sku(session, sku_code)

    cfg: Dict[str, Any] = {}
    try:
        sku_cfg = json.loads(sku.config_json or "{}")
        if isinstance(sku_cfg, dict):
            cfg.update(sku_cfg)
    except (ValueError, TypeError):
        pass

    if included_gb is None:
        included_gb = Decimal(
            str(cfg.get("default_included_gb", DEFAULT_ATTACHMENT_INCLUDED_GB))
        )
    if overage_per_gb is None:
        overage_per_gb = Decimal(
            str(
                cfg.get(
                    "default_overage_per_gb",
                    DEFAULT_ATTACHMENT_OVERAGE_PER_GB,
                )
            )
        )

    return await create_contract(
        session,
        user_id=user_id,
        sku_code=sku_code,
        params={
            "included_gb": str(included_gb),
            "overage_per_gb": str(overage_per_gb),
        },
        charge_today=False,
    )
