"""Public traffic figures (TA7 of docs/roadmap/TRAFFIC_ANALYTICS.md, section 8).

``GET /stats/public`` (:mod:`txwtf.api.public_stats`) serves, without a login:

- ``rates``: requests per second averaged over the last minute, hour and day,
  and today's busiest minute (UTC day);
- ``live``: live WebSocket connections, and users online (accounts with a
  request in the last :data:`ONLINE_SECONDS`);
- ``countries``: the countries with the most requests over the last day and
  week, with their share of the total;
- ``daily``: requests per UTC day over the last :data:`DAILY_DAYS` days.

The figures come from the traffic series (:mod:`txwtf.core.traffic`) and are
computed at most once per :data:`CACHE_SECONDS` per process.

A country is listed only if at least ``min_clients`` distinct clients (10 by
default) reached the site from it in the window; the rest, and ``ZZ``
(addresses GeoLite2 cannot place), are folded into ``other``, so a ranking
cannot point at one person. Distinct clients are counted per country and
hour by :class:`DistinctClients`: a Valkey HyperLogLog per country and hour
when the cluster has Valkey (``PFADD`` as requests are counted, ``PFCOUNT``
over the window's hours, which counts the union), or in-process sets on a
node without it. A client is its address, as the request log records it,
with an IPv6 address taken as its /64 (one host can use any address in its
/64, as the rate limiter's :func:`~txwtf.core.ratelimit.client_bucket`
groups it), hashed with a key derived from the JWT secret, so neither Valkey
nor memory holds addresses and every node hashes alike.

Regions (states, provinces; ISO 3166-2 codes such as ``US-TX``) are listed
the same way, from ``requests.geo``'s ``region`` label, each needing
``min_clients`` distinct clients of its own; the rest fold into ``other``.
Distinct clients are counted per region and hour alongside the country (a
region code always has a ``-``, so the keys don't collide).

The configuration is one setting, ``traffic.public_stats``, a JSON object
with ``enabled`` (true by default), ``hidden_sections``, ``min_clients`` and
``max_countries``; admins change it through ``/admin/traffic/public``.
"""

import asyncio
import hashlib
import json
import logging
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Set
from typing import Tuple

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core import traffic
from txwtf.core.errors import SettingsError
from txwtf.core.ratelimit import client_bucket

logger = logging.getLogger(__name__)

SETTING_GROUP = "traffic"
SETTING_KEY = "public_stats"

SECTIONS = ("rates", "live", "countries", "daily")

DEFAULT_MIN_CLIENTS = 10
#: A threshold of 1 would let a ranking point at one person.
MIN_MIN_CLIENTS = 2
#: Also the most members kept per country and hour in process (see
#: :class:`DistinctClients`), so any allowed threshold is decided exactly.
MAX_MIN_CLIENTS = 1000
DEFAULT_MAX_COUNTRIES = 10
MAX_MAX_COUNTRIES = 50

#: How long a computed set of figures is served from memory.
CACHE_SECONDS = 60
#: How long a node keeps the configuration before reading it again.
CONFIG_CACHE_SECONDS = 5.0

#: An account counts as online with a request in this many seconds.
ONLINE_SECONDS = 300
DAILY_DAYS = 30
#: The country windows, in hours: the current hour and the ones before it.
COUNTRY_WINDOWS = {"day": 24, "week": 7 * 24}

#: Distinct-client counts are kept for the longest window and a day more.
CLIENT_HOURS_KEPT = COUNTRY_WINDOWS["week"] + 24
CLIENT_KEY_PREFIX = "txwtf:traffic:clients"

UNKNOWN_COUNTRY = "ZZ"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PublicStatsConfig:
    enabled: bool = True
    hidden_sections: FrozenSet[str] = field(default_factory=frozenset)
    min_clients: int = DEFAULT_MIN_CLIENTS
    max_countries: int = DEFAULT_MAX_COUNTRIES

    @property
    def sections(self) -> List[str]:
        """The sections shown, in :data:`SECTIONS` order."""
        return [s for s in SECTIONS if s not in self.hidden_sections]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "hidden_sections": [s for s in SECTIONS if s in self.hidden_sections],
            "min_clients": self.min_clients,
            "max_countries": self.max_countries,
        }


def _bounded_int(data: Dict[str, Any], name: str, default: int, lo: int, hi: int):
    value = data.get(name, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("{} must be an integer".format(name))
    if not lo <= value <= hi:
        raise ValueError("{} must be between {} and {}".format(name, lo, hi))
    return value


def config_from_dict(data: Dict[str, Any]) -> PublicStatsConfig:
    """Build a configuration from stored or submitted fields; ValueError if
    invalid."""
    hidden = frozenset(data.get("hidden_sections") or ())
    unknown = sorted(hidden - set(SECTIONS))
    if unknown:
        raise ValueError(
            "unknown section(s): {}; known: {}".format(
                ", ".join(unknown), ", ".join(SECTIONS)
            )
        )
    return PublicStatsConfig(
        enabled=bool(data.get("enabled", True)),
        hidden_sections=hidden,
        min_clients=_bounded_int(
            data, "min_clients", DEFAULT_MIN_CLIENTS, MIN_MIN_CLIENTS, MAX_MIN_CLIENTS
        ),
        max_countries=_bounded_int(
            data, "max_countries", DEFAULT_MAX_COUNTRIES, 1, MAX_MAX_COUNTRIES
        ),
    )


async def read_config(session: AsyncSession) -> PublicStatsConfig:
    """The stored configuration; the default (on) when none is stored.

    A stored value that no longer parses is logged and the default used.
    """
    from txwtf.core import get_setting

    try:
        raw = await get_setting(
            session, SETTING_GROUP, SETTING_KEY, check_ownership=False
        )
    except SettingsError:
        return PublicStatsConfig()
    if not raw:
        return PublicStatsConfig()
    try:
        return config_from_dict(json.loads(raw))
    except (TypeError, ValueError) as e:
        logger.error("Ignoring an invalid public stats setting: %s", e)
        return PublicStatsConfig()


async def write_config(
    session: AsyncSession, config: PublicStatsConfig
) -> PublicStatsConfig:
    """Store ``config``. The caller authorizes; this writes as the system user."""
    from txwtf.core import set_setting
    from txwtf.core.content_retention import _as_root

    with _as_root(session):
        await set_setting(
            session,
            SETTING_GROUP,
            SETTING_KEY,
            json.dumps(config.to_dict(), sort_keys=True),
        )
    invalidate_cache()
    _config_cache[:] = [config, time.monotonic()]
    return config


# [config, loaded_at]
_config_cache: List[Any] = [None, 0.0]


async def current_config(engine) -> PublicStatsConfig:
    """The configuration in force, from the cache or the database.

    A read error keeps the last configuration this process knew.
    """
    config, loaded_at = _config_cache
    if config is not None and time.monotonic() - loaded_at < CONFIG_CACHE_SECONDS:
        return config
    from txwtf.core.db import SYSTEM_USER_ID, get_session

    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            config = await read_config(session)
    except Exception as e:
        logger.warning("Could not read the public stats setting: %s", e)
        config = config or PublicStatsConfig()
    _config_cache[:] = [config, time.monotonic()]
    return config


# ---------------------------------------------------------------------------
# Distinct clients per country and hour
# ---------------------------------------------------------------------------


def hour_of(when: datetime) -> int:
    """Hours since the epoch: the hour bucket of ``when``."""
    return int(when.timestamp()) // 3600


def window_hours(now: datetime, hours: int) -> List[int]:
    """The ``hours`` hour buckets ending with the current one."""
    current = hour_of(now)
    return list(range(current - hours + 1, current + 1))


_UNSET = object()


class DistinctClients:
    """Counts distinct clients per country and hour.

    :meth:`observe` is called for every request-log row and only adds to a
    set; :meth:`flush` (on the traffic counters' flush) sends the pending
    members to Valkey with ``PFADD``, one HyperLogLog per country and hour
    that expires after :data:`CLIENT_HOURS_KEPT` hours. Without Valkey, or
    when a Valkey call fails, the members are kept in process instead, at
    most :data:`MAX_MIN_CLIENTS` per country and hour: once a set is that
    full, any allowed threshold is met, so the cap changes no decision.
    :meth:`count` is ``PFCOUNT`` over the window's keys (their union) plus
    what this process holds.

    In-process counts are per node, so on several nodes without Valkey a
    country needs the threshold on one node: it errs towards hiding.
    """

    def __init__(self, key: Optional[bytes] = None, redis=_UNSET):
        self._key = key or os.urandom(32)
        self._redis = redis
        self._pending: Dict[Tuple[int, str], Set[str]] = defaultdict(set)
        self._local: Dict[Tuple[int, str], Set[str]] = defaultdict(set)
        self._lock = asyncio.Lock()

    def set_key(self, secret: str) -> None:
        """Derive the hashing key from a secret every node shares."""
        self._key = hashlib.blake2b(
            secret.encode(), digest_size=32, person=b"txwtf-clients"
        ).digest()

    @property
    def redis(self):
        if self._redis is not _UNSET:
            return self._redis
        from txwtf.core.cluster import get_cluster

        return get_cluster().redis

    @property
    def backend(self) -> str:
        return "valkey" if self.redis is not None else "local"

    def _member(self, addr: str) -> str:
        return hashlib.blake2b(addr.encode(), key=self._key, digest_size=8).hexdigest()

    def observe(
        self,
        country: Optional[str],
        addr: Optional[str],
        when: Optional[datetime] = None,
        region: Optional[str] = None,
    ) -> None:
        """Count ``addr`` for its country (and its region, when known)."""
        if not addr:
            return
        when = when or datetime.now(timezone.utc)
        # An IPv6 client counts once per /64, so rotating addresses within
        # it can't make one client look like the ten a country needs.
        member = self._member(client_bucket(addr))
        for place in (country or UNKNOWN_COUNTRY, region):
            if not place:
                continue
            bucket = self._pending[(hour_of(when), place)]
            if len(bucket) < MAX_MIN_CLIENTS:
                bucket.add(member)

    @staticmethod
    def redis_key(country: str, hour: int) -> str:
        return "{}:{}:{}".format(CLIENT_KEY_PREFIX, country, hour)

    def _keep_locally(self, pending) -> None:
        for key, members in pending.items():
            bucket = self._local[key]
            for member in members:
                if len(bucket) >= MAX_MIN_CLIENTS:
                    break
                bucket.add(member)

    def _prune(self, now: datetime) -> None:
        oldest = hour_of(now) - CLIENT_HOURS_KEPT
        for key in [k for k in self._local if k[0] < oldest]:
            del self._local[key]

    async def flush(self, now: Optional[datetime] = None) -> int:
        """Send the pending members on; returns how many (country, hour) sets."""
        async with self._lock:
            pending, self._pending = self._pending, defaultdict(set)
            self._prune(now or datetime.now(timezone.utc))
            if not pending:
                return 0
            client = self.redis
            if client is not None:
                try:
                    pipe = client.pipeline(transaction=False)
                    ttl = CLIENT_HOURS_KEPT * 3600
                    for (hour, country), members in pending.items():
                        key = self.redis_key(country, hour)
                        pipe.pfadd(key, *members)
                        pipe.expire(key, ttl)
                    await pipe.execute()
                    return len(pending)
                except Exception as e:
                    logger.warning("Could not count distinct clients in Valkey: %s", e)
            self._keep_locally(pending)
            return len(pending)

    async def counts(
        self, countries: Iterable[str], hours: List[int]
    ) -> Dict[str, int]:
        """Distinct clients from each country over ``hours`` (a union)."""
        countries = list(countries)
        out = {}
        for country in countries:
            members: Set[str] = set()
            for hour in hours:
                members |= self._local.get((hour, country), set())
                members |= self._pending.get((hour, country), set())
            out[country] = len(members)
        client = self.redis
        if client is not None and countries:
            try:
                pipe = client.pipeline(transaction=False)
                for country in countries:
                    pipe.pfcount(*(self.redis_key(country, h) for h in hours))
                for country, count in zip(countries, await pipe.execute()):
                    # The union of Valkey's and this process's members is at
                    # least the larger of the two.
                    out[country] = max(out[country], int(count))
            except Exception as e:
                logger.warning("Could not read distinct clients from Valkey: %s", e)
        return out

    def clear(self) -> None:
        self._pending.clear()
        self._local.clear()


_clients = DistinctClients()


def get_distinct_clients() -> DistinctClients:
    return _clients


def set_distinct_clients(clients: DistinctClients) -> None:
    global _clients
    _clients = clients


# ---------------------------------------------------------------------------
# The figures
# ---------------------------------------------------------------------------


def _day_start(when: datetime) -> datetime:
    return when.astimezone(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )


async def _requests(session, start: datetime, end: datetime) -> int:
    return sum(
        p["count"] for p in await _requests_points(session, start, end, tier=None)
    )


async def _requests_points(session, start, end, tier) -> List[Dict[str, Any]]:
    return await traffic.read_series(session, "requests", start, end, tier=tier)


async def _rates(session, now: datetime) -> Dict[str, Any]:
    # As /admin/traffic/live: the window ends a bucket ago, so every node has
    # written it.
    end = traffic.floor_time(now, traffic.BUCKET_SECONDS) - timedelta(
        seconds=traffic.BUCKET_SECONDS
    )
    out: Dict[str, Any] = {"end": end.isoformat()}
    for name, seconds in (("minute", 60), ("hour", 3600), ("day", 86400)):
        count = await _requests(session, end - timedelta(seconds=seconds), end)
        out["per_second_" + name] = count / seconds
    day_start = _day_start(now)
    peak = None
    if end > day_start:
        for p in await _requests_points(session, day_start, end, tier="1m"):
            if peak is None or p["count"] > peak["requests"]:
                peak = {"t": p["t"], "requests": p["count"]}
    if peak is not None:
        peak["per_second"] = peak["requests"] / 60.0
    out["today_start"] = day_start.isoformat()
    out["peak_minute"] = peak
    return out


async def _live(session, now: datetime) -> Dict[str, Any]:
    from sqlalchemy import func

    from txwtf.core.model import RequestLog

    end = traffic.floor_time(now, traffic.BUCKET_SECONDS) - timedelta(
        seconds=traffic.BUCKET_SECONDS
    )
    gauge = await traffic.read_gauge(
        session, "connections.live", end - timedelta(seconds=60), end, tier="10s"
    )
    online = (
        await session.exec(
            select(func.count(func.distinct(RequestLog.user_id)))
            .where(RequestLog.user_id.is_not(None))
            .where(RequestLog.timestamp >= now - timedelta(seconds=ONLINE_SECONDS))
        )
    ).one()
    return {
        "connections": int(round(gauge[-1]["total"])) if gauge else 0,
        "users_online": int(online or 0),
        "online_seconds": ONLINE_SECONDS,
    }


async def _countries(
    session, now: datetime, config: PublicStatsConfig, clients: DistinctClients
) -> Dict[str, Any]:
    out: Dict[str, Any] = {"min_clients": config.min_clients}
    for name, hours in COUNTRY_WINDOWS.items():
        span = window_hours(now, hours)
        start = datetime.fromtimestamp(span[0] * 3600, tz=timezone.utc)
        ranked = await traffic.top(session, "country", start, now, limit=10_000)
        total = ranked["total"]
        candidates = [
            e for e in ranked["entries"] if e["value"] != UNKNOWN_COUNTRY and e["count"]
        ]
        distinct = await clients.counts([e["value"] for e in candidates], span)
        listed = [
            e for e in candidates if distinct.get(e["value"], 0) >= config.min_clients
        ][: config.max_countries]
        shown = sum(e["count"] for e in listed)
        other = total - shown

        def share(count):
            return count / total if total else 0.0

        regional = await traffic.top(session, "region", start, now, limit=10_000)
        region_candidates = [e for e in regional["entries"] if e["count"]]
        region_distinct = await clients.counts(
            [e["value"] for e in region_candidates], span
        )
        regions = [
            e
            for e in region_candidates
            if region_distinct.get(e["value"], 0) >= config.min_clients
        ][: config.max_countries]

        out[name] = {
            "start": start.isoformat(),
            "end": now.isoformat(),
            "total": total,
            "countries": [
                {
                    "country": e["value"],
                    "requests": e["count"],
                    "share": share(e["count"]),
                }
                for e in listed
            ],
            "other": {"requests": other, "share": share(other)},
            "regions": [
                {
                    "region": e["value"],
                    "country": e["value"].split("-", 1)[0],
                    "requests": e["count"],
                    "share": share(e["count"]),
                }
                for e in regions
            ],
        }
    return out


async def _daily(session, now: datetime) -> List[Dict[str, Any]]:
    today = _day_start(now)
    start = today - timedelta(days=DAILY_DAYS - 1)
    per_day: Dict[str, int] = defaultdict(int)
    for p in await _requests_points(session, start, now, tier="1h"):
        day = _day_start(datetime.fromisoformat(p["t"]))
        per_day[day.date().isoformat()] += p["count"]
    return [
        {
            "date": (start + timedelta(days=i)).date().isoformat(),
            "requests": per_day.get((start + timedelta(days=i)).date().isoformat(), 0),
        }
        for i in range(DAILY_DAYS)
    ]


async def compute(
    session,
    config: PublicStatsConfig,
    now: Optional[datetime] = None,
    clients: Optional[DistinctClients] = None,
) -> Dict[str, Any]:
    """The figures of the shown sections (hidden ones are None)."""
    now = traffic._aware(now or datetime.now(timezone.utc))
    clients = clients or get_distinct_clients()
    shown = set(config.sections)
    await clients.flush(now)
    return {
        "generated_at": now.isoformat(),
        "cache_seconds": CACHE_SECONDS,
        "sections": config.sections,
        "rates": await _rates(session, now) if "rates" in shown else None,
        "live": await _live(session, now) if "live" in shown else None,
        "countries": (
            await _countries(session, now, config, clients)
            if "countries" in shown
            else None
        ),
        "daily": await _daily(session, now) if "daily" in shown else None,
    }


# ---------------------------------------------------------------------------
# Per-process cache of the figures
# ---------------------------------------------------------------------------


class _StatsCache:
    def __init__(self):
        self.key: Optional[Tuple] = None
        self.value: Optional[Dict[str, Any]] = None
        self.at = 0.0
        self.lock = asyncio.Lock()


_stats_cache = _StatsCache()


def invalidate_cache() -> None:
    """Forget the cached figures and configuration (tests, after a change)."""
    _stats_cache.key = None
    _stats_cache.value = None
    _stats_cache.at = 0.0
    _config_cache[:] = [None, 0.0]


def _cache_key(config: PublicStatsConfig) -> Tuple:
    return (config.hidden_sections, config.min_clients, config.max_countries)


async def cached_stats(
    engine,
    config: PublicStatsConfig,
    clock: Callable[[], float] = time.monotonic,
) -> Tuple[Dict[str, Any], int]:
    """The figures for ``config``, computed at most once per
    :data:`CACHE_SECONDS`; returns them and their age in seconds."""
    from txwtf.core.db import SYSTEM_USER_ID, get_session

    key = _cache_key(config)

    def fresh():
        if _stats_cache.key == key and _stats_cache.value is not None:
            age = clock() - _stats_cache.at
            if age < CACHE_SECONDS:
                return _stats_cache.value, int(age)
        return None

    hit = fresh()
    if hit is not None:
        return hit
    async with _stats_cache.lock:
        # Whoever held the lock may have just computed them.
        hit = fresh()
        if hit is not None:
            return hit
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            value = await compute(session, config)
        _stats_cache.key, _stats_cache.value, _stats_cache.at = key, value, clock()
        return value, 0
