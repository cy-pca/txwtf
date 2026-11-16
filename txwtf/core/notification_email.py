"""
Notification email job manager for tx.wtf.

Periodically checks for users with verified emails who have unread
notifications and sends them digest emails. Does not send one email
per notification - sends a single digest email per user with all
their unread notifications summarized.
"""

import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, List

from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select, func, col

from txwtf.core.codes import SystemLogEventCode
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.model import User, Notification

logger = logging.getLogger(__name__)


class NotificationEmailJobManager:
    """
    Background job manager for sending notification digest emails.

    Checks for users with verified emails who have unread notifications
    and sends them batch digest emails. Tracks when each user was last
    emailed to avoid sending duplicate emails for the same notifications.
    """

    def __init__(self, engine: AsyncEngine, interval_minutes: int = 5):
        from txwtf.core.job_manager import BaseJobManager

        self.engine = engine
        self.interval_minutes = interval_minutes
        self.interval_seconds = interval_minutes * 60
        self._enabled = True
        self._last_emails_sent = 0
        self._last_error = None

        class _NotificationEmailInnerJob(BaseJobManager):
            def __init__(inner_self, eng, interval_secs, outer):
                super().__init__(
                    engine=eng,
                    job_name="notification_email",
                    interval_seconds=interval_secs,
                    initial_delay_seconds=30,
                    job_started_event_code=SystemLogEventCode.NotificationEmailJobStarted,
                    job_completed_event_code=SystemLogEventCode.NotificationEmailJobCompleted,
                    job_failed_event_code=SystemLogEventCode.NotificationEmailJobFailed,
                )
                inner_self._outer = outer

            async def _execute_job(inner_self) -> Dict[str, Any]:
                if not inner_self._outer._enabled:
                    inner_self._outer._last_emails_sent = 0
                    inner_self._outer._last_error = "skipped: disabled"
                    return {"skipped": True, "reason": "disabled"}

                from txwtf.core.email import (
                    get_email_config_from_settings,
                    send_notification_digest_email,
                )
                from txwtf.core import get_setting

                total_emails_sent = 0
                errors = []

                async with get_session(
                    inner_self._engine, user_id=SYSTEM_USER_ID
                ) as session:
                    # Check if SMTP is configured and email is enabled
                    email_config = await get_email_config_from_settings(session)
                    if not email_config.email_enabled:
                        inner_self._outer._last_emails_sent = 0
                        inner_self._outer._last_error = "skipped: email disabled"
                        return {
                            "skipped": True,
                            "reason": "email disabled",
                        }
                    if not email_config.smtp_configured:
                        inner_self._outer._last_emails_sent = 0
                        inner_self._outer._last_error = "skipped: SMTP not configured"
                        return {
                            "skipped": True,
                            "reason": "SMTP not configured",
                        }

                    site_name = (
                        await get_setting(session, "site_title", default="tx.wtf")
                        or "tx.wtf"
                    )
                    site_url = await get_setting(session, "site_url", default="") or ""

                    # Find users with:
                    # 1. Verified email
                    # 2. notification_email_enabled = True
                    # 3. At least one unviewed notification
                    # 4. Either never emailed or have new notifications
                    #    since last email

                    # Get users with unread notifications
                    stmt = (
                        select(
                            User.id,
                            User.username,
                            User.email,
                            User.last_notification_email_time,
                            func.count(Notification.id).label("unread_count"),
                        )
                        .join(
                            Notification,
                            Notification.user_id == User.id,
                        )
                        .where(
                            User.email_verified == True,  # noqa: E712
                            User.notification_email_enabled == True,  # noqa: E712
                            Notification.viewed == False,  # noqa: E712
                        )
                        .group_by(
                            User.id,
                            User.username,
                            User.email,
                            User.last_notification_email_time,
                        )
                    )

                    result = await session.exec(stmt)
                    users_with_notifications = result.all()

                    for row in users_with_notifications:
                        user_id = row[0]
                        username = row[1]
                        user_email = row[2]
                        last_email_time = row[3]
                        unread_count = row[4]

                        # Check if there are new notifications since
                        # last email
                        notif_query = (
                            select(Notification)
                            .where(
                                Notification.user_id == user_id,
                                Notification.viewed == False,  # noqa: E712
                            )
                            .order_by(col(Notification.created_at).desc())
                        )

                        if last_email_time:
                            # Only email if there are notifications
                            # newer than last email
                            newest_notif_query = select(
                                func.count(Notification.id)
                            ).where(
                                Notification.user_id == user_id,
                                Notification.viewed == False,  # noqa: E712
                                Notification.created_at > last_email_time,
                            )
                            count_result = await session.exec(newest_notif_query)
                            new_count = count_result.one()
                            if new_count == 0:
                                continue  # No new notifications

                        # Get notification summaries
                        notif_result = await session.exec(notif_query.limit(10))
                        notifications = notif_result.all()
                        summaries = [n.message for n in notifications if n.message]

                        if not summaries:
                            continue

                        # Send digest email
                        try:
                            success = await send_notification_digest_email(
                                email_config,
                                user_email,
                                username,
                                unread_count,
                                summaries,
                                site_name=site_name,
                                site_url=site_url,
                            )

                            if success:
                                total_emails_sent += 1
                                # Update last email time
                                user_stmt = select(User).where(User.id == user_id)
                                user_result = await session.exec(user_stmt)
                                user = user_result.one()
                                user.last_notification_email_time = datetime.now(
                                    timezone.utc
                                )
                                session.add(user)
                                await session.commit()
                            else:
                                errors.append(f"Failed to send to {user_email}")
                        except Exception as e:
                            errors.append(f"Error sending to {user_email}: {e}")
                            logger.error(
                                f"Failed to send notification email to "
                                f"{user_email}: {e}"
                            )

                inner_self._outer._last_emails_sent = total_emails_sent
                if errors:
                    inner_self._outer._last_error = "; ".join(errors[:5])
                else:
                    inner_self._outer._last_error = None

                return {
                    "emails_sent": total_emails_sent,
                    "users_checked": len(users_with_notifications),
                    "errors": errors[:5] if errors else [],
                }

        self._inner_job = _NotificationEmailInnerJob(
            engine, self.interval_seconds, self
        )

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
            "interval_minutes": self.interval_minutes,
            "last_run": inner_status.get("last_run"),
            "next_run": inner_status.get("next_run"),
            "last_emails_sent": self._last_emails_sent,
            "last_error": self._last_error,
        }

    def set_enabled(self, enabled: bool):
        self._enabled = enabled
        self._inner_job.set_enabled(enabled)

    def set_interval(self, interval_minutes: int):
        self.interval_minutes = interval_minutes
        self.interval_seconds = interval_minutes * 60
        self._inner_job.set_interval(self.interval_seconds)

    async def start(self):
        await self._inner_job.start()

    async def stop(self):
        await self._inner_job.stop()

    async def run_once(self):
        return await self._inner_job.run_once()


# Global singleton
_notification_email_job_manager: Optional[NotificationEmailJobManager] = None


async def start_notification_email_job(
    engine: AsyncEngine,
    interval_minutes: int = 5,
) -> NotificationEmailJobManager:
    """Start the notification email background job."""
    global _notification_email_job_manager
    if _notification_email_job_manager is not None:
        await _notification_email_job_manager.stop()
    _notification_email_job_manager = NotificationEmailJobManager(
        engine, interval_minutes=interval_minutes
    )
    await _notification_email_job_manager.start()
    return _notification_email_job_manager


async def stop_notification_email_job():
    """Stop the notification email background job."""
    global _notification_email_job_manager
    if _notification_email_job_manager is not None:
        await _notification_email_job_manager.stop()
        _notification_email_job_manager = None


def get_notification_email_job_manager() -> Optional[NotificationEmailJobManager]:
    """Get the notification email job manager singleton."""
    return _notification_email_job_manager
