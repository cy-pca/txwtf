"""Sync :class:`~txwtf.core.model.BillingSKU` rows to and from Square's
Catalog API. Each ``BillingSKU`` becomes a Square ``CatalogItem`` (with
exactly one ``ITEM_VARIATION``); the resulting catalog object id and
variation id are persisted on the SKU row so subsequent payments can
reference them.

Push (``sync_sku_to_square``) is one-way: edits to a SKU in Square are
not reflected back unless ``import_skus_from_square`` is run.

The public functions here are best-effort helpers. They raise
:class:`~txwtf.core.square.SquareError` on Square-side failures and
:class:`~txwtf.core.billing.BillingError` on local-data failures so
callers can surface a useful message.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.billing import BillingError
from txwtf.core.model import BillingSKU, SKUKind
from txwtf.core.square import (
    SquareClient,
    SquareConfig,
    SquareError,
    get_square_config_from_settings,
)

logger = logging.getLogger(__name__)


def _sku_to_catalog_object(sku: BillingSKU) -> Dict[str, Any]:
    """Build a Square CatalogObject payload for ``sku``.

    Strategy:
      * Both SCRIP_PACK and QUOTA_* SKUs are represented as ITEM
        catalog objects with a single ITEM_VARIATION priced in the
        SKU's currency.
      * SCRIP_PACK uses ``price_cents`` directly.
      * QUOTA_* SKUs that were never priced in USD (only daily_scrip)
        get a placeholder price of $0.00 (Square requires a money
        object) and a description that explains the daily SCRIP cost.
      * The Square id field uses ``#code`` for new objects (so we can
        reference the variation id within the same upsert call) and
        the existing catalog id when updating.
    """
    item_id = sku.square_catalog_object_id or f"#sku_{sku.code}"
    variation_id = sku.square_variation_id or f"#sku_{sku.code}_var"

    if sku.kind == SKUKind.SCRIP_PACK:
        price = int(sku.price_cents or 0)
        amount_note = f"Mints {sku.scrip_amount} SCRIP into your TX.WTF wallet."
    else:
        # Quota SKUs aren't directly purchased through Square — but we
        # still publish them so reporting / dashboards can see the
        # full catalog. Price defaults to zero.
        price = int(sku.price_cents or 0)
        if sku.kind == SKUKind.QUOTA_USER_ATTACHMENT:
            amount_note = (
                f"Daily attachment-storage quota at "
                f"{sku.daily_scrip_cost} SCRIP/day base + metered overage."
            )
        else:
            amount_note = f"Daily quota contract: {sku.daily_scrip_cost} SCRIP/day."

    description = sku.description or ""
    if amount_note and amount_note not in description:
        description = (description + "\n\n" + amount_note).strip()

    return {
        "type": "ITEM",
        "id": item_id,
        "present_at_all_locations": True,
        "item_data": {
            "name": sku.name,
            "description": description,
            "abbreviation": sku.code[:24],
            "variations": [
                {
                    "type": "ITEM_VARIATION",
                    "id": variation_id,
                    "present_at_all_locations": True,
                    "item_variation_data": {
                        "name": "default",
                        "sku": sku.code,
                        "pricing_type": "FIXED_PRICING",
                        "price_money": {
                            "amount": price,
                            "currency": sku.currency or "USD",
                        },
                    },
                }
            ],
        },
    }


async def _upsert_catalog_object(
    client: SquareClient, obj: Dict[str, Any]
) -> Dict[str, Any]:
    """POST one catalog object via /v2/catalog/object. Square returns
    the freshly-assigned ids (when the request used ``#``-prefixed
    placeholders) along with the version number."""
    body = {
        "idempotency_key": str(uuid.uuid4()),
        "object": obj,
    }
    return await client._request(  # noqa: SLF001 — internal helper reuse
        "POST", "/v2/catalog/object", json_body=body
    )


def _extract_ids_from_upsert(
    response: Dict[str, Any],
) -> Tuple[Optional[str], Optional[str]]:
    """Pull the (catalog_object_id, variation_id) out of a Square
    upsert response. Square returns the canonical ids in the
    ``catalog_object`` payload after replacing any ``#``-placeholders."""
    obj = response.get("catalog_object") or {}
    item_id = obj.get("id")
    var_id: Optional[str] = None
    item_data = obj.get("item_data") or {}
    variations = item_data.get("variations") or []
    if variations:
        var_id = variations[0].get("id")
    return item_id, var_id


async def sync_sku_to_square(
    session: AsyncSession,
    sku: BillingSKU,
    *,
    config: Optional[SquareConfig] = None,
) -> BillingSKU:
    """Push ``sku`` to Square's catalog (create or update). Persists
    the resulting ``square_catalog_object_id`` / ``square_variation_id``
    / ``square_synced_time`` on the row.

    Raises :class:`SquareError` on transport / API failures and
    :class:`BillingError` if Square is not configured."""
    if config is None:
        config = await get_square_config_from_settings(session)
    if not config.configured:
        raise BillingError("Square is not configured; cannot sync SKUs")
    payload = _sku_to_catalog_object(sku)
    async with SquareClient(config) as client:
        resp = await _upsert_catalog_object(client, payload)
    item_id, var_id = _extract_ids_from_upsert(resp)
    if item_id:
        sku.square_catalog_object_id = item_id
    if var_id:
        sku.square_variation_id = var_id
    sku.square_synced_time = datetime.now(timezone.utc)
    session.add(sku)
    await session.flush()
    return sku


async def _list_catalog_items(client: SquareClient) -> List[Dict[str, Any]]:
    """List all ``ITEM`` catalog objects, paging through Square's
    cursor-based pagination."""
    items: List[Dict[str, Any]] = []
    cursor: Optional[str] = None
    while True:
        path = "/v2/catalog/list?types=ITEM"
        if cursor:
            path = f"{path}&cursor={cursor}"
        data = await client._request("GET", path)  # noqa: SLF001
        for obj in data.get("objects") or []:
            if obj.get("type") == "ITEM":
                items.append(obj)
        cursor = data.get("cursor")
        if not cursor:
            break
    return items


def _catalog_object_to_sku_fields(
    obj: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Best-effort mapping of a Square ITEM into the dict of fields we
    can push onto a local ``BillingSKU``. Returns ``None`` if the item
    has no SKU code (we don't auto-create unnamed items)."""
    item_data = obj.get("item_data") or {}
    variations = item_data.get("variations") or []
    if not variations:
        return None
    var = variations[0]
    var_data = var.get("item_variation_data") or {}
    code = var_data.get("sku")
    if not code:
        return None
    price_money = var_data.get("price_money") or {}
    return {
        "code": code,
        "name": item_data.get("name") or code,
        "description": item_data.get("description"),
        "price_cents": price_money.get("amount"),
        "currency": price_money.get("currency") or "USD",
        "square_catalog_object_id": obj.get("id"),
        "square_variation_id": var.get("id"),
    }


async def import_skus_from_square(
    session: AsyncSession,
    *,
    config: Optional[SquareConfig] = None,
    create_missing: bool = False,
) -> Dict[str, Any]:
    """Pull catalog items from Square and reconcile them with local
    ``BillingSKU`` rows.

    For each Square item that has a SKU code matching a local row, the
    ``square_catalog_object_id`` / ``square_variation_id`` /
    ``square_synced_time`` columns are updated. If ``create_missing`` is
    True, items without a local match are inserted as
    ``SKUKind.SCRIP_PACK`` with ``enabled=False`` so an admin can
    review / classify before they go live.

    Returns a summary dict::

        {
            "examined": 10,
            "linked": 7,
            "created": 1,
            "skipped": 2,
        }
    """
    if config is None:
        config = await get_square_config_from_settings(session)
    if not config.configured:
        raise BillingError("Square is not configured; cannot import SKUs")

    summary = {"examined": 0, "linked": 0, "created": 0, "skipped": 0}
    async with SquareClient(config) as client:
        items = await _list_catalog_items(client)

    now = datetime.now(timezone.utc)
    for obj in items:
        summary["examined"] += 1
        fields = _catalog_object_to_sku_fields(obj)
        if fields is None:
            summary["skipped"] += 1
            continue
        code = fields["code"]
        stmt = select(BillingSKU).where(BillingSKU.code == code)
        existing = (await session.exec(stmt)).first()
        if existing is not None:
            existing.square_catalog_object_id = fields["square_catalog_object_id"]
            existing.square_variation_id = fields["square_variation_id"]
            existing.square_synced_time = now
            session.add(existing)
            summary["linked"] += 1
            continue
        if not create_missing:
            summary["skipped"] += 1
            continue
        # Default new imports to disabled SCRIP_PACK so an admin
        # explicitly opts them in.
        sku = BillingSKU(
            code=code,
            kind=SKUKind.SCRIP_PACK,
            name=fields["name"],
            description=fields.get("description"),
            price_cents=fields.get("price_cents"),
            currency=fields.get("currency") or "USD",
            scrip_amount=Decimal("0"),
            config_json="{}",
            enabled=False,
            square_catalog_object_id=fields["square_catalog_object_id"],
            square_variation_id=fields["square_variation_id"],
            square_synced_time=now,
        )
        session.add(sku)
        summary["created"] += 1
    await session.flush()
    return summary
