"""
Auto-provision a default mailbox for a freshly-registered user.

Behavior:

* Gated by ``miab/enabled`` AND ``miab/auto_provision_on_register``
  (both default off).
* Uses ``miab/default_domain`` from globalsettings as the right-hand
  side of the address.
* Local-part defaults to the user's registration username (sanitized to
  the subset of characters Mail-in-a-Box allows: ``[a-z0-9._-]``).
* If that local-part is already in use on either the txwtf side
  (``EmailAddress`` row) or the MiaB side (``client.get_user()``), we
  pick a generated fallback name and notify the user that we did so.
* All failures are non-fatal — a user may simply end up without an
  inbox if MiaB is unreachable, the default domain is unset, etc.

This is intentionally separate from
``txwtf.api.admin_mail._provision_account``; we call into that helper
for the actual MiaB+DB persistence to share validation and recovery
logic with the admin path.
"""

from __future__ import annotations

import logging
import re
import secrets
from typing import Optional

from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.mailbox_notify import notify_mailbox_username_generated
from txwtf.core.mailinabox import (
    MailInABoxClient,
    MiaBError,
    get_miab_config_from_settings,
)
from txwtf.core.model import EmailAddress, EmailAddressType, MailboxStatus, User
from sqlmodel import select

logger = logging.getLogger(__name__)


_LOCAL_PART_RE = re.compile(r"[^a-z0-9._-]+")


def _sanitize_local_part(name: str) -> str:
    """Reduce ``name`` to a MiaB-acceptable mailbox local-part.

    Lowercased; non-``[a-z0-9._-]`` runs collapsed to a single ``-``;
    leading/trailing punctuation stripped; capped to 32 chars.
    Returns ``""`` if nothing usable remains.
    """
    s = (name or "").strip().lower()
    s = _LOCAL_PART_RE.sub("-", s)
    s = s.strip("-._")
    # Collapse repeated separators a little for readability.
    s = re.sub(r"[-._]{2,}", "-", s)
    return s[:32]


def _fallback_local_part(base: str) -> str:
    """Generate a uniqueified local-part by appending a short random suffix."""
    suffix = secrets.token_hex(3)  # 6 hex chars
    if base:
        return f"{base[:24]}-{suffix}"
    return f"user-{suffix}"


async def _local_part_in_use(
    session: AsyncSession,
    client: MailInABoxClient,
    email: str,
) -> bool:
    """Return True if ``email`` is already provisioned in either layer."""
    # Local (txwtf) DB row that isn't tombstoned.
    row = (
        await session.execute(
            select(EmailAddress).where(EmailAddress.email == email.lower())
        )
    ).scalar_one_or_none()
    if row is not None and row.status != MailboxStatus.DELETED:
        return True
    # MiaB side.
    try:
        existing = await client.get_user(email)
    except MiaBError as exc:
        logger.warning(
            "auto_provision: MiaB get_user(%s) failed: %s — assuming free",
            email,
            exc,
        )
        return False
    return existing is not None


async def auto_provision_user_mailbox(
    session: AsyncSession,
    user: User,
) -> Optional[EmailAddress]:
    """Best-effort provision a primary mailbox for a freshly-registered user.

    Returns the created ``EmailAddress`` (or ``None`` if skipped/failed).
    Never raises — callers should treat the absence of an inbox as a
    valid outcome.
    """
    try:
        cfg = await get_miab_config_from_settings(session)
    except Exception:  # noqa: BLE001
        logger.warning("auto_provision: failed to load MiaB config", exc_info=True)
        return None

    if not cfg.enabled or not cfg.auto_provision_on_register:
        return None
    if not cfg.configured:
        logger.info(
            "auto_provision: MiaB not configured; skipping for user_id=%s",
            user.id,
        )
        return None
    if not cfg.default_domain:
        logger.info(
            "auto_provision: miab/default_domain unset; skipping user_id=%s",
            user.id,
        )
        return None

    base_local = _sanitize_local_part(user.username)
    if not base_local:
        base_local = _fallback_local_part("")

    desired_local = base_local
    desired_email = f"{desired_local}@{cfg.default_domain}".lower()

    # Decide collision-free address.
    chosen_email = desired_email
    used_fallback = False
    try:
        async with MailInABoxClient(cfg) as client:
            if await _local_part_in_use(session, client, desired_email):
                fallback_local = _fallback_local_part(base_local)
                chosen_email = f"{fallback_local}@{cfg.default_domain}".lower()
                used_fallback = True
                # Extremely unlikely second collision; bail rather than loop.
                if await _local_part_in_use(session, client, chosen_email):
                    logger.warning(
                        "auto_provision: both desired (%s) and fallback (%s) "
                        "are in use; skipping user_id=%s",
                        desired_email,
                        chosen_email,
                        user.id,
                    )
                    return None
    except Exception:  # noqa: BLE001
        logger.warning(
            "auto_provision: collision check failed for user_id=%s",
            user.id,
            exc_info=True,
        )
        return None

    # Delegate to the shared admin/self-service provisioning helper.
    try:
        # Import lazily to avoid an api -> core -> api import cycle.
        from txwtf.api.admin_mail import _provision_account

        addr, _plaintext = await _provision_account(
            session,
            cfg,
            email=chosen_email,
            owner_user_id=user.id,
            password=None,  # auto-generate
            quota_mb=None,  # cfg.default_quota_mb
            address_type=EmailAddressType.PRIMARY.value,
        )
    except Exception:  # noqa: BLE001
        # Non-fatal: the user just doesn't get an inbox.
        logger.warning(
            "auto_provision: provisioning failed for user_id=%s desired=%s",
            user.id,
            chosen_email,
            exc_info=True,
        )
        return None

    if used_fallback:
        try:
            await notify_mailbox_username_generated(
                session, addr, requested_local=base_local
            )
            await session.commit()
        except Exception:  # noqa: BLE001
            logger.warning(
                "auto_provision: failed to notify user about fallback name",
                exc_info=True,
            )

    return addr
