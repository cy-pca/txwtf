"""
Data retention policy management for txwtf.

This module provides functions for managing data retention policies,
including:
- Setting/getting retention periods for different data types
- Purging old data based on retention policies
- Exporting data before purging for archival

Default retention period is 3 years (1095 days) for all data types.
"""

import asyncio
import csv
import io
import json
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, AsyncEngine

from txwtf.core.codes import ErrorCode, PermissionCode, SystemLogEventCode
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.model import (
    ExchangeLog,
    LedgerEntry,
    OIDCAuthorizationCode,
    OIDCDeviceAuthorization,
    OIDCRefreshToken,
    OIDCToken,
    RequestLog,
    SystemLog,
    TrafficPoint1h,
    TrafficPoint1m,
    TrafficPoint10s,
    CachedStatistic,
    Candlestick,
    Notification,
)
from txwtf.core.events import emit_event, TxEvent, EventType, EventCategory


# Import authorize_database_session lazily to avoid circular import
def _get_authorize_database_session():
    from txwtf.core import authorize_database_session

    return authorize_database_session


logger = logging.getLogger(__name__)


# Default retention period in days (3 years)
DEFAULT_RETENTION_DAYS = 1095

# Data types that can have retention policies
RETENTION_DATA_TYPES = [
    "request_logs",  # API request logs
    "system_logs",  # System event logs (login, logout, etc.)
    "exchange_logs",  # Trade/exchange history
    "ledger_entries",  # Bank account ledger entries
    "cached_stats",  # Cached statistics
    "candlesticks",  # Market candlestick data
    "notifications",  # User notifications
    "oidc_codes",  # Spent/expired OIDC authorization codes
    "oidc_tokens",  # Expired OIDC access tokens
    "oidc_refresh_tokens",  # Expired/rotated OIDC refresh tokens
    "oidc_device_codes",  # Expired OIDC device authorizations (RFC 8628)
    "traffic_10s",  # Traffic series, 10-second points
    "traffic_1m",  # Traffic series, minute points
    "traffic_1h",  # Traffic series, hour points
]

# Model mapping for each data type
DATA_TYPE_MODEL_MAP = {
    "request_logs": RequestLog,
    "system_logs": SystemLog,
    "exchange_logs": ExchangeLog,
    "ledger_entries": LedgerEntry,
    "cached_stats": CachedStatistic,
    "candlesticks": Candlestick,
    "notifications": Notification,
    "oidc_codes": OIDCAuthorizationCode,
    "oidc_tokens": OIDCToken,
    "oidc_refresh_tokens": OIDCRefreshToken,
    "oidc_device_codes": OIDCDeviceAuthorization,
    "traffic_10s": TrafficPoint10s,
    "traffic_1m": TrafficPoint1m,
    "traffic_1h": TrafficPoint1h,
}

# Timestamp field for each model. The OIDC types key off ``expires_time``, so
# the retention window is measured from when the credential DIED — a row is
# only ever purged well after it stopped being usable.
DATA_TYPE_TIMESTAMP_FIELD = {
    "request_logs": "timestamp",
    "system_logs": "event_time",
    "exchange_logs": "timestamp",
    "ledger_entries": "timestamp",
    "cached_stats": "period_start",
    "candlesticks": "timestamp",
    "notifications": "created_at",
    "oidc_codes": "expires_time",
    "oidc_tokens": "expires_time",
    "oidc_refresh_tokens": "expires_time",
    "oidc_device_codes": "expires_time",
    "traffic_10s": "bucket_start",
    "traffic_1m": "bucket_start",
    "traffic_1h": "bucket_start",
}

# Per-type overrides of DEFAULT_RETENTION_DAYS. OIDC rows are spent
# credentials, not history: every authorization writes a code row, and every
# hourly refresh writes an access-token and a refresh-token row, so without a
# short window they accumulate forever (~17k dead rows per offline session per
# year) while the live working set stays tiny. Keeping a few weeks past expiry
# leaves an incident-response trail without unbounded growth.
DATA_TYPE_DEFAULT_DAYS = {
    "oidc_codes": 7,
    "oidc_tokens": 30,
    "oidc_refresh_tokens": 30,
    # A device code lives ten minutes; a week past that is plenty to answer
    # "who approved this device sign-in" alongside the system log.
    "oidc_device_codes": 7,
    # Traffic series (docs/roadmap/TRAFFIC_ANALYTICS.md, section 3): a day of
    # 10-second points plus a day of slack for the rollup, a month of minutes,
    # and three years of hours. Long-term history lives in the hours, so the
    # raw request log keeps 30 days: long enough for abuse reports and support.
    "traffic_10s": 2,
    "traffic_1m": 31,
    "traffic_1h": 1095,
    "request_logs": 30,
}


async def get_retention_setting(
    session: AsyncSession, data_type: str, default: Optional[int] = None
) -> int:
    """
    Get the retention period in days for a specific data type.

    Args:
        session: Database session
        data_type: One of RETENTION_DATA_TYPES
        default: Default value if not set; when omitted, the type's entry in
            DATA_TYPE_DEFAULT_DAYS is used, falling back to
            DEFAULT_RETENTION_DAYS.

    Returns:
        Retention period in days
    """
    from txwtf.core import get_setting

    if data_type not in RETENTION_DATA_TYPES:
        raise ValueError(
            f"Invalid data type: {data_type}. Must be one of {RETENTION_DATA_TYPES}"
        )

    if default is None:
        default = DATA_TYPE_DEFAULT_DAYS.get(data_type, DEFAULT_RETENTION_DAYS)

    value = await get_setting(
        session, "retention", data_type, "days", default=str(default)
    )
    return int(value)


async def set_retention_setting(
    session: AsyncSession, data_type: str, days: int, do_commit: bool = True
) -> None:
    """
    Set the retention period in days for a specific data type.

    Args:
        session: Database session
        data_type: One of RETENTION_DATA_TYPES
        days: Retention period in days (minimum 1)
        do_commit: Whether to commit the transaction
    """
    from txwtf.core import set_setting

    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.DataRetentionSet)

    if data_type not in RETENTION_DATA_TYPES:
        raise ValueError(
            f"Invalid data type: {data_type}. Must be one of {RETENTION_DATA_TYPES}"
        )

    if days < 1:
        raise ValueError("Retention period must be at least 1 day")

    await set_setting(
        session, "retention", data_type, "days", str(days), do_commit=do_commit
    )


async def get_retention_enabled(
    session: AsyncSession, data_type: str, default: bool = True
) -> bool:
    """
    Check if retention policy is enabled for a specific data type.

    Args:
        session: Database session
        data_type: One of RETENTION_DATA_TYPES
        default: Default value if not set

    Returns:
        True if retention is enabled
    """
    from txwtf.core import get_setting

    if data_type not in RETENTION_DATA_TYPES:
        raise ValueError(
            f"Invalid data type: {data_type}. Must be one of {RETENTION_DATA_TYPES}"
        )

    value = await get_setting(
        session,
        "retention",
        data_type,
        "enabled",
        default="true" if default else "false",
    )
    return value.lower() in ("true", "1", "yes")


async def set_retention_enabled(
    session: AsyncSession, data_type: str, enabled: bool, do_commit: bool = True
) -> None:
    """
    Enable or disable retention policy for a specific data type.

    Args:
        session: Database session
        data_type: One of RETENTION_DATA_TYPES
        enabled: Whether to enable retention
        do_commit: Whether to commit the transaction
    """
    from txwtf.core import set_setting

    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.DataRetentionSet)

    if data_type not in RETENTION_DATA_TYPES:
        raise ValueError(
            f"Invalid data type: {data_type}. Must be one of {RETENTION_DATA_TYPES}"
        )

    await set_setting(
        session,
        "retention",
        data_type,
        "enabled",
        "true" if enabled else "false",
        do_commit=do_commit,
    )


async def get_all_retention_settings(
    session: AsyncSession,
) -> Dict[str, Dict[str, Any]]:
    """
    Get all retention settings for all data types.

    Returns:
        Dict mapping data_type to {"days": int, "enabled": bool}
    """
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.DataRetentionGet)

    result = {}
    for data_type in RETENTION_DATA_TYPES:
        result[data_type] = {
            "days": await get_retention_setting(session, data_type),
            "enabled": await get_retention_enabled(session, data_type),
        }
    return result


async def get_retention_stats(session: AsyncSession) -> Dict[str, Dict[str, Any]]:
    """
    Get statistics about data that would be affected by retention policies.

    Returns:
        Dict mapping data_type to stats including record counts and oldest records
    """
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.DataRetentionGet)

    result = {}
    now = datetime.now(timezone.utc)

    for data_type in RETENTION_DATA_TYPES:
        model = DATA_TYPE_MODEL_MAP[data_type]
        timestamp_field = DATA_TYPE_TIMESTAMP_FIELD[data_type]
        retention_days = await get_retention_setting(session, data_type)
        cutoff_date = now - timedelta(days=retention_days)

        # Get total count
        total_query = select(func.count()).select_from(model)
        total_result = await session.execute(total_query)
        total_count = total_result.scalar() or 0

        # Get count of records that would be purged
        ts_column = getattr(model, timestamp_field)
        purge_query = (
            select(func.count()).select_from(model).where(ts_column < cutoff_date)
        )
        purge_result = await session.execute(purge_query)
        purge_count = purge_result.scalar() or 0

        # Get oldest record timestamp
        oldest_query = select(func.min(ts_column)).select_from(model)
        oldest_result = await session.execute(oldest_query)
        oldest_timestamp = oldest_result.scalar()

        result[data_type] = {
            "total_records": total_count,
            "records_to_purge": purge_count,
            "retention_days": retention_days,
            "cutoff_date": cutoff_date.isoformat(),
            "oldest_record": oldest_timestamp.isoformat() if oldest_timestamp else None,
        }

    return result


async def purge_old_data(
    session: AsyncSession, data_type: str, dry_run: bool = False
) -> Dict[str, Any]:
    """
    Purge old data for a specific data type based on retention policy.

    Args:
        session: Database session
        data_type: One of RETENTION_DATA_TYPES
        dry_run: If True, only report what would be deleted

    Returns:
        Dict with purge statistics
    """
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.DataRetentionPurge)

    if data_type not in RETENTION_DATA_TYPES:
        raise ValueError(
            f"Invalid data type: {data_type}. Must be one of {RETENTION_DATA_TYPES}"
        )

    # Check if retention is enabled
    enabled = await get_retention_enabled(session, data_type)
    if not enabled:
        return {
            "data_type": data_type,
            "enabled": False,
            "records_deleted": 0,
            "message": "Retention policy is disabled for this data type",
        }

    retention_days = await get_retention_setting(session, data_type)
    now = datetime.now(timezone.utc)
    cutoff_date = now - timedelta(days=retention_days)

    model = DATA_TYPE_MODEL_MAP[data_type]
    timestamp_field = DATA_TYPE_TIMESTAMP_FIELD[data_type]
    ts_column = getattr(model, timestamp_field)

    # Count records to be deleted
    count_query = select(func.count()).select_from(model).where(ts_column < cutoff_date)
    count_result = await session.execute(count_query)
    records_to_delete = count_result.scalar() or 0

    if dry_run:
        return {
            "data_type": data_type,
            "enabled": True,
            "dry_run": True,
            "records_to_delete": records_to_delete,
            "retention_days": retention_days,
            "cutoff_date": cutoff_date.isoformat(),
        }

    # Perform deletion
    if records_to_delete > 0:
        delete_stmt = delete(model).where(ts_column < cutoff_date)
        await session.execute(delete_stmt)
        await session.commit()

    logger.info(
        f"Purged {records_to_delete} {data_type} records older than {cutoff_date}"
    )

    return {
        "data_type": data_type,
        "enabled": True,
        "dry_run": False,
        "records_deleted": records_to_delete,
        "retention_days": retention_days,
        "cutoff_date": cutoff_date.isoformat(),
    }


async def purge_all_old_data(
    session: AsyncSession, dry_run: bool = False
) -> Dict[str, Dict[str, Any]]:
    """
    Purge old data for all data types based on their retention policies.

    Args:
        session: Database session
        dry_run: If True, only report what would be deleted

    Returns:
        Dict mapping data_type to purge statistics
    """
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.DataRetentionPurge)

    results = {}
    for data_type in RETENTION_DATA_TYPES:
        try:
            results[data_type] = await purge_old_data(
                session, data_type, dry_run=dry_run
            )
        except Exception as e:
            logger.error(f"Error purging {data_type}: {e}")
            results[data_type] = {"data_type": data_type, "error": str(e)}

    return results


def _serialize_value(value: Any) -> Any:
    """Convert a value to JSON-serializable format."""
    if isinstance(value, datetime):
        return value.isoformat()
    elif isinstance(value, Decimal):
        return str(value)
    elif hasattr(value, "__dict__"):
        return {
            k: _serialize_value(v)
            for k, v in value.__dict__.items()
            if not k.startswith("_")
        }
    return value


async def export_data(
    session: AsyncSession,
    data_type: str,
    start_date: Optional[datetime] = None,
    end_date: Optional[datetime] = None,
    format: str = "json",
    limit: int = 10000,
) -> Tuple[str, str]:
    """
    Export data for archival or analysis.

    Args:
        session: Database session
        data_type: One of RETENTION_DATA_TYPES
        start_date: Optional start date filter
        end_date: Optional end date filter
        format: Export format ('json' or 'csv')
        limit: Maximum number of records to export

    Returns:
        Tuple of (content, content_type)
    """
    authorize_database_session = _get_authorize_database_session()
    await authorize_database_session(session, PermissionCode.DataRetentionExport)

    if data_type not in RETENTION_DATA_TYPES:
        raise ValueError(
            f"Invalid data type: {data_type}. Must be one of {RETENTION_DATA_TYPES}"
        )

    if format not in ("json", "csv"):
        raise ValueError("Format must be 'json' or 'csv'")

    model = DATA_TYPE_MODEL_MAP[data_type]
    timestamp_field = DATA_TYPE_TIMESTAMP_FIELD[data_type]
    ts_column = getattr(model, timestamp_field)

    # Build query
    query = select(model).order_by(ts_column)

    if start_date:
        query = query.where(ts_column >= start_date)
    if end_date:
        query = query.where(ts_column <= end_date)

    query = query.limit(limit)

    result = await session.execute(query)
    records = result.scalars().all()

    # Convert records to dicts
    data = []
    for record in records:
        record_dict = {}
        for column in record.__table__.columns:
            value = getattr(record, column.name)
            record_dict[column.name] = _serialize_value(value)
        data.append(record_dict)

    if format == "json":
        content = json.dumps(
            {
                "data_type": data_type,
                "export_date": datetime.now(timezone.utc).isoformat(),
                "record_count": len(data),
                "records": data,
            },
            indent=2,
        )
        content_type = "application/json"
    else:  # csv
        if not data:
            content = ""
        else:
            output = io.StringIO()
            writer = csv.DictWriter(output, fieldnames=data[0].keys())
            writer.writeheader()
            writer.writerows(data)
            content = output.getvalue()
        content_type = "text/csv"

    return content, content_type


class RetentionJobManager:
    """
    Background job manager for running data retention purges.

    This is a wrapper around BaseJobManager that provides the retention-specific
    job execution logic. It provides backward compatibility with the existing
    interface while using the new robust job infrastructure.

    Usage:
        manager = RetentionJobManager(engine)
        await manager.start()
        # ... later
        await manager.stop()
    """

    def __init__(
        self,
        engine: AsyncEngine,
        interval_hours: int = 24,  # Run once per day by default
    ):
        """
        Initialize the retention job manager.

        Args:
            engine: AsyncEngine for database connections
            interval_hours: How often to run the retention check (default 24h)
        """
        from txwtf.core.job_manager import BaseJobManager, JobState

        self.engine = engine
        self.interval_hours = interval_hours
        self.interval_seconds = interval_hours * 3600
        self._enabled = True  # Job enabled flag (separate from running)

        # Create the inner job manager using the base class
        class _RetentionInnerJob(BaseJobManager):
            def __init__(inner_self, eng, interval_secs, outer):
                # Call parent with job name "retention"
                super().__init__(
                    engine=eng,
                    job_name="retention",
                    interval_seconds=interval_secs,
                    initial_delay_seconds=60,  # Wait 60s before first run
                    job_started_event_code=SystemLogEventCode.RetentionJobStarted,
                    job_completed_event_code=SystemLogEventCode.RetentionJobCompleted,
                    job_failed_event_code=SystemLogEventCode.RetentionJobFailed,
                )
                inner_self._outer = outer

            async def _execute_job(inner_self) -> Dict[str, Any]:
                """Execute retention purge for all data types."""
                # Check if enabled at the outer level
                if not inner_self._outer._enabled:
                    return {"skipped": True, "reason": "disabled"}

                total_deleted = 0
                results = {}

                async with get_session(
                    inner_self._engine, user_id=SYSTEM_USER_ID
                ) as session:
                    for data_type in RETENTION_DATA_TYPES:
                        try:
                            # Check if enabled
                            enabled = await get_retention_enabled(session, data_type)
                            if not enabled:
                                continue

                            retention_days = await get_retention_setting(
                                session, data_type
                            )
                            now = datetime.now(timezone.utc)
                            cutoff_date = now - timedelta(days=retention_days)

                            model = DATA_TYPE_MODEL_MAP[data_type]
                            timestamp_field = DATA_TYPE_TIMESTAMP_FIELD[data_type]
                            ts_column = getattr(model, timestamp_field)

                            # Count and delete
                            count_query = (
                                select(func.count())
                                .select_from(model)
                                .where(ts_column < cutoff_date)
                            )
                            count_result = await session.execute(count_query)
                            records_to_delete = count_result.scalar() or 0

                            if records_to_delete > 0:
                                delete_stmt = delete(model).where(
                                    ts_column < cutoff_date
                                )
                                await session.execute(delete_stmt)
                                await session.commit()
                                logger.info(
                                    f"Purged {records_to_delete} {data_type} records"
                                )
                                total_deleted += records_to_delete

                            results[data_type] = records_to_delete

                        except Exception as e:
                            logger.error(f"Error purging {data_type}: {e}")
                            results[data_type] = f"error: {e}"

                    # Mailbox retention: hard-delete user-deleted and
                    # abandoned mailboxes past the grace window.
                    try:
                        from txwtf.core.mailbox_retention import (
                            purge_abandoned_mailboxes,
                            DEFAULT_MAILBOX_RETENTION_DAYS,
                        )

                        mb_result = await purge_abandoned_mailboxes(
                            session,
                            retention_days=(DEFAULT_MAILBOX_RETENTION_DAYS),
                        )
                        total_deleted += mb_result.get("total_deleted", 0)
                        results["abandoned_mailboxes"] = mb_result.get(
                            "total_deleted", 0
                        )
                    except Exception as e:
                        logger.error(f"Error purging abandoned mailboxes: {e}")
                        results["abandoned_mailboxes"] = f"error: {e}"

                return {
                    "total_deleted": total_deleted,
                    "results": results,
                }

        self._inner_job = _RetentionInnerJob(engine, self.interval_seconds, self)

    @property
    def is_running(self) -> bool:
        """Check if the job manager is running."""
        from txwtf.core.job_manager import JobState

        return self._inner_job._state in (
            JobState.RUNNING,
            JobState.EXECUTING,
            JobState.STARTING,
        )

    @property
    def is_enabled(self) -> bool:
        """Check if the job manager is enabled."""
        return self._enabled

    def status(self) -> Dict[str, Any]:
        """Get the status of the job manager."""
        inner_status = self._inner_job.status()
        return {
            "running": self.is_running,
            "enabled": self._enabled,
            "interval_hours": self.interval_hours,
            "last_run": inner_status.get("last_run"),
            "next_run": inner_status.get("next_run"),
            "last_duration_seconds": inner_status.get("last_duration_seconds"),
            "last_error": inner_status.get("last_error"),
            "state": inner_status.get("state"),
            "instance_id": inner_status.get("instance_id"),
            "total_executions": inner_status.get("total_executions"),
            "total_successes": inner_status.get("total_successes"),
            "total_failures": inner_status.get("total_failures"),
        }

    def set_enabled(self, enabled: bool):
        """Enable or disable the job (does not stop the loop, just skips execution)."""
        self._enabled = enabled
        logger.info(f"Retention job {'enabled' if enabled else 'disabled'}")

    def set_interval(self, interval_hours: int):
        """Set the interval for the retention job."""
        if interval_hours < 1:
            raise ValueError("Interval must be at least 1 hour")
        self.interval_hours = interval_hours
        self.interval_seconds = interval_hours * 3600
        self._inner_job._interval_seconds = self.interval_seconds
        logger.info(f"Retention job interval set to {interval_hours} hours")

    async def start(self):
        """Start the background job."""
        await self._inner_job.start()

    async def stop(self):
        """Stop the background job gracefully."""
        await self._inner_job.stop()

    async def run_now(self):
        """Run the retention job immediately (manual trigger)."""
        await self._inner_job.run_once()

    async def run_once(self):
        """Run the retention job once (alias for run_now)."""
        await self.run_now()


# Global job manager instance
_retention_job_manager: Optional[RetentionJobManager] = None


async def start_retention_job(
    engine: AsyncEngine,
    interval_hours: int = 24,
) -> RetentionJobManager:
    """
    Start the global retention job manager.

    Args:
        engine: AsyncEngine for database connections
        interval_hours: How often to run the retention check

    Returns:
        The running RetentionJobManager instance
    """
    global _retention_job_manager

    if _retention_job_manager is not None:
        await _retention_job_manager.stop()

    _retention_job_manager = RetentionJobManager(
        engine,
        interval_hours=interval_hours,
    )
    await _retention_job_manager.start()
    return _retention_job_manager


async def stop_retention_job():
    """Stop the global retention job manager."""
    global _retention_job_manager

    if _retention_job_manager is not None:
        await _retention_job_manager.stop()
        _retention_job_manager = None


def get_retention_job_manager() -> Optional[RetentionJobManager]:
    """Get the global retention job manager instance."""
    return _retention_job_manager
