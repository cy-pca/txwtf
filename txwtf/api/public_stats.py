"""Public traffic figures (TA7 of docs/roadmap/TRAFFIC_ANALYTICS.md, section 8).

- ``GET /stats/public``: no login; the ``public_stats`` rate-limit tier;
  served from a per-process cache refreshed every 60 s. A 404 when an admin
  has turned it off.
- ``GET/PUT /admin/traffic/public``: turn it off or on, hide sections, and
  set the distinct-client threshold (``TrafficPublicStatsGet``/``Set``).

The figures and the threshold rule are in :mod:`txwtf.core.public_stats`.

NOTE: this module must NOT use ``from __future__ import annotations`` — FastAPI
needs live ``Annotated[..., Depends(...)]`` metadata to wire the JWT dependency.
"""

import logging
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.responses import JSONResponse

from txwtf.core import public_stats as ps
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.db import get_session

logger = logging.getLogger(__name__)


class PublicPeakMinute(BaseModel):
    t: str = Field(description="The minute's start (ISO 8601, UTC)")
    requests: int
    per_second: float


class PublicRates(BaseModel):
    """Requests per second, averaged over windows ending at ``end``."""

    end: str
    per_second_minute: float
    per_second_hour: float
    per_second_day: float
    today_start: str = Field(description="Midnight UTC; today's peak is since then")
    peak_minute: Optional[PublicPeakMinute] = None


class PublicLive(BaseModel):
    connections: int = Field(description="Live WebSocket connections, all nodes")
    users_online: int = Field(
        description="Accounts with a request in the last online_seconds"
    )
    online_seconds: int


class PublicCountry(BaseModel):
    country: str = Field(description="ISO 3166-1 alpha-2")
    requests: int
    share: float


class PublicRegion(BaseModel):
    region: str = Field(description="ISO 3166-2, e.g. US-TX")
    country: str = Field(description="ISO 3166-1 alpha-2")
    requests: int
    share: float = Field(description="Of all requests in the window")


class PublicOther(BaseModel):
    requests: int
    share: float


class PublicCountryWindow(BaseModel):
    start: str
    end: str
    total: int
    countries: List[PublicCountry] = []
    other: PublicOther = Field(
        description="Countries under the threshold or the limit, and unplaced "
        "addresses"
    )
    regions: List[PublicRegion] = Field(
        default_factory=list,
        description="Regions (states, provinces) with at least min_clients "
        "distinct clients, most requests first",
    )


class PublicCountries(BaseModel):
    min_clients: int = Field(
        description="Distinct clients a country needs in a window to be listed"
    )
    day: PublicCountryWindow
    week: PublicCountryWindow


class PublicDay(BaseModel):
    date: str
    requests: int


class PublicStatsResponse(BaseModel):
    generated_at: str
    cache_seconds: int
    sections: List[str] = Field(description="The sections shown; hidden ones are null")
    rates: Optional[PublicRates] = None
    live: Optional[PublicLive] = None
    countries: Optional[PublicCountries] = None
    daily: Optional[List[PublicDay]] = None


class PublicStatsConfigBody(BaseModel):
    """What ``/stats/public`` shows, as the admin API reads and writes it."""

    enabled: bool = Field(True, description="Serve /stats/public at all")
    hidden_sections: List[str] = Field(
        default_factory=list,
        description="Sections to leave out: " + ", ".join(ps.SECTIONS),
    )
    min_clients: int = Field(
        ps.DEFAULT_MIN_CLIENTS,
        description="Distinct clients a country needs in a window to be listed "
        "({}-{})".format(ps.MIN_MIN_CLIENTS, ps.MAX_MIN_CLIENTS),
    )
    max_countries: int = Field(
        ps.DEFAULT_MAX_COUNTRIES,
        description="Countries listed per window (1-{})".format(ps.MAX_MAX_COUNTRIES),
    )


class PublicStatsConfigResponse(PublicStatsConfigBody):
    sections: List[str] = Field(description="Every section, in order")
    distinct_clients: str = Field(
        description="Where distinct clients are counted: valkey, or local "
        "(in process, per node)"
    )


_ERROR_STATUS = {
    ErrorCode.InvalidInput: 400,
    ErrorCode.AccessDenied: 403,
}


def get_public_stats_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    from txwtf.api import JWTBearer, map_txwtf_errors

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)
    router = APIRouter(tags=["traffic"])

    @router.get(
        "/stats/public",
        response_model=PublicStatsResponse,
        responses={404: {"description": "Public stats are turned off"}},
    )
    async def get_public_stats():
        """General traffic figures, for anyone (no login).

        Served from a cache refreshed every 60 s. A country is listed only if
        enough distinct clients reached the site from it in the window
        (``countries.min_clients``); the rest are in ``other``.
        """
        config = await ps.current_config(engine)
        if not config.enabled:
            raise HTTPException(status_code=404, detail="Public stats are turned off")
        value, age = await ps.cached_stats(engine, config)
        body = PublicStatsResponse(**value)
        max_age = max(0, ps.CACHE_SECONDS - age)
        return JSONResponse(
            content=body.model_dump(mode="json"),
            headers={"Cache-Control": "public, max-age={}".format(max_age)},
        )

    def _response(config: ps.PublicStatsConfig) -> PublicStatsConfigResponse:
        return PublicStatsConfigResponse(
            **config.to_dict(),
            sections=list(ps.SECTIONS),
            distinct_clients=ps.get_distinct_clients().backend,
        )

    @router.get(
        "/admin/traffic/public",
        response_model=PublicStatsConfigResponse,
        responses={
            401: {"description": "Unauthorized"},
            403: {"description": "Forbidden"},
        },
    )
    async def get_public_stats_config(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """What /stats/public shows (TRAFFIC_ANALYTICS.md, section 8)."""
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.TrafficPublicStatsGet],
            ) as session:
                return _response(await ps.read_config(session))

    @router.put(
        "/admin/traffic/public",
        response_model=PublicStatsConfigResponse,
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Forbidden"},
        },
    )
    async def put_public_stats_config(
        body: PublicStatsConfigBody,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Replace what /stats/public shows.

        Takes effect on this node at once and on the others within a few
        seconds (a new threshold, once their cached figures expire).
        """
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.TrafficPublicStatsSet],
            ) as session:
                try:
                    config = ps.config_from_dict(body.model_dump())
                except ValueError as e:
                    raise HTTPException(status_code=400, detail=str(e))
                await ps.write_config(session, config)
                logger.info(
                    "Public stats set by user %s: %s",
                    token_payload["user_id"],
                    config.to_dict(),
                )
                return _response(config)

    return router
