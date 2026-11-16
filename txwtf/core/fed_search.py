"""Federated search hook (Federation Phase 11).

Exposes the peer registry + per-peer signed auth + trust to a **federated
search** capability, exactly the substrate the
[Global Search](../../docs/roadmap/GLOBAL_SEARCH.md) "Federated Search"
enhancement consumes:

* **Locally-cached remote content is searchable immediately.** Every remote
  object this domain has accepted/cached lives in :class:`FederatedObject`
  (the lazy-cache index, Phase 7). :func:`search_cached_objects` scans that
  index with zero network I/O and ranks hits by the origin peer's trust.
* **Live fan-out is trust-gated, signed, and timeout-bounded.**
  :func:`federated_search` queries every *trusted* peer's
  ``GET /federation/search`` endpoint concurrently using the same detached
  Ed25519 request signatures as the rest of the S2S surface, merges the
  responses (dedup by Object-ID), and ranks by peer trust. Slow peers are
  dropped at the deadline so local results never wait on the network.

The peer-facing side (:func:`search_local_public`) only ever returns **public**
locally-originated content — private/group/follower-only objects are never
federated in search — and the S2S endpoint is protected by a per-peer inbound
rate limit (see :func:`check_search_rate`).

All limits are admin-tunable resource limits read from the ``federation``
settings group (see :mod:`txwtf.core.defaults`). Like Phase 10, the per-peer
inbound rate state is per-process (single node) pending the Part I Redis bus.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
from sqlmodel import or_, select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core import get_setting_record, set_setting
from txwtf.core.defaults import (
    FEDERATION_SEARCH_FANOUT_TIMEOUT_SECONDS,
    FEDERATION_SEARCH_MAX_CACHED_RESULTS,
    FEDERATION_SEARCH_MAX_RESULTS_PER_PEER,
    FEDERATION_SEARCH_MIN_TRUST,
    FEDERATION_SEARCH_RATE_MAX_PER_WINDOW,
    FEDERATION_SEARCH_RATE_WINDOW_SECONDS,
)
from txwtf.core.codes import ErrorCode
from txwtf.core.errors import FederationError
from txwtf.core.model import FederatedObject, FederatedPeer, FederatedPeerStatus
from txwtf.core.scrip import _root_context
from txwtf.core import federation as fed
from txwtf.core import trust as trust

logger = logging.getLogger(__name__)


FED_SETTINGS_GROUP = "federation"

# The S2S path peers call (and we call on peers) for a live search fan-out.
SEARCH_PATH = "/federation/search"

# Injectable async transport for the peer fan-out: fetch(url, headers, params)
# -> parsed JSON dict. Defaults to httpx; tests inject a stub.
FetchFn = Callable[[str, Dict[str, str], Dict[str, str]], Awaitable[Dict[str, Any]]]


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


async def _setting_str(session: AsyncSession, key: str, default: str) -> str:
    rec = await get_setting_record(
        session,
        FED_SETTINGS_GROUP,
        key,
        default=default,
        create=True,
        check_ownership=False,
    )
    return rec.val if rec is not None else default


async def _setting_int(session: AsyncSession, key: str, default: int) -> int:
    raw = await _setting_str(session, key, str(default))
    try:
        return int(str(raw))
    except (ValueError, TypeError):
        return default


async def _setting_float(session: AsyncSession, key: str, default: str) -> float:
    raw = await _setting_str(session, key, default)
    try:
        return float(str(raw))
    except (ValueError, TypeError):
        return float(default)


async def _setting_decimal(session: AsyncSession, key: str, default: str) -> Decimal:
    raw = await _setting_str(session, key, default)
    try:
        return Decimal(str(raw))
    except (InvalidOperation, TypeError):
        return Decimal(default)


async def set_search_setting(
    session: AsyncSession, key: str, value: str, do_commit: bool = True
) -> str:
    """Set a federated-search resource-limit knob (admin). Runs privileged."""
    with _root_context(session):
        await set_setting(
            session, FED_SETTINGS_GROUP, key, str(value), do_commit=do_commit
        )
    return str(value)


async def get_search_settings(session: AsyncSession) -> Dict[str, str]:
    """Return the current federated-search tuning knobs as a string dict."""
    return {
        "fanout_timeout_seconds": await _setting_str(
            session,
            "search_fanout_timeout_seconds",
            FEDERATION_SEARCH_FANOUT_TIMEOUT_SECONDS,
        ),
        "max_results_per_peer": await _setting_str(
            session,
            "search_max_results_per_peer",
            str(FEDERATION_SEARCH_MAX_RESULTS_PER_PEER),
        ),
        "max_cached_results": await _setting_str(
            session,
            "search_max_cached_results",
            str(FEDERATION_SEARCH_MAX_CACHED_RESULTS),
        ),
        "rate_max_per_window": await _setting_str(
            session,
            "search_rate_max_per_window",
            str(FEDERATION_SEARCH_RATE_MAX_PER_WINDOW),
        ),
        "rate_window_seconds": await _setting_str(
            session,
            "search_rate_window_seconds",
            str(FEDERATION_SEARCH_RATE_WINDOW_SECONDS),
        ),
        "min_trust": await _setting_str(
            session, "search_min_trust", FEDERATION_SEARCH_MIN_TRUST
        ),
    }


# ---------------------------------------------------------------------------
# Public / privacy classification
# ---------------------------------------------------------------------------

# Audience tokens that mark an object as world-visible (federatable in search).
_PUBLIC_TOKENS = {"public", "as:public", "https://www.w3.org/ns/activitystreams#public"}


def is_public_audience(audience_json: Optional[str]) -> bool:
    """Return True if an object's stored audience makes it publicly searchable.

    An object is public when it has no audience restriction, or its audience
    explicitly lists a public token. Objects addressed only to specific actors
    (DMs, follower-only, mentions) are private and never federated in search.
    """
    if not audience_json:
        return True
    try:
        audience = json.loads(audience_json)
    except (ValueError, TypeError):
        return False
    if not audience:
        return True
    if isinstance(audience, str):
        return audience.strip().lower() in _PUBLIC_TOKENS
    if isinstance(audience, list):
        return any(
            isinstance(a, str) and a.strip().lower() in _PUBLIC_TOKENS for a in audience
        )
    return False


def _norm_query(query: Optional[str]) -> str:
    return (query or "").strip()


def _snippet(payload_json: Optional[str], limit: int = 240) -> Optional[str]:
    """Extract a short human-readable snippet from a stored payload."""
    if not payload_json:
        return None
    try:
        payload = json.loads(payload_json)
    except (ValueError, TypeError):
        return payload_json[:limit]
    if isinstance(payload, dict):
        for key in ("content", "text", "body", "summary", "title", "name"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:limit]
        return json.dumps(payload)[:limit]
    if isinstance(payload, str):
        return payload[:limit]
    return str(payload)[:limit]


def _result_dict(
    obj: FederatedObject, *, trust_score: float, instance: str
) -> Dict[str, Any]:
    created = obj.origin_created_at or obj.received_at
    return {
        "object_id": obj.object_id,
        "origin": obj.origin_domain,
        "instance": instance,
        "type": obj.obj_type,
        "activity": obj.activity,
        "actor": obj.actor,
        "ref": obj.ref,
        "snippet": _snippet(obj.payload),
        "digest": obj.digest,
        "is_stale": bool(obj.is_stale),
        "created_at": created.isoformat() if isinstance(created, datetime) else None,
        "trust": round(float(trust_score), 6),
    }


# ---------------------------------------------------------------------------
# Local index search (cached remote + local public)
# ---------------------------------------------------------------------------


def _match_conditions(query: str):
    like = f"%{query}%"
    return or_(
        FederatedObject.payload.ilike(like),
        FederatedObject.actor.ilike(like),
    )


async def _peer_trust_map(
    session: AsyncSession, domains: List[str]
) -> Dict[str, float]:
    """Batch-resolve effective trust for a set of origin domains."""
    out: Dict[str, float] = {}
    wanted = {d for d in domains if d}
    if not wanted:
        return out
    rows = (
        await session.exec(
            select(FederatedPeer).where(FederatedPeer.domain.in_(wanted))
        )
    ).all()
    for peer in rows:
        try:
            out[peer.domain] = float(peer.effective_trust or 0)
        except (TypeError, ValueError):
            out[peer.domain] = 0.0
    return out


async def search_cached_objects(
    session: AsyncSession,
    query: str,
    *,
    obj_types: Optional[List[str]] = None,
    limit: Optional[int] = None,
    local_domain: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Search locally-cached **remote** content, ranked by origin peer trust.

    Zero network I/O — this scans the :class:`FederatedObject` lazy-cache index
    for public, non-deleted remote objects whose payload or actor matches
    ``query``. Results are ranked by the origin peer's effective trust, then by
    recency. This is what a federated search shows *instantly*.
    """
    query = _norm_query(query)
    if not query:
        return []
    if limit is None:
        limit = await _setting_int(
            session,
            "search_max_cached_results",
            FEDERATION_SEARCH_MAX_CACHED_RESULTS,
        )
    # Over-fetch so post-filtering for public audience still fills the limit.
    fetch_cap = max(1, min(int(limit) * 4, 500))
    stmt = (
        select(FederatedObject)
        .where(FederatedObject.is_local == False)  # noqa: E712
        .where(FederatedObject.is_deleted == False)  # noqa: E712
        .where(_match_conditions(query))
    )
    if obj_types:
        stmt = stmt.where(FederatedObject.obj_type.in_(list(obj_types)))
    stmt = stmt.order_by(FederatedObject.received_at.desc()).limit(fetch_cap)
    rows = list((await session.exec(stmt)).all())

    public_rows = [r for r in rows if is_public_audience(r.audience)]
    trust_map = await _peer_trust_map(session, [r.origin_domain for r in public_rows])

    results = [
        _result_dict(
            r,
            trust_score=trust_map.get(r.origin_domain, 0.0),
            instance=r.origin_domain,
        )
        for r in public_rows
    ]
    results.sort(key=lambda d: (d["trust"], d["created_at"] or ""), reverse=True)
    return results[: int(limit)]


async def search_local_public(
    session: AsyncSession,
    query: str,
    *,
    obj_types: Optional[List[str]] = None,
    limit: Optional[int] = None,
    local_domain: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Search this domain's **locally-originated public** content.

    This is what we return to a peer that calls our ``GET /federation/search``.
    Only public, non-deleted, locally-authoritative objects are eligible;
    private/group/follower-only content is never included.
    """
    query = _norm_query(query)
    if not query:
        return []
    if limit is None:
        limit = await _setting_int(
            session,
            "search_max_results_per_peer",
            FEDERATION_SEARCH_MAX_RESULTS_PER_PEER,
        )
    if local_domain is None:
        local_domain = await fed.get_local_domain(session)
    fetch_cap = max(1, min(int(limit) * 4, 200))
    stmt = (
        select(FederatedObject)
        .where(FederatedObject.is_local == True)  # noqa: E712
        .where(FederatedObject.is_deleted == False)  # noqa: E712
        .where(_match_conditions(query))
    )
    if obj_types:
        stmt = stmt.where(FederatedObject.obj_type.in_(list(obj_types)))
    stmt = stmt.order_by(FederatedObject.received_at.desc()).limit(fetch_cap)
    rows = list((await session.exec(stmt)).all())

    public_rows = [r for r in rows if is_public_audience(r.audience)]
    results = [
        _result_dict(r, trust_score=1.0, instance=local_domain) for r in public_rows
    ]
    return results[: int(limit)]


# ---------------------------------------------------------------------------
# Per-peer inbound rate limiting (single node; see module docstring)
# ---------------------------------------------------------------------------

# peer_domain -> list of request timestamps within the current window.
_SEARCH_RATE_STATE: Dict[str, List[float]] = {}


def reset_state() -> None:
    """Clear the per-process inbound search rate state (tests)."""
    _SEARCH_RATE_STATE.clear()


def _now() -> float:
    return time.monotonic()


async def check_search_rate(session: AsyncSession, peer_domain: str) -> None:
    """Enforce the per-peer inbound federated-search rate limit.

    Raises :class:`FederationError` (``FederationRateLimited``) when a peer
    exceeds the configured number of search requests within the window.
    """
    window = await _setting_int(
        session,
        "search_rate_window_seconds",
        FEDERATION_SEARCH_RATE_WINDOW_SECONDS,
    )
    limit = await _setting_int(
        session,
        "search_rate_max_per_window",
        FEDERATION_SEARCH_RATE_MAX_PER_WINDOW,
    )
    now = _now()
    cutoff = now - window
    stamps = _SEARCH_RATE_STATE.setdefault(peer_domain, [])
    stamps[:] = [t for t in stamps if t >= cutoff]
    if len(stamps) >= limit:
        raise FederationError(
            ErrorCode.FederationRateLimited,
            f"Federated search rate limit exceeded for {peer_domain}",
        )
    stamps.append(now)


# ---------------------------------------------------------------------------
# Live peer fan-out
# ---------------------------------------------------------------------------


async def _default_fetch(
    url: str, headers: Dict[str, str], params: Dict[str, str], *, timeout: float
) -> Dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.get(url, headers=headers, params=params)
        resp.raise_for_status()
        return resp.json()


async def _query_peer(
    peer: FederatedPeer,
    query: str,
    obj_types: Optional[List[str]],
    per_peer_limit: int,
    private_key,
    key_id: str,
    timeout: float,
    fetch: Optional[FetchFn],
) -> List[Dict[str, Any]]:
    """Query one peer's ``/federation/search`` with a signed request."""
    base = (peer.federation_base_url or "").rstrip("/")
    if not base:
        return []
    url = base + "/search"
    headers = fed.sign_request("GET", SEARCH_PATH, private_key, key_id)
    params: Dict[str, str] = {"q": query, "limit": str(per_peer_limit)}
    if obj_types:
        params["types"] = ",".join(obj_types)
    try:
        if fetch is not None:
            data = await fetch(url, headers, params)
        else:
            data = await _default_fetch(url, headers, params, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Federated search to %s failed: %s", peer.domain, exc)
        return []
    results = (data or {}).get("results") or []
    peer_trust = float(peer.effective_trust or 0)
    out: List[Dict[str, Any]] = []
    for item in results[:per_peer_limit]:
        if not isinstance(item, dict) or not item.get("object_id"):
            continue
        # Stamp provenance + trust from *our* view of the peer, so a peer can't
        # inflate its own ranking.
        item = dict(item)
        item["instance"] = peer.domain
        item["trust"] = round(peer_trust, 6)
        out.append(item)
    return out


async def _trusted_peers(session: AsyncSession) -> List[FederatedPeer]:
    min_trust = await _setting_decimal(
        session, "search_min_trust", FEDERATION_SEARCH_MIN_TRUST
    )
    peers = (
        await session.exec(
            select(FederatedPeer).where(
                FederatedPeer.status == FederatedPeerStatus.ACTIVE
            )
        )
    ).all()
    out = []
    for p in peers:
        if not p.federation_base_url or not p.public_key:
            continue
        if Decimal(str(p.effective_trust or 0)) < min_trust:
            continue
        out.append(p)
    return out


async def federated_search(
    session: AsyncSession,
    query: str,
    *,
    obj_types: Optional[List[str]] = None,
    per_peer_limit: Optional[int] = None,
    timeout: Optional[float] = None,
    fetch: Optional[FetchFn] = None,
    include_cached: bool = True,
) -> Dict[str, Any]:
    """Run a federated search: instant local cache + trust-gated live fan-out.

    Returns a dict with ``cached`` (locally-cached remote hits, instant),
    ``remote`` (live peer hits, trust-ranked, deduped against cache), and
    fan-out telemetry (``peers_queried``, ``peers_responded``, ``timed_out``).
    Slower-than-``timeout`` peers are dropped so the call never blocks on the
    network beyond the deadline.
    """
    query = _norm_query(query)
    if not query:
        return {
            "query": "",
            "cached": [],
            "remote": [],
            "peers_queried": 0,
            "peers_responded": 0,
            "timed_out": 0,
        }

    if per_peer_limit is None:
        per_peer_limit = await _setting_int(
            session,
            "search_max_results_per_peer",
            FEDERATION_SEARCH_MAX_RESULTS_PER_PEER,
        )
    if timeout is None:
        timeout = await _setting_float(
            session,
            "search_fanout_timeout_seconds",
            FEDERATION_SEARCH_FANOUT_TIMEOUT_SECONDS,
        )

    cached: List[Dict[str, Any]] = []
    if include_cached:
        cached = await search_cached_objects(session, query, obj_types=obj_types)
    seen_ids = {r["object_id"] for r in cached}

    peers = await _trusted_peers(session)
    peers_queried = len(peers)
    remote: List[Dict[str, Any]] = []
    peers_responded = 0
    timed_out = 0

    if peers:
        private_key, public_pem = await fed.get_or_create_signing_key(session)
        local_domain = await fed.get_local_domain(session)
        key_id = fed.build_key_id(local_domain, public_pem)

        tasks = [
            asyncio.ensure_future(
                _query_peer(
                    peer,
                    query,
                    obj_types,
                    per_peer_limit,
                    private_key,
                    key_id,
                    timeout,
                    fetch,
                )
            )
            for peer in peers
        ]
        done, pending = await asyncio.wait(tasks, timeout=timeout)
        timed_out = len(pending)
        for task in pending:
            task.cancel()
        for task in done:
            try:
                peer_results = task.result()
            except Exception:  # noqa: BLE001
                continue
            peers_responded += 1
            for item in peer_results:
                oid = item.get("object_id")
                if not oid or oid in seen_ids:
                    continue
                seen_ids.add(oid)
                remote.append(item)

    remote.sort(
        key=lambda d: (d.get("trust", 0), d.get("created_at") or ""), reverse=True
    )

    return {
        "query": query,
        "cached": cached,
        "remote": remote,
        "peers_queried": peers_queried,
        "peers_responded": peers_responded,
        "timed_out": timed_out,
    }
