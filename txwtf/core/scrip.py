"""
Scrip — TX.WTF utility token + daily quota contract billing engine.

Scrip is a regular currency in the existing bank: it is issued by the
``__bank__`` account (which carries the negative balance representing
total scrip in circulation, exactly like every other currency) and held
by per-user bank accounts.  All scrip movement goes through the
existing :class:`txwtf.core.bank.Bank` API — we never read or write
``LedgerEntry``/``Currency``/``BankAccount`` rows directly here.

Public API:

    ensure_scrip_currency(session, max_issuance=...)
    get_scrip_balance(session, user_id)
    get_scrip_runway_days(session, user_id)
    mint_scrip(session, user_id, amount, reason, related_id=None)
    debit_scrip(session, user_id, amount, reason, related_id=None)
    usd_cents_to_scrip(session, cents)
    scrip_to_usd_cents(session, amount)
    maybe_warn_low_scrip_balance(session, user_id)
    run_quota_contract_charges(session, today=None)

All functions are async. ``run_quota_contract_charges`` commits per
contract; the other helpers inherit Bank's commit semantics.
"""

from __future__ import annotations

import json
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from typing import List, Optional, Tuple

from sqlalchemy.exc import IntegrityError
from sqlmodel import select, func
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core import get_setting, get_setting_record


async def _sys_setting(session, *args, default):
    """Read a system-scoped scrip config setting without per-user ownership
    enforcement.  These are global config values (cents-per-scrip, grace
    days, etc.) that any authenticated session may read."""
    rec = await get_setting_record(
        session, *args, default=default, create=True, check_ownership=False
    )
    return rec.val if rec is not None else None


from txwtf.core.bank import Bank
from txwtf.core.db import SYSTEM_USER_ID
from txwtf.core.errors import BankError
from txwtf.core.model import (
    ContractStatus,
    EmailAddress,
    MailboxStatus,
    NotificationType,
    QuotaContract,
    QuotaContractCharge,
    ScripWarnState,
    SKUKind,
    User,
    UserFile,
)
from txwtf.core.notification import create_notification

logger = logging.getLogger(__name__)

SCRIP_SYMBOL = "SCRIP"
SCRIP_DESCRIPTION = (
    "TX.WTF system utility token. Internal-only currency used to pay "
    "daily quota contracts for mailboxes, aliases and storage upgrades."
)

# Admin-controlled reserve account.  Scrip-pack purchases (Square-funded)
# draw from this account; daily quota-contract debits flow into it.
# The balance here represents "service revenue collected as scrip ready
# to be re-issued to paying customers" — only when the reserve runs dry
# do we mint new scrip from ``__bank__``.
SCRIP_RESERVE_ACCOUNT = "__scrip_reserve__"

# Default low-balance warning thresholds (days of runway remaining).
DEFAULT_WARN_THRESHOLDS = [7, 3, 1]
# Default grace period (days) before an unfunded contract transitions
# from LAPSED to SUSPENDED.
DEFAULT_GRACE_DAYS = 3
# Default scrip pricing: 100 cents == 1 scrip ($1).
DEFAULT_CENTS_PER_SCRIP = 100
# Default max issuance for SCRIP. The __bank__ account is allowed to go
# this far negative in SCRIP. Override via globalsettings scrip/max_issuance.
DEFAULT_MAX_ISSUANCE = Decimal("100000000")  # 100M scrip


# ---------------------------------------------------------------------------
# Bootstrap
# ---------------------------------------------------------------------------


async def ensure_scrip_currency(
    session: AsyncSession,
    max_issuance: Optional[Decimal] = None,
) -> None:
    """Idempotently ensure the SCRIP currency exists in the bank.

    Creates the SCRIP currency via :meth:`Bank.create_currency`, which
    provisions the ``__bank__`` account's negative-balance allowance for
    SCRIP up to ``max_issuance`` — the cap on total scrip in circulation.
    All scrip ever issued comes out of ``__bank__``.

    Bootstrap is privileged: temporarily elevates the session to root
    (``__user_id = 0``) for the duration of the call so that ordinary
    user-context callers (e.g. ``/billing/scrip/balance``) don't need
    BankCurrencyCreate / BankAccountAllowNegative permissions.
    """
    bank = Bank(session)
    if SCRIP_SYMBOL in await bank.currencies():
        return
    # Elevate to root for system-level bootstrap.
    had_user = hasattr(session, "__user_id")
    saved_user = getattr(session, "__user_id", None)
    session.__user_id = 0
    try:
        if max_issuance is None:
            raw = await _sys_setting(
                session, "scrip", "max_issuance", default=str(DEFAULT_MAX_ISSUANCE)
            )
            try:
                max_issuance = Decimal(raw)
            except Exception:
                max_issuance = DEFAULT_MAX_ISSUANCE
        try:
            await bank.create_currency(
                symbol=SCRIP_SYMBOL,
                description=SCRIP_DESCRIPTION,
                max_issuance=Decimal(max_issuance),
                decimal_precision=2,
            )
        except BankError:
            # Race — another caller created it. Confirm and move on.
            if SCRIP_SYMBOL not in await bank.currencies():
                raise
    finally:
        if had_user:
            session.__user_id = saved_user
        else:
            try:
                del session.__user_id
            except AttributeError:
                pass


# ---------------------------------------------------------------------------
# Per-user account resolution (via Bank API only)
# ---------------------------------------------------------------------------


async def _username_for(session: AsyncSession, user_id: int) -> str:
    user = await session.get(User, user_id)
    if user is None or not user.username:
        raise ValueError(f"unknown user_id={user_id}")
    return user.username


async def _user_scrip_account_id(session: AsyncSession, user_id: int) -> int:
    """Return the user's primary bank-account id (named after their username),
    creating it via :meth:`Bank.account` if needed."""
    bank = Bank(session)
    username = await _username_for(session, user_id)
    return await bank.account(username)


async def _scrip_reserve_account_id(session: AsyncSession) -> int:
    """Return (creating if necessary) the admin-controlled scrip reserve
    account id.  All Square-funded scrip-pack purchases are sourced from
    here; daily quota charges accumulate here.

    Only ``__bank__`` mints new scrip; the reserve is replenished from
    ``__bank__`` only when it cannot cover an outgoing transfer.
    """
    bank = Bank(session)
    return await bank.account(SCRIP_RESERVE_ACCOUNT)


async def get_scrip_reserve_balance(session: AsyncSession) -> Decimal:
    """Return the current scrip balance held in the reserve account."""
    await ensure_scrip_currency(session)
    bank = Bank(session)
    rid = await _scrip_reserve_account_id(session)
    return await bank.balance(rid, SCRIP_SYMBOL)


# ---------------------------------------------------------------------------
# System treasury & platform fees (POST_TYPES feature 15)
# ---------------------------------------------------------------------------

# Platform-revenue account. Unlike ``__bank__`` (currency issuer, negative
# balance) and ``__scrip_reserve__`` (Square-funded buffer), ``__treasury__``
# holds a positive balance representing real platform revenue: tip/unlock/DM
# fees plus 100% of promotion spend. Monetized accounts are paid a share of
# this revenue (feature 16).
TREASURY_ACCOUNT = "__treasury__"

# GlobalSettings group + defaults for monetization/fees. All percentages are
# decimals in [0, 1]. Fees default to 0% (admins opt in to taking a cut).
MONETIZATION_SETTINGS_GROUP = "monetization"
MONETIZATION_SETTINGS_DEFAULTS = {
    "platform_tip_fee_percent": "0.0",
    "platform_unlock_fee_percent": "0.0",
    "platform_dm_unlock_fee_percent": "0.0",
    "revenue_share_percent": "0.20",
    "revenue_share_interval_hours": "24",
    "default_monetized": "false",
    "show_share_percent": "true",
    # Paid promotion tier prices (feature 6; durations/boosts are fixed in
    # PROMOTION_TIER_CONFIG below — only prices are admin-configurable).
    "promotion_basic_price": "100",
    "promotion_standard_price": "500",
    "promotion_premium_price": "2000",
    # Engagement score weights (feature 16; seeded here so the group is whole).
    "score_weight_views": "1.0",
    "score_weight_reactions": "3.0",
    "score_weight_replies": "5.0",
    "score_weight_tips": "10.0",
    "score_weight_unlocks": "10.0",
    "score_weight_posts": "2.0",
    "score_window_days": "30",
    # Tiered payouts (feature 16): an eligibility floor and score-threshold
    # tiers that scale a creator's proportional share by a multiplier. Empty
    # tiers + zero floor reproduce the flat proportional-by-score behaviour.
    "payout_min_score": "0",
    "payout_tiers": "[]",
}

# Settings the admin "Platform Fees" panel may write, with validation bounds.
# Each entry: (kind, min, max). kind is "percent" (0..1), "int" or "bool".
_MONETIZATION_WRITABLE = {
    "platform_tip_fee_percent": ("percent", Decimal("0"), Decimal("0.5")),
    "platform_unlock_fee_percent": ("percent", Decimal("0"), Decimal("0.5")),
    "platform_dm_unlock_fee_percent": ("percent", Decimal("0"), Decimal("0.5")),
    "revenue_share_percent": ("percent", Decimal("0"), Decimal("1")),
    "revenue_share_interval_hours": ("int", 1, 8760),
    "default_monetized": ("bool", None, None),
    "promotion_basic_price": ("scrip", Decimal("0"), Decimal("1000000000")),
    "promotion_standard_price": ("scrip", Decimal("0"), Decimal("1000000000")),
    "promotion_premium_price": ("scrip", Decimal("0"), Decimal("1000000000")),
    "payout_min_score": ("scrip", Decimal("0"), Decimal("1000000000")),
    "payout_tiers": ("json_tiers", None, None),
}

# Fixed config for each paid-promotion tier (feature 6): duration the boost
# lasts and the feed-algorithm score multiplier applied while active (used by
# feature 8). Prices live in GlobalSettings so admins can tune them.
PROMOTION_TIER_CONFIG = {
    "basic": {"duration_hours": 24, "boost": Decimal("1.5")},
    "standard": {"duration_hours": 72, "boost": Decimal("2.0")},
    "premium": {"duration_hours": 168, "boost": Decimal("3.0")},
}


@contextmanager
def _root_context(session: AsyncSession):
    """Temporarily elevate a session to the root user (``__user_id = 0``) so
    system-level bootstrap (account/setting creation) bypasses per-user
    permission checks. Restores the prior state on exit.

    The attribute is set with ``setattr``/``getattr`` and its literal name: a
    ``session.__user_id`` written inside a class body is name-mangled and would
    not be the attribute the permission helpers read.
    """
    had = hasattr(session, "__user_id")
    saved = getattr(session, "__user_id", None)
    setattr(session, "__user_id", SYSTEM_USER_ID)
    try:
        yield session
    finally:
        if had:
            setattr(session, "__user_id", saved)
        else:
            try:
                delattr(session, "__user_id")
            except AttributeError:
                pass


async def _treasury_account_id(session: AsyncSession) -> int:
    """Return (creating if necessary) the platform treasury account id."""
    bank = Bank(session)
    return await bank.account(TREASURY_ACCOUNT)


async def ensure_treasury_account(session: AsyncSession) -> int:
    """Idempotently create the ``__treasury__`` system account. Privileged:
    runs as root so startup seeding doesn't need bank-create permissions."""
    await ensure_scrip_currency(session)
    with _root_context(session):
        return await _treasury_account_id(session)


async def get_treasury_balance(session: AsyncSession) -> Decimal:
    """Return the current scrip balance held in the treasury account."""
    await ensure_scrip_currency(session)
    bank = Bank(session)
    with _root_context(session):
        tid = await _treasury_account_id(session)
        return await bank.balance(tid, SCRIP_SYMBOL)


async def ensure_monetization_settings(session: AsyncSession) -> None:
    """Idempotently seed default monetization/fee settings into GlobalSettings."""
    with _root_context(session):
        for key, default in MONETIZATION_SETTINGS_DEFAULTS.items():
            await _sys_setting(
                session, MONETIZATION_SETTINGS_GROUP, key, default=default
            )


async def get_monetization_settings(session: AsyncSession) -> dict:
    """Return all monetization settings as a dict of {key: value-string}."""
    out: dict = {}
    for key, default in MONETIZATION_SETTINGS_DEFAULTS.items():
        out[key] = await _sys_setting(
            session, MONETIZATION_SETTINGS_GROUP, key, default=default
        )
    return out


def parse_payout_tiers(raw) -> List[Tuple[Decimal, Decimal, str]]:
    """Parse the ``payout_tiers`` setting into a normalised tier list.

    Accepts either a JSON string or an already-decoded list of
    ``{"name", "min_score", "multiplier"}`` dicts. Returns a list of
    ``(min_score, multiplier, name)`` tuples sorted by ``min_score`` ascending.
    Raises ``ValueError`` if the payload is malformed or any entry has a
    negative ``min_score`` / non-positive ``multiplier``.
    """
    if raw is None or raw == "":
        return []
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            raise ValueError("payout_tiers must be valid JSON")
    if not isinstance(data, list):
        raise ValueError("payout_tiers must be a JSON list")

    tiers: List[Tuple[Decimal, Decimal, str]] = []
    for i, entry in enumerate(data):
        if not isinstance(entry, dict):
            raise ValueError("each payout tier must be an object")
        try:
            min_score = Decimal(str(entry.get("min_score", "0")))
            multiplier = Decimal(str(entry.get("multiplier", "1")))
        except Exception:
            raise ValueError("payout tier min_score/multiplier must be numbers")
        if min_score < 0:
            raise ValueError("payout tier min_score must be >= 0")
        if multiplier <= 0:
            raise ValueError("payout tier multiplier must be > 0")
        name = str(entry.get("name") or f"tier{i + 1}")
        tiers.append((min_score, multiplier, name))
    tiers.sort(key=lambda t: t[0])
    return tiers


def tier_for_score(
    score: Decimal, tiers: List[Tuple[Decimal, Decimal, str]]
) -> Tuple[Decimal, Optional[str]]:
    """Return ``(multiplier, name)`` for the highest tier whose ``min_score``
    does not exceed ``score``. Falls back to ``(Decimal("1"), None)`` when no
    tier matches (or none are configured)."""
    multiplier = Decimal("1")
    name: Optional[str] = None
    for min_score, mult, tier_name in tiers:  # tiers sorted ascending
        if score >= min_score:
            multiplier = mult
            name = tier_name
        else:
            break
    return multiplier, name


async def get_platform_fee_percent(session: AsyncSession, kind: str) -> Decimal:
    """Return the platform fee percentage (decimal 0..1) for the given source.

    ``kind`` is one of ``"tip"``, ``"unlock"``, ``"dm_unlock"``.
    """
    key = {
        "tip": "platform_tip_fee_percent",
        "unlock": "platform_unlock_fee_percent",
        "dm_unlock": "platform_dm_unlock_fee_percent",
    }.get(kind)
    if key is None:
        return Decimal("0")
    raw = await _sys_setting(
        session,
        MONETIZATION_SETTINGS_GROUP,
        key,
        default=MONETIZATION_SETTINGS_DEFAULTS[key],
    )
    try:
        pct = Decimal(str(raw))
    except Exception:
        return Decimal("0")
    if pct < 0:
        return Decimal("0")
    if pct > 1:
        return Decimal("1")
    return pct


def platform_fee_amount(amount: Decimal, fee_percent: Decimal) -> Decimal:
    """The platform's cut of ``amount`` at ``fee_percent``, to the 4-decimal scrip step.

    Computed at a fixed precision, as the other scrip conversions here are: under a
    lower ambient ``decimal`` precision the quantize would raise InvalidOperation.
    """
    with localcontext() as ctx:
        ctx.prec = 28
        return (Decimal(amount) * Decimal(fee_percent)).quantize(Decimal("0.0001"))


async def update_monetization_settings(session: AsyncSession, updates: dict) -> dict:
    """Validate and persist monetization/fee settings. Unknown keys are
    ignored. Raises ValueError on out-of-range values. Returns the full
    updated settings dict. Caller's session must hold ``SettingSet``."""
    from txwtf.core import set_setting

    for key, raw in updates.items():
        spec = _MONETIZATION_WRITABLE.get(key)
        if spec is None:
            continue
        kind, lo, hi = spec
        if kind == "percent":
            try:
                val = Decimal(str(raw))
            except Exception:
                raise ValueError(f"{key} must be a number")
            if val < lo or val > hi:
                raise ValueError(f"{key} must be between {lo} and {hi}")
            await set_setting(session, MONETIZATION_SETTINGS_GROUP, key, str(val))
        elif kind == "int":
            try:
                val_i = int(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{key} must be an integer")
            if val_i < lo or val_i > hi:
                raise ValueError(f"{key} must be between {lo} and {hi}")
            await set_setting(session, MONETIZATION_SETTINGS_GROUP, key, str(val_i))
        elif kind == "bool":
            s = str(raw).strip().lower()
            val_b = "true" if s in ("1", "true", "yes", "on") else "false"
            await set_setting(session, MONETIZATION_SETTINGS_GROUP, key, val_b)
        elif kind == "scrip":
            try:
                val_d = Decimal(str(raw))
            except Exception:
                raise ValueError(f"{key} must be a number")
            if val_d < lo or val_d > hi:
                raise ValueError(f"{key} must be between {lo} and {hi}")
            await set_setting(session, MONETIZATION_SETTINGS_GROUP, key, str(val_d))
        elif kind == "json_tiers":
            # Normalise + validate, then store the canonical JSON form.
            tiers = parse_payout_tiers(raw)
            canonical = json.dumps(
                [
                    {
                        "name": name,
                        "min_score": str(min_score),
                        "multiplier": str(multiplier),
                    }
                    for (min_score, multiplier, name) in tiers
                ]
            )
            await set_setting(session, MONETIZATION_SETTINGS_GROUP, key, canonical)
    return await get_monetization_settings(session)


async def get_promotion_tiers(session: AsyncSession) -> list:
    """Return the available paid-promotion tiers (feature 6) as a list of
    dicts ``{tier, price, duration_hours, boost}``. Prices come from
    GlobalSettings; durations and boosts are fixed in PROMOTION_TIER_CONFIG."""
    tiers = []
    for tier, cfg in PROMOTION_TIER_CONFIG.items():
        key = f"promotion_{tier}_price"
        raw = await _sys_setting(
            session,
            MONETIZATION_SETTINGS_GROUP,
            key,
            default=MONETIZATION_SETTINGS_DEFAULTS[key],
        )
        try:
            price = Decimal(str(raw))
        except Exception:
            price = Decimal(str(MONETIZATION_SETTINGS_DEFAULTS[key]))
        tiers.append(
            {
                "tier": tier,
                "price": price,
                "duration_hours": cfg["duration_hours"],
                "boost": cfg["boost"],
            }
        )
    return tiers


async def get_promotion_tier(session: AsyncSession, tier: str) -> Optional[dict]:
    """Return a single promotion tier dict (see :func:`get_promotion_tiers`)
    or ``None`` if ``tier`` is not a recognized tier name."""
    if tier not in PROMOTION_TIER_CONFIG:
        return None
    for t in await get_promotion_tiers(session):
        if t["tier"] == tier:
            return t
    return None


async def get_treasury_revenue_breakdown(
    session: AsyncSession, hours: int = 720
) -> dict:
    """Return platform revenue by source over the trailing ``hours`` window.

    Revenue is derived from the dedicated tables' fee columns (the bank
    ledger has no per-entry reason), giving an exact breakdown:

    - tip fees          → ``SUM(PostTip.fee_amount)``
    - unlock fees       → ``SUM(PostUnlock.fee_amount)``
    - DM unlock fees    → ``SUM(DMUnlock.fee_amount)``
    - promotions        → ``SUM(PostPromotion.amount_paid)`` (100% to treasury)
    """
    from txwtf.core.model import PostTip, PostUnlock, DMUnlock, PostPromotion

    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    zero = Decimal("0")

    async def _sum(column, ts_column, model) -> Decimal:
        stmt = select(func.coalesce(func.sum(column), zero)).where(ts_column >= cutoff)
        result = await session.scalar(stmt)
        return Decimal(str(result)) if result is not None else zero

    tip_fees = await _sum(PostTip.fee_amount, PostTip.created_at, PostTip)
    unlock_fees = await _sum(PostUnlock.fee_amount, PostUnlock.created_at, PostUnlock)
    dm_unlock_fees = await _sum(DMUnlock.fee_amount, DMUnlock.created_at, DMUnlock)
    promotions = await _sum(
        PostPromotion.amount_paid, PostPromotion.created_at, PostPromotion
    )
    total = tip_fees + unlock_fees + dm_unlock_fees + promotions

    return {
        "hours": hours,
        "tip_fees": str(tip_fees),
        "unlock_fees": str(unlock_fees),
        "dm_unlock_fees": str(dm_unlock_fees),
        "promotions": str(promotions),
        "total": str(total),
    }


# ---------------------------------------------------------------------------
# Pricing helpers (USD cents <-> scrip)
# ---------------------------------------------------------------------------


async def _cents_per_scrip(session: AsyncSession) -> int:
    raw = await _sys_setting(
        session, "scrip", "cents_per_scrip", default=str(DEFAULT_CENTS_PER_SCRIP)
    )
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_CENTS_PER_SCRIP


async def usd_cents_to_scrip(session: AsyncSession, cents: int) -> Decimal:
    cps = await _cents_per_scrip(session)
    with localcontext() as ctx:
        ctx.prec = 28
        return (Decimal(int(cents)) / Decimal(cps)).quantize(Decimal("0.0001"))


async def scrip_to_usd_cents(session: AsyncSession, amount: Decimal) -> int:
    cps = await _cents_per_scrip(session)
    with localcontext() as ctx:
        ctx.prec = 28
        return int((Decimal(amount) * Decimal(cps)).quantize(Decimal("1")))


async def get_warn_thresholds(session: AsyncSession) -> List[int]:
    raw = await _sys_setting(
        session,
        "scrip",
        "warn_thresholds_days",
        default=",".join(str(t) for t in DEFAULT_WARN_THRESHOLDS),
    )
    out: List[int] = []
    for tok in (raw or "").split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            out.append(int(tok))
        except ValueError:
            continue
    if not out:
        return list(DEFAULT_WARN_THRESHOLDS)
    out.sort(reverse=True)
    return out


async def get_grace_days(session: AsyncSession) -> int:
    raw = await _sys_setting(
        session, "scrip", "grace_days", default=str(DEFAULT_GRACE_DAYS)
    )
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEFAULT_GRACE_DAYS


# ---------------------------------------------------------------------------
# Balance + transfer primitives (Bank API only)
# ---------------------------------------------------------------------------


async def get_scrip_balance(session: AsyncSession, user_id: int) -> Decimal:
    """Return the user's primary-account scrip balance via :class:`Bank`."""
    await ensure_scrip_currency(session)
    bank = Bank(session)
    acct_id = await _user_scrip_account_id(session, user_id)
    return await bank.balance(acct_id, SCRIP_SYMBOL)


async def mint_scrip(
    session: AsyncSession,
    user_id: int,
    amount: Decimal,
    reason: str,
    related_id: Optional[int] = None,
) -> None:
    """Mint scrip into a user's primary account by transferring from
    ``__bank__``.  All scrip in circulation is sourced from ``__bank__``'s
    negative balance (capped by SCRIP max_issuance)."""
    if amount <= 0:
        raise ValueError("scrip mint amount must be positive")
    await ensure_scrip_currency(session)
    bank = Bank(session)
    bank_id = await bank.get_bank_account_id()
    user_acct = await _user_scrip_account_id(session, user_id)
    await bank.transfer(bank_id, user_acct, Decimal(amount), SCRIP_SYMBOL)
    # Top-ups always re-arm the warn ladder.
    await _clear_scrip_warn_state(session, user_id)
    logger.info(
        "scrip mint user=%s amount=%s reason=%s related_id=%s",
        user_id,
        amount,
        reason,
        related_id,
    )


async def debit_scrip(
    session: AsyncSession,
    user_id: int,
    amount: Decimal,
    reason: str,
    related_id: Optional[int] = None,
) -> None:
    """Burn scrip from a user's primary account by transferring back to
    ``__bank__``."""
    if amount <= 0:
        raise ValueError("scrip debit amount must be positive")
    await ensure_scrip_currency(session)
    bank = Bank(session)
    bank_id = await bank.get_bank_account_id()
    user_acct = await _user_scrip_account_id(session, user_id)
    await bank.transfer(user_acct, bank_id, Decimal(amount), SCRIP_SYMBOL)
    logger.info(
        "scrip debit user=%s amount=%s reason=%s related_id=%s",
        user_id,
        amount,
        reason,
        related_id,
    )


# ---------------------------------------------------------------------------
# Reserve-aware mint / burn used by Square-paid scrip packs and daily
# quota-contract charges.
# ---------------------------------------------------------------------------


async def credit_user_from_reserve(
    session: AsyncSession,
    user_id: int,
    amount: Decimal,
    reason: str,
    related_id: Optional[int] = None,
) -> Decimal:
    """Credit ``amount`` SCRIP to ``user_id`` sourced from the admin
    reserve account (``__scrip_reserve__``).

    If the reserve does not hold enough scrip, the shortfall is minted
    from ``__bank__`` into the reserve first, then transferred to the
    user.  Returns the amount minted from ``__bank__`` (zero when the
    reserve fully covered the credit).
    """
    if amount <= 0:
        raise ValueError("scrip credit amount must be positive")
    await ensure_scrip_currency(session)

    bank = Bank(session)
    bank_id = await bank.get_bank_account_id()
    reserve_id = await _scrip_reserve_account_id(session)
    user_acct = await _user_scrip_account_id(session, user_id)

    amount = Decimal(amount)
    reserve_bal = await bank.balance(reserve_id, SCRIP_SYMBOL)
    minted = Decimal("0")
    if reserve_bal < amount:
        with localcontext() as ctx:
            ctx.prec = 28
            minted = (amount - reserve_bal).quantize(Decimal("0.0001"))
        await bank.transfer(bank_id, reserve_id, minted, SCRIP_SYMBOL)

    await bank.transfer(reserve_id, user_acct, amount, SCRIP_SYMBOL)
    await _clear_scrip_warn_state(session, user_id)
    logger.info(
        "scrip credit-from-reserve user=%s amount=%s minted=%s reason=%s "
        "related_id=%s",
        user_id,
        amount,
        minted,
        reason,
        related_id,
    )
    return minted


async def debit_user_to_reserve(
    session: AsyncSession,
    user_id: int,
    amount: Decimal,
    reason: str,
    related_id: Optional[int] = None,
) -> None:
    """Move ``amount`` SCRIP from a user's primary account into the
    admin reserve account.  Used by daily quota-contract charges and
    refund claw-backs so that scrip collected from service charges is
    available to satisfy future scrip-pack purchases without minting."""
    if amount <= 0:
        raise ValueError("scrip debit amount must be positive")
    await ensure_scrip_currency(session)
    bank = Bank(session)
    reserve_id = await _scrip_reserve_account_id(session)
    user_acct = await _user_scrip_account_id(session, user_id)
    await bank.transfer(user_acct, reserve_id, Decimal(amount), SCRIP_SYMBOL)
    logger.info(
        "scrip debit-to-reserve user=%s amount=%s reason=%s related_id=%s",
        user_id,
        amount,
        reason,
        related_id,
    )


# ---------------------------------------------------------------------------
# Warn-state ladder
# ---------------------------------------------------------------------------


async def _get_or_create_warn_state(
    session: AsyncSession, user_id: int
) -> ScripWarnState:
    stmt = select(ScripWarnState).where(ScripWarnState.user_id == user_id)
    row = (await session.exec(stmt)).first()
    if row is not None:
        return row
    row = ScripWarnState(user_id=user_id, last_warned_threshold=None)
    session.add(row)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        row = (await session.exec(stmt)).first()
        if row is None:
            raise
    return row


async def _clear_scrip_warn_state(session: AsyncSession, user_id: int) -> None:
    stmt = select(ScripWarnState).where(ScripWarnState.user_id == user_id)
    row = (await session.exec(stmt)).first()
    if row is None:
        return
    row.last_warned_threshold = None
    row.last_warned_time = None
    session.add(row)
    await session.flush()


async def _user_total_daily_burn(session: AsyncSession, user_id: int) -> Decimal:
    stmt = select(func.sum(QuotaContract.daily_scrip_cost)).where(
        QuotaContract.user_id == user_id,
        QuotaContract.status.in_([ContractStatus.ACTIVE, ContractStatus.LAPSED]),
    )
    val = await session.scalar(stmt)
    return Decimal(val or 0)


async def get_scrip_runway_days(session: AsyncSession, user_id: int) -> Optional[int]:
    """Integer days of scrip runway (balance / daily burn).  ``None`` when
    the user has no active/lapsed contracts; ``0`` when contracts exist but
    balance is non-positive."""
    burn = await _user_total_daily_burn(session, user_id)
    if burn <= 0:
        return None
    balance = await get_scrip_balance(session, user_id)
    if balance <= 0:
        return 0
    return int((balance / burn).to_integral_value(rounding="ROUND_FLOOR"))


async def maybe_warn_low_scrip_balance(
    session: AsyncSession, user_id: int
) -> Optional[int]:
    """If the user has crossed below the next un-warned threshold, emit a
    notification and update their warn-state.  Returns the threshold that
    fired, or ``None`` if no notification was sent."""
    runway = await get_scrip_runway_days(session, user_id)
    if runway is None:
        return None
    thresholds = await get_warn_thresholds(session)
    state = await _get_or_create_warn_state(session, user_id)
    last = state.last_warned_threshold

    candidate: Optional[int] = None
    for t in thresholds:  # already sorted descending
        if runway <= t and (last is None or t < last):
            candidate = t
            break

    if candidate is None:
        return None

    balance = await get_scrip_balance(session, user_id)
    burn = await _user_total_daily_burn(session, user_id)
    msg = (
        f"Scrip balance low: ~{runway} day(s) of runway remaining "
        f"(balance {balance} SCRIP, daily cost {burn} SCRIP). "
        "Top up to keep your services active."
    )
    await create_notification(
        session,
        user_id=user_id,
        notification_type=NotificationType.SCRIP_LOW_BALANCE,
        message=msg,
        related_type="scrip",
        extra_data={
            "runway_days": runway,
            "threshold_days": candidate,
            "balance": str(balance),
            "daily_burn": str(burn),
        },
    )
    state.last_warned_threshold = candidate
    state.last_warned_time = datetime.now(timezone.utc)
    session.add(state)
    await session.flush()
    return candidate


# ---------------------------------------------------------------------------
# Daily quota-contract charge job
# ---------------------------------------------------------------------------


def _midnight_utc(dt: Optional[datetime] = None) -> datetime:
    if dt is None:
        dt = datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0)


async def _set_linked_mailbox_status(
    session: AsyncSession,
    contract: QuotaContract,
    new_status: MailboxStatus,
) -> None:
    """When a quota contract changes state, propagate to the linked
    EmailAddress so the mailbox API can refuse access to suspended
    mailboxes.

    Only applies to QUOTA_MAILBOX contracts that are linked to a real
    EmailAddress row; alias / quota-upgrade SKUs are left alone.
    Refuses to clobber DELETED mailboxes.
    """
    if contract.email_address_id is None:
        return
    if contract.sku_kind != SKUKind.QUOTA_MAILBOX:
        return
    addr = await session.get(EmailAddress, contract.email_address_id)
    if addr is None or addr.status == MailboxStatus.DELETED:
        return
    if addr.status == new_status:
        return
    addr.status = new_status
    session.add(addr)


# ---------------------------------------------------------------------------
# Attachment quota — usage + metered cost helpers
# ---------------------------------------------------------------------------


_BYTES_PER_GB = Decimal(1024 * 1024 * 1024)


async def compute_user_attachment_usage_bytes(
    session: AsyncSession, user_id: int
) -> int:
    """Return total bytes of non-deleted ``UserFile`` rows owned by
    ``user_id``. Files marked ``deleted=True`` and globally-shared system
    files (``user_id=0``) are excluded; the latter aren't billed against
    any user."""
    stmt = select(func.coalesce(func.sum(UserFile.file_size), 0)).where(
        UserFile.user_id == user_id,
        UserFile.deleted == False,  # noqa: E712 - SQL boolean compare
    )
    total = (await session.exec(stmt)).one()
    # SQLAlchemy may return a Decimal, int, or a 1-tuple depending on
    # dialect / driver.
    if isinstance(total, tuple):
        total = total[0]
    return int(total or 0)


def _contract_params(contract: QuotaContract) -> dict:
    import json

    try:
        data = json.loads(contract.params_json or "{}")
        return data if isinstance(data, dict) else {}
    except (ValueError, TypeError):
        return {}


def _attachment_overage_charge(
    usage_bytes: int,
    *,
    base_daily: Decimal,
    included_gb: Decimal,
    overage_per_gb: Decimal,
) -> Decimal:
    """Compute the actual daily charge for a QUOTA_USER_ATTACHMENT
    contract: ``base_daily`` plus ``ceil(usage_gb - included_gb)``
    rounded up to the next whole GB, times ``overage_per_gb``.

    All math is done in :class:`~decimal.Decimal` to keep the scrip
    ledger exact.
    """
    if usage_bytes <= 0 or overage_per_gb <= 0:
        return base_daily
    usage_gb = Decimal(usage_bytes) / _BYTES_PER_GB
    over = usage_gb - included_gb
    if over <= 0:
        return base_daily
    # Round up to next whole GB so a 1.01 GB user pays for 2 GB overage.
    whole_over = int(over)
    if Decimal(whole_over) < over:
        whole_over += 1
    return base_daily + (Decimal(whole_over) * overage_per_gb)


async def _resolve_daily_charge(
    session: AsyncSession, contract: QuotaContract
) -> Decimal:
    """Return the actual amount to debit for this charge run.

    For most SKU kinds this is just ``contract.daily_scrip_cost``. For
    ``QUOTA_USER_ATTACHMENT`` it is a metered amount that combines the
    contract's stored base daily cost with an overage rate read from
    ``params_json``.
    """
    base = Decimal(contract.daily_scrip_cost or 0)
    if contract.sku_kind != SKUKind.QUOTA_USER_ATTACHMENT:
        return base
    params = _contract_params(contract)
    try:
        included_gb = Decimal(str(params.get("included_gb", "0")))
    except Exception:
        included_gb = Decimal(0)
    try:
        overage_per_gb = Decimal(str(params.get("overage_per_gb", "0")))
    except Exception:
        overage_per_gb = Decimal(0)
    usage = await compute_user_attachment_usage_bytes(session, contract.user_id)
    return _attachment_overage_charge(
        usage,
        base_daily=base,
        included_gb=included_gb,
        overage_per_gb=overage_per_gb,
    )


async def _charge_one_contract(
    session: AsyncSession,
    contract: QuotaContract,
    charge_date: datetime,
) -> bool:
    """Try to charge a single contract for ``charge_date``. Returns True iff
    the contract was actually billed.  Idempotent on
    ``(contract_id, charge_date)``."""
    existing_stmt = select(QuotaContractCharge).where(
        QuotaContractCharge.contract_id == contract.id,
        QuotaContractCharge.charge_date == charge_date,
    )
    existing = (await session.exec(existing_stmt)).first()
    if existing is not None and existing.success:
        return False

    # For metered SKUs (e.g. attachment storage) the actual daily
    # charge depends on current usage; ``_resolve_daily_charge`` does
    # the math and falls back to ``contract.daily_scrip_cost`` for
    # all other SKU kinds.
    todays_charge = await _resolve_daily_charge(session, contract)

    balance = await get_scrip_balance(session, contract.user_id)
    if balance < todays_charge:
        # Insufficient funds — record failed charge, transition to LAPSED.
        if existing is None:
            row = QuotaContractCharge(
                contract_id=contract.id,
                charge_date=charge_date,
                scrip_cost=todays_charge,
                success=False,
                error="insufficient_scrip",
            )
            session.add(row)
        else:
            existing.error = "insufficient_scrip"
            session.add(existing)

        if contract.status == ContractStatus.ACTIVE:
            contract.status = ContractStatus.LAPSED
            contract.lapsed_since = charge_date
            session.add(contract)
            await create_notification(
                session,
                user_id=contract.user_id,
                notification_type=NotificationType.SCRIP_CONTRACT_LAPSED,
                message=(
                    f"Service '{contract.sku_code}' has lapsed — insufficient "
                    f"scrip for today's charge of {todays_charge} SCRIP."
                ),
                related_id=contract.id,
                related_type="quota_contract",
            )

        grace = await get_grace_days(session)
        lapsed_since = contract.lapsed_since
        if lapsed_since is not None and lapsed_since.tzinfo is None:
            lapsed_since = lapsed_since.replace(tzinfo=timezone.utc)
        if (
            contract.status == ContractStatus.LAPSED
            and lapsed_since is not None
            and (charge_date - lapsed_since).days >= grace
        ):
            contract.status = ContractStatus.SUSPENDED
            contract.suspended_time = charge_date
            session.add(contract)
            await _set_linked_mailbox_status(
                session,
                contract,
                MailboxStatus.SUSPENDED,
            )
            await create_notification(
                session,
                user_id=contract.user_id,
                notification_type=NotificationType.SCRIP_CONTRACT_SUSPENDED,
                message=(
                    f"Service '{contract.sku_code}' has been suspended after "
                    f"{grace} day(s) without payment."
                ),
                related_id=contract.id,
                related_type="quota_contract",
            )
        return False

    # Sufficient balance — debit and mark contract active again. A
    # zero-cost charge (e.g. attachment usage under the included
    # allowance) skips the debit but still records an audit row so the
    # daily charger advances ``last_charged_date``.
    if todays_charge > 0:
        await debit_user_to_reserve(
            session,
            user_id=contract.user_id,
            amount=todays_charge,
            reason="quota_contract_daily",
            related_id=contract.id,
        )
    if existing is None:
        row = QuotaContractCharge(
            contract_id=contract.id,
            charge_date=charge_date,
            scrip_cost=todays_charge,
            success=True,
        )
        session.add(row)
    else:
        existing.success = True
        existing.error = None
        session.add(existing)

    was_lapsed = contract.status == ContractStatus.LAPSED
    was_suspended = contract.status == ContractStatus.SUSPENDED
    contract.last_charged_date = charge_date
    if contract.status in (ContractStatus.LAPSED, ContractStatus.SUSPENDED):
        contract.status = ContractStatus.ACTIVE
        contract.lapsed_since = None
        contract.suspended_time = None
        # Mailbox may have been flipped to SUSPENDED on a prior pass; bring
        # it back regardless of which intermediate state we observed.
        await _set_linked_mailbox_status(
            session,
            contract,
            MailboxStatus.ACTIVE,
        )
        if was_lapsed:
            await create_notification(
                session,
                user_id=contract.user_id,
                notification_type=NotificationType.SCRIP_CONTRACT_RESUMED,
                message=(
                    f"Service '{contract.sku_code}' resumed after successful "
                    "scrip top-up."
                ),
                related_id=contract.id,
                related_type="quota_contract",
            )
    session.add(contract)
    return True


async def run_quota_contract_charges(
    session: AsyncSession, today: Optional[datetime] = None
) -> dict:
    """Charge all ACTIVE/LAPSED quota contracts for the given day.

    Idempotent on ``(contract_id, charge_date)``.  Commits per-contract so a
    mid-run crash leaves a coherent ledger.
    """
    await ensure_scrip_currency(session)
    charge_date = _midnight_utc(today)
    stmt = select(QuotaContract).where(
        QuotaContract.status.in_([ContractStatus.ACTIVE, ContractStatus.LAPSED]),
    )
    contracts = list((await session.exec(stmt)).all())

    summary = {
        "examined": len(contracts),
        "charged": 0,
        "skipped": 0,
        "lapsed": 0,
        "suspended": 0,
        "errors": 0,
    }
    affected_users = set()
    for contract in contracts:
        if (
            contract.last_charged_date is not None
            and contract.last_charged_date >= charge_date
        ):
            summary["skipped"] += 1
            continue
        affected_users.add(contract.user_id)
        try:
            charged = await _charge_one_contract(session, contract, charge_date)
            if charged:
                summary["charged"] += 1
            else:
                if contract.status == ContractStatus.SUSPENDED:
                    summary["suspended"] += 1
                elif contract.status == ContractStatus.LAPSED:
                    summary["lapsed"] += 1
            await session.commit()
        except Exception:
            summary["errors"] += 1
            logger.exception("quota_contract_charge failed contract_id=%s", contract.id)
            await session.rollback()

    for user_id in affected_users:
        try:
            await maybe_warn_low_scrip_balance(session, user_id)
            await session.commit()
        except Exception:
            await session.rollback()
            logger.exception("scrip warn failed user_id=%s", user_id)

    return summary
