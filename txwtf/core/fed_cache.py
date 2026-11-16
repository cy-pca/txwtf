"""Federation lazy caching (docs/roadmap/FEDERATION.md, Phase 7).

A domain is authoritative only for the objects it *originated*. Everything it
learns about remote actors, posts, threads, media, and currencies is held as a
**read-model cache** keyed by globally-unique Object-ID in
:class:`~txwtf.core.model.FederatedObject`. This module implements the caching
policy on top of that index:

- **Pull-on-access** — :func:`pull_object` returns a fresh cached copy when one
  exists, otherwise it fetches the object from its origin peer (signed GET to
  ``/federation/object/<id>``), verifies the signature, and refreshes the cache.
- **TTL + trust-driven retention** — a cached remote object's lifetime scales
  with the origin peer's effective trust, so content from trusted peers is kept
  longer (:func:`cache_ttl_seconds`, :func:`apply_cache_metadata`).
- **Serve-stale on origin outage** — if a refresh is impossible (origin
  unreachable / untrusted) but a copy exists within the stale grace window, the
  stale copy is returned with ``is_stale=True`` so consumers can flag it.
- **Update / Delete invalidation** — :func:`invalidate_for_activity` applies an
  origin's ``Update`` (refresh body + reset TTL) or ``Delete`` (tombstone)
  activity to the cached target, enforcing that only an object's origin may
  mutate it.
- **Eviction** — :func:`evict_expired` drops long-expired, cold remote rows to
  bound the cache footprint (local/authoritative rows are never evicted).

The fetch transport is injectable so tests can drive pull-on-access in-process
without real HTTP.
"""

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core import federation as fed
from txwtf.core import propagation as prop
from txwtf.core import trust
from txwtf.core.codes import ErrorCode
from txwtf.core.defaults import (
    FEDERATION_CACHE_EVICT_AFTER_SECONDS,
    FEDERATION_CACHE_STALE_GRACE_SECONDS,
    FEDERATION_CACHE_TTL_SECONDS,
    FEDERATION_CACHE_TTL_TRUST_BONUS,
)
from txwtf.core.errors import FederationError
from txwtf.core.model import (
    FederatedObject,
    FederatedPeer,
    FederatedPeerStatus,
)

CACHE_TTL_SECONDS = int(FEDERATION_CACHE_TTL_SECONDS)
CACHE_TTL_TRUST_BONUS = Decimal(str(FEDERATION_CACHE_TTL_TRUST_BONUS))
CACHE_STALE_GRACE_SECONDS = int(FEDERATION_CACHE_STALE_GRACE_SECONDS)
CACHE_EVICT_AFTER_SECONDS = int(FEDERATION_CACHE_EVICT_AFTER_SECONDS)

UPDATE_ACTIVITIES = ("Update", "Delete")

# A fetch callable lets tests inject an in-process transport. Signature:
# ``async (peer, object_id) -> envelope_dict`` (raises / returns None on failure).
FetchFn = Callable[[FederatedPeer, str], Awaitable[Optional[Dict[str, Any]]]]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize a possibly-naive DB datetime to UTC-aware for comparison."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def origin_from_object_id(object_id: str) -> Optional[str]:
    """Extract the origin domain from an ``<origin>/<type>/<uuid>`` Object-ID."""
    if not object_id or "/" not in object_id:
        return None
    return object_id.split("/", 1)[0].strip().lower() or None


# ---------------------------------------------------------------------------
# TTL / retention policy
# ---------------------------------------------------------------------------


def cache_ttl_seconds(effective_trust: Decimal) -> int:
    """Cache lifetime (seconds) for a remote object from a peer of this trust.

    ``base * (1 + clamp(trust) * bonus)`` so a fully-trusted peer's content is
    retained ``(1 + bonus)x`` longer than a barely-trusted one's.
    """
    t = trust.clamp_unit(Decimal(effective_trust))
    factor = Decimal("1") + (t * CACHE_TTL_TRUST_BONUS)
    return int(Decimal(CACHE_TTL_SECONDS) * factor)


def cache_expiry(effective_trust: Decimal, now: Optional[datetime] = None) -> datetime:
    """Absolute expiry instant for a freshly-cached remote object."""
    now = now or _now()
    return now + timedelta(seconds=cache_ttl_seconds(effective_trust))


def is_expired(obj: FederatedObject, now: Optional[datetime] = None) -> bool:
    """``True`` when a remote cache entry has passed its TTL."""
    if obj.is_local or obj.cache_expires_at is None:
        return False
    now = now or _now()
    return now >= _aware(obj.cache_expires_at)


def is_fresh(obj: FederatedObject, now: Optional[datetime] = None) -> bool:
    """``True`` when a cache entry can be served without a refresh."""
    if obj.is_deleted:
        return False
    if obj.is_local:
        return True
    return not is_expired(obj, now)


def within_stale_grace(obj: FederatedObject, now: Optional[datetime] = None) -> bool:
    """``True`` when an expired entry is still inside the serve-stale window."""
    if obj.is_local or obj.cache_expires_at is None:
        return True
    now = now or _now()
    grace_until = _aware(obj.cache_expires_at) + timedelta(
        seconds=CACHE_STALE_GRACE_SECONDS
    )
    return now < grace_until


def apply_cache_metadata(
    obj: FederatedObject,
    effective_trust: Decimal,
    now: Optional[datetime] = None,
) -> FederatedObject:
    """Stamp TTL on a remote object and clear any stale marker (local: no-op)."""
    if obj.is_local:
        return obj
    obj.cache_expires_at = cache_expiry(effective_trust, now=now)
    obj.is_stale = False
    return obj


async def mark_accessed(
    session: AsyncSession,
    obj: FederatedObject,
    *,
    now: Optional[datetime] = None,
    stale: bool = False,
    do_commit: bool = True,
) -> FederatedObject:
    """Record a read for retention; optionally flag the read as stale."""
    now = now or _now()
    obj.last_accessed_at = now
    obj.access_count = (obj.access_count or 0) + 1
    if stale:
        obj.is_stale = True
    session.add(obj)
    if do_commit:
        await session.commit()
        await session.refresh(obj)
    return obj


# ---------------------------------------------------------------------------
# Pull-on-access
# ---------------------------------------------------------------------------


async def _signed_fetch_object(
    session: AsyncSession, peer: FederatedPeer, object_id: str
) -> Optional[Dict[str, Any]]:
    """Default transport: signed GET of ``/federation/object/<id>`` from a peer."""
    local_domain = await fed.get_local_domain(session)
    private_key, public_pem = await fed.get_or_create_signing_key(session)
    key_id = fed.build_key_id(local_domain, public_pem)
    path = f"/federation/object/{object_id}"
    headers = fed.sign_request("GET", path, private_key, key_id)
    url = peer.federation_base_url.rstrip("/") + f"/object/{object_id}"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(url, headers=headers)
        resp.raise_for_status()
        return resp.json()


def _peer_can_serve(peer: Optional[FederatedPeer]) -> bool:
    return bool(
        peer is not None
        and peer.status == FederatedPeerStatus.ACTIVE
        and peer.public_key
        and peer.federation_base_url
        and trust.passes_trust_gate(peer.effective_trust)
    )


async def pull_object(
    session: AsyncSession,
    object_id: str,
    *,
    fetch: Optional[FetchFn] = None,
    now: Optional[datetime] = None,
    do_commit: bool = True,
) -> FederatedObject:
    """Return ``object_id`` from cache, pulling from its origin when needed.

    Behavior:

    - Local (authoritative) objects are returned as-is.
    - A fresh cached remote copy is returned directly (access recorded).
    - An expired/missing remote object is fetched from its origin peer, the
      signature is verified, and the cache is refreshed.
    - If the origin is unreachable/untrusted but a copy exists within the stale
      grace window, the stale copy is returned with ``is_stale=True``.

    Raises :class:`FederationError` (``FederationObjectUnavailable``) when no
    copy exists and the origin cannot be reached.
    """
    now = now or _now()
    obj = await prop.get_object(session, object_id)

    if obj is not None and obj.is_local:
        return await mark_accessed(session, obj, now=now, do_commit=do_commit)
    if obj is not None and obj.is_deleted:
        # Tombstoned by an origin Delete — never resurrect.
        return obj
    if obj is not None and is_fresh(obj, now):
        return await mark_accessed(session, obj, now=now, do_commit=do_commit)

    origin = obj.origin_domain if obj is not None else origin_from_object_id(object_id)
    peer = await fed.get_peer(session, origin) if origin else None

    if _peer_can_serve(peer):
        if fetch is None:

            async def fetch(p: FederatedPeer, oid: str):  # type: ignore[misc]
                return await _signed_fetch_object(session, p, oid)

        envelope: Optional[Dict[str, Any]] = None
        try:
            envelope = await fetch(peer, object_id)
        except Exception:  # noqa: BLE001 — any transport error => serve stale
            envelope = None

        if envelope is not None and fed.verify_envelope(envelope, peer.public_key):
            obj = await _store_or_refresh(
                session, obj, envelope, peer.effective_trust, now=now
            )
            obj.last_accessed_at = now
            obj.access_count = (obj.access_count or 0) + 1
            obj.is_stale = False
            session.add(obj)
            if do_commit:
                await session.commit()
                await session.refresh(obj)
            return obj

    # Refresh impossible — serve stale within grace, else surface what we have.
    if obj is not None:
        return await mark_accessed(
            session, obj, now=now, stale=True, do_commit=do_commit
        )

    raise FederationError(
        ErrorCode.FederationObjectUnavailable,
        f"Object unavailable and origin unreachable: {object_id}",
    )


async def _store_or_refresh(
    session: AsyncSession,
    obj: Optional[FederatedObject],
    envelope: Dict[str, Any],
    effective_trust: Decimal,
    *,
    now: Optional[datetime] = None,
) -> FederatedObject:
    """Insert a new cache row from ``envelope`` or refresh an existing one."""
    if obj is None:
        obj = await prop.store_object(
            session, envelope, is_local=False, do_commit=False
        )
    else:
        payload = envelope.get("payload")
        obj.payload = json.dumps(payload) if payload is not None else None
        obj.digest = envelope.get("digest", obj.digest)
        obj.envelope = json.dumps(envelope)
        obj.is_deleted = False
    apply_cache_metadata(obj, effective_trust, now=now)
    return obj


# ---------------------------------------------------------------------------
# Update / Delete invalidation
# ---------------------------------------------------------------------------


def activity_target(envelope: Dict[str, Any]) -> Optional[str]:
    """Resolve the target Object-ID an ``Update``/``Delete`` activity refers to.

    Convention: the target is the envelope ``ref`` (or ``payload.target`` as a
    fallback) — the Object-ID of the original object being mutated.
    """
    target = envelope.get("ref")
    if target:
        return target
    payload = envelope.get("payload")
    if isinstance(payload, dict):
        t = payload.get("target")
        if isinstance(t, str) and t:
            return t
    return None


async def invalidate_for_activity(
    session: AsyncSession,
    envelope: Dict[str, Any],
    *,
    verified_signer_domain: Optional[str] = None,
    effective_trust: Optional[Decimal] = None,
    now: Optional[datetime] = None,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Apply an ``Update``/``Delete`` activity to the cached target object.

    Enforces the authority rule that **only an object's origin domain may
    mutate it**. ``verified_signer_domain`` is the domain of the peer whose key
    actually signed this activity (from the signature-verification path); the
    authority check compares the target's origin against that authenticated
    identity, **not** the envelope's self-asserted ``origin`` field — otherwise
    an attacker just sets ``origin`` to the target's origin to bypass the guard.
    A mismatch raises ``FederationAuthorityViolation``. Returns a result dict
    with a ``status`` describing the outcome.
    """
    activity = envelope.get("activity") or ""
    if activity not in UPDATE_ACTIVITIES:
        return {"status": "ignored", "activity": activity}

    target_id = activity_target(envelope)
    if not target_id:
        return {"status": "no_target", "activity": activity}

    target = await prop.get_object(session, target_id)
    if target is None:
        # We never cached the object; nothing to invalidate.
        return {"status": "unknown_target", "target": target_id}

    # Trust the authenticated signer over the self-asserted envelope origin. Fall
    # back to the envelope origin only when no signer was supplied (internal
    # call); the inbound pipeline always passes the verified peer.
    mutator = (
        (
            verified_signer_domain
            if verified_signer_domain
            else (envelope.get("origin") or "")
        )
        .strip()
        .lower()
    )
    if (target.origin_domain or "").strip().lower() != mutator:
        raise FederationError(
            ErrorCode.FederationAuthorityViolation,
            f"{mutator or '<unknown>'} may not mutate object owned by "
            f"{target.origin_domain}",
        )

    if activity == "Delete":
        target.is_deleted = True
        target.is_stale = False
        target.payload = None  # tombstone: drop the cached body
        session.add(target)
        result = {"status": "deleted", "target": target_id}
    else:  # Update
        payload = envelope.get("payload")
        target.payload = json.dumps(payload) if payload is not None else target.payload
        target.digest = envelope.get("digest", target.digest)
        target.envelope = json.dumps(envelope)
        target.is_deleted = False
        if effective_trust is not None:
            apply_cache_metadata(target, effective_trust, now=now)
        else:
            target.is_stale = False
        session.add(target)
        result = {"status": "updated", "target": target_id}

    if do_commit:
        await session.commit()
    return result


# ---------------------------------------------------------------------------
# Eviction
# ---------------------------------------------------------------------------


async def evict_expired(
    session: AsyncSession,
    *,
    now: Optional[datetime] = None,
    do_commit: bool = True,
) -> int:
    """Drop cold remote cache rows expired beyond the eviction horizon.

    A remote row is evicted when it has been expired for longer than
    ``FEDERATION_CACHE_EVICT_AFTER_SECONDS`` (measured from its TTL expiry).
    Local/authoritative rows are never evicted. Returns the number removed.
    """
    now = now or _now()
    horizon = now - timedelta(seconds=CACHE_EVICT_AFTER_SECONDS)
    rows: List[FederatedObject] = list(
        (
            await session.exec(
                select(FederatedObject).where(
                    FederatedObject.is_local == False
                )  # noqa: E712
            )
        ).all()
    )
    evicted = 0
    for obj in rows:
        expires = _aware(obj.cache_expires_at)
        if expires is None:
            continue
        if expires < horizon:
            await session.delete(obj)
            evicted += 1
    if evicted and do_commit:
        await session.commit()
    return evicted
