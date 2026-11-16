"""Federation web of trust (see docs/roadmap/FEDERATION.md, Part III).

Each domain maintains *its own* trust graph — there is no global authority
(PGP / EigenTrust model). For every peer an admin sets a base trust score; the
system continuously derives an **effective** score from observed behavior and
computes a conservative **transitive** score for peers-of-peers.

Effective trust gates nearly every federation decision: inbound acceptance,
cache depth/retention, propagation TTL/fan-out, content ranking, and value-
transfer limits.
"""

from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable, List, Optional, Tuple

from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from txwtf.core.defaults import (
    FEDERATION_INDIRECT_TRUST_CEILING,
    FEDERATION_LATENCY_EWMA_ALPHA,
    FEDERATION_TRUST_DISTANCE_DECAY,
    FEDERATION_TRUST_FLOOR,
    FEDERATION_UPTIME_EWMA_ALPHA,
)
from txwtf.core.model import (
    FederatedPeer,
    FederatedPeerStatus,
    PeerTrustEdge,
)

# Behavior-factor tuning (conservative defaults; later admin-tunable).
_LATENCY_GOOD_MS = 200
_LATENCY_BAD_MS = 2000
_LATENCY_FLOOR_FACTOR = Decimal("0.5")
_SIGNATURE_FAILURE_PENALTY = Decimal("0.05")
_SIGNATURE_FAILURE_CAP = Decimal("0.5")
_ABUSE_PENALTY = Decimal("0.05")
_ABUSE_CAP = Decimal("0.5")
_RATE_VIOLATION_PENALTY = Decimal("0.03")
_RATE_VIOLATION_CAP = Decimal("0.3")


def clamp_unit(value: Decimal) -> Decimal:
    """Clamp ``value`` to the ``[0, 1]`` interval.

    A non-finite input (``NaN``/``Infinity``, e.g. from a corrupt or
    partially-initialized setting) is treated as ``0`` rather than propagating
    a non-finite value into downstream arithmetic (trust gates, transfer caps).
    """
    value = Decimal(value)
    if not value.is_finite():
        return Decimal("0")
    if value < Decimal("0"):
        return Decimal("0")
    if value > Decimal("1"):
        return Decimal("1")
    return value


def trust_floor() -> Decimal:
    """Inbound-acceptance trust floor; peers below this are rejected."""
    return Decimal(str(FEDERATION_TRUST_FLOOR))


def indirect_trust_ceiling() -> Decimal:
    """Ceiling applied to transitive (peers-of-peers) trust."""
    return Decimal(str(FEDERATION_INDIRECT_TRUST_CEILING))


def trust_distance_decay() -> Decimal:
    """Per-hop multiplicative decay applied to transitive trust."""
    return Decimal(str(FEDERATION_TRUST_DISTANCE_DECAY))


def _latency_factor(avg_latency_ms: int) -> Decimal:
    """Map average latency to a multiplicative factor in ``[0.5, 1.0]``."""
    if avg_latency_ms <= _LATENCY_GOOD_MS:
        return Decimal("1")
    if avg_latency_ms >= _LATENCY_BAD_MS:
        return _LATENCY_FLOOR_FACTOR
    span = Decimal(_LATENCY_BAD_MS - _LATENCY_GOOD_MS)
    over = Decimal(avg_latency_ms - _LATENCY_GOOD_MS)
    drop = (Decimal("1") - _LATENCY_FLOOR_FACTOR) * (over / span)
    return Decimal("1") - drop


def compute_effective_trust(
    base_trust: Decimal,
    *,
    uptime_ratio: Decimal = Decimal("1"),
    avg_latency_ms: int = 0,
    signature_failures: int = 0,
    abuse_reports: int = 0,
    rate_violations: int = 0,
) -> Decimal:
    """Derive an effective trust score from base trust + behavior signals.

    - **Availability/instability** scales trust by the rolling uptime ratio, so
      repeated unavailability decays the score and sustained uptime preserves it.
    - **Latency** demotes chronically slow peers.
    - **Integrity** (signature failures) and **abuse** reports sharply reduce
      trust; **rate violations** apply a smaller penalty.

    The result is clamped to ``[0, 1]``.
    """
    base = clamp_unit(base_trust)
    availability = clamp_unit(uptime_ratio)
    latency = _latency_factor(avg_latency_ms)

    score = base * availability * latency

    integrity_penalty = min(
        _SIGNATURE_FAILURE_CAP, Decimal(signature_failures) * _SIGNATURE_FAILURE_PENALTY
    )
    abuse_penalty = min(_ABUSE_CAP, Decimal(abuse_reports) * _ABUSE_PENALTY)
    rate_penalty = min(
        _RATE_VIOLATION_CAP, Decimal(rate_violations) * _RATE_VIOLATION_PENALTY
    )

    score = score - integrity_penalty - abuse_penalty - rate_penalty
    return clamp_unit(score)


def compute_effective_trust_for_peer(peer: FederatedPeer) -> Decimal:
    """Convenience wrapper around :func:`compute_effective_trust` for a peer row."""
    return compute_effective_trust(
        peer.base_trust,
        uptime_ratio=peer.uptime_ratio,
        avg_latency_ms=peer.avg_latency_ms,
        signature_failures=peer.signature_failures,
        abuse_reports=peer.abuse_reports,
        rate_violations=peer.rate_violations,
    )


def compute_transitive_trust(
    direct_trust_to_b: Decimal,
    asserted_b_to_c: Decimal,
    *,
    distance: int = 2,
    ceiling: Optional[Decimal] = None,
    decay: Optional[Decimal] = None,
) -> Decimal:
    """Compute trust in a peer-of-peer ``C`` reachable via direct peer ``B``.

    ``effective ≈ trust(B) × asserted(B→C) × decay^(distance-1)``, clamped by the
    indirect-trust ceiling. Trust strictly decays with distance and never
    exceeds the ceiling for indirect peers.
    """
    if ceiling is None:
        ceiling = indirect_trust_ceiling()
    if decay is None:
        decay = trust_distance_decay()
    hops = max(0, distance - 1)
    value = clamp_unit(direct_trust_to_b) * clamp_unit(asserted_b_to_c)
    value = value * (decay**hops)
    value = clamp_unit(value)
    if value > ceiling:
        value = ceiling
    return value


def combine_transitive_paths(values: Iterable[Decimal]) -> Decimal:
    """Conservatively combine multiple transitive-trust paths.

    We take the maximum path value (best evidence) but never exceed the
    indirect-trust ceiling, so a single over-trusting peer cannot inflate a
    stranger beyond our own cap.
    """
    best = Decimal("0")
    for v in values:
        v = clamp_unit(v)
        if v > best:
            best = v
    ceiling = indirect_trust_ceiling()
    return best if best <= ceiling else ceiling


def passes_trust_gate(
    effective_trust: Decimal, floor: Optional[Decimal] = None
) -> bool:
    """Return ``True`` when ``effective_trust`` meets the acceptance floor."""
    if floor is None:
        floor = trust_floor()
    return clamp_unit(effective_trust) >= floor


async def recompute_peer_trust(
    session: AsyncSession, peer: FederatedPeer, do_commit: bool = True
) -> Decimal:
    """Recompute and persist a peer's effective trust from its behavior signals."""
    effective = compute_effective_trust_for_peer(peer)
    peer.effective_trust = effective
    session.add(peer)
    if do_commit:
        await session.commit()
        await session.refresh(peer)
    return effective


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _norm_domain(domain: str) -> str:
    return (domain or "").strip().lower()


def _uptime_alpha() -> Decimal:
    return clamp_unit(Decimal(str(FEDERATION_UPTIME_EWMA_ALPHA)))


def _latency_alpha() -> Decimal:
    return clamp_unit(Decimal(str(FEDERATION_LATENCY_EWMA_ALPHA)))


# ---------------------------------------------------------------------------
# Behavior collectors (Phase 8)
# ---------------------------------------------------------------------------
# These record observed peer behavior onto the ``FederatedPeer`` row and
# recompute ``effective_trust`` so every downstream gate (accept / cache /
# propagate / rank / value) immediately reflects the new signal.


async def record_probe(
    session: AsyncSession,
    peer: FederatedPeer,
    *,
    ok: bool,
    latency_ms: Optional[int] = None,
    do_commit: bool = True,
) -> Decimal:
    """Record an availability probe result, updating rolling uptime/latency.

    ``uptime_ratio`` is an EWMA over success (1.0) / failure (0.0). On a
    successful probe an optional ``latency_ms`` sample also updates the EWMA
    ``avg_latency_ms`` and ``last_seen_at`` is stamped. Returns the recomputed
    effective trust.
    """
    alpha = _uptime_alpha()
    sample = Decimal("1") if ok else Decimal("0")
    current = clamp_unit(Decimal(str(peer.uptime_ratio or 0)))
    peer.uptime_ratio = clamp_unit(alpha * sample + (Decimal("1") - alpha) * current)
    if ok:
        peer.last_seen_at = _utcnow()
        if latency_ms is not None and latency_ms >= 0:
            la = _latency_alpha()
            prev = int(peer.avg_latency_ms or 0)
            if prev <= 0:
                peer.avg_latency_ms = int(latency_ms)
            else:
                peer.avg_latency_ms = int(
                    la * Decimal(int(latency_ms)) + (Decimal("1") - la) * Decimal(prev)
                )
    return await recompute_peer_trust(session, peer, do_commit=do_commit)


async def record_signature_failure(
    session: AsyncSession, peer: FederatedPeer, *, do_commit: bool = True
) -> Decimal:
    """Increment the peer's signature-failure counter and recompute trust."""
    peer.signature_failures = int(peer.signature_failures or 0) + 1
    return await recompute_peer_trust(session, peer, do_commit=do_commit)


async def record_abuse_report(
    session: AsyncSession,
    peer: FederatedPeer,
    *,
    count: int = 1,
    do_commit: bool = True,
) -> Decimal:
    """Increment the peer's abuse-report counter and recompute trust."""
    peer.abuse_reports = int(peer.abuse_reports or 0) + max(1, int(count))
    return await recompute_peer_trust(session, peer, do_commit=do_commit)


async def record_rate_violation(
    session: AsyncSession, peer: FederatedPeer, *, do_commit: bool = True
) -> Decimal:
    """Increment the peer's rate-violation counter, stamp time, recompute trust."""
    peer.rate_violations = int(peer.rate_violations or 0) + 1
    peer.last_rate_violation_at = _utcnow()
    return await recompute_peer_trust(session, peer, do_commit=do_commit)


# ---------------------------------------------------------------------------
# Trust-edge CRUD — advisory peer-of-peer assertions (transitive evidence)
# ---------------------------------------------------------------------------


async def get_trust_edge(
    session: AsyncSession, from_domain: str, to_domain: str
) -> Optional[PeerTrustEdge]:
    """Return the trust edge ``from_domain`` -> ``to_domain``, or ``None``."""
    fd, td = _norm_domain(from_domain), _norm_domain(to_domain)
    result = await session.exec(
        select(PeerTrustEdge).where(
            PeerTrustEdge.from_domain == fd,
            PeerTrustEdge.to_domain == td,
        )
    )
    return result.first()


async def upsert_trust_edge(
    session: AsyncSession,
    from_domain: str,
    to_domain: str,
    asserted_trust: Decimal,
    *,
    do_commit: bool = True,
) -> PeerTrustEdge:
    """Create or update the advisory trust assertion ``from_domain`` -> ``to_domain``."""
    fd, td = _norm_domain(from_domain), _norm_domain(to_domain)
    value = clamp_unit(Decimal(str(asserted_trust)))
    edge = await get_trust_edge(session, fd, td)
    if edge is None:
        edge = PeerTrustEdge(from_domain=fd, to_domain=td, asserted_trust=value)
    else:
        edge.asserted_trust = value
    edge.fetched_at = _utcnow()
    session.add(edge)
    if do_commit:
        await session.commit()
        await session.refresh(edge)
    return edge


async def list_trust_edges(
    session: AsyncSession,
    *,
    from_domain: Optional[str] = None,
    to_domain: Optional[str] = None,
) -> List[PeerTrustEdge]:
    """List trust edges, optionally filtered by ``from_domain`` and/or ``to_domain``."""
    stmt = select(PeerTrustEdge)
    if from_domain is not None:
        stmt = stmt.where(PeerTrustEdge.from_domain == _norm_domain(from_domain))
    if to_domain is not None:
        stmt = stmt.where(PeerTrustEdge.to_domain == _norm_domain(to_domain))
    result = await session.exec(stmt)
    return list(result.all())


# ---------------------------------------------------------------------------
# Transitive trust resolution — walk PeerTrustEdge rows from our direct peers
# ---------------------------------------------------------------------------


async def _get_active_peer(
    session: AsyncSession, domain: str
) -> Optional[FederatedPeer]:
    """Return the ``ACTIVE`` direct peer for ``domain``, or ``None``."""
    result = await session.exec(
        select(FederatedPeer).where(
            FederatedPeer.domain == _norm_domain(domain),
            FederatedPeer.status == FederatedPeerStatus.ACTIVE,
        )
    )
    return result.first()


async def _transitive_paths(
    session: AsyncSession, domain: str
) -> List[Tuple[str, Decimal, Decimal]]:
    """Return ``(via_domain, asserted, value)`` transitive paths to ``domain``.

    Each path runs through one of our own ACTIVE direct peers that asserts a
    trust edge into ``domain``. ``value`` is the conservative transitive trust
    (direct effective x asserted x decay, capped at the indirect ceiling).
    """
    td = _norm_domain(domain)
    edges = await list_trust_edges(session, to_domain=td)
    paths: List[Tuple[str, Decimal, Decimal]] = []
    for edge in edges:
        direct = await _get_active_peer(session, edge.from_domain)
        if direct is None:
            continue
        value = compute_transitive_trust(
            Decimal(str(direct.effective_trust)),
            Decimal(str(edge.asserted_trust)),
            distance=2,
        )
        paths.append(
            (
                edge.from_domain,
                clamp_unit(Decimal(str(edge.asserted_trust))),
                value,
            )
        )
    return paths


async def resolve_trust(session: AsyncSession, domain: str) -> Decimal:
    """Resolve the trust this domain places in ``domain``.

    Returns the direct ``effective_trust`` when ``domain`` is a known ACTIVE
    peer; otherwise combines transitive paths through our direct peers (capped
    by the indirect-trust ceiling). Returns ``0`` for unknown, evidence-free
    domains.
    """
    direct = await _get_active_peer(session, domain)
    if direct is not None:
        return clamp_unit(Decimal(str(direct.effective_trust)))
    paths = await _transitive_paths(session, domain)
    if not paths:
        return Decimal("0")
    return combine_transitive_paths(value for _, _, value in paths)


async def trust_breakdown(session: AsyncSession, domain: str) -> dict:
    """Return a JSON-friendly trust breakdown for ``domain`` (dashboard/debug)."""
    nd = _norm_domain(domain)
    direct = await _get_active_peer(session, nd)
    paths = await _transitive_paths(session, nd)
    resolved = await resolve_trust(session, nd)
    out = {
        "domain": nd,
        "known": direct is not None,
        "resolved_trust": str(resolved),
        "passes_gate": passes_trust_gate(resolved),
        "transitive_paths": [
            {"via": via, "asserted": str(asserted), "value": str(value)}
            for via, asserted, value in paths
        ],
    }
    if direct is not None:
        out["status"] = (
            direct.status.name if hasattr(direct.status, "name") else str(direct.status)
        )
        out["base_trust"] = str(direct.base_trust)
        out["effective_trust"] = str(direct.effective_trust)
        out["behavior"] = {
            "uptime_ratio": str(direct.uptime_ratio),
            "avg_latency_ms": int(direct.avg_latency_ms or 0),
            "signature_failures": int(direct.signature_failures or 0),
            "abuse_reports": int(direct.abuse_reports or 0),
            "rate_violations": int(direct.rate_violations or 0),
        }
    return out
