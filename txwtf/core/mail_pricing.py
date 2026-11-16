"""SCRIP pricing for one-time mail-administration operations.

Daily quota-contract charging lives in ``billing.py`` / ``scrip.py``.
This module owns the *one-time* SCRIP costs that gate mail-related
self-service actions:

* creating a new forwarding alias on a mailbox you own
* upgrading the storage quota on a mailbox you own

It also owns the lookup of *per-domain* daily mailbox SKUs used by the
provisioning flow to attach a :class:`QuotaContract` to a freshly
created mailbox.

Prices are configurable via the ``GlobalSettings`` table (so admins can
adjust them without a redeploy) and may optionally be overridden on a
per-domain basis via ``<key>_<domain>`` settings. Mailbox daily rates
use :class:`BillingSKU` rows named ``quota-mailbox-<domain>`` with the
fallback ``quota-mailbox-default``. Defaults are intentionally
non-trivial ("a sizeable amount") so aliases become a tradable scarce
resource — they can be transferred along with their parent mailbox via
the mailbox marketplace.

All public functions are *additive* and idempotent w.r.t. the alias /
mailbox row they're charging for; callers are responsible for creating
the EmailAddress row, calling the SCRIP charger, then committing the
session in one transaction.
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core import get_setting
from txwtf.core.errors import SettingsError
from txwtf.core.scrip import debit_user_to_reserve, get_scrip_balance
from txwtf.core.codes import ErrorCode
from txwtf.core.errors import TXWTFError

logger = logging.getLogger(__name__)


# Setting keys --------------------------------------------------------------

ALIAS_CREATE_PRICE_KEY = "mail_alias_create_scrip_price"
QUOTA_UPGRADE_PRICE_PER_GB_KEY = "mail_quota_upgrade_scrip_per_gb"


def _domain_key_suffix(domain: str) -> str:
    """Convert a domain to a settings-key-safe identifier.

    Settings names are validated against an identifier regex that
    forbids dots and limits each segment to 31 chars. We swap dots →
    dashes so ``tx.wtf`` becomes ``tx-wtf``.
    """
    return (domain or "").lower().replace(".", "-")


def alias_create_price_key(domain: Optional[str]) -> tuple:
    """Return the (nested) setting-key tuple for alias pricing.

    A non-empty ``domain`` is stored as a child setting under
    :data:`ALIAS_CREATE_PRICE_KEY` so the dotted-domain stays under the
    31-char-per-segment limit (e.g. the parent is
    ``mail_alias_create_scrip_price`` and the child is ``tx-wtf``).
    """
    if not domain:
        return (ALIAS_CREATE_PRICE_KEY,)
    return (ALIAS_CREATE_PRICE_KEY, _domain_key_suffix(domain))


def quota_upgrade_price_key(domain: Optional[str]) -> tuple:
    """Return the (nested) setting-key tuple for storage pricing."""
    if not domain:
        return (QUOTA_UPGRADE_PRICE_PER_GB_KEY,)
    return (QUOTA_UPGRADE_PRICE_PER_GB_KEY, _domain_key_suffix(domain))


# SKU naming convention for per-domain mailbox pricing ----------------------
#
# Mailbox provisioning resolves the daily-debit SKU by looking up
# ``quota-mailbox-<domain>`` first, then ``quota-mailbox-default`` as
# a fallback. If neither exists or both are disabled, the mailbox is
# provisioned without a :class:`QuotaContract` (free tier).
MAILBOX_SKU_PREFIX = "quota-mailbox-"
MAILBOX_DEFAULT_SKU_CODE = "quota-mailbox-default"


def mailbox_sku_code(domain: Optional[str]) -> str:
    """Return the canonical SKU code for the given domain (or default)."""
    if not domain:
        return MAILBOX_DEFAULT_SKU_CODE
    return f"{MAILBOX_SKU_PREFIX}{domain.lower()}"


# Defaults ------------------------------------------------------------------
#
# Aliases are sticky resources tied to a domain — making them cost
# enough that they're worth selling alongside a mailbox keeps the
# marketplace interesting and discourages spam-alias creation. 500
# SCRIP ≈ $5 at the default 1¢ scrip rate; adjust via settings.
DEFAULT_ALIAS_CREATE_PRICE_SCRIP = Decimal("500")
DEFAULT_QUOTA_UPGRADE_PER_GB_SCRIP = Decimal("200")


# ---------------------------------------------------------------------------
# Price lookups
# ---------------------------------------------------------------------------


async def _get_decimal_setting(
    session: AsyncSession, key, default: Decimal
) -> Optional[Decimal]:
    """Return the decimal value of a setting, or ``None`` if unset.

    ``key`` may be a single string or a tuple of nested path
    components. ``default`` is only returned as the fallback when the
    raw setting value is unparseable but present — a missing key or
    empty string returns ``None`` so callers can distinguish "unset"
    from "explicitly zero/default".
    """
    if isinstance(key, (list, tuple)):
        try:
            raw = await get_setting(session, *key, default=None)
        except SettingsError:
            raw = None
    else:
        try:
            raw = await get_setting(session, key, default=None)
        except SettingsError:
            raw = None
    if raw is None or raw == "":
        return None
    try:
        val = Decimal(str(raw))
        if val < 0:
            return default
        return val
    except Exception:
        return default


async def get_alias_create_price(
    session: AsyncSession, domain: Optional[str] = None
) -> Decimal:
    """Return the SCRIP cost to create one new alias on ``domain``.

    Resolution order:
    1. ``mail_alias_create_scrip_price_<domain>`` (per-domain override)
    2. ``mail_alias_create_scrip_price`` (global)
    3. :data:`DEFAULT_ALIAS_CREATE_PRICE_SCRIP`
    """
    if domain:
        per_domain = await _get_decimal_setting(
            session,
            alias_create_price_key(domain),
            DEFAULT_ALIAS_CREATE_PRICE_SCRIP,
        )
        if per_domain is not None:
            return per_domain
    raw = await get_setting(
        session,
        ALIAS_CREATE_PRICE_KEY,
        default=str(DEFAULT_ALIAS_CREATE_PRICE_SCRIP),
    )
    try:
        val = Decimal(str(raw))
        if val < 0:
            return DEFAULT_ALIAS_CREATE_PRICE_SCRIP
        return val
    except Exception:
        return DEFAULT_ALIAS_CREATE_PRICE_SCRIP


async def get_quota_upgrade_price_per_gb(
    session: AsyncSession, domain: Optional[str] = None
) -> Decimal:
    """Return the SCRIP cost to add one GB of storage to a mailbox on
    ``domain``.

    Resolution order:
    1. ``mail_quota_upgrade_scrip_per_gb_<domain>`` (per-domain override)
    2. ``mail_quota_upgrade_scrip_per_gb`` (global)
    3. :data:`DEFAULT_QUOTA_UPGRADE_PER_GB_SCRIP`
    """
    if domain:
        per_domain = await _get_decimal_setting(
            session,
            quota_upgrade_price_key(domain),
            DEFAULT_QUOTA_UPGRADE_PER_GB_SCRIP,
        )
        if per_domain is not None:
            return per_domain
    raw = await get_setting(
        session,
        QUOTA_UPGRADE_PRICE_PER_GB_KEY,
        default=str(DEFAULT_QUOTA_UPGRADE_PER_GB_SCRIP),
    )
    try:
        val = Decimal(str(raw))
        if val < 0:
            return DEFAULT_QUOTA_UPGRADE_PER_GB_SCRIP
        return val
    except Exception:
        return DEFAULT_QUOTA_UPGRADE_PER_GB_SCRIP


# ---------------------------------------------------------------------------
# Charge helpers
# ---------------------------------------------------------------------------


async def charge_for_alias_creation(
    session: AsyncSession,
    user_id: int,
    alias_email_address_id: Optional[int] = None,
    domain: Optional[str] = None,
) -> Decimal:
    """Debit the alias-creation price from ``user_id``.

    Raises ``TXWTFError(GenericError)`` if the user's balance is
    below the configured price. Returns the amount charged (zero if
    the price is configured to zero, in which case no transfer is
    posted).
    """
    price = await get_alias_create_price(session, domain=domain)
    if price == 0:
        return price
    balance = await get_scrip_balance(session, user_id)
    if balance < price:
        raise TXWTFError(
            ErrorCode.GenericError,
            f"Insufficient scrip: alias creation requires {price} SCRIP "
            f"(balance: {balance})",
        )
    await debit_user_to_reserve(
        session,
        user_id,
        price,
        reason="mail_alias_create",
        related_id=alias_email_address_id,
    )
    return price


async def charge_for_quota_upgrade(
    session: AsyncSession,
    user_id: int,
    address_id: int,
    gb_added: int,
    domain: Optional[str] = None,
) -> Decimal:
    """Debit ``gb_added`` × per-GB price from ``user_id``.

    ``gb_added`` must be a positive integer (rounded by the caller).
    Returns the SCRIP amount charged.
    """
    if gb_added <= 0:
        raise TXWTFError(
            ErrorCode.GenericError,
            "quota upgrade size must be at least 1 GB",
        )
    per_gb = await get_quota_upgrade_price_per_gb(session, domain=domain)
    total = Decimal(gb_added) * per_gb
    if total == 0:
        return total
    balance = await get_scrip_balance(session, user_id)
    if balance < total:
        raise TXWTFError(
            ErrorCode.GenericError,
            f"Insufficient scrip: quota upgrade of {gb_added} GB requires "
            f"{total} SCRIP (balance: {balance})",
        )
    await debit_user_to_reserve(
        session,
        user_id,
        total,
        reason="mail_quota_upgrade",
        related_id=address_id,
    )
    return total


# ---------------------------------------------------------------------------
# Mailbox daily-debit SKU resolution
# ---------------------------------------------------------------------------


async def resolve_mailbox_sku(session: AsyncSession, domain: str):
    """Return the enabled :class:`BillingSKU` that prices a new mailbox
    on ``domain``, or ``None`` if neither a per-domain SKU nor a
    default SKU is configured.

    Lookup order:
    1. ``quota-mailbox-<domain>``
    2. ``quota-mailbox-default``

    Disabled SKUs are skipped (treated as if not configured), so an
    admin can temporarily zero-rate a domain by disabling its SKU.
    """
    from txwtf.core.billing import get_sku, BillingError

    candidates = [mailbox_sku_code(domain), MAILBOX_DEFAULT_SKU_CODE]
    for code in candidates:
        try:
            sku = await get_sku(session, code)
        except BillingError:
            continue
        if sku.enabled:
            return sku
    return None


async def ensure_mailbox_contract(
    session: AsyncSession,
    user_id: int,
    domain: str,
    email_address_id: int,
):
    """Best-effort: create a :class:`QuotaContract` for a freshly
    provisioned mailbox.

    Resolves the per-domain mailbox SKU (with fallback to the default
    SKU) and, if found, calls :func:`txwtf.core.billing.create_contract`
    with ``charge_today=True``. The first day's charge is attempted
    immediately; if the user can't afford it the contract is created
    in ``LAPSED`` status (the daily-debit job will pick it back up
    once the balance is topped up). A failure to create the contract
    is logged and swallowed — the mailbox stays provisioned even if
    pricing wiring is broken so we never leave the user with a MiaB
    mailbox that has no local backing.

    Returns the created contract, or ``None`` when no pricing is
    configured for this domain (free mailbox).
    """
    from txwtf.core.billing import create_contract, BillingError

    try:
        sku = await resolve_mailbox_sku(session, domain)
        if sku is None:
            return None
        return await create_contract(
            session,
            user_id=user_id,
            sku_code=sku.code,
            email_address_id=email_address_id,
            charge_today=True,
        )
    except BillingError as exc:
        logger.warning(
            "ensure_mailbox_contract: billing rejected user=%s domain=%s: %s",
            user_id,
            domain,
            exc,
        )
        return None
    except Exception:
        logger.exception(
            "ensure_mailbox_contract failed user=%s domain=%s", user_id, domain
        )
        return None
