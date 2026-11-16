"""User-facing unified search endpoint (see ``docs/roadmap/GLOBAL_SEARCH.md``).

``GET /search`` composes the local per-category search
(``txwtf.core.search``) with the trust-gated federated fan-out
(``txwtf.core.fed_search``) into a single provenance-tagged result set.

The two access models are kept strictly separate: local access-controlled
categories are filtered by the authenticated caller's identity + group
memberships, while the federated tier is public-only and trust-gated. A
federated hit is never merged into a local category, and a local private row
is never exposed to a peer.
"""

import logging
from datetime import datetime
from typing import Annotated, List, Optional, Union

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import fed_search
from txwtf.core import federation as fed
from txwtf.core import search as search_core
from txwtf.core.db import get_session

logger = logging.getLogger(__name__)


def get_search_router(
    engine: AsyncEngine,
    jwt_secret: Optional[str] = None,
    jwt_algorithm: Optional[str] = None,
) -> APIRouter:
    """Create the unified search router. Mount at ``/search``."""
    from txwtf.api import JWTBearerOptional, map_txwtf_errors

    router = APIRouter(
        tags=["search"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
        },
    )

    def _parse_scope(scope: str, owner_user_id, owner_group_id):
        """Resolve a ``scope`` string into (mine, owner_user_id, owner_group_id).

        Explicit ``owner_*`` params take precedence; ``scope`` only fills in a
        value that was not already supplied. These are additive narrowing
        filters — they can never broaden the baseline access check.
        """
        mine = False
        s = (scope or "all").strip()
        if s == "mine":
            mine = True
        elif s.startswith("user:") and owner_user_id is None:
            try:
                owner_user_id = int(s.split(":", 1)[1])
            except (ValueError, IndexError):
                pass
        elif s.startswith("group:") and owner_group_id is None:
            try:
                owner_group_id = int(s.split(":", 1)[1])
            except (ValueError, IndexError):
                pass
        return mine, owner_user_id, owner_group_id

    @router.get("/search")
    async def unified_search(
        q: str = Query(..., description="Search term (min 2 chars)"),
        categories: Optional[str] = Query(
            None, description="Comma-separated categories to search"
        ),
        scope: str = Query("all", description="all | mine | user:<id> | group:<id>"),
        owner_user_id: Optional[int] = Query(None),
        owner_group_id: Optional[int] = Query(None),
        visibility: Optional[str] = Query(None),
        date_from: Optional[datetime] = Query(None),
        date_to: Optional[datetime] = Query(None),
        sort: str = Query("relevance"),
        limit: int = Query(10, ge=1, le=search_core.MAX_LIMIT),
        offset: int = Query(0, ge=0),
        autocomplete: bool = Query(False),
        federated: bool = Query(
            False, description="Also fan out to trusted federated peers"
        ),
        token_payload: Annotated[
            Union[dict, None],
            Depends(JWTBearerOptional(engine, jwt_secret, jwt_algorithm)),
        ] = None,
    ):
        user_id = token_payload.get("user_id") if token_payload else None
        cats: Optional[List[str]] = (
            [c.strip() for c in categories.split(",") if c.strip()]
            if categories
            else None
        )
        mine, owner_user_id, owner_group_id = _parse_scope(
            scope, owner_user_id, owner_group_id
        )

        async with map_txwtf_errors():
            async with get_session(engine, user_id=user_id) as session:
                actor = await search_core.resolve_actor(session, user_id)

                if len((q or "").strip()) < search_core.MIN_QUERY_LEN:
                    return {"query": q, "results": {}, "scope": scope}

                filters = search_core.SearchFilters(
                    query=q.strip(),
                    categories=cats,
                    scope=scope,
                    owner_user_id=owner_user_id,
                    owner_group_id=owner_group_id,
                    visibility=visibility,
                    date_from=date_from,
                    date_to=date_to,
                    sort=sort,
                    limit=min(limit, search_core.MAX_LIMIT),
                    offset=offset,
                    autocomplete=autocomplete,
                    mine=mine,
                )

                results = await search_core.search_local(session, filters, actor)
                response = {"query": q, "results": results, "scope": scope}

                if federated:
                    response["federated"] = await _run_federated(session, q, filters)

                return response

    async def _run_federated(session, query, filters):
        """Run the trust-gated federated fan-out and package its results.

        Public-only by construction (``fed_search`` only ever returns public,
        non-deleted objects). Kept in its own ``federated`` envelope so remote
        hits are never conflated with local access-controlled categories. Any
        failure degrades gracefully to an empty federated result.
        """
        empty = {
            "items": [],
            "total": 0,
            "peers_queried": 0,
            "peers_responded": 0,
            "timed_out": 0,
        }
        try:
            if not await fed.is_federation_enabled(session):
                return empty
            res = await fed_search.federated_search(session, query)
        except Exception as exc:  # never let federation break local search
            logger.warning("Federated search failed for %r: %s", query, exc)
            return empty

        items = list(res.get("cached") or []) + list(res.get("remote") or [])
        return {
            "items": items,
            "total": len(items),
            "peers_queried": res.get("peers_queried", 0),
            "peers_responded": res.get("peers_responded", 0),
            "timed_out": res.get("timed_out", 0),
        }

    return router
