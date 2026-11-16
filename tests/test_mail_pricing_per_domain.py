"""Per-domain resolution tests for ``txwtf.core.mail_pricing``."""

from __future__ import annotations

from decimal import Decimal

import pytest

from txwtf.core import set_setting
from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.mail_pricing import (
    DEFAULT_ALIAS_CREATE_PRICE_SCRIP,
    DEFAULT_QUOTA_UPGRADE_PER_GB_SCRIP,
    get_alias_create_price,
    get_quota_upgrade_price_per_gb,
    mailbox_sku_code,
    resolve_mailbox_sku,
)


async def _engine():
    eng = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    return eng


def test_mailbox_sku_code_builds_canonical_name():
    assert mailbox_sku_code("Tx.WTF") == "quota-mailbox-tx.wtf"
    assert mailbox_sku_code(None) == "quota-mailbox-default"
    assert mailbox_sku_code("") == "quota-mailbox-default"


@pytest.mark.asyncio
async def test_alias_price_falls_back_to_default_then_global_then_const():
    eng = await _engine()
    async with get_session(eng) as session:
        # Unset everywhere: returns the hard-coded default.
        assert await get_alias_create_price(session) == DEFAULT_ALIAS_CREATE_PRICE_SCRIP
        assert (
            await get_alias_create_price(session, domain="tx.wtf")
            == DEFAULT_ALIAS_CREATE_PRICE_SCRIP
        )


@pytest.mark.asyncio
async def test_alias_price_per_domain_override():
    eng = await _engine()
    async with get_session(eng) as session:
        # Set a global override.
        await set_setting(session, "mail_alias_create_scrip_price", "250")
        # And a per-domain override.
        await set_setting(session, "mail_alias_create_scrip_price", "tx-wtf", "100")
        await session.commit()

        # Per-domain wins when domain is supplied.
        assert await get_alias_create_price(session, domain="tx.wtf") == Decimal("100")
        # Falls back to global for unknown domains.
        assert await get_alias_create_price(session, domain="other.tld") == Decimal(
            "250"
        )
        # No domain → global only.
        assert await get_alias_create_price(session) == Decimal("250")


@pytest.mark.asyncio
async def test_storage_per_gb_per_domain_override():
    eng = await _engine()
    async with get_session(eng) as session:
        await set_setting(
            session,
            "mail_quota_upgrade_scrip_per_gb",
            "tx-wtf",
            "50",
        )
        await session.commit()
        assert await get_quota_upgrade_price_per_gb(
            session, domain="tx.wtf"
        ) == Decimal("50")
        assert (
            await get_quota_upgrade_price_per_gb(session, domain="other.tld")
            == DEFAULT_QUOTA_UPGRADE_PER_GB_SCRIP
        )


@pytest.mark.asyncio
async def test_resolve_mailbox_sku_prefers_per_domain_over_default():
    from txwtf.core.billing import upsert_sku
    from txwtf.core.model import SKUKind

    eng = await _engine()
    async with get_session(eng) as session:
        # No SKUs configured at all → None.
        assert await resolve_mailbox_sku(session, "tx.wtf") is None

        # Default SKU only → returned for any domain.
        await upsert_sku(
            session,
            code="quota-mailbox-default",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Default mailbox",
            daily_scrip_cost=Decimal("5"),
        )
        await session.commit()
        sku = await resolve_mailbox_sku(session, "tx.wtf")
        assert sku is not None and sku.code == "quota-mailbox-default"

        # Per-domain SKU takes precedence.
        await upsert_sku(
            session,
            code="quota-mailbox-tx.wtf",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Tx mailbox",
            daily_scrip_cost=Decimal("9"),
        )
        await session.commit()
        sku = await resolve_mailbox_sku(session, "tx.wtf")
        assert sku is not None and sku.code == "quota-mailbox-tx.wtf"


@pytest.mark.asyncio
async def test_resolve_mailbox_sku_skips_disabled():
    from txwtf.core.billing import get_sku, upsert_sku
    from txwtf.core.model import SKUKind

    eng = await _engine()
    async with get_session(eng) as session:
        await upsert_sku(
            session,
            code="quota-mailbox-default",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Default mailbox",
            daily_scrip_cost=Decimal("5"),
        )
        await upsert_sku(
            session,
            code="quota-mailbox-tx.wtf",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Tx mailbox",
            daily_scrip_cost=Decimal("9"),
            enabled=False,
        )
        await session.commit()

        # Disabled per-domain SKU is skipped → default returned.
        sku = await resolve_mailbox_sku(session, "tx.wtf")
        assert sku is not None and sku.code == "quota-mailbox-default"
