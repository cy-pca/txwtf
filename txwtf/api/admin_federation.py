"""
TX.WTF Federation Admin API

FastAPI router (mounted at ``/admin/federation``) for administrators to manage
the federation web of trust (see ``docs/roadmap/FEDERATION.md``, Phase 8):

* inspect and update instance federation settings (enable / local domain /
  peering policy) and the local signing key fingerprint,
* approve / suspend / block / remove peer domains and set their base trust,
* view a peer's effective-trust breakdown and observed behavior signals,
* record behavior signals (availability probes, abuse reports, rate
  violations) that feed ``effective_trust``,
* manage advisory peer-of-peer trust edges and resolve transitive trust.

Every endpoint requires the ``FederationAdmin`` permission.
"""

import logging
import time
from decimal import Decimal, InvalidOperation
from typing import Annotated, Any, Dict, List, Optional

import httpx
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import federation as fed
from txwtf.core import trust as trustmod
from txwtf.core import fed_value
from txwtf.core import fed_messaging
from txwtf.core import fed_search
from txwtf.core import fed_routing
from txwtf.core import fed_feed
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.db import get_session
from txwtf.core.errors import FederationError
from txwtf.core.model import (
    FederatedPeer,
    FederatedPeerStatus,
    FederatedTransfer,
    FederationPeeringPolicy,
    SwapRate,
)

logger = logging.getLogger(__name__)


# HTTP status overrides for federation error codes raised by the core layer.
_FED_CODE_MAP = {
    ErrorCode.AccessDenied: 403,
    ErrorCode.FederationDisabled: 409,
    ErrorCode.FederationLocalDomainUnset: 400,
    ErrorCode.FederationPeerNotFound: 404,
    ErrorCode.FederationPeerExists: 409,
    ErrorCode.FederationPeerBlocked: 403,
    ErrorCode.FederationPeerSuspended: 403,
    ErrorCode.FederationUntrustedPeer: 403,
    ErrorCode.FederationInvalidSignature: 400,
    ErrorCode.FederationKeyNotFound: 404,
    ErrorCode.FederationInvalidEnvelope: 400,
    ErrorCode.FederationResourceLimitExceeded: 429,
    ErrorCode.FederationAuthorityViolation: 403,
    ErrorCode.FederationObjectUnavailable: 502,
    # Phase 9 cross-domain value & swap codes.
    ErrorCode.FederationCurrencyUnsupported: 422,
    ErrorCode.FederationTransferLimitExceeded: 429,
    ErrorCode.FederationReserveLimitExceeded: 429,
    ErrorCode.FederationSwapRateUnavailable: 422,
    ErrorCode.FederationTransferNotFound: 404,
}


# ============================================================================
# Pydantic request / response models
# ============================================================================


class FederationSettingsResponse(BaseModel):
    enabled: bool
    local_domain: str
    peering_policy: str
    key_id: Optional[str] = None
    key_fingerprint: Optional[str] = None
    public_key: Optional[str] = None


class FederationSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    local_domain: Optional[str] = None
    peering_policy: Optional[str] = Field(
        default=None,
        description="Instance inbound policy: open | allowlist | closed",
    )


class PeerBehavior(BaseModel):
    uptime_ratio: str
    avg_latency_ms: int
    signature_failures: int
    abuse_reports: int
    rate_violations: int


class PeerOut(BaseModel):
    domain: str
    status: str
    peering_policy: str
    federation_base_url: Optional[str] = None
    public_key_id: Optional[str] = None
    subscribed_categories: Optional[str] = None
    base_trust: str
    effective_trust: str
    passes_gate: bool
    behavior: PeerBehavior
    # Feed sync state (docs/FEDERATION.md#subscriptions-and-the-federated-timeline).
    subscribed_at: Optional[str] = None
    last_pulled_at: Optional[str] = None
    pull_watermark: Optional[str] = None
    last_sync_error: Optional[str] = None


class PeerListResponse(BaseModel):
    peers: List[PeerOut]
    total: int


class PeerCreateRequest(BaseModel):
    domain: str
    base_trust: Optional[str] = Field(default=None, description="0..1")
    status: Optional[str] = Field(
        default=None, description="pending | active | suspended | blocked"
    )
    peering_policy: Optional[str] = Field(
        default=None, description="push+pull | pull-only | suspended"
    )
    federation_base_url: Optional[str] = None
    public_key: Optional[str] = None
    public_key_id: Optional[str] = None
    subscribed_categories: Optional[str] = None


class PeerUpdateRequest(BaseModel):
    status: Optional[str] = None
    base_trust: Optional[str] = None
    peering_policy: Optional[str] = None
    federation_base_url: Optional[str] = None
    public_key: Optional[str] = None
    public_key_id: Optional[str] = None
    subscribed_categories: Optional[str] = None


class AbuseReportRequest(BaseModel):
    count: int = Field(default=1, ge=1)


class PeerSubscribeResponse(BaseModel):
    peer: str
    active: bool
    ok: bool
    status_code: Optional[int] = None
    categories: Optional[str] = None
    error: Optional[str] = None


class PeerSyncResponse(BaseModel):
    peer: str
    skipped: Optional[str] = None
    subscribe: Optional[PeerSubscribeResponse] = None
    pull: Optional[Dict[str, Any]] = None


class ProbeResponse(BaseModel):
    domain: str
    ok: bool
    latency_ms: Optional[int] = None
    error: Optional[str] = None
    effective_trust: str


class TrustEdgeOut(BaseModel):
    from_domain: str
    to_domain: str
    asserted_trust: str


class TrustEdgeListResponse(BaseModel):
    edges: List[TrustEdgeOut]
    total: int


class TrustEdgeUpsertRequest(BaseModel):
    from_domain: str
    to_domain: str
    asserted_trust: str = Field(description="0..1")


class TrustDashboardResponse(BaseModel):
    total_peers: int
    by_status: Dict[str, int]
    trusted_peers: int
    average_effective_trust: str
    trust_edges: int


# -- Phase 9 cross-domain value transfer & swaps ---------------------------


class ValueSettingsResponse(BaseModel):
    transfer_max_per_tx: str
    reserve_max: str
    swap_default_spread: str
    transfer_min_trust: str
    supported_currencies: List[str]


class ValueSettingsUpdate(BaseModel):
    transfer_max_per_tx: Optional[str] = None
    reserve_max: Optional[str] = None
    swap_default_spread: Optional[str] = None
    transfer_min_trust: Optional[str] = None
    supported_currencies: Optional[List[str]] = None


class ReserveOut(BaseModel):
    peer_domain: str
    currency: str
    account_id: int
    balance: str


class ReserveListResponse(BaseModel):
    reserves: List[ReserveOut]


class SwapRateOut(BaseModel):
    from_currency: str
    to_currency: str
    rate: str
    spread: str
    enabled: bool
    effective_at: Optional[str] = None


class SwapRateListResponse(BaseModel):
    rates: List[SwapRateOut]


class SwapRateUpsertRequest(BaseModel):
    from_currency: str
    to_currency: str
    rate: str
    spread: Optional[str] = None
    enabled: bool = True


class TransferOut(BaseModel):
    object_id: str
    direction: str
    status: str
    sender: str
    recipient: str
    sender_domain: str
    recipient_domain: str
    currency: str
    amount: str
    credited_currency: Optional[str] = None
    credited_amount: Optional[str] = None
    swap_rate: Optional[str] = None
    memo: Optional[str] = None
    receipt_id: Optional[str] = None
    error: Optional[str] = None
    created_time: Optional[str] = None
    settled_time: Optional[str] = None


class TransferListResponse(BaseModel):
    transfers: List[TransferOut]


class ReconcileRow(BaseModel):
    peer_domain: str
    currency: str
    reserve_balance: str
    escrowed_out: str
    credited_in: str
    net: str


class ReconcileResponse(BaseModel):
    rows: List[ReconcileRow]


# -- Phase 10 network messaging & notifications ----------------------------


class MessagingSettingsResponse(BaseModel):
    rate_window_seconds: str
    rate_max_per_window: str
    coalesce_window_seconds: str
    shed_trust_threshold: str
    shed_priority_max: str


class MessagingSettingsUpdate(BaseModel):
    rate_window_seconds: Optional[str] = None
    rate_max_per_window: Optional[str] = None
    coalesce_window_seconds: Optional[str] = None
    shed_trust_threshold: Optional[str] = None
    shed_priority_max: Optional[str] = None


# -- Phase 11 federated search ---------------------------------------------


class SearchSettingsResponse(BaseModel):
    fanout_timeout_seconds: str
    max_results_per_peer: str
    max_cached_results: str
    rate_max_per_window: str
    rate_window_seconds: str
    min_trust: str


class SearchSettingsUpdate(BaseModel):
    fanout_timeout_seconds: Optional[str] = None
    max_results_per_peer: Optional[str] = None
    max_cached_results: Optional[str] = None
    rate_max_per_window: Optional[str] = None
    rate_window_seconds: Optional[str] = None
    min_trust: Optional[str] = None


# ============================================================================
# Helpers
# ============================================================================


def _parse_trust(value: Any, field: str = "trust") -> Decimal:
    try:
        return trustmod.clamp_unit(Decimal(str(value)))
    except (InvalidOperation, ValueError):
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope,
            f"Invalid {field} value: {value!r}",
        )


def _parse_status(value: str) -> FederatedPeerStatus:
    try:
        return FederatedPeerStatus(value)
    except ValueError:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope,
            f"Invalid peer status: {value!r}",
        )


def _parse_policy(value: str) -> FederationPeeringPolicy:
    try:
        return FederationPeeringPolicy(value)
    except ValueError:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope,
            f"Invalid peering policy: {value!r}",
        )


def _peer_out(peer: FederatedPeer) -> PeerOut:
    status = peer.status.value if hasattr(peer.status, "value") else str(peer.status)
    policy = (
        peer.peering_policy.value
        if hasattr(peer.peering_policy, "value")
        else str(peer.peering_policy)
    )
    return PeerOut(
        domain=peer.domain,
        status=status,
        peering_policy=policy,
        federation_base_url=peer.federation_base_url,
        public_key_id=peer.public_key_id,
        subscribed_categories=peer.subscribed_categories,
        base_trust=str(peer.base_trust),
        effective_trust=str(peer.effective_trust),
        passes_gate=trustmod.passes_trust_gate(Decimal(str(peer.effective_trust))),
        behavior=PeerBehavior(
            uptime_ratio=str(peer.uptime_ratio),
            avg_latency_ms=int(peer.avg_latency_ms or 0),
            signature_failures=int(peer.signature_failures or 0),
            abuse_reports=int(peer.abuse_reports or 0),
            rate_violations=int(peer.rate_violations or 0),
        ),
        subscribed_at=_iso(peer.subscribed_at),
        last_pulled_at=_iso(peer.last_pulled_at),
        pull_watermark=peer.pull_watermark,
        last_sync_error=peer.last_sync_error,
    )


def _iso(value) -> Optional[str]:
    return value.isoformat() if value is not None else None


def _dec_str(value) -> Optional[str]:
    """Serialize a Decimal without trailing zeros or scientific notation."""
    if value is None:
        return None
    d = Decimal(str(value))
    normalized = d.normalize()
    # ``normalize`` can yield exponent notation (e.g. 100 -> 1E+2); the ``f``
    # format forces plain decimal output.
    return format(normalized, "f")


def _swap_rate_out(row: SwapRate) -> SwapRateOut:
    return SwapRateOut(
        from_currency=row.from_currency,
        to_currency=row.to_currency,
        rate=_dec_str(row.rate),
        spread=_dec_str(row.spread),
        enabled=row.enabled,
        effective_at=row.effective_at.isoformat() if row.effective_at else None,
    )


def _transfer_out(t: FederatedTransfer) -> TransferOut:
    status = t.status.value if hasattr(t.status, "value") else str(t.status)
    return TransferOut(
        object_id=t.object_id,
        direction=t.direction,
        status=status,
        sender=t.sender,
        recipient=t.recipient,
        sender_domain=t.sender_domain,
        recipient_domain=t.recipient_domain,
        currency=t.currency,
        amount=_dec_str(t.amount),
        credited_currency=t.credited_currency,
        credited_amount=_dec_str(t.credited_amount),
        swap_rate=_dec_str(t.swap_rate),
        memo=t.memo,
        receipt_id=t.receipt_id,
        error=t.error,
        created_time=t.created_time.isoformat() if t.created_time else None,
        settled_time=t.settled_time.isoformat() if t.settled_time else None,
    )


async def _probe_peer(session, peer: FederatedPeer) -> ProbeResponse:
    """Probe a peer's discovery descriptor, recording availability + latency.

    A successful HTTP fetch of ``/.well-known/txwtf`` (at the root of the
    peer's site, see :func:`fed_feed.descriptor_url`) records uptime +
    latency; a failure records a downtime sample. Either way the peer's
    effective trust is recomputed and persisted.
    """
    url = fed_feed.descriptor_url(peer)
    ok = False
    latency_ms: Optional[int] = None
    error: Optional[str] = None
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(url)
            resp.raise_for_status()
        ok = True
        latency_ms = int((time.perf_counter() - started) * 1000)
    except Exception as exc:  # network / HTTP errors -> downtime sample
        error = str(exc)
    effective = await trustmod.record_probe(session, peer, ok=ok, latency_ms=latency_ms)
    return ProbeResponse(
        domain=peer.domain,
        ok=ok,
        latency_ms=latency_ms,
        error=error,
        effective_trust=str(effective),
    )


# ============================================================================
# Router factory
# ============================================================================


def get_admin_federation_router(
    engine: AsyncEngine,
    jwt_secret: str = None,
    jwt_algorithm: str = None,
) -> APIRouter:
    """Federation administration router. Mount at ``/admin/federation``."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(
        tags=["admin-federation"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
            404: {"description": "Not found"},
        },
    )

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)

    def _session(token_payload):
        return get_session(
            engine,
            user_id=token_payload["user_id"],
            required_perms=[PermissionCode.FederationAdmin],
        )

    # ------------------------------------------------------------------
    # Instance settings
    # ------------------------------------------------------------------

    @router.get("/settings", response_model=FederationSettingsResponse)
    async def get_settings(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> FederationSettingsResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                local_domain = await fed.get_local_domain(session)
                enabled = await fed.is_federation_enabled(session)
                policy = await fed.get_peering_policy(session)
                key_id = None
                fingerprint = None
                public_key = None
                try:
                    _priv, public_key = await fed.get_or_create_signing_key(session)
                    key_id = fed.build_key_id(local_domain, public_key)
                    fingerprint = fed.key_fingerprint(public_key)
                except Exception:  # signing key optional for read
                    logger.exception("Failed to load federation signing key")
                return FederationSettingsResponse(
                    enabled=enabled,
                    local_domain=local_domain,
                    peering_policy=policy,
                    key_id=key_id,
                    key_fingerprint=fingerprint,
                    public_key=public_key,
                )

    @router.put("/settings", response_model=FederationSettingsResponse)
    async def update_settings(
        body: FederationSettingsUpdate,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> FederationSettingsResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                if body.enabled is not None:
                    await fed.set_federation_enabled(
                        session, body.enabled, do_commit=False
                    )
                if body.local_domain is not None:
                    await fed.set_local_domain(
                        session, body.local_domain, do_commit=False
                    )
                if body.peering_policy is not None:
                    await fed.set_peering_policy(
                        session, body.peering_policy, do_commit=False
                    )
                await session.commit()
                local_domain = await fed.get_local_domain(session)
                enabled = await fed.is_federation_enabled(session)
                policy = await fed.get_peering_policy(session)
                key_id = None
                fingerprint = None
                public_key = None
                try:
                    _priv, public_key = await fed.get_or_create_signing_key(session)
                    key_id = fed.build_key_id(local_domain, public_key)
                    fingerprint = fed.key_fingerprint(public_key)
                except Exception:
                    logger.exception("Failed to load federation signing key")
                return FederationSettingsResponse(
                    enabled=enabled,
                    local_domain=local_domain,
                    peering_policy=policy,
                    key_id=key_id,
                    key_fingerprint=fingerprint,
                    public_key=public_key,
                )

    # ------------------------------------------------------------------
    # Peer management
    # ------------------------------------------------------------------

    @router.get("/peers", response_model=PeerListResponse)
    async def list_peers(
        request: Request,
        status: Optional[str] = None,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> PeerListResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                status_filter = _parse_status(status) if status else None
                peers = await fed.list_peers(session, status=status_filter)
                out = [_peer_out(p) for p in peers]
                return PeerListResponse(peers=out, total=len(out))

    @router.post("/peers", response_model=PeerOut, status_code=201)
    async def create_peer(
        body: PeerCreateRequest,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> PeerOut:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                kwargs: Dict[str, Any] = {}
                if body.base_trust is not None:
                    kwargs["base_trust"] = _parse_trust(body.base_trust, "base_trust")
                if body.status is not None:
                    kwargs["status"] = _parse_status(body.status)
                if body.peering_policy is not None:
                    kwargs["peering_policy"] = _parse_policy(body.peering_policy)
                if body.federation_base_url is not None:
                    kwargs["federation_base_url"] = body.federation_base_url
                if body.public_key is not None:
                    kwargs["public_key"] = body.public_key
                if body.public_key_id is not None:
                    kwargs["public_key_id"] = body.public_key_id
                if body.subscribed_categories is not None:
                    kwargs["subscribed_categories"] = body.subscribed_categories
                # Fill in what the peer's own descriptor says when the admin
                # left out its federation URL or key.
                discovery_error = None
                if body.federation_base_url is None or body.public_key is None:
                    try:
                        found = await fed_feed.discover_peer(session, body.domain)
                        if body.federation_base_url is None:
                            kwargs["federation_base_url"] = found["federation_base_url"]
                        if body.public_key is None:
                            kwargs["public_key"] = found["public_key"]
                            if body.public_key_id is None:
                                kwargs["public_key_id"] = found["public_key_id"]
                    except FederationError as exc:
                        discovery_error = exc.args[1] if len(exc.args) > 1 else None
                peer = await fed.add_peer(session, body.domain, **kwargs)
                if discovery_error:
                    fed_feed._set_sync_error(peer, "discovery", discovery_error)
                    session.add(peer)
                    await session.commit()
                await fed_feed.on_peer_changed(session, peer, was_active=False)
                return _peer_out(peer)

    @router.get("/peers/{domain}", response_model=Dict[str, Any])
    async def get_peer_detail(
        domain: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                peer = await fed.get_peer(session, domain)
                if peer is None:
                    raise FederationError(
                        ErrorCode.FederationPeerNotFound, f"No such peer: {domain}"
                    )
                breakdown = await trustmod.trust_breakdown(session, domain)
                return {
                    "peer": _peer_out(peer).model_dump(),
                    "trust": breakdown,
                }

    @router.patch("/peers/{domain}", response_model=PeerOut)
    async def update_peer(
        domain: str,
        body: PeerUpdateRequest,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> PeerOut:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                peer = await fed.get_peer(session, domain)
                if peer is None:
                    raise FederationError(
                        ErrorCode.FederationPeerNotFound, f"No such peer: {domain}"
                    )
                was_active = peer.status == FederatedPeerStatus.ACTIVE
                was_wanted = fed_feed.wants_push(peer)
                old_categories = peer.subscribed_categories
                if body.status is not None:
                    peer.status = _parse_status(body.status)
                if body.peering_policy is not None:
                    peer.peering_policy = _parse_policy(body.peering_policy)
                if body.federation_base_url is not None:
                    peer.federation_base_url = body.federation_base_url
                if body.public_key is not None:
                    peer.public_key = body.public_key
                if body.public_key_id is not None:
                    peer.public_key_id = body.public_key_id
                if body.subscribed_categories is not None:
                    peer.subscribed_categories = body.subscribed_categories
                if body.base_trust is not None:
                    peer.base_trust = _parse_trust(body.base_trust, "base_trust")
                session.add(peer)
                # Recompute effective trust (also persists the row).
                await trustmod.recompute_peer_trust(session, peer, do_commit=True)
                # Subscribe when the peer became one we want pushes from (or
                # what we ask for changed); withdraw when it stopped being
                # active.
                if fed_feed.wants_push(peer) != was_wanted or (
                    fed_feed.wants_push(peer)
                    and peer.subscribed_categories != old_categories
                ):
                    await fed_feed.on_peer_changed(session, peer, was_active=was_active)
                return _peer_out(peer)

    @router.delete("/peers/{domain}", status_code=204)
    async def delete_peer(
        domain: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> None:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                peer = await fed.get_peer(session, domain)
                if peer is None:
                    raise FederationError(
                        ErrorCode.FederationPeerNotFound, f"No such peer: {domain}"
                    )
                await session.delete(peer)
                await session.commit()

    # ------------------------------------------------------------------
    # Behavior signals
    # ------------------------------------------------------------------

    @router.post("/peers/{domain}/probe", response_model=ProbeResponse)
    async def probe_peer(
        domain: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> ProbeResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                peer = await fed.get_peer(session, domain)
                if peer is None:
                    raise FederationError(
                        ErrorCode.FederationPeerNotFound, f"No such peer: {domain}"
                    )
                return await _probe_peer(session, peer)

    @router.post("/peers/{domain}/subscribe", response_model=PeerSubscribeResponse)
    async def subscribe_peer(
        domain: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> PeerSubscribeResponse:
        """Send (or refresh) our feed subscription to the peer now.

        The sync job does this on its own; this is for checking a new peering
        without waiting for the next tick. The peer must have registered this
        domain as an active peer, or it refuses (reported in ``error``).
        """
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                peer = await fed.get_peer(session, domain)
                if peer is None:
                    raise FederationError(
                        ErrorCode.FederationPeerNotFound, f"No such peer: {domain}"
                    )
                result = await fed_feed.subscribe_to_peer(session, peer)
                return PeerSubscribeResponse(**result)

    @router.post("/peers/{domain}/sync", response_model=PeerSyncResponse)
    async def sync_peer(
        domain: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> PeerSyncResponse:
        """Run one sync with the peer now: subscribe, then pull the public
        posts, edits and deletes we are missing (what the sync job does on
        each tick)."""
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                peer = await fed.get_peer(session, domain)
                if peer is None:
                    raise FederationError(
                        ErrorCode.FederationPeerNotFound, f"No such peer: {domain}"
                    )
                result = await fed_feed.sync_peer(session, peer, force_subscribe=True)
                return PeerSyncResponse(**result)

    @router.post("/peers/{domain}/abuse", response_model=PeerOut)
    async def report_abuse(
        domain: str,
        body: AbuseReportRequest,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> PeerOut:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                peer = await fed.get_peer(session, domain)
                if peer is None:
                    raise FederationError(
                        ErrorCode.FederationPeerNotFound, f"No such peer: {domain}"
                    )
                await trustmod.record_abuse_report(
                    session, peer, count=body.count, do_commit=True
                )
                return _peer_out(peer)

    @router.post("/peers/{domain}/rate-violation", response_model=PeerOut)
    async def report_rate_violation(
        domain: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> PeerOut:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                peer = await fed.get_peer(session, domain)
                if peer is None:
                    raise FederationError(
                        ErrorCode.FederationPeerNotFound, f"No such peer: {domain}"
                    )
                await trustmod.record_rate_violation(session, peer, do_commit=True)
                return _peer_out(peer)

    # ------------------------------------------------------------------
    # Web of trust — edges & resolution
    # ------------------------------------------------------------------

    @router.get("/trust/edges", response_model=TrustEdgeListResponse)
    async def list_edges(
        request: Request,
        from_domain: Optional[str] = None,
        to_domain: Optional[str] = None,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> TrustEdgeListResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                edges = await trustmod.list_trust_edges(
                    session, from_domain=from_domain, to_domain=to_domain
                )
                out = [
                    TrustEdgeOut(
                        from_domain=e.from_domain,
                        to_domain=e.to_domain,
                        asserted_trust=str(e.asserted_trust),
                    )
                    for e in edges
                ]
                return TrustEdgeListResponse(edges=out, total=len(out))

    @router.put("/trust/edges", response_model=TrustEdgeOut)
    async def upsert_edge(
        body: TrustEdgeUpsertRequest,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> TrustEdgeOut:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                value = _parse_trust(body.asserted_trust, "asserted_trust")
                edge = await trustmod.upsert_trust_edge(
                    session, body.from_domain, body.to_domain, value, do_commit=True
                )
                return TrustEdgeOut(
                    from_domain=edge.from_domain,
                    to_domain=edge.to_domain,
                    asserted_trust=str(edge.asserted_trust),
                )

    @router.get("/trust/{domain}", response_model=Dict[str, Any])
    async def resolve_domain_trust(
        domain: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                return await trustmod.trust_breakdown(session, domain)

    # ------------------------------------------------------------------
    # Dashboard
    # ------------------------------------------------------------------

    @router.get("/dashboard", response_model=TrustDashboardResponse)
    async def dashboard(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> TrustDashboardResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                peers = await fed.list_peers(session)
                by_status: Dict[str, int] = {}
                trusted = 0
                trust_sum = Decimal("0")
                for p in peers:
                    key = (
                        p.status.value if hasattr(p.status, "value") else str(p.status)
                    )
                    by_status[key] = by_status.get(key, 0) + 1
                    eff = Decimal(str(p.effective_trust))
                    trust_sum += eff
                    if trustmod.passes_trust_gate(eff):
                        trusted += 1
                total = len(peers)
                avg = (trust_sum / total) if total else Decimal("0")
                edges = await trustmod.list_trust_edges(session)
                return TrustDashboardResponse(
                    total_peers=total,
                    by_status=by_status,
                    trusted_peers=trusted,
                    average_effective_trust=str(
                        trustmod.clamp_unit(avg) if total else Decimal("0")
                    ),
                    trust_edges=len(edges),
                )

    # ------------------------------------------------------------------
    # Network graph & routing (BGP-inspired path-vector view)
    # ------------------------------------------------------------------

    @router.get("/graph", response_model=Dict[str, Any])
    async def network_graph(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        """Return the full known federation network graph.

        Nodes are domains (this domain, every directly-connected peer, and every
        destination reachable only via a learned path-vector route); edges are
        direct peer links and route adjacencies. Drives the admin panel's
        "Network Graph" view."""
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                return await fed_routing.network_graph(session)

    @router.get("/routes", response_model=Dict[str, Any])
    async def list_routes(
        request: Request,
        dest: Optional[str] = None,
        include_withdrawn: bool = False,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        """List the routing information base (RIB): every candidate path-vector
        route, best-path flags included."""
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                routes = await fed_routing.list_routes(
                    session,
                    dest_domain=dest,
                    include_withdrawn=include_withdrawn,
                )
                import json as _json

                return {
                    "routes": [
                        {
                            "dest_domain": r.dest_domain,
                            "next_hop": r.next_hop,
                            "learned_from": r.learned_from,
                            "as_path": _json.loads(r.as_path) if r.as_path else [],
                            "origin_domain": r.origin_domain,
                            "path_length": r.path_length,
                            "local_pref": float(r.local_pref),
                            "is_best": r.is_best,
                            "withdrawn": r.withdrawn,
                        }
                        for r in routes
                    ]
                }

    @router.post("/routes/exchange", response_model=Dict[str, Any])
    async def exchange_routes(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        """Trigger an immediate route-advertisement exchange with all active
        peers (otherwise driven by the periodic federation job)."""
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                results = await fed_routing.exchange_routes(session)
                return {"exchanges": len(results), "results": results}

    @router.get("/network-health", response_model=Dict[str, Any])
    async def network_health(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        """Aggregate routing/reachability statistics for the network.

        Reports peer eligibility, RIB size and best/withdrawn route counts, and
        — most importantly for operators — how many destinations are currently
        reachable, how many are *multi-homed* (survive a node going down) versus
        *single-homed* (a single point of failure), and an overall resilience
        ratio. Drives the admin panel's "Network Health" view."""
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                return await fed_routing.network_health(session)

    # ------------------------------------------------------------------
    # Phase 9 — cross-domain value transfer, reserves & swaps
    # ------------------------------------------------------------------

    @router.get("/value/settings", response_model=ValueSettingsResponse)
    async def get_value_settings(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> ValueSettingsResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                settings = await fed_value.get_transfer_settings(session)
                supported = await fed_value.supported_currencies(session)
                return ValueSettingsResponse(supported_currencies=supported, **settings)

    @router.put("/value/settings", response_model=ValueSettingsResponse)
    async def update_value_settings(
        body: ValueSettingsUpdate,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> ValueSettingsResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                if body.transfer_max_per_tx is not None:
                    await fed_value.set_fed_setting(
                        session, "transfer_max_per_tx", body.transfer_max_per_tx
                    )
                if body.reserve_max is not None:
                    await fed_value.set_fed_setting(
                        session, "reserve_max", body.reserve_max
                    )
                if body.swap_default_spread is not None:
                    await fed_value.set_fed_setting(
                        session, "swap_default_spread", body.swap_default_spread
                    )
                if body.transfer_min_trust is not None:
                    await fed_value.set_fed_setting(
                        session, "transfer_min_trust", body.transfer_min_trust
                    )
                if body.supported_currencies is not None:
                    await fed_value.set_supported_currencies(
                        session, body.supported_currencies
                    )
                settings = await fed_value.get_transfer_settings(session)
                supported = await fed_value.supported_currencies(session)
                return ValueSettingsResponse(supported_currencies=supported, **settings)

    @router.get("/value/reserves", response_model=ReserveListResponse)
    async def list_reserves_endpoint(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> ReserveListResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                reserves = await fed_value.list_reserves(session)
                return ReserveListResponse(reserves=[ReserveOut(**r) for r in reserves])

    @router.get("/value/swap-rates", response_model=SwapRateListResponse)
    async def list_swap_rates_admin(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> SwapRateListResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                rows = await fed_value.list_swap_rates(session)
                return SwapRateListResponse(rates=[_swap_rate_out(r) for r in rows])

    @router.put("/value/swap-rates", response_model=SwapRateOut)
    async def upsert_swap_rate(
        body: SwapRateUpsertRequest,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> SwapRateOut:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                try:
                    rate = Decimal(str(body.rate))
                    spread = (
                        Decimal(str(body.spread)) if body.spread is not None else None
                    )
                except (InvalidOperation, ValueError):
                    raise FederationError(
                        ErrorCode.FederationInvalidEnvelope,
                        "Invalid rate or spread value",
                    )
                row = await fed_value.publish_swap_rate(
                    session,
                    body.from_currency,
                    body.to_currency,
                    rate,
                    spread=spread,
                    enabled=body.enabled,
                )
                return _swap_rate_out(row)

    @router.get("/value/transfers", response_model=TransferListResponse)
    async def list_transfers_endpoint(
        request: Request,
        direction: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> TransferListResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                rows = await fed_value.list_transfers(
                    session, direction=direction, status=status, limit=limit
                )
                return TransferListResponse(transfers=[_transfer_out(t) for t in rows])

    @router.get("/value/reconcile", response_model=ReconcileResponse)
    async def reconcile_endpoint(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> ReconcileResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                rows = await fed_value.reconcile_reserves(session)
                return ReconcileResponse(rows=[ReconcileRow(**r) for r in rows])

    # ------------------------------------------------------------------
    # Phase 10 network messaging resource limits
    # ------------------------------------------------------------------

    @router.get("/messaging/settings", response_model=MessagingSettingsResponse)
    async def get_messaging_settings_endpoint(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> MessagingSettingsResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                settings = await fed_messaging.get_messaging_settings(session)
                return MessagingSettingsResponse(**settings)

    @router.put("/messaging/settings", response_model=MessagingSettingsResponse)
    async def update_messaging_settings_endpoint(
        body: MessagingSettingsUpdate,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> MessagingSettingsResponse:
        _key_map = {
            "rate_window_seconds": "msg_rate_window_seconds",
            "rate_max_per_window": "msg_rate_max_per_window",
            "coalesce_window_seconds": "msg_coalesce_window_seconds",
            "shed_trust_threshold": "msg_shed_trust_threshold",
            "shed_priority_max": "msg_shed_priority_max",
        }
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                for field, setting_key in _key_map.items():
                    value = getattr(body, field)
                    if value is not None:
                        await fed_messaging.set_messaging_setting(
                            session, setting_key, value
                        )
                settings = await fed_messaging.get_messaging_settings(session)
                return MessagingSettingsResponse(**settings)

    # ------------------------------------------------------------------
    # Phase 11 federated-search resource limits
    # ------------------------------------------------------------------

    @router.get("/search/settings", response_model=SearchSettingsResponse)
    async def get_search_settings_endpoint(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> SearchSettingsResponse:
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                settings = await fed_search.get_search_settings(session)
                return SearchSettingsResponse(**settings)

    @router.put("/search/settings", response_model=SearchSettingsResponse)
    async def update_search_settings_endpoint(
        body: SearchSettingsUpdate,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> SearchSettingsResponse:
        _key_map = {
            "fanout_timeout_seconds": "search_fanout_timeout_seconds",
            "max_results_per_peer": "search_max_results_per_peer",
            "max_cached_results": "search_max_cached_results",
            "rate_max_per_window": "search_rate_max_per_window",
            "rate_window_seconds": "search_rate_window_seconds",
            "min_trust": "search_min_trust",
        }
        async with map_txwtf_errors(code_map=_FED_CODE_MAP):
            async with _session(token_payload) as session:
                for field, setting_key in _key_map.items():
                    value = getattr(body, field)
                    if value is not None:
                        await fed_search.set_search_setting(session, setting_key, value)
                settings = await fed_search.get_search_settings(session)
                return SearchSettingsResponse(**settings)

    return router
