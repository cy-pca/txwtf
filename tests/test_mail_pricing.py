"""Tests for ``txwtf.core.mail_pricing`` — SCRIP charges for one-time
mail self-service operations (alias creation, quota upgrades).
"""

from decimal import Decimal

import pytest
from sqlmodel import SQLModel

from txwtf.core.db import get_engine, get_session, ensure_system_user
from txwtf.core.errors import TXWTFError
from txwtf.core.mail_pricing import (
    DEFAULT_ALIAS_CREATE_PRICE_SCRIP,
    DEFAULT_QUOTA_UPGRADE_PER_GB_SCRIP,
    charge_for_alias_creation,
    charge_for_quota_upgrade,
    get_alias_create_price,
    get_quota_upgrade_price_per_gb,
)
from txwtf.core.model import User
from txwtf.core.scrip import get_scrip_balance, mint_scrip


async def _init_db():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    await ensure_system_user(engine)
    return engine


async def _make_user(session, user_id: int):
    session.add(
        User(
            id=user_id,
            username=f"u{user_id}",
            email=f"u{user_id}@example.invalid",
            password="x",
            name=f"u{user_id}",
        )
    )
    await session.commit()
    return user_id


@pytest.mark.asyncio
async def test_default_prices_are_nonzero():
    engine = await _init_db()
    async with get_session(engine) as s:
        assert await get_alias_create_price(s) == DEFAULT_ALIAS_CREATE_PRICE_SCRIP
        assert (
            await get_quota_upgrade_price_per_gb(s)
            == DEFAULT_QUOTA_UPGRADE_PER_GB_SCRIP
        )
        # Both defaults should be "sizeable" (>0) so aliases are scarce.
        assert DEFAULT_ALIAS_CREATE_PRICE_SCRIP > 0
        assert DEFAULT_QUOTA_UPGRADE_PER_GB_SCRIP > 0


@pytest.mark.asyncio
async def test_alias_charge_debits_user_to_reserve():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, 42)
        await mint_scrip(s, 42, Decimal("1000"), "topup")
        before = await get_scrip_balance(s, 42)
        charged = await charge_for_alias_creation(s, 42, alias_email_address_id=None)
        after = await get_scrip_balance(s, 42)
        assert charged == DEFAULT_ALIAS_CREATE_PRICE_SCRIP
        assert before - after == DEFAULT_ALIAS_CREATE_PRICE_SCRIP


@pytest.mark.asyncio
async def test_alias_charge_rejects_insufficient_balance():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, 7)
        # Mint less than the price.
        await mint_scrip(s, 7, DEFAULT_ALIAS_CREATE_PRICE_SCRIP - Decimal("1"), "topup")
        with pytest.raises(TXWTFError):
            await charge_for_alias_creation(s, 7, alias_email_address_id=None)


@pytest.mark.asyncio
async def test_quota_upgrade_charge_scales_with_gb():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, 99)
        await mint_scrip(s, 99, Decimal("10000"), "topup")
        per_gb = await get_quota_upgrade_price_per_gb(s)
        before = await get_scrip_balance(s, 99)
        charged = await charge_for_quota_upgrade(s, 99, address_id=1, gb_added=5)
        after = await get_scrip_balance(s, 99)
        assert charged == per_gb * Decimal(5)
        assert before - after == per_gb * Decimal(5)


@pytest.mark.asyncio
async def test_quota_upgrade_rejects_zero_gb():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, 1)
        with pytest.raises(TXWTFError):
            await charge_for_quota_upgrade(s, 1, address_id=1, gb_added=0)
