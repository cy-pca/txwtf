"""Tests for `txwtf.core.scrip` — scrip ledger primitives, runway logic,
quota-contract daily charges, and low-balance threshold notifications."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlmodel import SQLModel, select

from txwtf.core import set_setting
from txwtf.core.db import get_engine, get_session, ensure_system_user
from txwtf.core.model import (
    BillingSKU,
    ContractStatus,
    Notification,
    NotificationType,
    QuotaContract,
    QuotaContractCharge,
    SKUKind,
    User,
)
from txwtf.core.scrip import (
    debit_scrip,
    ensure_scrip_currency,
    get_scrip_balance,
    get_scrip_runway_days,
    maybe_warn_low_scrip_balance,
    mint_scrip,
    run_quota_contract_charges,
    usd_cents_to_scrip,
)


async def _init_db():
    db_url = "sqlite+aiosqlite:///:memory:"
    engine = get_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    await ensure_system_user(engine)
    return engine


async def _make_user(session, *, user_id: int = 100, username: str = "alice") -> int:
    user = User(
        id=user_id,
        username=username,
        email=f"{username}@example.invalid",
        password="x",
        name=username,
    )
    session.add(user)
    await session.commit()
    return user_id


@pytest.mark.asyncio
async def test_ensure_scrip_currency_idempotent():
    engine = await _init_db()
    async with get_session(engine) as s:
        from txwtf.core.bank import Bank

        await ensure_scrip_currency(s)
        await ensure_scrip_currency(s)  # second call must be a no-op
        currencies = await Bank(s).currencies()
        assert "SCRIP" in currencies
        # Only one row exists (no duplicate from second call).
        assert currencies.count("SCRIP") == 1


@pytest.mark.asyncio
async def test_mint_and_balance():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, user_id=100, amount=Decimal("50.00"), reason="test")
        await s.commit()
        bal = await get_scrip_balance(s, 100)
        assert bal == Decimal("50.00")


@pytest.mark.asyncio
async def test_debit_reduces_balance():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, 100, Decimal("100"), "test")
        await debit_scrip(s, 100, Decimal("30"), "test")
        await s.commit()
        assert await get_scrip_balance(s, 100) == Decimal("70")


@pytest.mark.asyncio
async def test_usd_cents_to_scrip_default_rate():
    engine = await _init_db()
    async with get_session(engine) as s:
        # default rate: 100 cents per scrip ($1 = 1 SCRIP)
        assert await usd_cents_to_scrip(s, 500) == Decimal("5.0000")
        # override rate
        await set_setting(s, "scrip", "cents_per_scrip", "50")
        assert await usd_cents_to_scrip(s, 500) == Decimal("10.0000")


@pytest.mark.asyncio
async def test_runway_with_no_contracts_is_none():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, 100, Decimal("100"), "test")
        await s.commit()
        assert await get_scrip_runway_days(s, 100) is None


async def _make_contract(
    session, user_id: int, daily_cost: str, *, status=ContractStatus.ACTIVE
):
    sku = BillingSKU(
        code=f"mailbox-{user_id}",
        kind=SKUKind.QUOTA_MAILBOX,
        name="Mailbox 1GB",
        daily_scrip_cost=Decimal(daily_cost),
        enabled=True,
    )
    session.add(sku)
    await session.commit()
    await session.refresh(sku)
    contract = QuotaContract(
        user_id=user_id,
        sku_id=sku.id,
        sku_code=sku.code,
        sku_kind=sku.kind,
        daily_scrip_cost=Decimal(daily_cost),
        status=status,
    )
    session.add(contract)
    await session.commit()
    await session.refresh(contract)
    return contract


@pytest.mark.asyncio
async def test_runway_with_contract():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, 100, Decimal("100"), "test")
        await s.commit()
        await _make_contract(s, 100, "10")
        # 100 / 10 = 10 days
        assert await get_scrip_runway_days(s, 100) == 10


@pytest.mark.asyncio
async def test_charge_active_contract_debits_balance():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, 100, Decimal("50"), "test")
        await s.commit()
        contract = await _make_contract(s, 100, "5")

        summary = await run_quota_contract_charges(
            s, today=datetime(2026, 1, 15, tzinfo=timezone.utc)
        )
        assert summary["charged"] == 1
        assert summary["lapsed"] == 0
        assert await get_scrip_balance(s, 100) == Decimal("45")

        # Idempotent: running again same day does nothing.
        summary2 = await run_quota_contract_charges(
            s, today=datetime(2026, 1, 15, 12, 0, tzinfo=timezone.utc)
        )
        assert summary2["charged"] == 0
        assert summary2["skipped"] == 1
        assert await get_scrip_balance(s, 100) == Decimal("45")

        charges = (await s.exec(select(QuotaContractCharge))).all()
        assert len(charges) == 1
        assert charges[0].success is True


@pytest.mark.asyncio
async def test_insufficient_scrip_lapses_then_suspends():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, 100, Decimal("3"), "test")
        await s.commit()
        await _make_contract(s, 100, "5")
        # default grace = 3 days

        # Day 0: insufficient — lapsed
        d0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
        await run_quota_contract_charges(s, today=d0)
        c = (await s.exec(select(QuotaContract))).first()
        assert c.status == ContractStatus.LAPSED

        # Day 3 (>= grace) still insufficient → suspended
        d3 = datetime(2026, 1, 4, tzinfo=timezone.utc)
        await run_quota_contract_charges(s, today=d3)
        await s.refresh(c)
        assert c.status == ContractStatus.SUSPENDED


@pytest.mark.asyncio
async def test_topup_resumes_lapsed_contract():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, 100, Decimal("3"), "test")
        await s.commit()
        await _make_contract(s, 100, "5")

        # Lapse it.
        await run_quota_contract_charges(
            s, today=datetime(2026, 1, 1, tzinfo=timezone.utc)
        )
        c = (await s.exec(select(QuotaContract))).first()
        assert c.status == ContractStatus.LAPSED

        # Top up.
        await mint_scrip(s, 100, Decimal("100"), "topup")
        await s.commit()

        # Next day: charge succeeds and resumes.
        await run_quota_contract_charges(
            s, today=datetime(2026, 1, 2, tzinfo=timezone.utc)
        )
        await s.refresh(c)
        assert c.status == ContractStatus.ACTIVE

        notes = (
            await s.exec(
                select(Notification).where(
                    Notification.notification_type
                    == NotificationType.SCRIP_CONTRACT_RESUMED
                )
            )
        ).all()
        assert len(notes) == 1


@pytest.mark.asyncio
async def test_low_balance_threshold_warns_once_per_step():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        # 7 scrip @ 1/day → 7 days runway exactly: should fire 7-day warning.
        await mint_scrip(s, 100, Decimal("7"), "test")
        await s.commit()
        await _make_contract(s, 100, "1")
        fired = await maybe_warn_low_scrip_balance(s, 100)
        await s.commit()
        assert fired == 7

        # Re-running with same runway: no second notification.
        fired2 = await maybe_warn_low_scrip_balance(s, 100)
        await s.commit()
        assert fired2 is None

        # Now drop to 3-day threshold by debiting.
        await debit_scrip(s, 100, Decimal("4"), "test")
        await s.commit()
        fired3 = await maybe_warn_low_scrip_balance(s, 100)
        await s.commit()
        assert fired3 == 3

        notes = (
            await s.exec(
                select(Notification).where(
                    Notification.notification_type == NotificationType.SCRIP_LOW_BALANCE
                )
            )
        ).all()
        assert len(notes) == 2


@pytest.mark.asyncio
async def test_topup_clears_warn_state():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, 100, Decimal("3"), "test")
        await s.commit()
        await _make_contract(s, 100, "1")
        await maybe_warn_low_scrip_balance(s, 100)
        await s.commit()
        # Top-up clears the warn state.
        await mint_scrip(s, 100, Decimal("100"), "topup")
        await s.commit()
        # Now drain back to low — should warn again from the top.
        await debit_scrip(s, 100, Decimal("100"), "test")
        await s.commit()
        fired = await maybe_warn_low_scrip_balance(s, 100)
        await s.commit()
        assert fired == 7
