"""Tests for GlobalSettings.val TEXT column – ensures long values survive round-trip."""

from __future__ import annotations

import pytest

from txwtf.core import get_setting, set_setting
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.mailinabox import MailInABoxConfig, save_miab_config_to_settings


async def _engine():
    eng = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    return eng


# The 34 real domains that were failing at 506 characters.
PROD_DOMAINS = [
    "jriv.us",
    "elementzero.com",
    "b4xp.com",
    "tvb4.com",
    "atxcf.com",
    "xs.atxcf.sx",
    "xs2.atxcf.sx",
    "xi.atxcf.sx",
    "tx.wtf",
    "ncviz.com",
    "qe0.com",
    "mthdjnl.com",
    "ncvis.com",
    "atxcf.sx",
    "cfze.co",
    "cfze.net",
    "cfze.org",
    "cfze.xyz",
    "cfze.tech",
    "cfze.io",
    "cryptofield.us",
    "mcviz.net",
    "mcviz.org",
    "ncviz.net",
    "ncviz.org",
    "txwtf.com",
    "xi.atxcf.com",
    "xs.atxcf.com",
    "xs2.atxcf.com",
    "ncviz.xyz",
    "ncviz.tech",
    "ncviz.io",
    "mcviz.com",
    "mcviz.io",
]


@pytest.mark.asyncio
async def test_setting_stores_long_value():
    """A plain setting value longer than 256 chars must be stored and retrieved intact."""
    eng = await _engine()
    long_val = "x" * 600
    async with get_session(eng) as session:
        await set_setting(session, "long_test", long_val)
        result = await get_setting(session, "long_test")
        assert result == long_val
        assert len(result) == 600


@pytest.mark.asyncio
async def test_managed_domains_round_trip():
    """save_miab_config_to_settings must handle the real 34-domain list (506 chars)."""
    eng = await _engine()
    config = MailInABoxConfig(
        api_url="https://mx.example.com",
        admin_email="admin@example.com",
        admin_password="secret",
        default_domain="tx.wtf",
        managed_domains=list(PROD_DOMAINS),
    )
    async with get_session(eng) as session:
        await save_miab_config_to_settings(session, config)
        await session.commit()

    async with get_session(eng) as session:
        stored = await get_setting(session, "miab", "managed_domains")
        domains = stored.split(",")
        assert domains == PROD_DOMAINS
        assert len(stored) > 256  # confirms the old limit would have failed


@pytest.mark.asyncio
async def test_setting_hierarchical_long_value():
    """Hierarchical (parent/child) settings also support long values."""
    eng = await _engine()
    long_val = "y" * 1024
    async with get_session(eng) as session:
        await set_setting(session, "parent", "child", long_val)
        result = await get_setting(session, "parent", "child")
        assert result == long_val
