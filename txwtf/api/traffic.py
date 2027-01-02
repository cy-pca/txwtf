"""
Traffic analytics admin API (TA3 of docs/roadmap/TRAFFIC_ANALYTICS.md).

- ``GET /admin/traffic/live``: the last complete minute, summed across nodes,
  with the live WebSocket connections per node.
- ``GET /admin/traffic/series``: one series over a range, from the tier that
  fits it (or the step asked for, up to a day), filtered and split by labels.
- ``GET /admin/traffic/top``: the groups, countries, regions, client
  families, status classes, refusal reasons or login methods with the most
  events over the last hours, optionally filtered by labels.

All three need ``StatsTrafficView``. The country policy's endpoints are in
:mod:`txwtf.api.country_policy`. The figures come from
:mod:`txwtf.core.traffic`.
"""

import logging
from datetime import datetime, timedelta, timezone
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.api.model import (
    TrafficLiveResponse,
    TrafficSeriesPoint,
    TrafficSeriesResponse,
    TrafficTopEntry,
    TrafficTopResponse,
)
from txwtf.core import traffic
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.db import get_session

logger = logging.getLogger(__name__)

# A series read returns at most this many buckets per label set: at step
# 1h that's about 208 days, so longer ranges need step 1d (the hour tier
# keeps 1095 days).
MAX_POINTS = 5000
# The furthest back /admin/traffic/top looks (the hour tier's default
# retention).
MAX_TOP_HOURS = 1095 * 24

_ERROR_STATUS = {
    ErrorCode.InvalidInput: 400,
    ErrorCode.AccessDenied: 403,
}


def _parse_time(value: Optional[str], name: str) -> Optional[datetime]:
    if value is None or value == "":
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(
            status_code=400, detail=f"{name} is not an ISO 8601 time: {value}"
        )
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return when


def _parse_labels(value: Optional[str]) -> dict:
    if not value:
        return {}
    labels = {}
    for part in value.split(","):
        key, sep, val = part.partition("=")
        if not sep or not key.strip():
            raise HTTPException(
                status_code=400,
                detail=f"labels must be key=value pairs separated by commas: {value}",
            )
        labels[key.strip()] = val.strip()
    return labels


def get_traffic_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    from txwtf.api import JWTBearer, map_txwtf_errors

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)
    router = APIRouter(
        prefix="/admin/traffic",
        tags=["traffic"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Forbidden"},
        },
    )

    def _session(token_payload):
        return get_session(
            engine,
            user_id=token_payload["user_id"],
            required_perms=[PermissionCode.StatsTrafficView],
        )

    @router.get("/live", response_model=TrafficLiveResponse)
    async def get_traffic_live(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """The last complete minute of traffic, summed across nodes.

        Rates are per second over the minute that ended one 10 s bucket ago,
        so every node has written it. Live WebSocket connections are the
        latest bucket's, per node and added up; ``sessions_active`` is the
        latest minute's count of logged-in sessions.
        """
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with _session(token_payload) as session:
                return TrafficLiveResponse(**await traffic.live(session))

    @router.get("/series", response_model=TrafficSeriesResponse)
    async def get_traffic_series(
        name: str = Query(..., description="Series name, e.g. requests"),
        start: Optional[str] = Query(
            None, alias="from", description="ISO 8601; default an hour before `to`"
        ),
        end: Optional[str] = Query(
            None, alias="to", description="ISO 8601; default now"
        ),
        step: str = Query(
            "auto",
            description="10s, 1m, 1h, 1d, or auto (the tier that fits the range)",
        ),
        labels: Optional[str] = Query(
            None, description="Keep only these label values: key=value,key=value"
        ),
        group_by: Optional[str] = Query(
            None,
            description="Labels to keep apart, comma separated; the rest are summed",
        ),
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """One series over a range, summed across nodes.

        A point's ``value`` is what the series measures (``kind``): events
        for ``count``, bytes for ``sum``, the average for ``mean`` and
        ``gauge``, and the nodes added up for ``node_gauge``
        (``group_by=node`` gives each node), whose ``max`` is the peak.
        ``1d`` folds the hour tier by UTC day; ``auto`` takes it when hours
        would be more than ``MAX_POINTS``. The latest minutes come from the
        finer tiers until the rollup reaches them.
        """
        kind = traffic.SERIES.get(name)
        if kind is None:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown series {name}; known: {', '.join(sorted(traffic.SERIES))}",
            )
        to = _parse_time(end, "to") or datetime.now(timezone.utc)
        frm = _parse_time(start, "from") or to - timedelta(hours=1)
        if frm >= to:
            raise HTTPException(status_code=400, detail="from must be before to")
        span = (to - frm).total_seconds()
        if step == "auto":
            step = traffic.pick_tier(frm, to)
            if span / traffic.STEPS[step][1] > MAX_POINTS:
                step = "1d"
        elif step not in traffic.STEPS:
            raise HTTPException(
                status_code=400, detail="step must be 10s, 1m, 1h, 1d or auto"
            )
        tier, seconds = traffic.STEPS[step]
        if span / seconds > MAX_POINTS:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"More than {MAX_POINTS} points at step {step}; use a coarser "
                    "step (up to 1d) or a shorter range"
                ),
            )
        want = _parse_labels(labels)
        keep = [g.strip() for g in (group_by or "").split(",") if g.strip()]

        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with _session(token_payload) as session:
                if kind == "node_gauge":
                    points = []
                    for p in await traffic.read_gauge(
                        session, name, frm, to, tier=tier, labels=want, step=seconds
                    ):
                        if "node" in keep:
                            points.extend(
                                TrafficSeriesPoint(
                                    t=p["t"],
                                    labels={"node": node},
                                    value=value,
                                    max=p["node_peaks"].get(node),
                                )
                                for node, value in sorted(p["nodes"].items())
                            )
                        else:
                            points.append(
                                TrafficSeriesPoint(
                                    t=p["t"], value=p["total"], max=p["peak"]
                                )
                            )
                else:
                    points = [
                        TrafficSeriesPoint(**p, value=traffic.point_value(kind, p))
                        for p in await traffic.read_series(
                            session,
                            name,
                            frm,
                            to,
                            tier=tier,
                            labels=want,
                            group_by=keep,
                            step=seconds,
                        )
                    ]
        return TrafficSeriesResponse(
            name=name,
            kind=kind,
            step=step,
            start=frm.isoformat(),
            end=to.isoformat(),
            points=points,
        )

    @router.get("/top", response_model=TrafficTopResponse)
    async def get_traffic_top(
        by: str = Query(
            ...,
            description=(
                "group, country, region, client, status_class, refusal_reason "
                "or login_method"
            ),
        ),
        hours: int = Query(24, ge=1, le=MAX_TOP_HOURS),
        limit: int = Query(10, ge=1, le=100),
        labels: Optional[str] = Query(
            None,
            description=(
                "Count only events with these label values of the ranked "
                "series: key=value,key=value (e.g. status_class=5xx for by=group)"
            ),
        ),
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """The label values with the most events over the last ``hours``.

        ``share`` is each one's fraction of the total. ``labels`` filters on
        the other labels of the series ``by`` ranks (``requests`` for
        ``group`` and ``status_class``, ``requests.geo`` for ``country`` and
        ``region``, and so on), e.g. ``by=region&labels=country=US``.
        """
        if by not in traffic.TOP_BY:
            detail = f"by must be one of {', '.join(traffic.TOP_BY)}"
            raise HTTPException(status_code=400, detail=detail)
        want = _parse_labels(labels)
        to = datetime.now(timezone.utc)
        frm = to - timedelta(hours=hours)
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with _session(token_payload) as session:
                result = await traffic.top(
                    session, by, frm, to, limit=limit, labels=want
                )
        return TrafficTopResponse(
            by=by,
            hours=hours,
            start=frm.isoformat(),
            end=to.isoformat(),
            total=result["total"],
            entries=[TrafficTopEntry(**e) for e in result["entries"]],
        )

    return router
