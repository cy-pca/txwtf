"""
Mailbox new-mail poll job for tx.wtf.

Periodically polls every active user-owned mailbox over IMAP and emits
``MAILBOX_MESSAGE_RECEIVED`` notifications for messages whose UID has
not been seen on a previous poll. Per ``(email_address_id, folder)``
state lives in the :class:`MailboxFolderState` table; the highest UID we
have already notified on is the watermark.

Only the ``INBOX`` folder is polled (the only one where new mail
appears for end users). A first-run ``MailboxFolderState`` row is
seeded with the current max UID so users do not get a flood of
"new" notifications for messages that already existed before this
feature shipped.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select

from txwtf.core.codes import SystemLogEventCode
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.mailbox import (
    MailboxClient,
    MailboxError,
    decrypt_user_credentials,
)
from txwtf.core.mailbox_notify import notify_mailbox_message_received
from txwtf.core.mailinabox import get_miab_config_from_settings
from txwtf.core.model import (
    EmailAddress,
    EmailAddressType,
    MailboxFolderState,
    MailboxStatus,
)

logger = logging.getLogger(__name__)


POLL_FOLDER = "INBOX"
POLL_FETCH_LIMIT = 200


def _miab_hostname(api_url: Optional[str]) -> str:
    """Return the bare hostname for a MiaB ``api_url``. Mirrors the
    helper in ``txwtf.api.mailbox`` to avoid an api→core import."""
    if not api_url:
        return ""
    from urllib.parse import urlparse

    parsed = urlparse(api_url)
    return parsed.hostname or api_url


class MailboxPollJobManager:
    """Background job that polls user mailboxes for new IMAP messages."""

    def __init__(self, engine: AsyncEngine, interval_seconds: int = 60):
        from txwtf.core.job_manager import BaseJobManager

        self.engine = engine
        self.interval_seconds = interval_seconds
        self._enabled = True
        self._last_notifications_emitted = 0
        self._last_mailboxes_polled = 0
        self._last_error: Optional[str] = None

        class _MailboxPollInnerJob(BaseJobManager):
            def __init__(inner_self, eng, interval_secs, outer):
                super().__init__(
                    engine=eng,
                    job_name="mailbox_poll",
                    interval_seconds=interval_secs,
                    initial_delay_seconds=30,
                    job_started_event_code=SystemLogEventCode.MailboxPollJobStarted,
                    job_completed_event_code=SystemLogEventCode.MailboxPollJobCompleted,
                    job_failed_event_code=SystemLogEventCode.MailboxPollJobFailed,
                )
                inner_self._outer = outer

            async def _execute_job(inner_self) -> Dict[str, Any]:
                if not inner_self._outer._enabled:
                    return {"skipped": True, "reason": "disabled"}

                total_notified = 0
                mailboxes_polled = 0
                errors: list[str] = []

                async with get_session(
                    inner_self._engine, user_id=SYSTEM_USER_ID
                ) as session:
                    try:
                        cfg = await get_miab_config_from_settings(session)
                    except Exception as e:  # pragma: no cover - defensive
                        return {
                            "skipped": True,
                            "reason": f"miab config unavailable: {e}",
                        }
                    host = _miab_hostname(getattr(cfg, "api_url", None))
                    if not host:
                        return {
                            "skipped": True,
                            "reason": "miab api_url not configured",
                        }

                    addr_stmt = select(EmailAddress).where(
                        EmailAddress.status == MailboxStatus.ACTIVE,
                        EmailAddress.address_type != EmailAddressType.ALIAS,
                        EmailAddress.miab_password_enc.is_not(None),
                        EmailAddress.owner_user_id.is_not(None),
                    )
                    addrs = (await session.exec(addr_stmt)).all()

                    for addr in addrs:
                        try:
                            new_count = await _poll_one_mailbox(session, addr, host)
                        except (MailboxError, Exception) as e:
                            errors.append(f"{addr.email}: {e}")
                            logger.warning(
                                "mailbox poll failed for %s: %s", addr.email, e
                            )
                            continue
                        mailboxes_polled += 1
                        total_notified += new_count
                    await session.commit()

                inner_self._outer._last_notifications_emitted = total_notified
                inner_self._outer._last_mailboxes_polled = mailboxes_polled
                inner_self._outer._last_error = (
                    "; ".join(errors[:5]) if errors else None
                )

                return {
                    "mailboxes_polled": mailboxes_polled,
                    "notifications_emitted": total_notified,
                    "errors": errors[:5],
                }

        self._inner_job = _MailboxPollInnerJob(engine, interval_seconds, self)

    @property
    def is_running(self) -> bool:
        return self._inner_job.is_running

    @property
    def is_enabled(self) -> bool:
        return self._enabled

    def status(self) -> Dict[str, Any]:
        inner_status = self._inner_job.status()
        return {
            "running": self._inner_job.is_running,
            "enabled": self._enabled,
            "interval_seconds": self.interval_seconds,
            "last_run": inner_status.get("last_run"),
            "next_run": inner_status.get("next_run"),
            "last_mailboxes_polled": self._last_mailboxes_polled,
            "last_notifications_emitted": self._last_notifications_emitted,
            "last_error": self._last_error,
        }

    def set_enabled(self, enabled: bool):
        self._enabled = enabled
        self._inner_job.set_enabled(enabled)

    def set_interval(self, interval_seconds: int):
        self.interval_seconds = interval_seconds
        self._inner_job.set_interval(interval_seconds)

    async def start(self):
        await self._inner_job.start()

    async def stop(self):
        await self._inner_job.stop()

    async def run_once(self):
        return await self._inner_job.run_once()


async def _poll_one_mailbox(session, addr: EmailAddress, host: str) -> int:
    """Poll a single mailbox's INBOX. Returns the number of new
    notifications emitted. Caller is responsible for committing.
    """
    if addr.owner_user_id is None or not addr.miab_password_enc:
        return 0
    try:
        email_addr, password = await decrypt_user_credentials(
            session, addr.owner_user_id, addr.email
        )
    except Exception as e:
        logger.debug("decrypt failed for %s: %s", addr.email, e)
        return 0

    state_stmt = select(MailboxFolderState).where(
        MailboxFolderState.email_address_id == addr.id,
        MailboxFolderState.folder == POLL_FOLDER,
    )
    state = (await session.exec(state_stmt)).first()

    client = MailboxClient(email_addr, password, host)
    new_emitted = 0
    async with client as c:
        _, headers = await c.list_messages(POLL_FOLDER, limit=POLL_FETCH_LIMIT)

    if not headers:
        if state is None:
            state = MailboxFolderState(
                email_address_id=addr.id,
                folder=POLL_FOLDER,
                last_seen_uid=0,
                updated_at=datetime.now(timezone.utc),
            )
            session.add(state)
        return 0

    max_uid = max(h.uid for h in headers)

    if state is None:
        # First-ever poll for this mailbox: seed the watermark at the
        # current max UID so we do NOT spam users with notifications
        # for old mail that pre-dates the feature.
        state = MailboxFolderState(
            email_address_id=addr.id,
            folder=POLL_FOLDER,
            last_seen_uid=max_uid,
            updated_at=datetime.now(timezone.utc),
        )
        session.add(state)
        return 0

    watermark = int(state.last_seen_uid or 0)
    new_headers = [h for h in headers if h.uid > watermark]
    new_headers.sort(key=lambda h: h.uid)

    for h in new_headers:
        await notify_mailbox_message_received(
            session,
            addr,
            folder=POLL_FOLDER,
            uid=h.uid,
            subject=h.subject,
            from_addr=h.from_,
        )
        new_emitted += 1

    if new_headers:
        state.last_seen_uid = max_uid
        state.updated_at = datetime.now(timezone.utc)
        session.add(state)

    return new_emitted


# Global singleton
_mailbox_poll_job_manager: Optional[MailboxPollJobManager] = None


async def start_mailbox_poll_job(
    engine: AsyncEngine,
    interval_seconds: int = 60,
) -> MailboxPollJobManager:
    """Start the mailbox new-mail poll background job."""
    global _mailbox_poll_job_manager
    if _mailbox_poll_job_manager is not None:
        await _mailbox_poll_job_manager.stop()
    _mailbox_poll_job_manager = MailboxPollJobManager(
        engine, interval_seconds=interval_seconds
    )
    await _mailbox_poll_job_manager.start()
    return _mailbox_poll_job_manager


async def stop_mailbox_poll_job():
    """Stop the mailbox new-mail poll background job."""
    global _mailbox_poll_job_manager
    if _mailbox_poll_job_manager is not None:
        await _mailbox_poll_job_manager.stop()
        _mailbox_poll_job_manager = None


def get_mailbox_poll_job_manager() -> Optional[MailboxPollJobManager]:
    """Get the mailbox poll job manager singleton."""
    return _mailbox_poll_job_manager
