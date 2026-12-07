"""Federation server-to-server propagation engine (FEDERATION.md, Phase 6).

This module implements the Usenet-style flood-fill propagation layer that moves
signed activities between peer domains, with the loop/flood controls the plan
calls for:

- **Globally-unique Object-IDs + content digest** back a persistent
  :class:`~txwtf.core.model.FederatedObject` **seen-set**: if we have already
  accepted an ``object_id`` we never store, apply, or relay it again.
- **``Path:`` header loop breaking** — every relay appends its domain; we skip
  any peer already in ``path`` and drop anything that has looped back to us.
- **TTL / hop limits** — ``ttl`` decrements per relay and stops at 0, bounding
  how far any event ripples.
- **Per-peer subscription filters** — a peer only receives categories it has
  subscribed to (no open relay by default).
- **Fan-out caps & trust gating** — relay only to active, sufficiently-trusted
  peers, up to a configured fan-out cap.
- **Idempotent apply** — processing is keyed by Object-ID, so duplicate
  deliveries are harmless.

The inbound pipeline is ``verify → dedup → trust gate → idempotent apply →
(lazily cache) → conditional relay`` and the outbound side builds, signs, and
delivers envelopes to subscribed peers.
"""

import json
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import logging

import httpx
from sqlalchemy import or_
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core import federation as fed
from txwtf.core import trust
from txwtf.core.codes import ErrorCode
from txwtf.core.defaults import (
    FEDERATION_ANTI_ENTROPY_LIMIT,
    FEDERATION_DEFAULT_TTL,
    FEDERATION_MAX_FANOUT,
    FEDERATION_MAX_PAYLOAD_BYTES,
    FEDERATION_MAX_TTL,
)
from txwtf.core.errors import FederationError
from txwtf.core.model import (
    FederatedObject,
    FederatedPeer,
    FederatedPeerStatus,
    FederatedSubscription,
    FederationPeeringPolicy,
)

DEFAULT_TTL = int(FEDERATION_DEFAULT_TTL)
MAX_TTL = int(FEDERATION_MAX_TTL)

logger = logging.getLogger(__name__)
MAX_PAYLOAD_BYTES = int(FEDERATION_MAX_PAYLOAD_BYTES)
MAX_FANOUT = int(FEDERATION_MAX_FANOUT)
ANTI_ENTROPY_LIMIT = int(FEDERATION_ANTI_ENTROPY_LIMIT)

REQUIRED_ENVELOPE_FIELDS = ("object_id", "origin", "activity", "type", "path", "ttl")

# A delivery callable lets tests inject an in-process transport instead of real
# HTTP. Signature: ``async (target_url, envelope, peer) -> dict``.
DeliverFn = Callable[[str, Dict[str, Any], FederatedPeer], Awaitable[Dict[str, Any]]]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# ---------------------------------------------------------------------------
# Envelope structure, routing headers, and loop/TTL controls
# ---------------------------------------------------------------------------


def clamp_ttl(ttl: int) -> int:
    """Clamp a TTL into ``[0, MAX_TTL]`` to bound worst-case fan-out."""
    try:
        ttl = int(ttl)
    except (TypeError, ValueError):
        return 0
    return max(0, min(ttl, MAX_TTL))


def validate_envelope_structure(envelope: Any) -> None:
    """Raise :class:`FederationError` if ``envelope`` is malformed or too large.

    Enforces required routing fields, a non-negative integer TTL, the payload
    size limit, and (when both are present) that the ``digest`` matches the
    payload so a relay cannot silently swap content under a valid envelope hash.
    """
    if not isinstance(envelope, dict):
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope, "Envelope must be an object"
        )
    for field in REQUIRED_ENVELOPE_FIELDS:
        if field not in envelope:
            raise FederationError(
                ErrorCode.FederationInvalidEnvelope,
                f"Envelope missing required field: {field}",
            )
    if not isinstance(envelope.get("path"), list):
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope, "Envelope path must be a list"
        )
    ttl = envelope.get("ttl")
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 0:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope,
            "Envelope ttl must be a non-negative integer",
        )
    payload = envelope.get("payload")
    if payload is not None:
        size = len(json.dumps(payload, default=str).encode("utf-8"))
        if size > MAX_PAYLOAD_BYTES:
            raise FederationError(
                ErrorCode.FederationResourceLimitExceeded,
                f"Envelope payload too large: {size} > {MAX_PAYLOAD_BYTES}",
            )
        digest = envelope.get("digest")
        if digest is not None and fed.content_digest(payload) != digest:
            raise FederationError(
                ErrorCode.FederationInvalidEnvelope,
                "Envelope digest does not match payload",
            )


def in_path(envelope: Dict[str, Any], domain: str) -> bool:
    """Return ``True`` if ``domain`` already appears in the envelope ``path``."""
    target = (domain or "").lower()
    return any((d or "").lower() == target for d in envelope.get("path", []))


def is_expired(envelope: Dict[str, Any]) -> bool:
    """Return ``True`` when the envelope has no relay hops left (``ttl <= 0``)."""
    return clamp_ttl(envelope.get("ttl", 0)) <= 0


def advance_envelope(envelope: Dict[str, Any], local_domain: str) -> Dict[str, Any]:
    """Return a copy advanced for relay: append self to ``path``, ``hops+1``,
    ``ttl-1``, and strip the inbound signature (the relayer re-signs)."""
    nxt = dict(envelope)
    path = list(envelope.get("path", []))
    if not in_path(envelope, local_domain):
        path.append(local_domain)
    nxt["path"] = path
    nxt["hops"] = int(envelope.get("hops", 0)) + 1
    nxt["ttl"] = max(0, clamp_ttl(envelope.get("ttl", 0)) - 1)
    nxt.pop("signature", None)
    return nxt


# ---------------------------------------------------------------------------
# Seen-set / object store (dedup + lazy cache index)
# ---------------------------------------------------------------------------


# What a peer may read through the pull endpoints (``/federation/anti-entropy``,
# ``/federation/object`` and ``/federation/thread``): public posts, replies and
# reactions, including their ``Update``/``Delete`` activities. Everything else
# in the object store (E2EE DM envelopes, targeted objects, any other type a
# peer delivered) stays with the peers it was addressed to.
PULL_OBJECT_TYPES = ("post", "reply", "reaction")
PUBLIC_AUDIENCE_JSON = json.dumps(["public"])


def _pull_servable_clauses(obj_types: Optional[List[str]] = None) -> list:
    types = [t for t in (obj_types or PULL_OBJECT_TYPES) if t in PULL_OBJECT_TYPES]
    return [
        FederatedObject.obj_type.in_(types),
        or_(
            FederatedObject.audience.is_(None),
            FederatedObject.audience == PUBLIC_AUDIENCE_JSON,
        ),
        FederatedObject.is_deleted == False,  # noqa: E712
        FederatedObject.envelope.is_not(None),
    ]


def is_pull_servable(obj: Optional[FederatedObject]) -> bool:
    """Whether ``obj`` may be served to a peer that pulls it."""
    return bool(
        obj is not None
        and obj.obj_type in PULL_OBJECT_TYPES
        and obj.audience in (None, PUBLIC_AUDIENCE_JSON)
        and not obj.is_deleted
        and obj.envelope
    )


async def get_object(
    session: AsyncSession, object_id: str
) -> Optional[FederatedObject]:
    return (
        await session.exec(
            select(FederatedObject).where(FederatedObject.object_id == object_id)
        )
    ).first()


async def seen_object(session: AsyncSession, object_id: str) -> bool:
    """First line of dedup: have we already accepted this Object-ID?"""
    return (await get_object(session, object_id)) is not None


async def store_object(
    session: AsyncSession,
    envelope: Dict[str, Any],
    *,
    is_local: bool = False,
    do_commit: bool = True,
) -> FederatedObject:
    """Idempotently persist an object from its envelope (dedup by Object-ID)."""
    object_id = envelope["object_id"]
    existing = await get_object(session, object_id)
    if existing is not None:
        return existing
    audience = envelope.get("audience")
    payload = envelope.get("payload")
    obj = FederatedObject(
        object_id=object_id,
        origin_domain=(envelope.get("origin") or "").lower(),
        obj_type=envelope.get("type", ""),
        activity=envelope.get("activity", ""),
        actor=envelope.get("actor"),
        ref=envelope.get("ref"),
        digest=envelope.get("digest"),
        audience=json.dumps(audience) if audience is not None else None,
        payload=json.dumps(payload) if payload is not None else None,
        envelope=json.dumps(envelope),
        is_local=is_local,
        hops=int(envelope.get("hops", 0)),
        origin_created_at=_parse_dt(envelope.get("created_at")),
    )
    session.add(obj)
    if do_commit:
        await session.commit()
        await session.refresh(obj)
    return obj


async def list_objects_since(
    session: AsyncSession,
    since: Optional[datetime] = None,
    *,
    limit: int = ANTI_ENTROPY_LIMIT,
    obj_types: Optional[List[str]] = None,
) -> List[FederatedObject]:
    """List recently-received objects for anti-entropy gossip catch-up,
    optionally only those of ``obj_types``. Lists only what
    :func:`is_pull_servable` allows."""
    limit = max(1, min(int(limit), ANTI_ENTROPY_LIMIT))
    stmt = select(FederatedObject).where(*_pull_servable_clauses(obj_types))
    if since is not None:
        stmt = stmt.where(FederatedObject.received_at > since)
    stmt = stmt.order_by(FederatedObject.received_at).limit(limit)
    return list((await session.exec(stmt)).all())


async def list_thread_replies(
    session: AsyncSession, root_object_id: str, *, limit: int = ANTI_ENTROPY_LIMIT
) -> List[FederatedObject]:
    """List objects that reference ``root_object_id`` as their parent (``ref``),
    only those :func:`is_pull_servable` allows."""
    limit = max(1, min(int(limit), ANTI_ENTROPY_LIMIT))
    stmt = (
        select(FederatedObject)
        .where(FederatedObject.ref == root_object_id, *_pull_servable_clauses())
        .order_by(FederatedObject.received_at)
        .limit(limit)
    )
    return list((await session.exec(stmt)).all())


# ---------------------------------------------------------------------------
# Per-peer subscriptions (what a peer wants pushed to it)
# ---------------------------------------------------------------------------


def _category_set(categories: Optional[str]) -> Optional[set]:
    if not categories:
        return None  # None means "accept all categories"
    cats = {c.strip().lower() for c in categories.split(",") if c.strip()}
    return cats or None


def subscription_accepts(categories: Optional[str], obj_type: str) -> bool:
    """Return ``True`` if a subscription with ``categories`` wants ``obj_type``."""
    cats = _category_set(categories)
    if cats is None:
        return True
    return (obj_type or "").lower() in cats


async def get_subscription(
    session: AsyncSession, peer_domain: str
) -> Optional[FederatedSubscription]:
    return (
        await session.exec(
            select(FederatedSubscription).where(
                FederatedSubscription.peer_domain == peer_domain.lower()
            )
        )
    ).first()


async def upsert_subscription(
    session: AsyncSession,
    peer_domain: str,
    categories: Optional[str],
    *,
    active: bool = True,
    do_commit: bool = True,
) -> FederatedSubscription:
    """Create or refresh a peer's feed subscription."""
    peer_domain = peer_domain.strip().lower()
    sub = await get_subscription(session, peer_domain)
    if sub is None:
        sub = FederatedSubscription(
            peer_domain=peer_domain, categories=categories, active=active
        )
        session.add(sub)
    else:
        sub.categories = categories
        sub.active = active
        sub.modified_time = _now()
        session.add(sub)
    if do_commit:
        await session.commit()
        await session.refresh(sub)
    return sub


# ---------------------------------------------------------------------------
# Relay target selection (loop/trust/subscription/fan-out gated)
# ---------------------------------------------------------------------------


async def select_relay_targets(
    session: AsyncSession, envelope: Dict[str, Any], local_domain: str
) -> List[FederatedPeer]:
    """Choose peers to relay ``envelope`` to.

    A peer qualifies only if it is active, push-enabled, not already in the
    envelope ``path`` (loop breaking), has a verifiable key + base URL, passes
    the trust gate, and has an **active subscription** that accepts the object's
    category. The result is capped at the configured fan-out.
    """
    if int(envelope.get("ttl", 0)) <= 0:
        return []
    obj_type = envelope.get("type", "")
    peers = await fed.list_peers(session, status=FederatedPeerStatus.ACTIVE)
    targets: List[FederatedPeer] = []
    for peer in peers:
        if peer.peering_policy in (
            FederationPeeringPolicy.PULL_ONLY,
            FederationPeeringPolicy.SUSPENDED,
        ):
            continue
        if in_path(envelope, peer.domain):
            continue
        if not peer.public_key or not peer.federation_base_url:
            continue
        if not trust.passes_trust_gate(peer.effective_trust):
            continue
        sub = await get_subscription(session, peer.domain)
        if sub is None or not sub.active:
            continue
        if not subscription_accepts(sub.categories, obj_type):
            continue
        targets.append(peer)
        if len(targets) >= MAX_FANOUT:
            break
    return targets


# ---------------------------------------------------------------------------
# Inbound pipeline: verify → dedup → trust gate → apply → conditional relay
# ---------------------------------------------------------------------------


async def process_inbound(
    session: AsyncSession,
    envelope: Dict[str, Any],
    *,
    local_domain: str,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Run the full inbound pipeline (:func:`_process_inbound`) and count it.

    Each envelope is one ``federation.activities{direction=in}`` event in the
    traffic series, with its ``status`` (``accepted``, ``duplicate``,
    ``loop``) or ``refused`` as the result and the signing peer's domain.
    """
    peer_domain = None
    try:
        sig = envelope.get("signature") if isinstance(envelope, dict) else None
        if isinstance(sig, dict) and "key_id" in sig:
            peer_domain = fed.signer_domain_from_key_id(sig["key_id"])
    except Exception:
        peer_domain = None
    from txwtf.core.traffic import observe_federation

    try:
        result = await _process_inbound(
            session, envelope, local_domain=local_domain, do_commit=do_commit
        )
    except Exception:
        observe_federation("in", "refused", peer_domain)
        raise
    observe_federation("in", str(result.get("status") or "accepted"), peer_domain)
    return result


async def _process_inbound(
    session: AsyncSession,
    envelope: Dict[str, Any],
    *,
    local_domain: str,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Run the full inbound pipeline for a received envelope.

    Returns a result dict with a ``status`` of ``accepted``/``duplicate``/
    ``loop`` and, for accepted activities, the ``relay_targets`` (peer domains)
    and a ``relay_envelope`` ready to be re-signed and delivered. Raises
    :class:`FederationError` for unknown/blocked/untrusted peers or bad
    signatures (the caller maps these to HTTP status codes).
    """
    validate_envelope_structure(envelope)

    sig = envelope.get("signature")
    if not isinstance(sig, dict) or "key_id" not in sig:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope, "Envelope is not signed"
        )
    signer = fed.signer_domain_from_key_id(sig["key_id"])
    peer = await fed.get_peer(session, signer)
    if peer is None:
        raise FederationError(
            ErrorCode.FederationPeerNotFound, f"Unknown peer: {signer}"
        )
    if peer.status == FederatedPeerStatus.BLOCKED:
        raise FederationError(
            ErrorCode.FederationPeerBlocked, f"Peer is blocked: {signer}"
        )
    if (
        peer.status != FederatedPeerStatus.ACTIVE
        or peer.peering_policy == FederationPeeringPolicy.SUSPENDED
    ):
        raise FederationError(
            ErrorCode.FederationPeerSuspended, f"Peer not active: {signer}"
        )
    if not peer.public_key:
        raise FederationError(
            ErrorCode.FederationKeyNotFound, f"Peer has no signing key: {signer}"
        )

    # Signature verification — a failure is an integrity event that demotes trust.
    if not fed.verify_envelope(envelope, peer.public_key):
        await trust.record_signature_failure(session, peer, do_commit=do_commit)
        raise FederationError(
            ErrorCode.FederationInvalidSignature,
            f"Invalid envelope signature from {signer}",
        )

    # Trust gate.
    if not trust.passes_trust_gate(peer.effective_trust):
        raise FederationError(
            ErrorCode.FederationUntrustedPeer,
            f"Peer below trust floor: {signer}",
        )

    # Origin authority: a trusted peer may *relay* another domain's object, but
    # it may not forge a **direct** attribution to a domain it is not, nor mint
    # an object whose Object-ID / actor disagree with its claimed origin. Bind
    # the self-asserted origin to the peer that actually signed this delivery so
    # spoofed attributions (and the local notifications they would trigger) are
    # rejected before anything is stored or notified.
    await fed.check_origin_authority(
        session, envelope, verified_peer_domain=peer.domain
    )
    actor_domain = fed.address_domain(envelope.get("actor"))
    if actor_domain is not None and actor_domain != (
        (envelope.get("origin") or "").strip().lower()
    ):
        raise FederationError(
            ErrorCode.FederationAuthorityViolation,
            f"Actor {envelope.get('actor')} is not from origin "
            f"{envelope.get('origin')}",
        )

    object_id = envelope["object_id"]

    # Loop control: if we are already in the path, this looped back to us.
    if in_path(envelope, local_domain):
        return {"status": "loop", "object_id": object_id, "relay_targets": []}

    # Dedup: already accepted this object.
    if await seen_object(session, object_id):
        peer.last_seen_at = _now()
        session.add(peer)
        if do_commit:
            await session.commit()
        return {"status": "duplicate", "object_id": object_id, "relay_targets": []}

    # Idempotent apply + lazy cache index.
    from txwtf.core import fed_cache

    stored = await store_object(session, envelope, is_local=False, do_commit=False)
    # Stamp a trust-scaled cache TTL on the freshly-cached remote object.
    fed_cache.apply_cache_metadata(stored, peer.effective_trust)
    # The federated timeline orders by origin_created_at; a date in the future
    # would pin a post to the top.
    now = _now()
    if stored.origin_created_at is not None and (
        _aware(stored.origin_created_at) > now
    ):
        stored.origin_created_at = now
    session.add(stored)
    # A pull can deliver an origin's Delete before the Create it names.
    from txwtf.core import fed_feed

    await fed_feed.apply_earlier_delete(session, stored)
    peer.last_seen_at = _now()
    session.add(peer)

    # Phase 7: an Update/Delete from an object's origin invalidates/refreshes
    # the cached target.
    if envelope.get("activity") in fed_cache.UPDATE_ACTIVITIES:
        await fed_cache.invalidate_for_activity(
            session,
            envelope,
            verified_signer_domain=peer.domain,
            effective_trust=peer.effective_trust,
            do_commit=False,
        )

    # Phase 10: raise local notifications for activities targeting local users,
    # applying coalescing / rate limiting / shedding. Notification failures must
    # not void an otherwise-accepted activity, so this is best-effort.
    messaging: Dict[str, Any] = {}
    try:
        from txwtf.core import fed_messaging

        messaging = await fed_messaging.process_network_message(
            session,
            envelope,
            peer,
            local_domain=local_domain,
            do_commit=False,
        )
    except Exception:  # pragma: no cover - defensive
        logger.exception("Federated notification raise failed for %s", object_id)

    # Conditional relay: build the relay source (clamped TTL) and pick targets.
    relay_src = dict(envelope)
    relay_src["ttl"] = clamp_ttl(envelope.get("ttl", 0))
    targets = await select_relay_targets(session, relay_src, local_domain)

    if do_commit:
        await session.commit()

    return {
        "status": "accepted",
        "object_id": object_id,
        "relay_targets": [p.domain for p in targets],
        "relay_envelope": relay_src if targets else None,
        "messaging": messaging,
    }


# ---------------------------------------------------------------------------
# Outbound: build / sign / deliver / propagate
# ---------------------------------------------------------------------------


async def build_local_object(
    session: AsyncSession,
    *,
    activity: str,
    obj_type: str,
    actor: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    audience: Optional[List[str]] = None,
    ref: Optional[str] = None,
    object_uuid: Optional[str] = None,
    ttl: Optional[int] = None,
    do_commit: bool = True,
) -> Tuple[Dict[str, Any], FederatedObject]:
    """Create, sign, and persist a locally-originated federatable object.

    Returns ``(signed_envelope, federated_object)``. The object is stored with
    ``is_local=True`` (this domain is authoritative for it).
    """
    local_domain = await fed.get_local_domain(session)
    object_id = fed.make_object_id(local_domain, obj_type, object_uuid)
    if ttl is None:
        ttl = DEFAULT_TTL
    envelope = fed.build_envelope(
        object_id=object_id,
        origin=local_domain,
        activity=activity,
        obj_type=obj_type,
        actor=actor,
        audience=audience,
        payload=payload,
        ref=ref,
        ttl=clamp_ttl(ttl),
    )
    private_key, public_pem = await fed.get_or_create_signing_key(
        session, do_commit=do_commit
    )
    key_id = fed.build_key_id(local_domain, public_pem)
    signed = fed.sign_envelope(envelope, private_key, key_id)
    obj = await store_object(session, signed, is_local=True, do_commit=do_commit)
    return signed, obj


async def resign_for_relay(
    session: AsyncSession, advanced_envelope: Dict[str, Any]
) -> Dict[str, Any]:
    """Re-sign a relay-advanced envelope with this domain's signing key."""
    local_domain = await fed.get_local_domain(session)
    private_key, public_pem = await fed.get_or_create_signing_key(session)
    key_id = fed.build_key_id(local_domain, public_pem)
    return fed.sign_envelope(advanced_envelope, private_key, key_id)


async def _http_deliver(
    target_url: str, envelope: Dict[str, Any], peer: FederatedPeer
) -> Dict[str, Any]:
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(target_url, json=envelope)
        return {
            "ok": resp.is_success,
            "status_code": resp.status_code,
            "target": target_url,
        }


async def deliver_envelope(
    peer: FederatedPeer,
    envelope: Dict[str, Any],
    *,
    deliver: Optional[DeliverFn] = None,
) -> Dict[str, Any]:
    """Deliver a signed envelope to a peer's inbox.

    ``deliver`` may be injected (e.g. an in-process ASGI transport in tests);
    by default an HTTPS POST is made to ``<federation_base_url>/inbox``.
    """
    if not peer.federation_base_url:
        return {"ok": False, "error": "peer has no federation_base_url"}
    target_url = peer.federation_base_url.rstrip("/") + "/inbox"
    fn = deliver or _http_deliver
    return await fn(target_url, envelope, peer)


async def propagate(
    session: AsyncSession,
    envelope: Dict[str, Any],
    *,
    deliver: Optional[DeliverFn] = None,
    do_commit: bool = True,
) -> List[Dict[str, Any]]:
    """Relay ``envelope`` to every qualifying subscribed peer.

    For each target the envelope is advanced (path/hops/ttl) and re-signed by
    this domain before delivery, so loop control and trust gating hold across
    the whole network. Delivery errors are captured per-peer and never abort
    the fan-out.
    """
    local_domain = await fed.get_local_domain(session)
    targets = await select_relay_targets(session, envelope, local_domain)
    results: List[Dict[str, Any]] = []
    for peer in targets:
        advanced = advance_envelope(envelope, local_domain)
        signed = await resign_for_relay(session, advanced)
        try:
            res = await deliver_envelope(peer, signed, deliver=deliver)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": str(exc)}
        res["peer"] = peer.domain
        results.append(res)

    if results:
        obj = await get_object(session, envelope["object_id"])
        if obj is not None:
            obj.last_relayed_at = _now()
            session.add(obj)
            if do_commit:
                await session.commit()
    return results
