"""
Background job manager for computing and caching statistics.

This module provides the StatsJobManager which periodically computes
and caches statistics in the database.

CRITICAL: This code is part of the financial system infrastructure.
Any changes must be thoroughly reviewed for thread safety and data integrity.
"""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from enum import Enum
from typing import Any, Dict, Optional, List, Callable, Awaitable

from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select

from txwtf.core.job_manager import BaseJobManager, JobState
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.stats import compute_all_stats
from txwtf.core.codes import SystemLogEventCode
from txwtf.core.model import (
    SystemLog,
    WalletConfig,
    ExternalWithdrawal,
    WithdrawalStatus,
)
from txwtf.core.wallet.deposit import (
    process_incoming_deposits,
    update_deposit_confirmations,
)
from txwtf.core.wallet.withdrawal import (
    process_approved_withdrawal,
    update_withdrawal_confirmations,
)
from txwtf.core.wallet import get_wallet_config, get_rpc_client, select_wallet_endpoint
from txwtf.core.email import EmailService

logger = logging.getLogger(__name__)


class StatsJobManager(BaseJobManager):
    """
    Manages background jobs for computing statistics.

    This job periodically computes various statistics and caches them
    in the database for fast retrieval.

    Usage:
        manager = StatsJobManager(engine, interval_seconds=60)
        await manager.start()
        # ... later
        await manager.stop()
    """

    # Default hours list for stats computation
    DEFAULT_HOURS_LIST = [1, 24, 168]  # 1h, 24h, 7d

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 60,
        hours_list: List[int] = None,
        initial_delay_seconds: int = 5,
        enabled: bool = True,
    ):
        """
        Initialize the stats job manager.

        Args:
            engine: AsyncEngine for database connections
            interval_seconds: How often to run the stats computation
            hours_list: List of hour periods to compute stats for
            initial_delay_seconds: Delay before first execution
            enabled: Whether the job is enabled
        """
        super().__init__(
            engine=engine,
            job_name="stats",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
            job_started_event_code=SystemLogEventCode.StatsJobStarted,
            job_completed_event_code=SystemLogEventCode.StatsJobCompleted,
            job_failed_event_code=SystemLogEventCode.StatsJobFailed,
        )

        self._hours_list = hours_list or self.DEFAULT_HOURS_LIST

    @property
    def hours_list(self) -> List[int]:
        """Get the list of hour periods to compute stats for."""
        return self._hours_list

    def set_hours_list(self, hours_list: List[int]) -> None:
        """Set the list of hour periods to compute stats for."""
        if not hours_list or len(hours_list) == 0:
            raise ValueError("Hours list must contain at least one period")
        self._hours_list = hours_list
        logger.info(
            f"[{self._job_name}:{self._instance_id}] " f"Hours list set to {hours_list}"
        )

    def status(self) -> Dict[str, Any]:
        """Get comprehensive status including stats-specific info."""
        base_status = super().status()
        base_status["hours_list"] = self._hours_list
        return base_status

    async def _execute_job(self) -> Dict[str, Any]:
        """
        Compute and cache all statistics.

        This is the core job logic that computes stats for all configured
        hour periods and stores them in the database.

        Returns:
            Dictionary with stats computation results
        """
        logger.debug(
            f"[{self._job_name}:{self._instance_id}] "
            f"Computing stats for periods: {self._hours_list}"
        )

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            # Compute stats for all configured periods
            results = await compute_all_stats(session, self._hours_list)

            return {
                "stat_groups_computed": len(results),
                "hours_list": self._hours_list,
                "results": results,
            }


# Global job manager instance (optional, for app-wide use)
_job_manager: Optional[StatsJobManager] = None


async def start_stats_job(
    engine: AsyncEngine,
    interval_seconds: int = 60,
    hours_list: List[int] = None,
    initial_delay_seconds: int = 5,
) -> StatsJobManager:
    """
    Start the global stats job manager.

    This function manages a singleton instance of StatsJobManager.
    If a job is already running, it will be stopped first.

    Args:
        engine: AsyncEngine for database connections
        interval_seconds: How often to run the stats computation
        hours_list: List of hour periods to compute stats for
        initial_delay_seconds: Delay before first execution

    Returns:
        The running StatsJobManager instance
    """
    global _job_manager

    if _job_manager is not None:
        logger.info("Stopping existing stats job manager before starting new one")
        await _job_manager.stop()

    _job_manager = StatsJobManager(
        engine,
        interval_seconds=interval_seconds,
        hours_list=hours_list,
        initial_delay_seconds=initial_delay_seconds,
    )
    await _job_manager.start()
    return _job_manager


async def stop_stats_job() -> None:
    """
    Stop the global stats job manager.

    This function safely stops the singleton instance and ensures
    clean shutdown with proper resource cleanup.
    """
    global _job_manager

    if _job_manager is not None:
        await _job_manager.stop()
        _job_manager = None


def get_stats_job_manager() -> Optional[StatsJobManager]:
    """Get the global stats job manager instance."""
    return _job_manager


# ==================== User Status Check Job ====================


class UserStatusJobManager(BaseJobManager):
    """
    Manages background job for checking user status transitions.

    This job periodically checks all ONLINE users and transitions them
    to AWAY if they have been inactive for longer than the configured timeout.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 30,
        initial_delay_seconds: int = 10,
        enabled: bool = True,
    ):
        """
        Initialize the user status job manager.

        Args:
            engine: AsyncEngine for database connections
            interval_seconds: How often to check for status transitions
            initial_delay_seconds: Delay before first execution
            enabled: Whether the job is enabled
        """
        super().__init__(
            engine=engine,
            job_name="user_status",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
            # Use generic system log events
            job_started_event_code=None,
            job_completed_event_code=None,
            job_failed_event_code=None,
        )

    async def _execute_job(self) -> Dict[str, Any]:
        """
        Check all ONLINE users and transition inactive ones to AWAY.
        """
        from txwtf.core import (
            get_away_timeout_minutes,
            update_user_status,
            UserStatus,
        )
        from txwtf.core.model import User
        from sqlmodel import select

        logger.debug(f"[{self._job_name}:{self._instance_id}] Checking user statuses")

        transitions = 0
        checked = 0

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            away_timeout = await get_away_timeout_minutes(session)
            now = datetime.now(timezone.utc)

            # Find all users who are currently ONLINE
            statement = select(User).where(
                User.status == UserStatus.ONLINE.value, User.enabled == True
            )
            results = await session.exec(statement)
            online_users = results.all()

            for user in online_users:
                checked += 1
                # Check if they should transition to AWAY
                if user.last_activity:
                    last_activity = user.last_activity
                    if last_activity.tzinfo is None:
                        last_activity = last_activity.replace(tzinfo=timezone.utc)

                    inactivity_minutes = (now - last_activity).total_seconds() / 60
                    if inactivity_minutes > away_timeout:
                        # Transition to AWAY
                        result = await update_user_status(session, user, now)
                        if result:
                            transitions += 1
                            logger.debug(
                                f"User {user.username} transitioned to AWAY "
                                f"(inactive for {inactivity_minutes:.1f} minutes)"
                            )
                else:
                    # No activity recorded, transition to AWAY
                    result = await update_user_status(session, user, now)
                    if result:
                        transitions += 1

        return {
            "users_checked": checked,
            "transitions": transitions,
        }


# Global user status job manager instance
_status_job_manager: Optional[UserStatusJobManager] = None


async def start_user_status_job(
    engine: AsyncEngine,
    interval_seconds: int = 30,
    initial_delay_seconds: int = 10,
) -> UserStatusJobManager:
    """
    Start the global user status job manager.

    Args:
        engine: AsyncEngine for database connections
        interval_seconds: How often to check for status transitions
        initial_delay_seconds: Delay before first execution

    Returns:
        The running UserStatusJobManager instance
    """
    global _status_job_manager

    if _status_job_manager is not None:
        logger.info("Stopping existing user status job manager before starting new one")
        await _status_job_manager.stop()

    _status_job_manager = UserStatusJobManager(
        engine,
        interval_seconds=interval_seconds,
        initial_delay_seconds=initial_delay_seconds,
    )
    await _status_job_manager.start()
    return _status_job_manager


async def stop_user_status_job() -> None:
    """
    Stop the global user status job manager.
    """
    global _status_job_manager

    if _status_job_manager is not None:
        await _status_job_manager.stop()
        _status_job_manager = None


def get_user_status_job_manager() -> Optional[UserStatusJobManager]:
    """Get the global user status job manager instance."""
    return _status_job_manager


# ==================== Post Expiration Job ====================


class PostExpirationJobManager(BaseJobManager):
    """
    Manages the background job that hard-deletes expired disappearing posts
    (POST_TYPES feature).

    Each cycle it finds posts whose ``expires_at`` has passed and removes them
    (and their reply threads + attachments + associated data) permanently.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 60,
        initial_delay_seconds: int = 15,
        batch_limit: int = 200,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="post_expiration",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
            job_started_event_code=None,
            job_completed_event_code=None,
            job_failed_event_code=None,
        )
        self._batch_limit = batch_limit

    async def _execute_job(self) -> Dict[str, Any]:
        """Find and hard-delete expired disappearing posts and direct messages,
        and clear expired post promotions."""
        from txwtf.core.social import (
            get_expired_post_ids,
            expire_post,
            expire_promotions,
            get_expired_dm_ids,
            expire_dm,
        )

        deleted = 0
        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            expired_ids = await get_expired_post_ids(session, limit=self._batch_limit)

        for post_id in expired_ids:
            # Use a fresh session per post so one failure doesn't roll back
            # the whole batch.
            try:
                async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
                    if await expire_post(session, post_id):
                        deleted += 1
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(f"Failed to expire post {post_id}: {exc}")

        # Expire disappearing direct messages (same cadence).
        dms_deleted = 0
        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            expired_dm_ids = await get_expired_dm_ids(session, limit=self._batch_limit)

        for dm_id in expired_dm_ids:
            try:
                async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
                    if await expire_dm(session, dm_id):
                        dms_deleted += 1
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(f"Failed to expire DM {dm_id}: {exc}")

        # Clear expired promotion flags (same cadence as disappearing posts).
        promotions_cleared = 0
        try:
            async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
                promotions_cleared = await expire_promotions(
                    session, limit=self._batch_limit
                )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning(f"Failed to clear expired promotions: {exc}")

        if deleted or dms_deleted:
            logger.info(
                f"[{self._job_name}:{self._instance_id}] "
                f"Expired {deleted} posts, {dms_deleted} DMs"
            )

        return {
            "expired_found": len(expired_ids),
            "deleted": deleted,
            "dms_expired_found": len(expired_dm_ids),
            "dms_deleted": dms_deleted,
            "promotions_cleared": promotions_cleared,
        }


# Global post expiration job manager instance
_post_expiration_job_manager: Optional[PostExpirationJobManager] = None


async def start_post_expiration_job(
    engine: AsyncEngine,
    interval_seconds: int = 60,
    initial_delay_seconds: int = 15,
) -> PostExpirationJobManager:
    """Start the global post expiration job manager."""
    global _post_expiration_job_manager

    if _post_expiration_job_manager is not None:
        logger.info(
            "Stopping existing post expiration job manager before starting new one"
        )
        await _post_expiration_job_manager.stop()

    _post_expiration_job_manager = PostExpirationJobManager(
        engine,
        interval_seconds=interval_seconds,
        initial_delay_seconds=initial_delay_seconds,
    )
    await _post_expiration_job_manager.start()
    return _post_expiration_job_manager


async def stop_post_expiration_job() -> None:
    """Stop the global post expiration job manager."""
    global _post_expiration_job_manager

    if _post_expiration_job_manager is not None:
        await _post_expiration_job_manager.stop()
        _post_expiration_job_manager = None


def get_post_expiration_job_manager() -> Optional[PostExpirationJobManager]:
    """Get the global post expiration job manager instance."""
    return _post_expiration_job_manager


class ContentRetentionJobManager(BaseJobManager):
    """Background sweep that applies content-retention policies.

    Each cycle it expires local public posts/media past the admin horizon,
    applies every user's private retention policy, evicts cached remote
    federated objects past their per-peer horizon, and runs the federation
    lazy-cache TTL eviction. All horizons default to ``0`` (disabled) for local
    content, so nothing is deleted until an admin opts in.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 3600,
        initial_delay_seconds: int = 30,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="content_retention",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
            job_started_event_code=None,
            job_completed_event_code=None,
            job_failed_event_code=None,
        )

    async def _execute_job(self) -> Dict[str, Any]:
        from txwtf.core import content_retention

        try:
            from txwtf.core.storage import get_storage_backend

            storage = get_storage_backend()
        except Exception:  # pragma: no cover - storage optional
            storage = None

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            result = await content_retention.sweep_all(session, storage=storage)

        if (
            any(
                result.get(k)
                for k in (
                    "local_posts_expired",
                    "local_media_removed",
                    "peer_objects_evicted",
                )
            )
            or result.get("private", {}).get("posts_expired")
            or result.get("private", {}).get("media_removed")
        ):
            logger.info(
                f"[{self._job_name}:{self._instance_id}] content retention sweep: "
                f"{result}"
            )
        return result


# Global content retention job manager instance
_content_retention_job_manager: Optional[ContentRetentionJobManager] = None


async def start_content_retention_job(
    engine: AsyncEngine,
    interval_seconds: int = 3600,
    initial_delay_seconds: int = 30,
) -> ContentRetentionJobManager:
    """Start the global content retention job manager."""
    global _content_retention_job_manager

    if _content_retention_job_manager is not None:
        logger.info(
            "Stopping existing content retention job manager before starting new one"
        )
        await _content_retention_job_manager.stop()

    _content_retention_job_manager = ContentRetentionJobManager(
        engine,
        interval_seconds=interval_seconds,
        initial_delay_seconds=initial_delay_seconds,
    )
    await _content_retention_job_manager.start()
    return _content_retention_job_manager


async def stop_content_retention_job() -> None:
    """Stop the global content retention job manager."""
    global _content_retention_job_manager

    if _content_retention_job_manager is not None:
        await _content_retention_job_manager.stop()
        _content_retention_job_manager = None


def get_content_retention_job_manager() -> Optional[ContentRetentionJobManager]:
    """Get the global content retention job manager instance."""
    return _content_retention_job_manager


# ==================== Guest Idle Removal Job ====================


class GuestIdleJobManager(BaseJobManager):
    """Removes guests unused for ``guests.idle_days`` (CALLS_AND_GUESTS.md).

    The rows are the truth, so any worker may run it: a guest another worker
    removed first is simply not found.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 3600,
        initial_delay_seconds: int = 60,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="guest_idle",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
            job_started_event_code=None,
            job_completed_event_code=None,
            job_failed_event_code=None,
        )

    async def _execute_job(self) -> Dict[str, Any]:
        from txwtf.core.guests import remove_idle_guests

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            removed = await remove_idle_guests(session)
        if removed:
            logger.info(
                f"[{self._job_name}:{self._instance_id}] removed {removed} idle "
                "guest(s)"
            )
        return {"removed": removed}


_guest_idle_job_manager: Optional[GuestIdleJobManager] = None


async def start_guest_idle_job(
    engine: AsyncEngine, interval_seconds: int = 3600
) -> GuestIdleJobManager:
    """Start the global guest idle-removal job manager."""
    global _guest_idle_job_manager

    if _guest_idle_job_manager is not None:
        await _guest_idle_job_manager.stop()
    _guest_idle_job_manager = GuestIdleJobManager(
        engine, interval_seconds=interval_seconds
    )
    await _guest_idle_job_manager.start()
    return _guest_idle_job_manager


async def stop_guest_idle_job() -> None:
    """Stop the global guest idle-removal job manager."""
    global _guest_idle_job_manager

    if _guest_idle_job_manager is not None:
        await _guest_idle_job_manager.stop()
        _guest_idle_job_manager = None


# ==================== Call Sweep Job ====================


class CallSweepJobManager(BaseJobManager):
    """Every 5 s: members who haven't answered within ``calls.ring_seconds``
    are missed, and calls nobody accepted end ``no_answer``
    (CALLS_AND_GUESTS.md, C1c). The rows are the truth, so any worker may
    run it."""

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 5,
        initial_delay_seconds: int = 5,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="call_sweep",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
            job_started_event_code=None,
            job_completed_event_code=None,
            job_failed_event_code=None,
            # Every 5 s: only failures go to the system log.
            quiet=True,
        )

    #: How often the sweep also deletes call history past calls.history_days.
    PRUNE_EVERY_SECONDS = 3600

    async def _execute_job(self) -> Dict[str, Any]:
        import time

        from txwtf.core.calls import prune_history, sweep

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            result = await sweep(session)
            now = time.monotonic()
            last = getattr(self, "_last_prune", None)
            if last is None or now - last >= self.PRUNE_EVERY_SECONDS:
                self._last_prune = now
                result["pruned"] = await prune_history(session)
        return result


_call_sweep_job_manager: Optional[CallSweepJobManager] = None


async def start_call_sweep_job(
    engine: AsyncEngine, interval_seconds: int = 5
) -> CallSweepJobManager:
    """Start the global call sweep job manager."""
    global _call_sweep_job_manager

    if _call_sweep_job_manager is not None:
        await _call_sweep_job_manager.stop()
    _call_sweep_job_manager = CallSweepJobManager(
        engine, interval_seconds=interval_seconds
    )
    await _call_sweep_job_manager.start()
    return _call_sweep_job_manager


async def stop_call_sweep_job() -> None:
    """Stop the global call sweep job manager."""
    global _call_sweep_job_manager

    if _call_sweep_job_manager is not None:
        await _call_sweep_job_manager.stop()
        _call_sweep_job_manager = None


# ==================== Monetization Payout Job ====================


class MonetizationPayoutJobManager(BaseJobManager):
    """
    Manages the background job that runs revenue-share payout cycles
    (POST_TYPES feature 16).

    The job checks each tick whether a full payout interval
    (``revenue_share_interval_hours``) has elapsed since the last recorded
    payout cycle; if so it runs a fresh cycle, distributing a share of recent
    treasury revenue across monetized accounts proportional to engagement.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 3600,
        initial_delay_seconds: int = 30,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="monetization_payout",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
            job_started_event_code=None,
            job_completed_event_code=None,
            job_failed_event_code=None,
        )

    async def _execute_job(self) -> Dict[str, Any]:
        from sqlalchemy import func as _func
        from txwtf.core.model import MonetizationPayout
        from txwtf.core.monetization import (
            run_payout_cycle,
            refresh_monetized_engagement_scores,
        )
        from txwtf.core.scrip import get_monetization_settings

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            settings = await get_monetization_settings(session)
            try:
                interval_hours = int(settings.get("revenue_share_interval_hours", 24))
            except (TypeError, ValueError):
                interval_hours = 24

            # Refresh cached engagement scores for monetized users on every tick
            # so the creator directory / dashboard stay current between payout
            # cycles (scores otherwise only refresh during a payout).
            refreshed = await refresh_monetized_engagement_scores(
                session, settings=settings
            )

            # Only run if a full interval has elapsed since the last cycle.
            last_cycle_end = await session.scalar(
                select(_func.max(MonetizationPayout.cycle_end))
            )
            now = datetime.now(timezone.utc)
            if last_cycle_end is not None:
                if last_cycle_end.tzinfo is None:
                    last_cycle_end = last_cycle_end.replace(tzinfo=timezone.utc)
                if now - last_cycle_end < timedelta(hours=interval_hours):
                    await session.commit()
                    return {
                        "ran": False,
                        "reason": "interval_not_elapsed",
                        "scores_refreshed": refreshed,
                    }

            summary = await run_payout_cycle(
                session, cycle_hours=interval_hours, now=now
            )
            await session.commit()

        if summary.get("paid_accounts"):
            logger.info(
                f"[{self._job_name}:{self._instance_id}] "
                f"Paid {summary['paid_accounts']} accounts, "
                f"total {summary['total_paid']} scrip"
            )
        return {"ran": True, "summary": summary, "scores_refreshed": refreshed}


# Global monetization payout job manager instance
_monetization_payout_job_manager: Optional[MonetizationPayoutJobManager] = None


async def start_monetization_payout_job(
    engine: AsyncEngine,
    interval_seconds: int = 3600,
    initial_delay_seconds: int = 30,
) -> MonetizationPayoutJobManager:
    """Start the global monetization payout job manager."""
    global _monetization_payout_job_manager

    if _monetization_payout_job_manager is not None:
        logger.info(
            "Stopping existing monetization payout job manager before starting new one"
        )
        await _monetization_payout_job_manager.stop()

    _monetization_payout_job_manager = MonetizationPayoutJobManager(
        engine,
        interval_seconds=interval_seconds,
        initial_delay_seconds=initial_delay_seconds,
    )
    await _monetization_payout_job_manager.start()
    return _monetization_payout_job_manager


async def stop_monetization_payout_job() -> None:
    """Stop the global monetization payout job manager."""
    global _monetization_payout_job_manager

    if _monetization_payout_job_manager is not None:
        await _monetization_payout_job_manager.stop()
        _monetization_payout_job_manager = None


def get_monetization_payout_job_manager() -> Optional[MonetizationPayoutJobManager]:
    """Get the global monetization payout job manager instance."""
    return _monetization_payout_job_manager


# ==================== Wallet Job Queue Helpers ====================


class WalletJobType(str, Enum):
    """Supported wallet work item types."""

    SCAN_DEPOSITS = "scan_deposits"
    UPDATE_CONFIRMATIONS = "update_confirmations"
    PROCESS_WITHDRAWALS = "process_withdrawals"
    CLEANUP_CODES = "cleanup_codes"


@dataclass
class WalletWorkItem:
    """Payload that represents a single wallet job to execute."""

    job_type: WalletJobType
    currency_symbol: Optional[str]
    payload: Dict[str, Any]
    enqueued_at: datetime


class ShardedWalletJobQueue:
    """Dispatches wallet work items to shard-specific worker pools."""

    GLOBAL_SHARD_KEY = "__global__"

    def __init__(
        self,
        handler: Callable[[WalletWorkItem], Awaitable[None]],
        *,
        workers_per_shard: int = 2,
        max_queue_size: int = 500,
        idle_poll_interval: float = 0.25,
    ) -> None:
        if workers_per_shard < 1:
            raise ValueError("workers_per_shard must be >= 1")
        self._handler = handler
        self._workers_per_shard = workers_per_shard
        self._max_queue_size = max_queue_size
        self._idle_poll_interval = idle_poll_interval
        self._queues: Dict[str, asyncio.Queue] = {}
        self._workers: Dict[str, List[asyncio.Task]] = {}
        self._stop_event = asyncio.Event()
        self._started = False
        self._metrics = {
            "enqueued": 0,
            "completed": 0,
            "failed": 0,
        }

    @property
    def is_running(self) -> bool:
        return self._started and not self._stop_event.is_set()

    async def start(self) -> None:
        if self._started:
            return
        self._stop_event.clear()
        self._started = True

    async def stop(self) -> None:
        if not self._started:
            return
        self._stop_event.set()
        tasks = [task for workers in self._workers.values() for task in workers]
        for task in tasks:
            task.cancel()
        for task in tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("wallet queue worker cleanup error: %s", exc)
        self._queues.clear()
        self._workers.clear()
        self._started = False

    async def enqueue(
        self,
        job_type: WalletJobType,
        *,
        currency_symbol: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> None:
        if not self._started:
            raise RuntimeError("Wallet job queue is not running")
        shard_key = currency_symbol or self.GLOBAL_SHARD_KEY
        queue = self._queues.get(shard_key)
        if queue is None:
            queue = asyncio.Queue(maxsize=self._max_queue_size)
            self._queues[shard_key] = queue
            self._workers[shard_key] = [
                asyncio.create_task(
                    self._worker_loop(shard_key, queue),
                    name=f"wallet-job-{shard_key}-{idx}",
                )
                for idx in range(self._workers_per_shard)
            ]
        work_item = WalletWorkItem(
            job_type=job_type,
            currency_symbol=currency_symbol,
            payload=payload or {},
            enqueued_at=datetime.now(timezone.utc),
        )
        await queue.put(work_item)
        self._metrics["enqueued"] += 1

    async def wait_for_all(self, *, timeout: Optional[float] = None) -> None:
        if not self._queues:
            return
        tasks = [
            asyncio.create_task(
                self._wait_on_queue(queue, timeout=timeout),
                name=f"wallet-queue-wait-{key}",
            )
            for key, queue in self._queues.items()
        ]
        await asyncio.gather(*tasks)

    async def _wait_on_queue(
        self, queue: asyncio.Queue, *, timeout: Optional[float]
    ) -> None:
        if timeout is None:
            await queue.join()
            return
        await asyncio.wait_for(queue.join(), timeout=timeout)

    async def _worker_loop(self, shard_key: str, queue: asyncio.Queue) -> None:
        while not self._stop_event.is_set():
            try:
                work_item = await asyncio.wait_for(
                    queue.get(),
                    timeout=self._idle_poll_interval,
                )
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            try:
                await self._handler(work_item)
                self._metrics["completed"] += 1
            except Exception:
                self._metrics["failed"] += 1
                logger.exception(
                    "wallet job %s failed on shard %s",
                    work_item.job_type.value,
                    shard_key,
                )
            finally:
                queue.task_done()

    def stats(self) -> Dict[str, Any]:
        return {
            "running": self.is_running,
            "shards": len(self._queues),
            "workers_per_shard": self._workers_per_shard,
            "metrics": dict(self._metrics),
            "pending": {key: queue.qsize() for key, queue in self._queues.items()},
        }


# ==================== Wallet Job Manager ====================


class WalletJobManager(BaseJobManager):
    """Runs periodic tasks for wallet integrations."""

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 30,
        deposit_interval_seconds: int = 30,
        confirmation_interval_seconds: int = 60,
        withdrawal_interval_seconds: int = 30,
        code_cleanup_interval_seconds: int = 300,
        *,
        workers_per_currency: int = 2,
        max_queue_size: int = 500,
        withdrawal_batch_size: int = 25,
    ) -> None:
        super().__init__(
            engine=engine,
            job_name="wallet",
            interval_seconds=interval_seconds,
            initial_delay_seconds=10,
            enabled=True,
            job_started_event_code=SystemLogEventCode.JobStarted,
            job_completed_event_code=SystemLogEventCode.JobCompleted,
            job_failed_event_code=SystemLogEventCode.JobFailed,
        )
        self._deposit_interval = timedelta(seconds=deposit_interval_seconds)
        self._confirmation_interval = timedelta(seconds=confirmation_interval_seconds)
        self._withdrawal_interval = timedelta(seconds=withdrawal_interval_seconds)
        self._code_interval = timedelta(seconds=code_cleanup_interval_seconds)
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        self._last_deposit_scan = epoch
        self._last_confirmation_update = epoch
        self._last_withdrawal_process = epoch
        self._last_code_cleanup = epoch
        self._withdrawal_batch_size = max(1, withdrawal_batch_size)
        self._queue_lock = asyncio.Lock()
        self._job_queue = ShardedWalletJobQueue(
            handler=self._dispatch_work_item,
            workers_per_shard=workers_per_currency,
            max_queue_size=max_queue_size,
        )

    async def _ensure_queue_started(self) -> None:
        if self._job_queue.is_running:
            return
        async with self._queue_lock:
            if not self._job_queue.is_running:
                await self._job_queue.start()

    async def start(self) -> None:
        await self._ensure_queue_started()
        await super().start()

    async def stop(self) -> None:
        await super().stop()
        await self._job_queue.stop()

    async def wait_for_idle(self, timeout: Optional[float] = None) -> None:
        await self._job_queue.wait_for_all(timeout=timeout)

    def status(self) -> Dict[str, Any]:
        status = super().status()
        status["queue"] = self._job_queue.stats()
        return status

    async def _enabled_currencies(self) -> List[str]:
        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            stmt = select(WalletConfig).where(WalletConfig.enabled == True)
            result = await session.exec(stmt)
            return [cfg.currency_symbol for cfg in result.all()]

    async def scan_deposits_job(self) -> Dict[str, Any]:
        await self._ensure_queue_started()
        currencies = await self._enabled_currencies()
        for symbol in currencies:
            await self._job_queue.enqueue(
                WalletJobType.SCAN_DEPOSITS,
                currency_symbol=symbol,
            )
        return {"currencies_enqueued": len(currencies)}

    async def update_confirmations_job(self) -> Dict[str, Any]:
        await self._ensure_queue_started()
        currencies = await self._enabled_currencies()
        for symbol in currencies:
            await self._job_queue.enqueue(
                WalletJobType.UPDATE_CONFIRMATIONS,
                currency_symbol=symbol,
            )
        return {"currencies_enqueued": len(currencies)}

    async def process_withdrawals_job(self) -> Dict[str, Any]:
        await self._ensure_queue_started()
        currencies = await self._enabled_currencies()
        for symbol in currencies:
            await self._job_queue.enqueue(
                WalletJobType.PROCESS_WITHDRAWALS,
                currency_symbol=symbol,
            )
        return {"currencies_enqueued": len(currencies)}

    async def cleanup_expired_codes_job(self) -> Dict[str, Any]:
        await self._ensure_queue_started()
        await self._job_queue.enqueue(WalletJobType.CLEANUP_CODES)
        return {"jobs_enqueued": 1}

    async def _dispatch_work_item(self, work_item: WalletWorkItem) -> None:
        if work_item.job_type == WalletJobType.SCAN_DEPOSITS:
            await self._run_scan_deposits(work_item.currency_symbol)
        elif work_item.job_type == WalletJobType.UPDATE_CONFIRMATIONS:
            await self._run_update_confirmations(work_item.currency_symbol)
        elif work_item.job_type == WalletJobType.PROCESS_WITHDRAWALS:
            await self._run_process_withdrawals(work_item.currency_symbol)
        elif work_item.job_type == WalletJobType.CLEANUP_CODES:
            await self._run_cleanup_codes()
        else:  # pragma: no cover - defensive
            logger.warning("Unknown wallet job type: %s", work_item.job_type)

    async def _run_scan_deposits(self, currency_symbol: Optional[str]) -> None:
        if not currency_symbol:
            raise ValueError("currency_symbol required for deposit scan job")
        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            await process_incoming_deposits(session, currency_symbol)

    async def _run_update_confirmations(self, currency_symbol: Optional[str]) -> None:
        if not currency_symbol:
            raise ValueError("currency_symbol required for confirmation job")
        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            config = await get_wallet_config(
                session, currency_symbol, require_enabled=False
            )
            endpoint = await select_wallet_endpoint(session, config)

            async with get_rpc_client(config, endpoint) as rpc:
                await update_deposit_confirmations(session, currency_symbol, rpc)
            await update_withdrawal_confirmations(session, currency_symbol)

    async def _run_process_withdrawals(self, currency_symbol: Optional[str]) -> None:
        if not currency_symbol:
            raise ValueError("currency_symbol required for withdrawal job")
        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            stmt = (
                select(ExternalWithdrawal)
                .where(
                    ExternalWithdrawal.currency_symbol == currency_symbol,
                    ExternalWithdrawal.status == WithdrawalStatus.APPROVED,
                )
                .order_by(ExternalWithdrawal.created_at.asc())
                .limit(self._withdrawal_batch_size)
            )
            if self._supports_skip_locked(session):
                stmt = stmt.with_for_update(skip_locked=True)
            result = await session.exec(stmt)
            withdrawals = result.all()
            for withdrawal in withdrawals:
                await process_approved_withdrawal(session, withdrawal)

    async def _run_cleanup_codes(self) -> None:
        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            service = EmailService(session)
            await service.cleanup_expired_codes()

    @staticmethod
    def _supports_skip_locked(session) -> bool:
        try:
            bind = session.get_bind()
            dialect_name = getattr(getattr(bind, "dialect", None), "name", "")
            return dialect_name == "postgresql"
        except Exception:
            return False

    async def _execute_job(self) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        results: Dict[str, Any] = {}
        if now - self._last_deposit_scan >= self._deposit_interval:
            results["deposit_scan"] = await self.scan_deposits_job()
            self._last_deposit_scan = now
        if now - self._last_confirmation_update >= self._confirmation_interval:
            results["confirmations"] = await self.update_confirmations_job()
            self._last_confirmation_update = now
        if now - self._last_withdrawal_process >= self._withdrawal_interval:
            results["withdrawals"] = await self.process_withdrawals_job()
            self._last_withdrawal_process = now
        if now - self._last_code_cleanup >= self._code_interval:
            results["code_cleanup"] = await self.cleanup_expired_codes_job()
            self._last_code_cleanup = now
        if not results:
            results["noop"] = True
        return results


_wallet_job_manager: Optional[WalletJobManager] = None


async def start_wallet_job_manager(
    engine: AsyncEngine,
    interval_seconds: int = 30,
) -> WalletJobManager:
    """Start the wallet background job manager."""

    global _wallet_job_manager
    if _wallet_job_manager is not None:
        await _wallet_job_manager.stop()
    _wallet_job_manager = WalletJobManager(engine, interval_seconds=interval_seconds)
    await _wallet_job_manager.start()
    return _wallet_job_manager


async def stop_wallet_job_manager() -> None:
    """Stop the wallet job manager if running."""

    global _wallet_job_manager
    if _wallet_job_manager is not None:
        await _wallet_job_manager.stop()
        _wallet_job_manager = None


def get_wallet_job_manager() -> Optional[WalletJobManager]:
    """Return the wallet job manager instance, if running."""

    return _wallet_job_manager


# ==================== Quota Contract Daily-Charge Job ====================


class QuotaContractJobManager(BaseJobManager):
    """Daily debit of scrip from users with active quota contracts.

    Wraps :func:`txwtf.core.scrip.run_quota_contract_charges` in a
    :class:`BaseJobManager` so the FastAPI lifespan can start/stop it
    alongside the stats and wallet jobs.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 86_400,  # daily
        initial_delay_seconds: int = 60,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="quota_contract_daily_charge",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
            job_started_event_code=SystemLogEventCode.QuotaContractJobStarted,
            job_completed_event_code=SystemLogEventCode.QuotaContractJobCompleted,
            job_failed_event_code=SystemLogEventCode.QuotaContractJobFailed,
        )

    async def _execute_job(self) -> Dict[str, Any]:
        from txwtf.core.scrip import run_quota_contract_charges

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            summary = await run_quota_contract_charges(session)
            await session.commit()
            return summary


_quota_contract_job_manager: Optional[QuotaContractJobManager] = None


async def start_quota_contract_job(
    engine: AsyncEngine,
    interval_seconds: int = 86_400,
    initial_delay_seconds: int = 60,
) -> QuotaContractJobManager:
    """Start the global quota-contract daily-charge job."""
    global _quota_contract_job_manager
    if _quota_contract_job_manager is not None:
        await _quota_contract_job_manager.stop()
    _quota_contract_job_manager = QuotaContractJobManager(
        engine,
        interval_seconds=interval_seconds,
        initial_delay_seconds=initial_delay_seconds,
    )
    await _quota_contract_job_manager.start()
    return _quota_contract_job_manager


async def stop_quota_contract_job() -> None:
    """Stop the global quota-contract daily-charge job."""
    global _quota_contract_job_manager
    if _quota_contract_job_manager is not None:
        await _quota_contract_job_manager.stop()
        _quota_contract_job_manager = None


def get_quota_contract_job_manager() -> Optional[QuotaContractJobManager]:
    return _quota_contract_job_manager


# ==================== Federation Outbox Drain Job ====================


class FederationOutboxJobManager(BaseJobManager):
    """Drains the durable ``federation_outbox`` push-delivery queue.

    Each tick delivers due pending rows to their target peers (advancing +
    re-signing per peer), retrying failures with exponential backoff. Runs only
    on the leader (via the ``singleton-jobs`` lease) so a locally-originated
    activity fans out to peers exactly once cluster-wide.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 30,
        initial_delay_seconds: int = 20,
        batch_limit: int = 100,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="federation_outbox",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
            job_started_event_code=None,
            job_completed_event_code=None,
            job_failed_event_code=None,
        )
        self._batch_limit = batch_limit

    async def _execute_job(self) -> Dict[str, Any]:
        from txwtf.core import federation as fed
        from txwtf.core import fed_outbound

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            if not await fed.is_federation_enabled(session):
                return {"ran": False, "reason": "federation_disabled"}
            summary = await fed_outbound.drain_outbox(session, limit=self._batch_limit)

        if summary.get("delivered") or summary.get("failed"):
            logger.info(
                f"[{self._job_name}:{self._instance_id}] "
                f"delivered={summary.get('delivered')} "
                f"retried={summary.get('retried')} "
                f"failed={summary.get('failed')}"
            )
        return {"ran": True, **summary}


_federation_outbox_job_manager: Optional[FederationOutboxJobManager] = None


async def start_federation_outbox_job(
    engine: AsyncEngine,
    interval_seconds: int = 30,
    initial_delay_seconds: int = 20,
) -> FederationOutboxJobManager:
    """Start the global federation outbox drain job."""
    global _federation_outbox_job_manager
    if _federation_outbox_job_manager is not None:
        await _federation_outbox_job_manager.stop()
    _federation_outbox_job_manager = FederationOutboxJobManager(
        engine,
        interval_seconds=interval_seconds,
        initial_delay_seconds=initial_delay_seconds,
    )
    await _federation_outbox_job_manager.start()
    return _federation_outbox_job_manager


async def stop_federation_outbox_job() -> None:
    """Stop the global federation outbox drain job."""
    global _federation_outbox_job_manager
    if _federation_outbox_job_manager is not None:
        await _federation_outbox_job_manager.stop()
        _federation_outbox_job_manager = None


def get_federation_outbox_job_manager() -> Optional[FederationOutboxJobManager]:
    return _federation_outbox_job_manager


# ==================== Federation Feed Sync Job ====================


class FederationSyncJobManager(BaseJobManager):
    """Keeps feed subscriptions with peers and pulls what pushes missed.

    Each tick, for every active peer above the trust floor: (re)sends our
    subscription when the peer has not accepted one yet or it is a day old,
    then pulls the public posts, edits and deletes we lack from the peer's
    anti-entropy listing (:mod:`txwtf.core.fed_feed`). Runs only on the
    leader.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 300,
        initial_delay_seconds: int = 30,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="federation_sync",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
            job_started_event_code=None,
            job_completed_event_code=None,
            job_failed_event_code=None,
        )

    async def _execute_job(self) -> Dict[str, Any]:
        from txwtf.core import federation as fed
        from txwtf.core import fed_feed

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            if not await fed.is_federation_enabled(session):
                return {"ran": False, "reason": "federation_disabled"}
            summary = await fed_feed.sync_all_peers(session)

        if summary.get("subscribed") or summary.get("accepted"):
            logger.info(
                f"[{self._job_name}:{self._instance_id}] "
                f"peers={summary.get('peers')} "
                f"subscribed={summary.get('subscribed')} "
                f"accepted={summary.get('accepted')}"
            )
        summary.pop("results", None)
        return {"ran": True, **summary}


_federation_sync_job_manager: Optional[FederationSyncJobManager] = None


async def start_federation_sync_job(
    engine: AsyncEngine,
    interval_seconds: int = 300,
    initial_delay_seconds: int = 30,
) -> FederationSyncJobManager:
    """Start the global federation feed sync job."""
    global _federation_sync_job_manager
    if _federation_sync_job_manager is not None:
        await _federation_sync_job_manager.stop()
    _federation_sync_job_manager = FederationSyncJobManager(
        engine,
        interval_seconds=interval_seconds,
        initial_delay_seconds=initial_delay_seconds,
    )
    await _federation_sync_job_manager.start()
    return _federation_sync_job_manager


async def stop_federation_sync_job() -> None:
    """Stop the global federation feed sync job."""
    global _federation_sync_job_manager
    if _federation_sync_job_manager is not None:
        await _federation_sync_job_manager.stop()
        _federation_sync_job_manager = None


def get_federation_sync_job_manager() -> Optional[FederationSyncJobManager]:
    return _federation_sync_job_manager


# ==================== Federation Reserve Reconciliation Job ====================


class FederationReconcileJobManager(BaseJobManager):
    """Periodically reconciles cross-domain value reserves and logs drift.

    Runs :func:`fed_value.reconcile_reserves` on the leader and logs any
    per-(peer, currency) net drift between reserve balances and recorded
    settled transfers, so operators are alerted before drift compounds. The
    computation is read-only; actual netting settlement remains a deliberate
    manual step.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 3600,
        initial_delay_seconds: int = 45,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="federation_reconcile",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
            job_started_event_code=None,
            job_completed_event_code=None,
            job_failed_event_code=None,
        )

    async def _execute_job(self) -> Dict[str, Any]:
        from txwtf.core import federation as fed
        from txwtf.core import fed_value

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            if not await fed.is_federation_enabled(session):
                return {"ran": False, "reason": "federation_disabled"}
            rows = await fed_value.reconcile_reserves(session)

        drifted = [r for r in rows if r.get("net") not in (None, 0)]
        for r in drifted:
            logger.warning(
                f"[{self._job_name}:{self._instance_id}] reserve drift "
                f"peer={r.get('peer_domain')} currency={r.get('currency')} "
                f"reserve={r.get('reserve_balance')} net={r.get('net')}"
            )
        return {
            "ran": True,
            "reserves_checked": len(rows),
            "drifted": len(drifted),
        }


_federation_reconcile_job_manager: Optional[FederationReconcileJobManager] = None


async def start_federation_reconcile_job(
    engine: AsyncEngine,
    interval_seconds: int = 3600,
    initial_delay_seconds: int = 45,
) -> FederationReconcileJobManager:
    """Start the global federation reserve reconciliation job."""
    global _federation_reconcile_job_manager
    if _federation_reconcile_job_manager is not None:
        await _federation_reconcile_job_manager.stop()
    _federation_reconcile_job_manager = FederationReconcileJobManager(
        engine,
        interval_seconds=interval_seconds,
        initial_delay_seconds=initial_delay_seconds,
    )
    await _federation_reconcile_job_manager.start()
    return _federation_reconcile_job_manager


async def stop_federation_reconcile_job() -> None:
    """Stop the global federation reserve reconciliation job."""
    global _federation_reconcile_job_manager
    if _federation_reconcile_job_manager is not None:
        await _federation_reconcile_job_manager.stop()
        _federation_reconcile_job_manager = None


def get_federation_reconcile_job_manager() -> Optional[FederationReconcileJobManager]:
    return _federation_reconcile_job_manager


class EmojiImageCopyJobManager(BaseJobManager):
    """
    Copies custom emoji images that are still only on another server into
    this instance's storage (txwtf/core/emoji_images.py).

    It runs shortly after every start, so each deploy copies whatever an older
    release left off-site (a Slack import from before tx.wtf kept copies) on
    every instance, with nobody running ``txwtf copy-emoji-images``; then
    hourly, for emojis made from a link since. Copied emojis are never
    selected again, so a run with nothing to do is one query, and one that
    failed is retried on the next run. Image requests copy an emoji on demand
    as well; this gets ahead of them.

    The app's lifespan creates and stops it (``app._emoji_copy_job``); there is
    no module-level instance.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 3600,
        initial_delay_seconds: int = 30,
        batch_limit: int = 1000,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="emoji_image_copy",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
        )
        self._batch_limit = batch_limit

    async def _execute_job(self) -> Dict[str, Any]:
        from txwtf.core.emoji_images import copy_remote_emoji_images
        from txwtf.core.storage import get_storage_backend

        try:
            get_storage_backend()
        except RuntimeError:
            # Nothing to copy into yet; recording every emoji as failed would
            # only hold them back. The next run tries again.
            logger.warning(
                f"[{self._job_name}:{self._instance_id}] "
                "Storage backend not initialized; skipping this run"
            )
            return {"skipped": "storage backend not initialized"}

        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            report = await copy_remote_emoji_images(session, limit=self._batch_limit)

        for entry in report["failed"]:
            logger.warning(
                f"[{self._job_name}:{self._instance_id}] "
                f"Could not copy emoji :{entry['name']}: (id {entry['id']}) "
                f"from {entry['source_url']}: {entry['error']}"
            )
        copied, failed = len(report["copied"]), len(report["failed"])
        if copied or failed:
            logger.info(
                f"[{self._job_name}:{self._instance_id}] "
                f"Copied {copied} emoji image(s), {failed} failed"
            )
        return {
            "copied": copied,
            "failed": failed,
            "skipped": len(report["skipped"]),
            "failures": [f":{e['name']}: {e['error']}" for e in report["failed"][:20]],
        }


class FreeIPASyncJobManager(BaseJobManager):
    """
    Makes FreeIPA match txwtf: the users, mapped groups, SSH keys and machine
    rules txwtf owns there (txwtf/core/freeipa_sync.py,
    docs/roadmap/FREEIPA_INTEGRATION.md).

    Commits are reconciled a moment after they land (the change hooks); this
    full run is the backstop for anything they missed, a change another
    worker made, or an edit by hand in FreeIPA to an object txwtf owns. It
    does nothing while ``freeipa.enabled`` is off. FreeIPA being unreachable
    is reported in the run's data, not raised, so the job keeps its schedule.

    The app's lifespan creates and stops it (``app._freeipa_sync_job``); there
    is no module-level instance.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 900,
        initial_delay_seconds: int = 60,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="freeipa_sync",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
        )

    async def _execute_job(self) -> Dict[str, Any]:
        from txwtf.core.freeipa_sync import reconcile

        report = await reconcile(self._engine)
        if report.ran and (report.errors or report.conflicts):
            logger.warning(
                f"[{self._job_name}:{self._instance_id}] "
                f"{len(report.errors)} error(s), {report.conflicts} conflict(s)"
            )
        elif not report.ran and report.reason not in (
            "freeipa_disabled",
            "freeipa_not_configured",
        ):
            logger.warning(
                f"[{self._job_name}:{self._instance_id}] "
                f"FreeIPA sync did not run: {report.reason}"
            )
        return report.as_dict()


class TrafficRollupJobManager(BaseJobManager):
    """
    Rolls the traffic series up (TA2 of docs/roadmap/TRAFFIC_ANALYTICS.md).

    Every minute, on the leader only: folds complete minutes of
    ``traffic_point_10s`` into ``traffic_point_1m`` and complete hours of
    ``traffic_point_1m`` into ``traffic_point_1h``, and samples
    ``sessions.active`` (live, unexpired sessions) and
    ``federation.peers.live`` as 10 s points. With a write-through request
    log (SQLite) it first flushes the traffic counters, so an idle node still
    writes its gauge samples once a minute. Each rollup keeps a watermark,
    so a bucket is folded once even across restarts. Until it is done, each
    run first folds a chunk of the request log from before the series began
    into the minute and hour tiers (:func:`txwtf.core.traffic.backfill_from_request_logs`).
    Once an hour it also purges each tier by its retention setting
    (``traffic_10s``, ``traffic_1m``, ``traffic_1h``); the general retention
    job isn't started by the app, and the 10 s tier must not grow unbounded.

    The app's lifespan creates and stops it (``app._traffic_rollup_job``).
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_seconds: int = 60,
        initial_delay_seconds: int = 30,
        enabled: bool = True,
    ):
        super().__init__(
            engine=engine,
            job_name="traffic_rollup",
            interval_seconds=interval_seconds,
            initial_delay_seconds=initial_delay_seconds,
            enabled=enabled,
        )
        self.purge_interval_seconds = 3600
        self._last_purge: Optional[datetime] = None
        self._backfill_done = False

    async def _purge(self) -> Dict[str, Any]:
        from txwtf.core.retention import purge_old_data

        now = datetime.now(timezone.utc)
        if (
            self._last_purge is not None
            and (now - self._last_purge).total_seconds() < self.purge_interval_seconds
        ):
            return {}
        self._last_purge = now
        purged = {}
        for data_type in ("traffic_10s", "traffic_1m", "traffic_1h"):
            async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
                result = await purge_old_data(session, data_type)
            purged[data_type] = result.get("records_deleted", 0)
        return purged

    async def _execute_job(self) -> Dict[str, Any]:
        from txwtf.core import traffic
        from txwtf.core.request_log import get_request_log_writer

        # A write-through writer (SQLite) flushes only after a request, so an
        # idle node would sample no gauges (connections.live) and keep counts
        # made outside requests (ws.messages, federation) in memory. Flush it
        # once a tick, the current bucket included, so they're written.
        writer = get_request_log_writer()
        if writer is not None and writer.write_through:
            await writer.flush(final=True)
        backfill: Dict[str, Any] = {"rows": 0, "done": True}
        if not self._backfill_done:
            counters = traffic.get_traffic_counters()
            async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
                backfill = await traffic.backfill_from_request_logs(
                    session, groups=counters.groups if counters else ()
                )
            self._backfill_done = backfill["done"]
        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            minutes = await traffic.rollup(session, "10s", "1m")
            hours = await traffic.rollup(
                session, "1m", "1h", margin=timedelta(minutes=2)
            )
            active = await traffic.sample_active_sessions(session)
            peers = await traffic.sample_federation_peers(session)
        return {
            "backfill": backfill,
            "minute_points": minutes,
            "hour_points": hours,
            "sessions_active": active,
            "federation_peers_live": peers,
            "purged": await self._purge(),
        }
