"""
Statistics module for computing and caching system statistics.

Provides functions to compute exchange, transfer, API, and user statistics,
with support for caching in the database via CachedStatistic model.
"""

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional, Dict, Any, List, Tuple
from sqlmodel import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core.model import (
    CachedStatistic,
    RequestLog,
    ExchangeLog,
    LedgerEntry,
    SystemLog,
    AuthorizedSession,
    User,
    Currency,
    BankAccount,
)
from txwtf.core.codes import PermissionCode, SystemLogEventCode

# Cache expiration times (in seconds)
CACHE_TTL_SHORT = 60  # 1 minute for real-time data
CACHE_TTL_MEDIUM = 300  # 5 minutes for moderate updates
CACHE_TTL_LONG = 3600  # 1 hour for historical aggregates


async def get_cached_stat(
    session: AsyncSession,
    category: str,
    stat_key: str,
    period_start: Optional[datetime] = None,
    require_period_match: bool = False,
) -> Optional[CachedStatistic]:
    """Get a cached statistic if it exists and hasn't expired."""
    query = select(CachedStatistic).where(
        CachedStatistic.category == category,
        CachedStatistic.stat_key == stat_key,
    )
    if period_start:
        query = query.where(CachedStatistic.period_start == period_start)
    elif require_period_match:
        query = query.where(CachedStatistic.period_start.is_(None))

    result = await session.execute(query)
    stat = result.scalar_one_or_none()

    if stat and stat.expires_at:
        # Handle both timezone-aware and naive datetimes
        now = datetime.now(timezone.utc)
        expires = stat.expires_at
        if expires.tzinfo is None:
            # Assume naive datetime is UTC
            expires = expires.replace(tzinfo=timezone.utc)
        if expires < now:
            return None  # Expired

    return stat


async def set_cached_stat(
    session: AsyncSession,
    category: str,
    stat_key: str,
    numeric_value: Optional[Decimal] = None,
    json_value: Optional[Any] = None,
    period_start: Optional[datetime] = None,
    period_end: Optional[datetime] = None,
    ttl_seconds: int = CACHE_TTL_MEDIUM,
) -> CachedStatistic:
    """Set or update a cached statistic.

    For rolling-window stats (like summary_24h), the category+stat_key uniquely
    identifies the stat. period_start/end are informational only.
    """
    # Check if exists - just match by category and stat_key
    query = select(CachedStatistic).where(
        CachedStatistic.category == category,
        CachedStatistic.stat_key == stat_key,
    )

    result = await session.execute(query)
    stat = result.scalar_one_or_none()

    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(seconds=ttl_seconds)

    json_str = json.dumps(json_value) if json_value is not None else None

    if stat:
        stat.numeric_value = numeric_value
        stat.json_value = json_str
        stat.period_start = period_start
        stat.period_end = period_end
        stat.computed_at = now
        stat.expires_at = expires_at
    else:
        stat = CachedStatistic(
            category=category,
            stat_key=stat_key,
            period_start=period_start,
            period_end=period_end,
            numeric_value=numeric_value,
            json_value=json_str,
            computed_at=now,
            expires_at=expires_at,
        )
        session.add(stat)

    await session.commit()
    return stat


# ====================
# Exchange Statistics
# ====================


async def get_exchange_stats(
    session: AsyncSession,
    hours: int = 24,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """
    Get exchange statistics for the specified time period.

    Returns:
        - total_trades: Number of trades
        - total_volume: Total volume in base currencies
        - volume_by_pair: Volume breakdown by trading pair
        - trades_over_time: Trade count per hour
    """
    cache_key = f"summary_{hours}h"

    if use_cache:
        cached = await get_cached_stat(session, "exchange", cache_key)
        if cached and cached.json_value:
            return json.loads(cached.json_value)

    now = datetime.now(timezone.utc)
    start_time = now - timedelta(hours=hours)

    # Total trades
    total_trades_query = select(func.count(ExchangeLog.id)).where(
        ExchangeLog.timestamp >= start_time
    )
    result = await session.execute(total_trades_query)
    total_trades = result.scalar() or 0

    # Total volume (sum of from_amount)
    total_volume_query = select(func.sum(ExchangeLog.from_amount)).where(
        ExchangeLog.timestamp >= start_time
    )
    result = await session.execute(total_volume_query)
    total_volume = float(result.scalar() or 0)

    # Volume by currency pair
    volume_by_pair_query = (
        select(
            ExchangeLog.from_currency_id,
            ExchangeLog.to_currency_id,
            func.count(ExchangeLog.id).label("trade_count"),
            func.sum(ExchangeLog.from_amount).label("from_volume"),
            func.sum(ExchangeLog.to_amount).label("to_volume"),
        )
        .where(ExchangeLog.timestamp >= start_time)
        .group_by(
            ExchangeLog.from_currency_id,
            ExchangeLog.to_currency_id,
        )
    )
    result = await session.execute(volume_by_pair_query)
    volume_by_pair = []
    for row in result:
        volume_by_pair.append(
            {
                "from_currency_id": row.from_currency_id,
                "to_currency_id": row.to_currency_id,
                "trade_count": row.trade_count,
                "from_volume": float(row.from_volume or 0),
                "to_volume": float(row.to_volume or 0),
            }
        )

    # Trades over time (hourly buckets)
    # This is a simplified version - for production, use date_trunc
    trades_over_time = []
    for i in range(min(hours, 24)):
        bucket_start = now - timedelta(hours=i + 1)
        bucket_end = now - timedelta(hours=i)
        count_query = select(func.count(ExchangeLog.id)).where(
            ExchangeLog.timestamp >= bucket_start,
            ExchangeLog.timestamp < bucket_end,
        )
        result = await session.execute(count_query)
        count = result.scalar() or 0
        trades_over_time.append(
            {
                "time": bucket_end.isoformat(),
                "count": count,
            }
        )
    trades_over_time.reverse()

    stats = {
        "total_trades": total_trades,
        "total_volume": total_volume,
        "volume_by_pair": volume_by_pair,
        "trades_over_time": trades_over_time,
        "period_hours": hours,
        "computed_at": now.isoformat(),
    }

    # Cache the result
    await set_cached_stat(
        session,
        "exchange",
        cache_key,
        json_value=stats,
        period_start=start_time,
        period_end=now,
        ttl_seconds=CACHE_TTL_SHORT,
    )

    return stats


# ====================
# Transfer Statistics
# ====================


async def get_transfer_stats(
    session: AsyncSession,
    hours: int = 24,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """
    Get transfer statistics for the specified time period.

    Returns:
        - total_transfers: Number of transfers
        - total_volume: Total transferred amount
        - volume_by_currency: Volume breakdown by currency
        - transfers_over_time: Transfer count per hour
    """
    cache_key = f"summary_{hours}h"

    if use_cache:
        cached = await get_cached_stat(session, "transfer", cache_key)
        if cached and cached.json_value:
            return json.loads(cached.json_value)

    now = datetime.now(timezone.utc)
    start_time = now - timedelta(hours=hours)

    # Total transfers (credits only to avoid double-counting)
    total_query = select(func.count(LedgerEntry.id)).where(
        LedgerEntry.timestamp >= start_time,
        LedgerEntry.is_credit == True,
    )
    result = await session.execute(total_query)
    total_transfers = result.scalar() or 0

    # Total volume
    volume_query = select(func.sum(LedgerEntry.amount)).where(
        LedgerEntry.timestamp >= start_time,
        LedgerEntry.is_credit == True,
    )
    result = await session.execute(volume_query)
    total_volume = float(result.scalar() or 0)

    # Volume by currency
    by_currency_query = (
        select(
            LedgerEntry.currency_id,
            func.count(LedgerEntry.id).label("transfer_count"),
            func.sum(LedgerEntry.amount).label("volume"),
        )
        .where(
            LedgerEntry.timestamp >= start_time,
            LedgerEntry.is_credit == True,
        )
        .group_by(
            LedgerEntry.currency_id,
        )
    )
    result = await session.execute(by_currency_query)
    volume_by_currency = []
    for row in result:
        volume_by_currency.append(
            {
                "currency_id": row.currency_id,
                "transfer_count": row.transfer_count,
                "volume": float(row.volume or 0),
            }
        )

    # Transfers over time (hourly buckets)
    transfers_over_time = []
    for i in range(min(hours, 24)):
        bucket_start = now - timedelta(hours=i + 1)
        bucket_end = now - timedelta(hours=i)
        count_query = select(func.count(LedgerEntry.id)).where(
            LedgerEntry.timestamp >= bucket_start,
            LedgerEntry.timestamp < bucket_end,
            LedgerEntry.is_credit == True,
        )
        result = await session.execute(count_query)
        count = result.scalar() or 0
        transfers_over_time.append(
            {
                "time": bucket_end.isoformat(),
                "count": count,
            }
        )
    transfers_over_time.reverse()

    stats = {
        "total_transfers": total_transfers,
        "total_volume": total_volume,
        "volume_by_currency": volume_by_currency,
        "transfers_over_time": transfers_over_time,
        "period_hours": hours,
        "computed_at": now.isoformat(),
    }

    # Cache the result
    await set_cached_stat(
        session,
        "transfer",
        cache_key,
        json_value=stats,
        period_start=start_time,
        period_end=now,
        ttl_seconds=CACHE_TTL_SHORT,
    )

    return stats


# ====================
# API Statistics
# ====================


async def get_api_stats(
    session: AsyncSession,
    hours: int = 24,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """
    Get API statistics for the specified time period.

    Returns:
        - total_requests: Number of API requests
        - avg_response_time_ms: Average response time
        - requests_by_endpoint: Request count by endpoint
        - requests_by_status: Request count by status code
        - unique_hosts: Number of unique client hosts
        - requests_over_time: Request count per hour
    """
    cache_key = f"summary_{hours}h"

    if use_cache:
        cached = await get_cached_stat(session, "api", cache_key)
        if cached and cached.json_value:
            return json.loads(cached.json_value)

    now = datetime.now(timezone.utc)
    start_time = now - timedelta(hours=hours)

    # Total requests
    total_query = select(func.count(RequestLog.id)).where(
        RequestLog.timestamp >= start_time
    )
    result = await session.execute(total_query)
    total_requests = result.scalar() or 0

    # Average response time
    avg_time_query = select(func.avg(RequestLog.response_time_ms)).where(
        RequestLog.timestamp >= start_time
    )
    result = await session.execute(avg_time_query)
    avg_response_time = float(result.scalar() or 0)

    # Requests by endpoint (top 20)
    by_endpoint_query = (
        select(
            RequestLog.endpoint,
            func.count(RequestLog.id).label("count"),
            func.avg(RequestLog.response_time_ms).label("avg_time"),
        )
        .where(RequestLog.timestamp >= start_time)
        .group_by(
            RequestLog.endpoint,
        )
        .order_by(func.count(RequestLog.id).desc())
        .limit(20)
    )
    result = await session.execute(by_endpoint_query)
    requests_by_endpoint = []
    for row in result:
        requests_by_endpoint.append(
            {
                "endpoint": row.endpoint,
                "count": row.count,
                "avg_time_ms": float(row.avg_time or 0),
            }
        )

    # Requests by status code
    by_status_query = (
        select(
            RequestLog.status_code,
            func.count(RequestLog.id).label("count"),
        )
        .where(RequestLog.timestamp >= start_time)
        .group_by(
            RequestLog.status_code,
        )
    )
    result = await session.execute(by_status_query)
    requests_by_status = []
    for row in result:
        requests_by_status.append(
            {
                "status_code": row.status_code,
                "count": row.count,
            }
        )

    # Unique hosts
    unique_hosts_query = select(
        func.count(func.distinct(RequestLog.remote_addr))
    ).where(RequestLog.timestamp >= start_time)
    result = await session.execute(unique_hosts_query)
    unique_hosts = result.scalar() or 0

    # Requests over time (hourly buckets)
    requests_over_time = []
    for i in range(min(hours, 24)):
        bucket_start = now - timedelta(hours=i + 1)
        bucket_end = now - timedelta(hours=i)
        count_query = select(func.count(RequestLog.id)).where(
            RequestLog.timestamp >= bucket_start,
            RequestLog.timestamp < bucket_end,
        )
        result = await session.execute(count_query)
        count = result.scalar() or 0
        requests_over_time.append(
            {
                "time": bucket_end.isoformat(),
                "count": count,
            }
        )
    requests_over_time.reverse()

    stats = {
        "total_requests": total_requests,
        "avg_response_time_ms": avg_response_time,
        "requests_by_endpoint": requests_by_endpoint,
        "requests_by_status": requests_by_status,
        "unique_hosts": unique_hosts,
        "requests_over_time": requests_over_time,
        "period_hours": hours,
        "computed_at": now.isoformat(),
    }

    # Cache the result
    await set_cached_stat(
        session,
        "api",
        cache_key,
        json_value=stats,
        period_start=start_time,
        period_end=now,
        ttl_seconds=CACHE_TTL_SHORT,
    )

    return stats


# ====================
# User Statistics
# ====================


async def get_user_stats(
    session: AsyncSession,
    hours: int = 24,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """
    Get user statistics for the specified time period.

    Returns:
        - total_users: Total registered users
        - new_users: New registrations in period
        - active_sessions: Currently active sessions
        - logins: Number of logins in period
        - logouts: Number of logouts in period
        - activity_over_time: Login activity per hour
    """
    cache_key = f"summary_{hours}h"

    if use_cache:
        cached = await get_cached_stat(session, "user", cache_key)
        if cached and cached.json_value:
            return json.loads(cached.json_value)

    now = datetime.now(timezone.utc)
    start_time = now - timedelta(hours=hours)

    # Total users
    total_users_query = select(func.count(User.id))
    result = await session.execute(total_users_query)
    total_users = result.scalar() or 0

    # New users in period (using SystemLog for UserCreate events)
    new_users_query = select(func.count(SystemLog.id)).where(
        SystemLog.event_time >= start_time,
        SystemLog.event_code == int(SystemLogEventCode.UserCreate),
    )
    result = await session.execute(new_users_query)
    new_users = result.scalar() or 0

    # Active sessions
    active_sessions_query = select(func.count(AuthorizedSession.id)).where(
        AuthorizedSession.active == True,
    )
    result = await session.execute(active_sessions_query)
    active_sessions = result.scalar() or 0

    # Logins in period
    logins_query = select(func.count(SystemLog.id)).where(
        SystemLog.event_time >= start_time,
        SystemLog.event_code == int(SystemLogEventCode.UserLogin),
    )
    result = await session.execute(logins_query)
    logins = result.scalar() or 0

    # Logouts in period
    logouts_query = select(func.count(SystemLog.id)).where(
        SystemLog.event_time >= start_time,
        SystemLog.event_code == int(SystemLogEventCode.UserLogout),
    )
    result = await session.execute(logouts_query)
    logouts = result.scalar() or 0

    # Activity over time (logins per hour)
    activity_over_time = []
    for i in range(min(hours, 24)):
        bucket_start = now - timedelta(hours=i + 1)
        bucket_end = now - timedelta(hours=i)
        count_query = select(func.count(SystemLog.id)).where(
            SystemLog.event_time >= bucket_start,
            SystemLog.event_time < bucket_end,
            SystemLog.event_code == int(SystemLogEventCode.UserLogin),
        )
        result = await session.execute(count_query)
        count = result.scalar() or 0
        activity_over_time.append(
            {
                "time": bucket_end.isoformat(),
                "logins": count,
            }
        )
    activity_over_time.reverse()

    stats = {
        "total_users": total_users,
        "new_users": new_users,
        "active_sessions": active_sessions,
        "logins": logins,
        "logouts": logouts,
        "activity_over_time": activity_over_time,
        "period_hours": hours,
        "computed_at": now.isoformat(),
    }

    # Cache the result
    await set_cached_stat(
        session,
        "user",
        cache_key,
        json_value=stats,
        period_start=start_time,
        period_end=now,
        ttl_seconds=CACHE_TTL_SHORT,
    )

    return stats


async def get_user_detail_stats(
    session: AsyncSession,
    user_id: int,
    hours: int = 24,
) -> Dict[str, Any]:
    """
    Get detailed statistics for a specific user.

    Returns:
        - login_count: Number of logins in period
        - last_login: Last login time
        - session_count: Number of sessions
        - trade_count: Number of trades in period
        - transfer_count: Number of transfers in period
    """
    now = datetime.now(timezone.utc)
    start_time = now - timedelta(hours=hours)

    # Login count
    login_query = select(func.count(SystemLog.id)).where(
        SystemLog.user_id == user_id,
        SystemLog.event_time >= start_time,
        SystemLog.event_code == int(SystemLogEventCode.UserLogin),
    )
    result = await session.execute(login_query)
    login_count = result.scalar() or 0

    # Last login
    last_login_query = (
        select(SystemLog.event_time)
        .where(
            SystemLog.user_id == user_id,
            SystemLog.event_code == int(SystemLogEventCode.UserLogin),
        )
        .order_by(SystemLog.event_time.desc())
        .limit(1)
    )
    result = await session.execute(last_login_query)
    last_login = result.scalar_one_or_none()

    # Session count
    session_query = select(func.count(AuthorizedSession.id)).where(
        AuthorizedSession.user_id == user_id,
    )
    result = await session.execute(session_query)
    session_count = result.scalar() or 0

    # Trade count (involving user's accounts)
    # First get user's account IDs
    accounts_query = select(BankAccount.id).where(BankAccount.user_id == user_id)
    result = await session.execute(accounts_query)
    account_ids = [row[0] for row in result]

    trade_count = 0
    if account_ids:
        trade_query = select(func.count(ExchangeLog.id)).where(
            ExchangeLog.timestamp >= start_time,
            (
                ExchangeLog.from_account_id.in_(account_ids)
                | ExchangeLog.to_account_id.in_(account_ids)
            ),
        )
        result = await session.execute(trade_query)
        trade_count = result.scalar() or 0

    # Transfer count
    transfer_count = 0
    if account_ids:
        transfer_query = select(func.count(LedgerEntry.id)).where(
            LedgerEntry.timestamp >= start_time,
            LedgerEntry.account_id.in_(account_ids),
        )
        result = await session.execute(transfer_query)
        transfer_count = result.scalar() or 0

    return {
        "user_id": user_id,
        "login_count": login_count,
        "last_login": last_login.isoformat() if last_login else None,
        "session_count": session_count,
        "trade_count": trade_count,
        "transfer_count": transfer_count,
        "period_hours": hours,
        "computed_at": now.isoformat(),
    }


# ====================
# Background Job for Computing Stats
# ====================


async def compute_all_stats(
    session: AsyncSession,
    hours_list: List[int] = [1, 24, 168],  # 1h, 24h, 7d
) -> Dict[str, Any]:
    """
    Compute and cache all statistics for the given time periods.
    This function is designed to be called by a background job.
    """
    results = {}

    for hours in hours_list:
        results[f"exchange_{hours}h"] = await get_exchange_stats(
            session, hours, use_cache=False
        )
        results[f"transfer_{hours}h"] = await get_transfer_stats(
            session, hours, use_cache=False
        )
        results[f"api_{hours}h"] = await get_api_stats(session, hours, use_cache=False)
        results[f"user_{hours}h"] = await get_user_stats(
            session, hours, use_cache=False
        )

    return results
