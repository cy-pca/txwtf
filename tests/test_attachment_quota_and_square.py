"""Tests for the user-attachment quota contract subsystem and Square
catalog sync helpers added in this branch.

Covers:
  * compute_user_attachment_usage_bytes — sum of non-deleted UserFile
    rows owned by the user.
  * _attachment_overage_charge — pure-math helper rounds overage up to
    the next whole GB.
  * _charge_one_contract metered path — actual charge depends on
    current usage, audit row records the metered amount.
  * ensure_default_attachment_sku / ensure_user_attachment_contract —
    idempotent free-tier provisioning.
  * sync_sku_to_square / import_skus_from_square with a fake
    SquareClient (no network).
"""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional
from unittest import mock

import pytest
from sqlmodel import SQLModel, select

from txwtf.core.billing import (
    DEFAULT_ATTACHMENT_INCLUDED_GB,
    DEFAULT_ATTACHMENT_OVERAGE_PER_GB,
    DEFAULT_ATTACHMENT_SKU_CODE,
    ensure_default_attachment_sku,
    ensure_user_attachment_contract,
    upsert_sku,
)
from txwtf.core.db import ensure_system_user, get_engine, get_session
from txwtf.core.model import (
    BillingSKU,
    ContractStatus,
    QuotaContract,
    QuotaContractCharge,
    SKUKind,
    StorageBackendType,
    User,
    UserFile,
)
from txwtf.core.scrip import (
    _attachment_overage_charge,
    _charge_one_contract,
    _midnight_utc,
    compute_user_attachment_usage_bytes,
    get_scrip_balance,
    mint_scrip,
)

_GB = 1024 * 1024 * 1024


async def _init_db():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    await ensure_system_user(engine)
    return engine


async def _make_user(session, *, user_id: int = 100, username: str = "alice") -> int:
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


def _user_file(user_id: int, *, size: int, deleted: bool = False) -> UserFile:
    return UserFile(
        user_id=user_id,
        original_name=f"file-{size}.bin",
        mime_type="application/octet-stream",
        file_size=size,
        storage_backend=StorageBackendType.FILESYSTEM,
        storage_key=f"u{user_id}/file-{size}",
        checksum_sha256="0" * 64,
        deleted=deleted,
    )


# ---------------------------------------------------------------------------
# Pure-math overage helper
# ---------------------------------------------------------------------------


def test_attachment_overage_under_allowance_returns_base():
    charge = _attachment_overage_charge(
        usage_bytes=int(0.5 * _GB),
        base_daily=Decimal("0"),
        included_gb=Decimal("1"),
        overage_per_gb=Decimal("0.5"),
    )
    assert charge == Decimal("0")


def test_attachment_overage_rounds_up_to_next_whole_gb():
    # 1.01 GB usage with 1 GB allowance → 0.01 GB overage → bills as 1 GB.
    charge = _attachment_overage_charge(
        usage_bytes=int(1.01 * _GB),
        base_daily=Decimal("0"),
        included_gb=Decimal("1"),
        overage_per_gb=Decimal("0.5"),
    )
    assert charge == Decimal("0.5")


def test_attachment_overage_includes_base():
    charge = _attachment_overage_charge(
        usage_bytes=int(2.5 * _GB),
        base_daily=Decimal("0.25"),
        included_gb=Decimal("1"),
        overage_per_gb=Decimal("0.5"),
    )
    # 1.5 GB over → ceil → 2 GB → 2*0.5 = 1.0; +0.25 base = 1.25
    assert charge == Decimal("1.25")


def test_attachment_overage_zero_rate_is_free():
    charge = _attachment_overage_charge(
        usage_bytes=10 * _GB,
        base_daily=Decimal("0"),
        included_gb=Decimal("1"),
        overage_per_gb=Decimal("0"),
    )
    assert charge == Decimal("0")


# ---------------------------------------------------------------------------
# Usage computation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_compute_usage_excludes_deleted_and_other_users():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=100, username="alice")
        await _make_user(s, user_id=101, username="bob")
        s.add(_user_file(100, size=1000))
        s.add(_user_file(100, size=2000))
        s.add(_user_file(100, size=9_999_999, deleted=True))
        s.add(_user_file(101, size=4242))
        await s.commit()

        assert await compute_user_attachment_usage_bytes(s, 100) == 3000
        assert await compute_user_attachment_usage_bytes(s, 101) == 4242
        assert await compute_user_attachment_usage_bytes(s, 102) == 0


# ---------------------------------------------------------------------------
# Default SKU + contract auto-enrollment
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ensure_default_attachment_sku_idempotent():
    engine = await _init_db()
    async with get_session(engine) as s:
        sku1 = await ensure_default_attachment_sku(s)
        await s.commit()
        sku2 = await ensure_default_attachment_sku(s)
        await s.commit()
        assert sku1.id == sku2.id
        assert sku1.code == DEFAULT_ATTACHMENT_SKU_CODE
        assert sku1.kind == SKUKind.QUOTA_USER_ATTACHMENT


@pytest.mark.asyncio
async def test_ensure_user_attachment_contract_creates_then_returns_existing():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        c1 = await ensure_user_attachment_contract(s, 100)
        await s.commit()
        assert c1.sku_kind == SKUKind.QUOTA_USER_ATTACHMENT
        assert c1.status == ContractStatus.ACTIVE
        assert "included_gb" in c1.params_json

        c2 = await ensure_user_attachment_contract(s, 100)
        await s.commit()
        assert c2.id == c1.id


# ---------------------------------------------------------------------------
# End-to-end metered charge through _charge_one_contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_metered_charge_under_allowance_costs_zero():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        # Mint enough scrip so balance check never lapses.
        await mint_scrip(s, 100, Decimal("100"), "seed")
        contract = await ensure_user_attachment_contract(s, 100)
        # 0.5 GB of attachments — under the 1 GB allowance.
        s.add(_user_file(100, size=int(0.5 * _GB)))
        await s.commit()

        charged = await _charge_one_contract(s, contract, _midnight_utc())
        await s.commit()

        # _charge_one_contract returns True iff anything was actually
        # debited; a zero-cost charge still records an audit row but
        # the user balance must be unchanged.
        assert await get_scrip_balance(s, 100) == Decimal("100")
        # An audit row exists with scrip_cost == 0.
        rows = list((await s.exec(select(QuotaContractCharge))).all())
        assert len(rows) == 1
        assert Decimal(rows[0].scrip_cost) == Decimal("0")
        # We don't strictly care whether ``charged`` is True or False
        # here — debit_user_to_reserve with amount=0 may short-circuit;
        # what matters is the balance and audit row above.
        _ = charged


@pytest.mark.asyncio
async def test_metered_charge_over_allowance_debits_and_audits():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, 100, Decimal("100"), "seed")
        contract = await ensure_user_attachment_contract(s, 100)
        # 3.2 GB → 2.2 GB overage → ceil → 3 GB → 3 * 0.5 = 1.5 SCRIP.
        s.add(_user_file(100, size=int(3.2 * _GB)))
        await s.commit()

        await _charge_one_contract(s, contract, _midnight_utc())
        await s.commit()

        balance = await get_scrip_balance(s, 100)
        assert balance == Decimal("98.5")
        rows = list((await s.exec(select(QuotaContractCharge))).all())
        assert len(rows) == 1
        assert Decimal(rows[0].scrip_cost) == Decimal("1.5")
        assert rows[0].success is True


@pytest.mark.asyncio
async def test_metered_charge_lapses_when_underfunded():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        # Only 0.25 SCRIP balance — not enough for the 1.5 SCRIP overage.
        await mint_scrip(s, 100, Decimal("0.25"), "seed")
        contract = await ensure_user_attachment_contract(s, 100)
        s.add(_user_file(100, size=int(3.2 * _GB)))
        await s.commit()

        await _charge_one_contract(s, contract, _midnight_utc())
        await s.commit()

        await s.refresh(contract)
        assert contract.status == ContractStatus.LAPSED
        rows = list((await s.exec(select(QuotaContractCharge))).all())
        assert len(rows) == 1
        assert rows[0].success is False
        assert rows[0].error == "insufficient_scrip"
        # Audit row records the metered amount, not the SKU base.
        assert Decimal(rows[0].scrip_cost) == Decimal("1.5")


# ---------------------------------------------------------------------------
# Square catalog push / pull (with a fake client)
# ---------------------------------------------------------------------------


class _FakeSquareConfig:
    configured = True
    application_id = "app_fake"
    location_id = "loc_fake"
    access_token = "tok_fake"
    base_url = "https://connect.squareupsandbox.invalid"
    timeout = 10.0


class _FakeSquareClient:
    """Stub that records calls and returns scripted responses."""

    def __init__(self, *_, **__):
        self.upserts: List[Dict[str, Any]] = []
        self.list_calls = 0
        self._scripted_items: List[Dict[str, Any]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if method == "POST" and path == "/v2/catalog/object":
            assert json_body is not None
            self.upserts.append(json_body)
            obj = json_body["object"]
            # Square assigns canonical ids in place of #-placeholders.
            new_obj = {
                **obj,
                "id": obj["id"].lstrip("#") + "_sq",
                "item_data": {
                    **obj["item_data"],
                    "variations": [
                        {
                            **v,
                            "id": v["id"].lstrip("#") + "_sq",
                        }
                        for v in obj["item_data"]["variations"]
                    ],
                },
            }
            return {"catalog_object": new_obj}
        if method == "GET" and path.startswith("/v2/catalog/list"):
            self.list_calls += 1
            return {"objects": self._scripted_items}
        raise AssertionError(f"unexpected request {method} {path}")


@pytest.mark.asyncio
async def test_sync_sku_to_square_persists_ids_and_timestamp():
    engine = await _init_db()
    async with get_session(engine) as s:
        sku = await upsert_sku(
            s,
            code="pack-5",
            kind=SKUKind.SCRIP_PACK,
            name="Pack $5",
            price_cents=500,
            scrip_amount=Decimal("5"),
        )
        await s.commit()

    fake_cfg = _FakeSquareConfig()
    fake_client = _FakeSquareClient()

    with mock.patch(
        "txwtf.core.square_catalog.SquareClient",
        return_value=fake_client,
    ):
        from txwtf.core.square_catalog import sync_sku_to_square

        async with get_session(engine) as s:
            stmt = select(BillingSKU).where(BillingSKU.code == "pack-5")
            sku = (await s.exec(stmt)).first()
            assert sku is not None
            synced = await sync_sku_to_square(s, sku, config=fake_cfg)
            await s.commit()

    assert synced.square_catalog_object_id is not None
    assert synced.square_catalog_object_id.endswith("_sq")
    assert synced.square_variation_id is not None
    assert synced.square_synced_time is not None
    # The fake recorded one upsert with our SKU code in the variation.
    assert len(fake_client.upserts) == 1
    var = fake_client.upserts[0]["object"]["item_data"]["variations"][0]
    assert var["item_variation_data"]["sku"] == "pack-5"
    assert var["item_variation_data"]["price_money"]["amount"] == 500


@pytest.mark.asyncio
async def test_import_skus_links_existing_and_skips_unknown_by_default():
    engine = await _init_db()
    async with get_session(engine) as s:
        await upsert_sku(
            s,
            code="pack-5",
            kind=SKUKind.SCRIP_PACK,
            name="Pack $5",
            price_cents=500,
            scrip_amount=Decimal("5"),
        )
        await s.commit()

    fake_cfg = _FakeSquareConfig()
    fake_client = _FakeSquareClient()
    fake_client._scripted_items = [
        {
            "type": "ITEM",
            "id": "ITEM_PACK5",
            "item_data": {
                "name": "Pack $5",
                "variations": [
                    {
                        "id": "VAR_PACK5",
                        "item_variation_data": {
                            "sku": "pack-5",
                            "price_money": {"amount": 500, "currency": "USD"},
                        },
                    }
                ],
            },
        },
        {
            "type": "ITEM",
            "id": "ITEM_UNKNOWN",
            "item_data": {
                "name": "Unknown Tier",
                "variations": [
                    {
                        "id": "VAR_UNKNOWN",
                        "item_variation_data": {
                            "sku": "tier-mystery",
                            "price_money": {"amount": 999, "currency": "USD"},
                        },
                    }
                ],
            },
        },
    ]

    with mock.patch(
        "txwtf.core.square_catalog.SquareClient",
        return_value=fake_client,
    ):
        from txwtf.core.square_catalog import import_skus_from_square

        async with get_session(engine) as s:
            summary = await import_skus_from_square(
                s, config=fake_cfg, create_missing=False
            )
            await s.commit()

    assert summary == {"examined": 2, "linked": 1, "created": 0, "skipped": 1}

    async with get_session(engine) as s:
        sku = (
            await s.exec(select(BillingSKU).where(BillingSKU.code == "pack-5"))
        ).first()
        assert sku is not None
        assert sku.square_catalog_object_id == "ITEM_PACK5"
        assert sku.square_variation_id == "VAR_PACK5"
        # The unknown SKU was skipped, not inserted.
        unknown = (
            await s.exec(select(BillingSKU).where(BillingSKU.code == "tier-mystery"))
        ).first()
        assert unknown is None


@pytest.mark.asyncio
async def test_import_skus_creates_missing_when_requested():
    engine = await _init_db()
    fake_cfg = _FakeSquareConfig()
    fake_client = _FakeSquareClient()
    fake_client._scripted_items = [
        {
            "type": "ITEM",
            "id": "ITEM_NEW",
            "item_data": {
                "name": "New Pack",
                "variations": [
                    {
                        "id": "VAR_NEW",
                        "item_variation_data": {
                            "sku": "pack-new",
                            "price_money": {"amount": 700, "currency": "USD"},
                        },
                    }
                ],
            },
        },
    ]
    with mock.patch(
        "txwtf.core.square_catalog.SquareClient",
        return_value=fake_client,
    ):
        from txwtf.core.square_catalog import import_skus_from_square

        async with get_session(engine) as s:
            summary = await import_skus_from_square(
                s, config=fake_cfg, create_missing=True
            )
            await s.commit()

    assert summary == {"examined": 1, "linked": 0, "created": 1, "skipped": 0}

    async with get_session(engine) as s:
        sku = (
            await s.exec(select(BillingSKU).where(BillingSKU.code == "pack-new"))
        ).first()
        assert sku is not None
        assert sku.enabled is False  # opt-in via admin review
        assert sku.square_catalog_object_id == "ITEM_NEW"
