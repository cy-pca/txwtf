"""
Mailbox retention: hard-delete abandoned and user-deleted email
addresses after a grace period.

Triggered nightly by the standard retention job. An EmailAddress is
considered for hard-deletion if any of:

  - status == DELETED and updated_at older than the grace window
    (the user already deleted it; grace window allows a recovery
    request before we wipe the row).
  - The most-recent QuotaContract for the address is CANCELLED or
    LAPSED, the cancellation/lapse happened older than the grace
    window, AND no ACTIVE contract currently funds the mailbox.
    (The mailbox has been abandoned with no one paying for it.)

Hard-delete here means: best-effort MIAB delete_user, drop any
MailUserSession rows, NULL out QuotaContract.email_address_id refs
to keep billing history intact, then DELETE the EmailAddress row.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core.codes import PermissionCode
from txwtf.core.model import (
    ContractStatus,
    EmailAddress,
    MailUserSession,
    MailboxStatus,
    QuotaContract,
)

logger = logging.getLogger(__name__)


# Grace period before a cancelled/abandoned/user-deleted mailbox is
# permanently purged.
DEFAULT_MAILBOX_RETENTION_DAYS = 90


def _get_authorize_database_session():
    from txwtf.core import authorize_database_session

    return authorize_database_session


def _to_naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Coerce a possibly tz-aware datetime to a naive UTC datetime so
    it compares safely with values returned by SQLite (which strips
    tz)."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


async def _candidates_user_deleted(
    session: AsyncSession, cutoff: datetime
) -> List[EmailAddress]:
    rows = (
        (
            await session.execute(
                select(EmailAddress).where(
                    EmailAddress.status == MailboxStatus.DELETED,
                )
            )
        )
        .scalars()
        .all()
    )
    cutoff_n = _to_naive_utc(cutoff)
    return [
        a
        for a in rows
        if a.updated_at is not None and _to_naive_utc(a.updated_at) < cutoff_n
    ]


async def _candidates_abandoned(
    session: AsyncSession, cutoff: datetime
) -> List[EmailAddress]:
    """
    Mailboxes whose newest QuotaContract is CANCELLED or LAPSED past
    the cutoff and which have no ACTIVE contract funding them right
    now.
    """
    # Active mailboxes only (DELETED handled separately).
    addrs = (
        (
            await session.execute(
                select(EmailAddress).where(
                    EmailAddress.status.in_(
                        [
                            MailboxStatus.ACTIVE,
                            MailboxStatus.SUSPENDED,
                            MailboxStatus.PENDING,
                        ]
                    )
                )
            )
        )
        .scalars()
        .all()
    )

    candidates: List[EmailAddress] = []
    for addr in addrs:
        contracts = (
            (
                await session.execute(
                    select(QuotaContract).where(
                        QuotaContract.email_address_id == addr.id
                    )
                )
            )
            .scalars()
            .all()
        )
        if not contracts:
            # Pre-existing mailboxes with no contract record at all
            # are not auto-purged here — they may have been provisioned
            # before billing or by an admin gift; require explicit
            # admin action.
            continue
        if any(c.status == ContractStatus.ACTIVE for c in contracts):
            continue
        # All contracts non-active. Find the most recent
        # cancellation/lapse stamp.
        stamps: List[datetime] = []
        for c in contracts:
            if c.status == ContractStatus.CANCELLED and c.cancelled_time:
                stamps.append(_to_naive_utc(c.cancelled_time))
            if c.status == ContractStatus.LAPSED and c.lapsed_since:
                stamps.append(_to_naive_utc(c.lapsed_since))
        if not stamps:
            continue
        if max(stamps) < _to_naive_utc(cutoff):
            candidates.append(addr)
    return candidates


async def _hard_delete_address(
    session: AsyncSession, addr: EmailAddress, miab_client=None
) -> None:
    """
    Best-effort MIAB delete + DB row removal. Caller owns commit.
    """
    if miab_client is not None:
        try:
            await miab_client.delete_user(addr.email)
        except Exception as exc:  # pragma: no cover - best effort
            logger.warning(
                "MiaB delete_user(%s) failed during retention purge: %s",
                addr.email,
                exc,
            )

    # Drop dependent MailUserSession rows.
    await session.execute(
        delete(MailUserSession).where(MailUserSession.address_id == addr.id)
    )
    # Null QuotaContract.email_address_id so we keep billing history.
    await session.execute(
        update(QuotaContract)
        .where(QuotaContract.email_address_id == addr.id)
        .values(email_address_id=None)
    )
    # Remove the address row itself.
    await session.delete(addr)


async def purge_abandoned_mailboxes(
    session: AsyncSession,
    *,
    retention_days: int = DEFAULT_MAILBOX_RETENTION_DAYS,
    dry_run: bool = False,
    miab_client=None,
) -> Dict[str, Any]:
    """
    Hard-delete EmailAddress rows whose owning user has cancelled the
    underlying mailbox or whose paying contract has been
    cancelled/lapsed for longer than ``retention_days``.

    Args:
        session: Authorized async session. The caller must hold the
            ``DataRetentionPurge`` permission.
        retention_days: Grace window in days. Defaults to 90.
        dry_run: If True, do not actually delete anything; report
            counts only.
        miab_client: Optional Mail-in-a-Box client (already opened).
            If provided, ``delete_user`` is invoked best-effort for
            each candidate. May be None during tests or when MIAB is
            not configured.

    Returns:
        Dict with keys ``user_deleted``, ``abandoned``,
        ``total_deleted``, ``cutoff_date``, ``dry_run``.
    """
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.DataRetentionPurge)

    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=retention_days)

    user_deleted = await _candidates_user_deleted(session, cutoff)
    abandoned = await _candidates_abandoned(session, cutoff)

    result: Dict[str, Any] = {
        "user_deleted": len(user_deleted),
        "abandoned": len(abandoned),
        "total_deleted": 0,
        "cutoff_date": cutoff.isoformat(),
        "dry_run": dry_run,
    }

    if dry_run:
        return result

    deleted = 0
    for addr in user_deleted + abandoned:
        await _hard_delete_address(session, addr, miab_client=miab_client)
        deleted += 1

    if deleted:
        await session.commit()

    result["total_deleted"] = deleted
    logger.info(
        "Mailbox retention purge: %s user-deleted, %s abandoned, " "cutoff=%s",
        len(user_deleted),
        len(abandoned),
        cutoff.isoformat(),
    )
    return result
