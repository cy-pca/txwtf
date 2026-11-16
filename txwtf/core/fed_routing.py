"""
TX.WTF Federation routing — a BGP-inspired path-vector layer.

Federation is an overlay graph of peered domains. Public content floods the
graph Usenet-style, but *directed* payloads (encrypted DMs, value transfers)
need to reach a specific destination domain that may not be directly
connected. This module provides the routing intelligence for that:

* a **path-vector protocol** (modeled on BGP): each domain advertises the
  destinations it can reach — starting with itself — and every advertisement
  carries an ``as_path`` (the ordered list of domains it traverses). A neighbor
  receiving an advertisement prepends itself and re-advertises, so reachability
  propagates hop by hop across the mesh;

* a **RIB** (:class:`FederationRoute`) that stores *every* candidate route to a
  destination, so a destination reached through several independent neighbors
  is multi-homed for failure resistance;

* a **best-path decision process** that mirrors BGP's: highest LOCAL_PREF
  (next-hop trust) → shortest AS_PATH → lowest next-hop latency → deterministic
  tie-break. The winner is flagged ``is_best`` and used as the primary next
  hop, while the remaining candidates are ranked backups for failover;

* **loop control** via the ``as_path`` (a route whose path already contains our
  own domain is rejected) and **split-horizon / poison-reverse** when we
  re-advertise (we never advertise a route back toward a domain already on its
  path).

The routing layer never sees plaintext — it only decides *where to forward the
opaque envelope next*. Delivery, re-signing and dedup remain the caller's job.
"""

import json
import logging
from decimal import Decimal
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core import federation as fed
from txwtf.core import trust as trustmod
from txwtf.core.model import (
    FederatedPeer,
    FederatedPeerStatus,
    FederationPeeringPolicy,
    FederationRoute,
)

logger = logging.getLogger(__name__)

# Never accept or build a route longer than this (bounds propagation, mirrors
# the envelope TTL ceiling used by the flood-fill engine).
MAX_AS_PATH = 16

# Optional module-level transport for pushing route advertisements to peers.
# ``advertise(url, body, headers) -> {"ok", "status_code", "body"}`` where
# ``body`` is the peer's JSON reply (its own advertisements). Tests set this to
# route over the in-process ASGI mesh; production leaves it ``None`` and a real
# signed HTTPS POST is made.
_route_transport = None


def set_route_transport(fn) -> None:
    """Install (or clear) the transport used to push route advertisements."""
    global _route_transport
    _route_transport = fn


def _norm(domain: Optional[str]) -> str:
    return (domain or "").strip().lower().rstrip(".")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _decode_path(raw: Optional[str]) -> List[str]:
    if not raw:
        return []
    try:
        val = json.loads(raw)
    except (ValueError, TypeError):
        return []
    if not isinstance(val, list):
        return []
    return [_norm(d) for d in val if d]


# ---------------------------------------------------------------------------
# BGP-style best-path decision
# ---------------------------------------------------------------------------


def _decision_key(
    *,
    local_pref: Decimal,
    path_length: int,
    latency_ms: int,
    next_hop: str,
) -> Tuple[float, int, int, str]:
    """Return a sort key implementing the BGP decision process (lower wins).

    Precedence: highest LOCAL_PREF (next-hop trust) → shortest AS_PATH →
    lowest next-hop latency → lexicographically smallest next hop (a stable,
    deterministic router-id style tie-break so every domain converges on the
    same winner).
    """
    return (
        -float(local_pref),
        int(path_length),
        int(latency_ms),
        next_hop,
    )


def _eligible_peer(peer: FederatedPeer) -> bool:
    """A peer usable as a next hop: active, push-capable, trusted, addressable."""
    if peer.status != FederatedPeerStatus.ACTIVE:
        return False
    if peer.peering_policy in (
        FederationPeeringPolicy.PULL_ONLY,
        FederationPeeringPolicy.SUSPENDED,
    ):
        return False
    if not peer.federation_base_url:
        return False
    if not trustmod.passes_trust_gate(peer.effective_trust):
        return False
    return True


# ---------------------------------------------------------------------------
# RIB access
# ---------------------------------------------------------------------------


async def get_route(
    session: AsyncSession, dest_domain: str, next_hop: str
) -> Optional[FederationRoute]:
    dest_domain = _norm(dest_domain)
    next_hop = _norm(next_hop)
    return (
        await session.exec(
            select(FederationRoute).where(
                FederationRoute.dest_domain == dest_domain,
                FederationRoute.next_hop == next_hop,
            )
        )
    ).first()


async def list_routes(
    session: AsyncSession,
    *,
    dest_domain: Optional[str] = None,
    include_withdrawn: bool = False,
) -> List[FederationRoute]:
    stmt = select(FederationRoute)
    if dest_domain is not None:
        stmt = stmt.where(FederationRoute.dest_domain == _norm(dest_domain))
    if not include_withdrawn:
        stmt = stmt.where(FederationRoute.withdrawn == False)  # noqa: E712
    return list((await session.exec(stmt)).all())


async def _routes_to(session: AsyncSession, dest_domain: str) -> List[FederationRoute]:
    return await list_routes(session, dest_domain=dest_domain, include_withdrawn=False)


# ---------------------------------------------------------------------------
# Best-path selection
# ---------------------------------------------------------------------------


async def recompute_best(
    session: AsyncSession, dest_domain: str, *, do_commit: bool = True
) -> Optional[FederationRoute]:
    """Re-run the decision process for ``dest_domain`` and flag the winner.

    Only routes whose next hop is a currently-eligible peer can win; if none
    qualifies, every route to the destination is cleared of ``is_best``.
    """
    dest_domain = _norm(dest_domain)
    routes = await _routes_to(session, dest_domain)
    peers = {_norm(p.domain): p for p in await fed.list_peers(session)}

    best: Optional[FederationRoute] = None
    best_key: Optional[Tuple[float, int, int, str]] = None
    for route in routes:
        peer = peers.get(_norm(route.next_hop))
        route.is_best = False
        if peer is None or not _eligible_peer(peer):
            continue
        key = _decision_key(
            local_pref=route.local_pref,
            path_length=route.path_length,
            latency_ms=peer.avg_latency_ms or 0,
            next_hop=route.next_hop,
        )
        if best_key is None or key < best_key:
            best, best_key = route, key

    if best is not None:
        best.is_best = True
    for route in routes:
        session.add(route)
    if do_commit:
        await session.commit()
        if best is not None:
            await session.refresh(best)
    return best


async def best_route(
    session: AsyncSession, dest_domain: str
) -> Optional[FederationRoute]:
    """Return the currently-selected best route to ``dest_domain`` (if any)."""
    dest_domain = _norm(dest_domain)
    return (
        await session.exec(
            select(FederationRoute).where(
                FederationRoute.dest_domain == dest_domain,
                FederationRoute.is_best == True,  # noqa: E712
                FederationRoute.withdrawn == False,  # noqa: E712
            )
        )
    ).first()


async def ranked_next_hops(
    session: AsyncSession,
    dest_domain: str,
    *,
    exclude: Optional[List[str]] = None,
    limit: Optional[int] = None,
) -> List[FederatedPeer]:
    """Return eligible next-hop peers toward ``dest_domain``, best first.

    Combines **learned** path-vector routes with the **implicit** direct route
    that exists when the destination is itself a directly-connected peer
    (``as_path=[dest]``, length 1). Candidates are de-duplicated per next hop
    (keeping each one's best metric), filtered to eligible peers that are not in
    ``exclude`` (the envelope ``path``, for loop avoidance), and ordered by the
    BGP decision process. The ordered list is exactly the primary-then-backup
    sequence a caller should try for multi-homed failover.
    """
    dest_domain = _norm(dest_domain)
    excluded = {_norm(d) for d in (exclude or [])}
    peers = {_norm(p.domain): p for p in await fed.list_peers(session)}

    # candidate next_hop -> (key, peer)
    candidates: Dict[str, Tuple[Tuple[float, int, int, str], FederatedPeer]] = {}

    def _consider(next_hop: str, path_length: int, local_pref: Decimal) -> None:
        nh = _norm(next_hop)
        if nh in excluded:
            return
        peer = peers.get(nh)
        if peer is None or not _eligible_peer(peer):
            return
        key = _decision_key(
            local_pref=local_pref,
            path_length=path_length,
            latency_ms=peer.avg_latency_ms or 0,
            next_hop=nh,
        )
        existing = candidates.get(nh)
        if existing is None or key < existing[0]:
            candidates[nh] = (key, peer)

    # Implicit direct route: the destination is a direct peer. Then it is the
    # only route: learned routes to it come from third parties, which
    # import_advertisement no longer accepts for such a destination, and any
    # learned before must not outrank the authenticated peering.
    direct = peers.get(dest_domain)
    if direct is not None and _eligible_peer(direct):
        _consider(dest_domain, 1, direct.effective_trust)
        ordered = sorted(candidates.values(), key=lambda item: item[0])
        return [peer for _key, peer in ordered]

    # Learned path-vector routes.
    for route in await _routes_to(session, dest_domain):
        # A route that loops back through an excluded domain is unusable.
        if excluded & set(_decode_path(route.as_path)):
            continue
        _consider(route.next_hop, route.path_length, route.local_pref)

    ordered = sorted(candidates.values(), key=lambda item: item[0])
    result = [peer for _key, peer in ordered]
    if limit is not None:
        result = result[:limit]
    return result


# ---------------------------------------------------------------------------
# Advertisement import (learning routes from neighbors)
# ---------------------------------------------------------------------------


async def import_advertisement(
    session: AsyncSession,
    *,
    from_peer_domain: str,
    dest_domain: str,
    as_path: List[str],
    origin_domain: Optional[str] = None,
    withdrawn: bool = False,
    do_commit: bool = True,
) -> Optional[FederationRoute]:
    """Learn (or withdraw) a single route advertised by a neighbor.

    ``as_path`` is the advertiser's path to the destination, already beginning
    with the advertiser itself. The advertisement is rejected (returns ``None``)
    when it loops through our own domain, when the destination is ourselves,
    when the path is empty/over-long, or when the neighbor is not the first hop
    of the path. Otherwise the candidate route is upserted (``next_hop`` = the
    advertising neighbor) and the destination's best path is recomputed.
    """
    local_domain = _norm(await fed.get_local_domain(session))
    neighbor = _norm(from_peer_domain)
    dest_domain = _norm(dest_domain)
    path = [_norm(d) for d in (as_path or []) if _norm(d)]

    if not dest_domain or not neighbor:
        return None
    if dest_domain == local_domain:
        return None  # we are authoritative for ourselves
    if not path or len(path) > MAX_AS_PATH:
        return None
    if path[0] != neighbor:
        # The neighbor must have prepended itself; otherwise the path is bogus.
        return None
    if path[-1] != dest_domain:
        return None
    if local_domain in path:
        return None  # loop: we are already on this path

    # Entitlement / anti-hijack gate: only *learn reachability* advertised by a
    # neighbor we have an established peering with, and only while that neighbor
    # is trusted enough for its routing claims to count. Without this an unknown
    # or below-trust domain could advertise a route to any destination
    # (including one it is not entitled to serve) and hijack directed traffic —
    # encrypted DMs and value transfers — toward itself. Eligibility for actually
    # *forwarding* is still re-checked per hop by the best-path selector, so a
    # route learned here from a peer that later goes blocked/untrusted simply
    # stops being selected.
    peer = await fed.get_peer(session, neighbor)
    if peer is None:
        return None  # not a peer we have a relationship with
    if not trustmod.passes_trust_gate(peer.effective_trust):
        return None  # neighbor below the trust floor — ignore its advertisements

    # Per-destination entitlement: a destination we can reach over a direct,
    # authenticated peering may only be advertised by itself. Any other
    # neighbor claiming a path to it is either redundant or a hijack (a route
    # with a higher LOCAL_PREF would otherwise win over the direct peering), so
    # it is refused. Withdrawals still go through, to clear an older route.
    if dest_domain != neighbor and not withdrawn:
        dest_peer = await fed.get_peer(session, dest_domain)
        if dest_peer is not None and _eligible_peer(dest_peer):
            return None

    origin_domain = _norm(origin_domain) or dest_domain
    route = await get_route(session, dest_domain, neighbor)
    if route is None:
        if withdrawn:
            return None
        route = FederationRoute(
            dest_domain=dest_domain,
            next_hop=neighbor,
            learned_from=neighbor,
            as_path=json.dumps(path),
            origin_domain=origin_domain,
            path_length=len(path),
            local_pref=Decimal("0.5"),
            is_best=False,
            withdrawn=False,
        )
    else:
        route.as_path = json.dumps(path)
        route.origin_domain = origin_domain
        route.path_length = len(path)
        route.learned_from = neighbor
        route.withdrawn = withdrawn
    route.last_updated_at = _now()

    # LOCAL_PREF tracks the next hop's current trust.
    route.local_pref = trustmod.clamp_unit(peer.effective_trust)

    session.add(route)
    await session.flush()
    await recompute_best(session, dest_domain, do_commit=False)
    if do_commit:
        await session.commit()
        await session.refresh(route)
    return route


async def import_advertisements(
    session: AsyncSession,
    *,
    from_peer_domain: str,
    advertisements: List[Dict[str, Any]],
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Import a batch of advertisements from one neighbor.

    Each advertisement is ``{"dest": str, "as_path": [str, ...],
    "origin": str, "withdrawn": bool}``. Returns a summary with the counts of
    accepted / withdrawn / rejected routes.
    """
    accepted = 0
    withdrew = 0
    rejected = 0
    for adv in advertisements or []:
        if not isinstance(adv, dict):
            rejected += 1
            continue
        route = await import_advertisement(
            session,
            from_peer_domain=from_peer_domain,
            dest_domain=str(adv.get("dest") or ""),
            as_path=list(adv.get("as_path") or []),
            origin_domain=adv.get("origin"),
            withdrawn=bool(adv.get("withdrawn", False)),
            do_commit=False,
        )
        if route is None:
            rejected += 1
        elif route.withdrawn:
            withdrew += 1
        else:
            accepted += 1
    if do_commit:
        await session.commit()
    return {"accepted": accepted, "withdrawn": withdrew, "rejected": rejected}


# ---------------------------------------------------------------------------
# Advertisement build (exporting our routes to neighbors)
# ---------------------------------------------------------------------------


async def build_advertisements(
    session: AsyncSession, *, to_peer_domain: str
) -> List[Dict[str, Any]]:
    """Build the advertisements this domain sends to one neighbor.

    We always advertise **ourselves** (``as_path=[local]``). Then, for each
    destination we have a best route to, we prepend our domain and advertise it
    — applying **split-horizon / poison-reverse**: a route is not advertised
    back to the neighbor it would traverse (the destination equals the peer, or
    the peer already appears on the path), which prevents routing loops.
    """
    local_domain = _norm(await fed.get_local_domain(session))
    to_peer = _norm(to_peer_domain)

    ads: List[Dict[str, Any]] = [
        {"dest": local_domain, "as_path": [local_domain], "origin": local_domain}
    ]
    seen_dest = set()

    # Advertise our directly-connected peers (each reachable in one hop) so a
    # neighbor learns to reach them through us — except the neighbor's own
    # domain (poison reverse).
    for peer in await fed.list_peers(session, status=FederatedPeerStatus.ACTIVE):
        dest = _norm(peer.domain)
        if dest == to_peer or dest == local_domain or dest in seen_dest:
            continue
        if not _eligible_peer(peer):
            continue
        ads.append(
            {
                "dest": dest,
                "as_path": [local_domain, dest],
                "origin": dest,
            }
        )
        seen_dest.add(dest)

    # Best route per learned destination, never advertising a route back toward
    # a domain already on its path.
    for route in await list_routes(session):
        if not route.is_best:
            continue
        dest = _norm(route.dest_domain)
        if dest == to_peer or dest == local_domain or dest in seen_dest:
            continue
        path = _decode_path(route.as_path)
        if to_peer in path:
            continue  # poison reverse
        new_path = [local_domain] + path
        if len(new_path) > MAX_AS_PATH:
            continue
        ads.append(
            {
                "dest": dest,
                "as_path": new_path,
                "origin": _norm(route.origin_domain) or dest,
            }
        )
        seen_dest.add(dest)
    return ads


async def withdraw_via(
    session: AsyncSession, next_hop_domain: str, *, do_commit: bool = True
) -> int:
    """Withdraw every route that forwards through ``next_hop_domain``.

    Used when a peer becomes unreachable/blocked so the RIB stops selecting it
    and traffic reconverges onto surviving multi-homed paths. Returns the count
    of routes withdrawn.
    """
    next_hop_domain = _norm(next_hop_domain)
    routes = list(
        (
            await session.exec(
                select(FederationRoute).where(
                    FederationRoute.next_hop == next_hop_domain,
                    FederationRoute.withdrawn == False,  # noqa: E712
                )
            )
        ).all()
    )
    affected_dests = set()
    for route in routes:
        route.withdrawn = True
        route.is_best = False
        route.last_updated_at = _now()
        session.add(route)
        affected_dests.add(_norm(route.dest_domain))
    await session.flush()
    for dest in affected_dests:
        await recompute_best(session, dest, do_commit=False)
    if do_commit:
        await session.commit()
    return len(routes)


async def withdraw_dest(
    session: AsyncSession, dest_domain: str, *, do_commit: bool = True
) -> int:
    """Withdraw every route *to* ``dest_domain`` (ban a destination).

    Where :func:`withdraw_via` reacts to a *next hop* going down, this drops a
    *destination* outright — the primitive an operator uses to defederate/ban a
    domain network-wide: no matter which neighbor advertised a path to it, we
    refuse to route toward it. Returns the count of routes withdrawn.
    """
    dest_domain = _norm(dest_domain)
    routes = list(
        (
            await session.exec(
                select(FederationRoute).where(
                    FederationRoute.dest_domain == dest_domain,
                    FederationRoute.withdrawn == False,  # noqa: E712
                )
            )
        ).all()
    )
    for route in routes:
        route.withdrawn = True
        route.is_best = False
        route.last_updated_at = _now()
        session.add(route)
    if do_commit:
        await session.commit()
    return len(routes)


# ---------------------------------------------------------------------------
# Route exchange (pushing advertisements to neighbors)
# ---------------------------------------------------------------------------


async def advertise_to_peer(
    session: AsyncSession,
    peer: FederatedPeer,
    *,
    deliver=None,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Push our advertisements to one neighbor and import its reply.

    Builds the advertisement set for ``peer`` (split-horizon applied), sends it
    to the peer's ``/federation/routes`` endpoint as a signed request, and
    imports the peer's returned advertisements so routing converges in both
    directions from a single exchange.
    """
    import httpx

    local_domain = _norm(await fed.get_local_domain(session))
    if not peer.federation_base_url:
        return {"ok": False, "error": "peer has no base url", "peer": peer.domain}

    ads = await build_advertisements(session, to_peer_domain=peer.domain)
    body = {"advertisements": ads}
    raw = fed._canonical_bytes(body)
    private_key, public_pem = await fed.get_or_create_signing_key(session)
    key_id = fed.build_key_id(local_domain, public_pem)
    body_digest = fed.body_sha256_hex(raw)
    headers = fed.sign_request(
        "POST", "/federation/routes", private_key, key_id, body_sha256=body_digest
    )
    url = peer.federation_base_url.rstrip("/") + "/routes"

    fn = deliver or _route_transport
    try:
        if fn is not None:
            result = await fn(url, body, headers)
        else:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    url,
                    content=raw,
                    headers={**headers, "content-type": "application/json"},
                )
                result = {
                    "ok": resp.is_success,
                    "status_code": resp.status_code,
                    "body": resp.json() if resp.is_success else None,
                }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "peer": peer.domain}

    # Import the peer's reciprocal advertisements.
    reply = result.get("body") if isinstance(result, dict) else None
    imported = None
    if isinstance(reply, dict) and isinstance(reply.get("advertisements"), list):
        imported = await import_advertisements(
            session,
            from_peer_domain=peer.domain,
            advertisements=reply["advertisements"],
            do_commit=False,
        )
    if do_commit:
        await session.commit()
    result["peer"] = peer.domain
    result["imported"] = imported
    return result


async def exchange_routes(
    session: AsyncSession, *, deliver=None, do_commit: bool = True
) -> List[Dict[str, Any]]:
    """Exchange route advertisements with every active peer.

    Suitable for a periodic federation job: one call advertises our reachable
    destinations to all neighbors and imports theirs, propagating reachability
    one hop further across the mesh each round.
    """
    results = []
    for peer in await fed.list_peers(session, status=FederatedPeerStatus.ACTIVE):
        if not _eligible_peer(peer):
            continue
        results.append(
            await advertise_to_peer(session, peer, deliver=deliver, do_commit=False)
        )
    if do_commit:
        await session.commit()
    return results


# ---------------------------------------------------------------------------
# Network graph (admin view)
# ---------------------------------------------------------------------------


async def network_graph(session: AsyncSession) -> Dict[str, Any]:
    """Return the full known federation graph for the admin network view.

    Nodes are domains (this domain plus every directly-connected peer plus every
    destination reachable only via a learned route). Edges are (a) direct peer
    links from this domain and (b) path-vector adjacencies derived from learned
    ``as_path`` hops. Each node/edge is annotated so the UI can convey trust,
    reachability and the currently-selected best path.
    """
    local_domain = _norm(await fed.get_local_domain(session))
    peers = await fed.list_peers(session)
    peer_by_domain = {_norm(p.domain): p for p in peers}
    routes = await list_routes(session, include_withdrawn=False)

    nodes: Dict[str, Dict[str, Any]] = {
        local_domain: {
            "domain": local_domain,
            "kind": "self",
            "status": "active",
            "reachable": True,
        }
    }

    def _ensure_node(domain: str, kind: str) -> Dict[str, Any]:
        domain = _norm(domain)
        node = nodes.get(domain)
        if node is None:
            node = {"domain": domain, "kind": kind, "reachable": False}
            nodes[domain] = node
        return node

    for peer in peers:
        node = _ensure_node(peer.domain, "peer")
        node["kind"] = "peer" if _norm(peer.domain) != local_domain else "self"
        node["status"] = getattr(peer.status, "value", str(peer.status))
        node["peering_policy"] = getattr(
            peer.peering_policy, "value", str(peer.peering_policy)
        )
        node["effective_trust"] = float(peer.effective_trust)
        node["base_trust"] = float(peer.base_trust)
        node["avg_latency_ms"] = int(peer.avg_latency_ms or 0)
        node["reachable"] = _eligible_peer(peer)
        node["direct"] = True

    edges: List[Dict[str, Any]] = []
    edge_seen = set()

    def _add_edge(src: str, dst: str, kind: str, **attrs: Any) -> None:
        src, dst = _norm(src), _norm(dst)
        if not src or not dst or src == dst:
            return
        key = (src, dst, kind)
        if key in edge_seen:
            return
        edge_seen.add(key)
        edges.append({"source": src, "target": dst, "kind": kind, **attrs})

    # Direct peer links radiating from this domain.
    for peer in peers:
        _add_edge(
            local_domain,
            peer.domain,
            "peer",
            effective_trust=float(peer.effective_trust),
            status=getattr(peer.status, "value", str(peer.status)),
        )

    # Path-vector adjacencies + reachability of remote destinations.
    for route in routes:
        path = _decode_path(route.as_path)
        dest = _norm(route.dest_domain)
        dnode = _ensure_node(dest, "remote")
        dnode["reachable"] = True
        # Walk the advertised path: local -> next_hop -> ... -> dest.
        walk = [local_domain] + path
        for src, dst in zip(walk, walk[1:]):
            _ensure_node(dst, "remote" if dst not in peer_by_domain else "peer")
            _add_edge(
                src,
                dst,
                "route",
                dest=dest,
                best=bool(route.is_best),
                path_length=int(route.path_length),
                local_pref=float(route.local_pref),
            )

    return {
        "local_domain": local_domain,
        "nodes": list(nodes.values()),
        "edges": edges,
        "route_count": len(routes),
        "peer_count": len(peers),
        "health": await network_health(session),
    }


# ---------------------------------------------------------------------------
# Network health (admin stats)
# ---------------------------------------------------------------------------


async def network_health(session: AsyncSession) -> Dict[str, Any]:
    """Aggregate routing/reachability statistics for the admin dashboard.

    Summarizes the health of this domain's view of the federation graph:

    * **peers** — totals by status and how many are currently *eligible* to
      carry traffic (active, push-capable, above the trust gate);
    * **routes** — RIB size, how many are best-path winners, and how many are
      currently withdrawn (e.g. after a peer went down);
    * **destinations** — every domain we know how to reach (direct peers plus
      learned route destinations), split into *reachable* vs *unreachable* and,
      among the reachable, *multi-homed* (>=2 independent next hops, so
      failover is possible) vs *single-homed* (one path — a failure risk);
    * **resilience** — the fraction of reachable destinations that are
      multi-homed, plus the average best-path length.

    The numbers are computed against the *live* eligibility of peers, so a
    suspended/blocked/low-trust peer immediately drops its destinations toward
    unreachable/single-homed exactly as the forwarding path would see them.
    """
    local_domain = _norm(await fed.get_local_domain(session))
    peers = await fed.list_peers(session)
    all_routes = await list_routes(session, include_withdrawn=True)

    by_status: Dict[str, int] = {}
    eligible_peers = 0
    trust_sum = Decimal("0")
    for p in peers:
        key = getattr(p.status, "value", str(p.status))
        by_status[key] = by_status.get(key, 0) + 1
        trust_sum += Decimal(str(p.effective_trust))
        if _eligible_peer(p):
            eligible_peers += 1
    avg_trust = (trust_sum / len(peers)) if peers else Decimal("0")

    active_routes = [r for r in all_routes if not r.withdrawn]
    best_routes = [r for r in active_routes if r.is_best]
    withdrawn_routes = [r for r in all_routes if r.withdrawn]

    # Known destinations: learned route dests + eligible direct peers (never
    # counting our own domain).
    known_dests = {_norm(r.dest_domain) for r in active_routes if _norm(r.dest_domain)}
    for p in peers:
        d = _norm(p.domain)
        if d and d != local_domain and _eligible_peer(p):
            known_dests.add(d)
    known_dests.discard(local_domain)

    reachable = 0
    unreachable = 0
    multi_homed = 0
    single_homed = 0
    unreachable_domains: List[str] = []
    single_homed_domains: List[str] = []
    best_path_len_sum = 0
    for dest in sorted(known_dests):
        hops = await ranked_next_hops(session, dest)
        n = len(hops)
        if n == 0:
            unreachable += 1
            unreachable_domains.append(dest)
            continue
        reachable += 1
        if n >= 2:
            multi_homed += 1
        else:
            single_homed += 1
            single_homed_domains.append(dest)
        best = await best_route(session, dest)
        best_path_len_sum += best.path_length if best is not None else 1

    avg_best_path_length = (best_path_len_sum / reachable) if reachable else 0.0
    resilience = (multi_homed / reachable) if reachable else 0.0

    return {
        "local_domain": local_domain,
        "peers": {
            "total": len(peers),
            "eligible": eligible_peers,
            "by_status": by_status,
            "average_effective_trust": (
                float(trustmod.clamp_unit(avg_trust)) if peers else 0.0
            ),
        },
        "routes": {
            "total": len(active_routes),
            "best": len(best_routes),
            "withdrawn": len(withdrawn_routes),
        },
        "destinations": {
            "known": len(known_dests),
            "reachable": reachable,
            "unreachable": unreachable,
            "multi_homed": multi_homed,
            "single_homed": single_homed,
            "unreachable_domains": unreachable_domains,
            "single_homed_domains": single_homed_domains,
        },
        "resilience": {
            "multi_homed_ratio": round(resilience, 4),
            "average_best_path_length": round(avg_best_path_length, 4),
        },
    }
