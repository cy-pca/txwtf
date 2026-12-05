"""Traffic series: in-memory counters, 10-second buckets, rollups and reads.

TA2 of docs/roadmap/TRAFFIC_ANALYTICS.md. Each process counts what it serves
in memory and appends one row per series, label set and complete 10-second
bucket to ``traffic_point_10s`` whenever the request log flushes
(:class:`txwtf.core.request_log.RequestLogWriter`). A leader-only job
(:class:`txwtf.core.jobs.TrafficRollupJobManager`) folds complete minutes into
``traffic_point_1m`` and complete hours into ``traffic_point_1h``; retention
keeps each tier for its own window. Rows are insert-only: several nodes
writing the same bucket each add a row, and readers and the rollup sum them.

The series come from the request log's rows (``RequestLogWriter.record`` calls
:meth:`TrafficCounters.observe_request`), so the rate limiter's 429s and the
country policy's refusals are counted where they're logged:

========================  =======================================  ==========
series                    labels                                   value
========================  =======================================  ==========
``requests``              ``group``, ``method``, ``status_class``  1
``latency_ms``            ``group``                                ms
``bytes.in``              ``proto``, ``group``                     bytes
``bytes.out``             ``proto``, ``group``                     bytes
``requests.geo``          ``country`` (``ZZ`` when unknown)        1
``logins``                ``method``, ``result``                   1
``refusals``              ``reason``                               1
``ws.sessions``           ``result`` (``accepted``, ``refused``)   1
``connections.live``      ``proto`` (``ws``), ``node``             gauge
``sessions.active``       (none; the rollup job samples it)        gauge
========================  =======================================  ==========

``group`` is a path's first segment when the app routes it (the matched
route's, or a known group's), else ``other``, so label cardinality stays
bounded. A gauge's points are samples: ``sum / count`` is the average over the
bucket, ``max`` its peak. A gauge each node samples for itself carries a
``node`` label (:func:`txwtf.core.cluster.get_node_id`), so :func:`read_gauge`
can add the nodes' averages up.

Reads (:func:`read_series`, :func:`read_gauge`, :func:`top`, :func:`live`)
take a coarse tier up to its rollup watermark and the finer tiers after it,
so the latest minutes are included before the rollup reaches them.
"""

import asyncio
import logging
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Type

from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select

from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import (
    TrafficPoint1h,
    TrafficPoint1m,
    TrafficPoint10s,
    TrafficPointBase,
)

logger = logging.getLogger(__name__)

BUCKET_SECONDS = 10

TIERS: Dict[str, Type[TrafficPointBase]] = {
    "10s": TrafficPoint10s,
    "1m": TrafficPoint1m,
    "1h": TrafficPoint1h,
}
TIER_SECONDS = {"10s": 10, "1m": 60, "1h": 3600}

# Login routes, and the login method each one is.
_LOGIN_ROUTES = {
    "/user/login": "password",
    "/user/login/2fa": "2fa",
    "/user/login/oidc": "oidc",
    "/oauth/token": "oauth",
}

_counters: Optional["TrafficCounters"] = None


def _label_value(value: Any) -> str:
    text = str(value if value is not None else "")
    return text.replace(",", "_").replace("=", "_")[:64]


def canonical_labels(labels: Optional[Dict[str, Any]]) -> str:
    """``{"b": 2, "a": 1}`` -> ``"a=1,b=2"``; the stored form of a label set."""
    if not labels:
        return ""
    return ",".join(
        f"{_label_value(k)}={_label_value(v)}" for k, v in sorted(labels.items())
    )


def parse_labels(text: str) -> Dict[str, str]:
    if not text:
        return {}
    out = {}
    for part in text.split(","):
        key, _, value = part.partition("=")
        out[key] = value
    return out


def floor_time(when: datetime, seconds: int) -> datetime:
    epoch = int(when.timestamp())
    return datetime.fromtimestamp(epoch - epoch % seconds, tz=timezone.utc)


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=timezone.utc)


@dataclass
class _Agg:
    count: int = 0
    sum: float = 0.0
    min: Optional[float] = None
    max: Optional[float] = None

    def add(self, value: float) -> None:
        self.count += 1
        self.sum += value
        self.min = value if self.min is None else min(self.min, value)
        self.max = value if self.max is None else max(self.max, value)


class TrafficCounters:
    """One process's counters for the current and recent 10-second buckets."""

    def __init__(
        self,
        engine: Optional[AsyncEngine],
        groups: Optional[Iterable[str]] = None,
        node: Optional[str] = None,
    ):
        if node is None:
            from txwtf.core.cluster import get_node_id

            node = get_node_id()
        self.engine = engine
        self.groups: Set[str] = set(groups or ())
        self.node = node
        self.ws_live = 0
        self.written = 0
        #: TA7's distinct clients per country and hour
        #: (:class:`txwtf.core.public_stats.DistinctClients`). Set by create_app.
        self.clients = None
        self._buckets: Dict[Tuple[datetime, str, str], _Agg] = {}
        self._lock = asyncio.Lock()

    # ---- observing -------------------------------------------------------

    def _now(self) -> datetime:
        return datetime.now(timezone.utc)

    def observe(
        self,
        series: str,
        labels: Optional[Dict[str, Any]] = None,
        value: float = 1.0,
        when: Optional[datetime] = None,
    ) -> None:
        bucket = floor_time(when or self._now(), BUCKET_SECONDS)
        key = (bucket, series, canonical_labels(labels))
        agg = self._buckets.get(key)
        if agg is None:
            agg = self._buckets[key] = _Agg()
        agg.add(float(value))

    def group_of(self, path: Optional[str], route: Optional[str] = None) -> str:
        """The ``group`` label: the path's first segment if the app routes it.

        ``route`` is the matched route's path template (``scope["route"]``).
        FastAPI 0.140 and later give it without the prefix its router was
        included with, so when a route matched, the request path's own first
        segment is the group, and is remembered for requests refused before
        routing. A route that starts with a parameter (a catch-all) doesn't
        count, or any path could make a group; then, and when nothing
        matched, the segment counts only if it is a known group.
        """
        segment = (path or "/").strip("/").split("/", 1)[0]
        if not segment:
            return "root"
        if route is not None and not route.strip("/").startswith("{"):
            self.groups.add(segment)
            return segment
        return segment if segment in self.groups else "other"

    def observe_request(
        self,
        row: Dict[str, Any],
        refusal: Optional[str] = None,
        route: Optional[str] = None,
    ) -> None:
        """Count one request-log row (see the module docstring's table)."""
        path = row.get("endpoint") or "/"
        method = row.get("method") or "GET"
        status = int(row.get("status_code") or 0)
        group = self.group_of(path, route)
        proto = "ws" if method == "WS" else "http"

        if proto == "ws":
            self.observe(
                "ws.sessions", {"result": "accepted" if status == 101 else "refused"}
            )
        else:
            self.observe(
                "requests",
                {
                    "group": group,
                    "method": method,
                    "status_class": f"{status // 100}xx",
                },
            )
            self.observe(
                "latency_ms", {"group": group}, row.get("response_time_ms") or 0.0
            )
        self.observe(
            "bytes.in", {"proto": proto, "group": group}, row.get("request_size") or 0
        )
        self.observe(
            "bytes.out", {"proto": proto, "group": group}, row.get("response_size") or 0
        )
        self.observe("requests.geo", {"country": row.get("geo_country_code") or "ZZ"})
        if self.clients is not None:
            self.clients.observe(
                row.get("geo_country_code"), row.get("remote_addr"), self._now()
            )

        login_method = _LOGIN_ROUTES.get(path) if method == "POST" else None
        if login_method and refusal is None:
            self.observe(
                "logins",
                {"method": login_method, "result": "ok" if status == 200 else "fail"},
            )
            if status in (400, 401, 403):
                refusal = refusal or "auth"

        if refusal is not None:
            self.observe("refusals", {"reason": refusal})

    def ws_opened(self) -> None:
        self.ws_live += 1

    def ws_closed(self) -> None:
        self.ws_live = max(0, self.ws_live - 1)

    def sample_gauges(self) -> None:
        """Record the gauges' current values (called on every flush)."""
        self.observe(
            "connections.live", {"proto": "ws", "node": self.node}, self.ws_live
        )

    # ---- flushing --------------------------------------------------------

    def _take(self, final: bool) -> List[TrafficPoint10s]:
        current = floor_time(self._now(), BUCKET_SECONDS)
        rows = []
        for key in list(self._buckets):
            bucket, series, labels = key
            if not final and bucket >= current:
                continue
            agg = self._buckets.pop(key)
            rows.append(
                TrafficPoint10s(
                    series=series,
                    labels=labels,
                    bucket_start=bucket,
                    count=agg.count,
                    sum=agg.sum,
                    min=agg.min,
                    max=agg.max,
                )
            )
        return rows

    async def flush(self, final: bool = False) -> int:
        """Write the complete buckets (every bucket when ``final``)."""
        if self.clients is not None:
            try:
                await self.clients.flush()
            except Exception as e:
                logger.warning("Failed to count distinct clients: %s", e)
        if self.engine is None:
            return 0
        async with self._lock:
            rows = self._take(final)
            if not rows:
                return 0
            try:
                async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
                    s.add_all(rows)
                    await s.commit()
            except Exception as e:
                logger.warning("Failed to write %d traffic point(s): %s", len(rows), e)
                return 0
            self.written += len(rows)
            return len(rows)


def set_traffic_counters(counters: Optional[TrafficCounters]) -> None:
    global _counters
    _counters = counters


def get_traffic_counters() -> Optional[TrafficCounters]:
    return _counters


def route_groups(routes: Iterable[Any]) -> Set[str]:
    """The first path segments of an app's top-level routes.

    A starting set for the ``group`` label. FastAPI 0.140 and later keep
    included routers as single entries without a path, so their groups are
    learned from the matched route instead (:meth:`TrafficCounters.group_of`).
    """
    groups = set()
    for route in routes:
        path = getattr(route, "path", "") or ""
        segment = path.strip("/").split("/", 1)[0]
        if segment and "{" not in segment:
            groups.add(segment)
    return groups


# ---- rollups -------------------------------------------------------------


def _fold(rows: Sequence[TrafficPointBase], seconds: int) -> Dict[Tuple, _Agg]:
    out: Dict[Tuple, _Agg] = defaultdict(_Agg)
    for r in rows:
        key = (floor_time(_aware(r.bucket_start), seconds), r.series, r.labels)
        agg = out[key]
        agg.count += r.count
        agg.sum += r.sum
        if r.min is not None:
            agg.min = r.min if agg.min is None else min(agg.min, r.min)
        if r.max is not None:
            agg.max = r.max if agg.max is None else max(agg.max, r.max)
    return out


async def _watermark(session, tier: str) -> Optional[datetime]:
    from txwtf.core import get_setting

    try:
        value = await get_setting(session, "traffic", "rollup", "tier_" + tier)
    except Exception:  # no watermark yet
        return None
    if not value:
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


async def _set_watermark(session, tier: str, when: datetime) -> None:
    from txwtf.core import set_setting

    await set_setting(
        session, "traffic", "rollup", "tier_" + tier, when.isoformat(), do_commit=False
    )


async def rollup(
    session,
    source: str,
    target: str,
    now: Optional[datetime] = None,
    margin: timedelta = timedelta(seconds=20),
) -> int:
    """Fold complete ``source`` buckets into ``target`` buckets; returns rows written.

    A target bucket is complete once it ended ``margin`` ago (flush lag).
    The progress is kept as a watermark (setting ``traffic.rollup.tier_<target>``),
    so a bucket is folded once even when the job restarts.
    """
    src_model, dst_model = TIERS[source], TIERS[target]
    step = TIER_SECONDS[target]
    now = now or datetime.now(timezone.utc)
    end = floor_time(now - margin, step)

    start = await _watermark(session, target)
    if start is None:
        first = (
            await session.exec(
                select(src_model.bucket_start).order_by(src_model.bucket_start).limit(1)
            )
        ).first()
        if first is None:
            return 0
        start = floor_time(_aware(first), step)
    if start >= end:
        return 0

    rows = (
        await session.exec(
            select(src_model)
            .where(src_model.bucket_start >= start)
            .where(src_model.bucket_start < end)
        )
    ).all()
    folded = _fold(rows, step)
    session.add_all(
        dst_model(
            series=series,
            labels=labels,
            bucket_start=bucket,
            count=agg.count,
            sum=agg.sum,
            min=agg.min,
            max=agg.max,
        )
        for (bucket, series, labels), agg in folded.items()
    )
    await _set_watermark(session, target, end)
    await session.commit()
    return len(folded)


async def sample_active_sessions(session, now: Optional[datetime] = None) -> int:
    """Write ``sessions.active`` (live, unexpired sessions) as a 10 s point.

    The rollup job samples it once a minute and folds it up like the rest.
    """
    from sqlalchemy import func

    from txwtf.core.model import AuthorizedSession

    now = now or datetime.now(timezone.utc)
    count = (
        await session.exec(
            select(func.count(AuthorizedSession.id))
            .where(AuthorizedSession.active == True)  # noqa: E712
            .where(AuthorizedSession.expires_time > now)
        )
    ).one()
    session.add(
        TrafficPoint10s(
            series="sessions.active",
            labels="",
            bucket_start=floor_time(now, BUCKET_SECONDS),
            count=1,
            sum=float(count),
            min=float(count),
            max=float(count),
        )
    )
    await session.commit()
    return int(count)


# ---- reading -------------------------------------------------------------


def pick_tier(start: datetime, end: datetime) -> str:
    """The finest tier that keeps a range to a sensible number of points."""
    span = (end - start).total_seconds()
    if span <= 2 * 3600:
        return "10s"
    if span <= 3 * 86400:
        return "1m"
    return "1h"


async def _stitched_rows(
    session,
    series: str,
    start: datetime,
    end: datetime,
    tier: str,
    step: Optional[int] = None,
) -> List[Tuple[datetime, str, int, float, Optional[float], Optional[float]]]:
    """Rows of ``series`` in ``[start, end)``, each bucket floored to ``step``.

    ``tier`` is read up to its rollup watermark (everything for ``10s``),
    and the next finer tier covers the rest.
    """
    step = step or TIER_SECONDS[tier]
    order = list(TIERS)
    finer = order[order.index(tier) - 1] if tier != order[0] else None
    upto = end
    if finer is not None:
        mark = await _watermark(session, tier)
        upto = start if mark is None else max(start, min(end, mark))
    out = []
    if upto > start:
        model = TIERS[tier]
        rows = (
            await session.exec(
                select(model)
                .where(model.series == series)
                .where(model.bucket_start >= start)
                .where(model.bucket_start < upto)
            )
        ).all()
        out.extend(
            (
                floor_time(_aware(r.bucket_start), step),
                r.labels,
                r.count,
                r.sum,
                r.min,
                r.max,
            )
            for r in rows
        )
    if finer is not None and upto < end:
        out.extend(await _stitched_rows(session, series, upto, end, finer, step))
    return out


def _matches(parsed: Dict[str, str], want: Optional[Dict[str, str]]) -> bool:
    return all(parsed.get(k) == v for k, v in (want or {}).items())


async def read_series(
    session,
    series: str,
    start: datetime,
    end: datetime,
    tier: Optional[str] = None,
    labels: Optional[Dict[str, str]] = None,
    group_by: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Points of ``series`` in ``[start, end)``, summed across nodes.

    ``labels`` keeps only label sets with those values; ``group_by`` names the
    labels to keep apart (the others are summed over). Returns
    ``[{"t": iso, "labels": {...}, "count", "sum", "min", "max"}]`` sorted by
    time.
    """
    start, end = _aware(start), _aware(end)
    tier = tier or pick_tier(start, end)
    keep = list(group_by or [])
    out: Dict[Tuple, _Agg] = defaultdict(_Agg)
    for bucket, label_text, count, total, lo, hi in await _stitched_rows(
        session, series, start, end, tier
    ):
        parsed = parse_labels(label_text)
        if not _matches(parsed, labels):
            continue
        key_labels = tuple((k, parsed.get(k, "")) for k in keep)
        agg = out[(bucket, key_labels)]
        agg.count += count
        agg.sum += total
        if lo is not None:
            agg.min = lo if agg.min is None else min(agg.min, lo)
        if hi is not None:
            agg.max = hi if agg.max is None else max(agg.max, hi)
    return [
        {
            "t": t.isoformat(),
            "labels": dict(key_labels),
            "count": agg.count,
            "sum": agg.sum,
            "min": agg.min,
            "max": agg.max,
        }
        for (t, key_labels), agg in sorted(out.items(), key=lambda kv: kv[0][0])
    ]


async def read_gauge(
    session,
    series: str,
    start: datetime,
    end: datetime,
    tier: Optional[str] = None,
    labels: Optional[Dict[str, str]] = None,
) -> List[Dict[str, Any]]:
    """A per-node gauge in ``[start, end)``, added up across nodes.

    Each node's average over a bucket is ``sum / count`` of its rows; the
    total is the nodes' averages added, and ``peak`` their peaks added (an
    upper bound, since the peaks needn't coincide). Returns
    ``[{"t", "total", "peak", "nodes": {node: average}}]`` sorted by time.
    """
    start, end = _aware(start), _aware(end)
    tier = tier or pick_tier(start, end)
    per_node: Dict[Tuple[datetime, str], _Agg] = defaultdict(_Agg)
    for bucket, label_text, count, total, _lo, hi in await _stitched_rows(
        session, series, start, end, tier
    ):
        parsed = parse_labels(label_text)
        if not _matches(parsed, labels):
            continue
        agg = per_node[(bucket, parsed.get("node", ""))]
        agg.count += count
        agg.sum += total
        if hi is not None:
            agg.max = hi if agg.max is None else max(agg.max, hi)
    buckets: Dict[datetime, Dict[str, Any]] = {}
    for (bucket, node), agg in per_node.items():
        point = buckets.setdefault(bucket, {"total": 0.0, "peak": 0.0, "nodes": {}})
        average = agg.sum / agg.count if agg.count else 0.0
        point["nodes"][node] = average
        point["total"] += average
        point["peak"] += agg.max or 0.0
    return [{"t": t.isoformat(), **buckets[t]} for t in sorted(buckets)]


# Every series, and what a point's value is: the number of events
# ("count"), their total ("sum", bytes), their average ("mean", ms), a
# sampled gauge's average ("gauge"), or a per-node gauge's nodes added up
# ("node_gauge", see read_gauge).
SERIES = {
    "requests": "count",
    "requests.geo": "count",
    "logins": "count",
    "refusals": "count",
    "ws.sessions": "count",
    "bytes.in": "sum",
    "bytes.out": "sum",
    "latency_ms": "mean",
    "sessions.active": "gauge",
    "connections.live": "node_gauge",
}


def point_value(kind: str, point: Dict[str, Any]) -> Optional[float]:
    """A :func:`read_series` point's value for a series of ``kind``."""
    if kind == "count":
        return float(point["count"])
    if kind == "sum":
        return point["sum"]
    return point["sum"] / point["count"] if point["count"] else None


# What /admin/traffic/top can rank by: (series, label).
TOP_BY = {
    "group": ("requests", "group"),
    "status_class": ("requests", "status_class"),
    "country": ("requests.geo", "country"),
    "refusal_reason": ("refusals", "reason"),
    "login_method": ("logins", "method"),
}


async def top(
    session,
    by: str,
    start: datetime,
    end: datetime,
    limit: int = 10,
    labels: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """The label values of ``TOP_BY[by]`` with the most events in the range.

    Returns ``{"total", "entries": [{"value", "count", "share"}]}``, largest
    first; ``share`` is the fraction of ``total``.
    """
    series, label = TOP_BY[by]
    counts: Dict[str, int] = defaultdict(int)
    for _bucket, label_text, count, _sum, _lo, _hi in await _stitched_rows(
        session, series, _aware(start), _aware(end), pick_tier(start, end)
    ):
        parsed = parse_labels(label_text)
        if _matches(parsed, labels):
            counts[parsed.get(label, "")] += count
    total = sum(counts.values())
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:limit]
    return {
        "total": total,
        "entries": [
            {"value": v, "count": c, "share": (c / total) if total else 0.0}
            for v, c in ranked
        ],
    }


LIVE_WINDOW_SECONDS = 60


async def live(session, now: Optional[datetime] = None) -> Dict[str, Any]:
    """The last complete minute of 10 s points, summed across nodes.

    The window ends at the start of the previous 10 s bucket, so every node
    has had a flush to write it. Gauges are the window's latest bucket.
    """
    now = _aware(now or datetime.now(timezone.utc))
    end = floor_time(now, BUCKET_SECONDS) - timedelta(seconds=BUCKET_SECONDS)
    start = end - timedelta(seconds=LIVE_WINDOW_SECONDS)
    seconds = float(LIVE_WINDOW_SECONDS)

    async def by(series: str, label: str) -> Dict[str, int]:
        out: Dict[str, int] = defaultdict(int)
        for p in await read_series(
            session, series, start, end, tier="10s", group_by=[label]
        ):
            out[p["labels"][label]] += p["count"]
        return dict(out)

    async def summed(series: str) -> Tuple[int, float, Optional[float]]:
        count, total, peak = 0, 0.0, None
        for p in await read_series(session, series, start, end, tier="10s"):
            count += p["count"]
            total += p["sum"]
            if p["max"] is not None:
                peak = p["max"] if peak is None else max(peak, p["max"])
        return count, total, peak

    status = await by("requests", "status_class")
    requests = sum(status.values())
    latency_count, latency_sum, latency_max = await summed("latency_ms")
    _, bytes_in, _ = await summed("bytes.in")
    _, bytes_out, _ = await summed("bytes.out")
    ws = await read_gauge(session, "connections.live", start, end, tier="10s")
    sessions = await read_series(
        session,
        "sessions.active",
        end - timedelta(minutes=5),
        end + timedelta(seconds=BUCKET_SECONDS),
        tier="1m",
    )
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "window_seconds": LIVE_WINDOW_SECONDS,
        "requests": requests,
        "requests_per_second": requests / seconds,
        "requests_by_status_class": status,
        "latency_ms_avg": (latency_sum / latency_count) if latency_count else None,
        "latency_ms_max": latency_max,
        "bytes_in_per_second": bytes_in / seconds,
        "bytes_out_per_second": bytes_out / seconds,
        "logins": await by("logins", "result"),
        "refusals": await by("refusals", "reason"),
        "ws_sessions": await by("ws.sessions", "result"),
        "connections_live": ws[-1]["total"] if ws else 0.0,
        "connections_live_by_node": ws[-1]["nodes"] if ws else {},
        "sessions_active": sessions[-1]["max"] if sessions else None,
    }
