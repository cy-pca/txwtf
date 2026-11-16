"""
Square webhook receiver.

Square posts payment.created/payment.updated/refund.created events to
``POST /webhooks/square``.  We verify the HMAC, look up the matching
``BillingPayment`` / ``BillingRefund`` rows by Square id, and advance
the order state machine (paid + credit, or mark refunded).

This is the canonical reconciliation path: the synchronous flow in
:func:`txwtf.api.billing.pay_order_endpoint` already calls
``mark_order_paid`` / ``credit_order`` immediately after Square returns,
but webhooks make us robust to retries, async settlement, and refunds
issued from the Square dashboard.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from fastapi import FastAPI, Request, Response
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select

from txwtf.core.billing import (
    BillingError,
    credit_order,
    mark_order_paid,
    refund_order,
)
from txwtf.core.db import get_session
from txwtf.core.model import BillingOrder, BillingPayment, OrderStatus
from txwtf.core.square import (
    get_square_config_from_settings,
    verify_webhook_signature,
)

logger = logging.getLogger(__name__)


def register_square_webhook(app: FastAPI, engine: AsyncEngine) -> None:
    """Register ``POST /webhooks/square`` on the given app."""

    @app.post("/webhooks/square", tags=["billing"])
    async def square_webhook(request: Request) -> Response:
        body = await request.body()
        signature = request.headers.get("x-square-hmacsha256-signature", "")
        notification_url = str(request.url)

        async with get_session(engine, user_id=0) as session:
            cfg = await get_square_config_from_settings(session)
            if not cfg.webhook_signature_key:
                logger.warning("square webhook received but signing key not configured")
                return Response(status_code=503)

            if not verify_webhook_signature(
                body, signature, cfg.webhook_signature_key, notification_url
            ):
                logger.warning("square webhook signature verification failed")
                return Response(status_code=401)

            try:
                event = json.loads(body or b"{}")
            except json.JSONDecodeError:
                return Response(status_code=400)

            event_type = str(event.get("type") or "")
            data = event.get("data") or {}
            obj = data.get("object") or {}

            try:
                if event_type in ("payment.created", "payment.updated"):
                    await _handle_payment_event(session, obj)
                elif event_type in ("refund.created", "refund.updated"):
                    await _handle_refund_event(session, obj)
                else:
                    logger.info("square webhook ignored event type=%s", event_type)
            except BillingError as exc:
                logger.warning("square webhook billing error: %s", exc)
                return Response(status_code=400)
            except Exception:
                logger.exception("square webhook handler crashed")
                return Response(status_code=500)

            await session.commit()
            return Response(status_code=200)


async def _handle_payment_event(session, obj: Dict[str, Any]) -> None:
    payment = obj.get("payment") or {}
    payment_id = payment.get("id")
    if not payment_id:
        return

    status = str(payment.get("status") or "").upper()
    if status != "COMPLETED":
        return

    # reference_id is the BillingOrder.id we set when creating the payment
    ref = payment.get("reference_id") or payment.get("order_id")
    order: Optional[BillingOrder] = None

    if ref:
        try:
            order = await session.get(BillingOrder, int(ref))
        except (TypeError, ValueError):
            order = None

    if order is None:
        # Already-recorded payment row (sync path winners) — try to find via payment id
        existing = (
            await session.exec(
                select(BillingPayment).where(
                    BillingPayment.square_payment_id == payment_id
                )
            )
        ).first()
        if existing is None:
            logger.warning(
                "square webhook payment.completed has no matching order "
                "(payment_id=%s reference_id=%s)",
                payment_id,
                ref,
            )
            return
        order = await session.get(BillingOrder, existing.order_id)
        if order is None:
            return

    amount_money = payment.get("amount_money") or {}
    amount_cents = int(amount_money.get("amount") or order.price_cents)
    currency = amount_money.get("currency") or order.currency

    # mark_order_paid + credit_order are idempotent on square_payment_id
    await mark_order_paid(
        session,
        order.id,
        square_payment_id=payment_id,
        amount_cents=amount_cents,
        currency=currency,
        status=status,
        receipt_url=payment.get("receipt_url"),
        raw_json=payment,
    )
    if order.status == OrderStatus.PAID:
        await credit_order(session, order.id)


async def _handle_refund_event(session, obj: Dict[str, Any]) -> None:
    refund = obj.get("refund") or {}
    refund_id = refund.get("id")
    payment_id = refund.get("payment_id")
    if not refund_id or not payment_id:
        return

    status = str(refund.get("status") or "").upper()
    if status not in ("COMPLETED", "PENDING"):
        return

    payment_row = (
        await session.exec(
            select(BillingPayment).where(BillingPayment.square_payment_id == payment_id)
        )
    ).first()
    if payment_row is None:
        logger.warning("square webhook refund for unknown payment_id=%s", payment_id)
        return

    amount_money = refund.get("amount_money") or {}
    amount_cents = int(amount_money.get("amount") or 0)
    if amount_cents <= 0:
        return

    await refund_order(
        session,
        payment_row.order_id,
        payment_id=payment_row.id,
        square_refund_id=refund_id,
        amount_cents=amount_cents,
        reason=refund.get("reason"),
        status=status,
        raw_json=refund,
        claw_back_scrip=True,
    )
