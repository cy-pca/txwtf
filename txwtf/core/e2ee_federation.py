"""Cross-domain end-to-end-encrypted direct messages (Phase E4).

See docs/roadmap/E2EE.md. This module federates the E2EE DM primitives so an
encrypted conversation can span two tx.wtf domains without any domain in the
path being able to read a message:

- **Prekey discovery.** :func:`fetch_remote_prekey_bundle` resolves a remote
  ``user@domain`` address, signs an authenticated server-to-server GET, and
  fetches that user's X3DH prekey bundle from their home domain (consuming one
  one-time prekey there, exactly as a local bundle fetch does). The bundle is
  public key material only.
- **Encrypted-DM relay.** :func:`send_remote_encrypted_dm` builds and signs an
  opaque ``EncryptedDM`` envelope (ciphertext + the recipient's wrapped content
  key + ratchet header, all produced client-side under the pairwise Double
  Ratchet session) and POSTs it to the recipient's home domain over the same
  signed transport used for every other federated activity. The sending domain,
  any relay, and the receiving domain forward opaque bytes they cannot decrypt.
- **Inbound delivery.** :func:`receive_remote_encrypted_dm` verifies the target
  is a local user, stores the opaque payload as a
  :class:`~txwtf.core.model.FederatedEncryptedMessage`, and raises a local
  notification. :func:`list_remote_encrypted_dms` returns a user's federated
  encrypted DMs for the client to decrypt.

The server never holds a private key or a key that decrypts a message body; the
zero-knowledge guarantee of Phases E1–E3 is preserved across the domain
boundary.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

import httpx
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core import e2ee_keys, federation as fed
from txwtf.core.codes import ErrorCode
from txwtf.core.errors import E2EEError, FederationError
from txwtf.core.model import FederatedEncryptedMessage, NotificationType, User

logger = logging.getLogger(__name__)

# Federation activity verb + object type for a relayed encrypted DM.
E2EE_DM_ACTIVITY = "EncryptedDM"
E2EE_DM_OBJ_TYPE = "encrypted-dm"

# Bound the opaque payload a peer may relay (matches the local E2 cap).
MAX_CIPHERTEXT_LEN = 262144  # 256 KiB of base64/framing

# Injectable transports (in-process routing in tests).
# Prekey fetch: fetch(url, headers) -> dict (the bundle JSON).
FetchFn = Callable[[str, Dict[str, str]], Any]
# DM relay: deliver(url, envelope, headers) -> {"ok", "status_code", "body"}.
DeliverFn = Callable[[str, Dict[str, Any], Dict[str, str]], Any]

# Optional module-level transport used when an intermediate ("transit") domain
# forwards an opaque encrypted DM to the next hop from inside its inbound
# request handler (where no per-call ``deliver`` can be threaded through). Tests
# set this to route over the in-process ASGI mesh; production leaves it ``None``
# and a real signed HTTPS POST is made.
_relay_transport: Optional[DeliverFn] = None


def set_relay_transport(fn: Optional[DeliverFn]) -> None:
    """Install (or clear) the transit relay transport used for onward hops."""
    global _relay_transport
    _relay_transport = fn


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _norm_domain(domain: str) -> str:
    return (domain or "").strip().lower()


def split_actor(actor: str) -> Tuple[str, str]:
    """Split ``@user@domain`` (or ``user@domain``) into ``(user, domain)``."""
    a = (actor or "").lstrip("@")
    if "@" not in a:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope,
            f"Address must be user@domain, got: {actor!r}",
        )
    user, domain = a.rsplit("@", 1)
    if not user:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope,
            f"Address must be user@domain, got: {actor!r}",
        )
    return user, _norm_domain(domain)


async def _require_federation(session: AsyncSession) -> str:
    """Ensure federation is on and return the local domain."""
    if not await fed.is_federation_enabled(session):
        raise E2EEError(
            ErrorCode.E2EEFederationDisabled,
            "Federation is disabled on this domain.",
        )
    local_domain = await fed.get_local_domain(session)
    if not local_domain:
        raise E2EEError(
            ErrorCode.E2EEFederationDisabled,
            "Local domain is not configured.",
        )
    return local_domain


async def _peer_or_raise(session: AsyncSession, domain: str):
    from txwtf.core.model import FederatedPeerStatus

    peer = await fed.get_peer(session, domain)
    if peer is None:
        raise FederationError(
            ErrorCode.FederationPeerNotFound, f"Unknown peer: {domain}"
        )
    if peer.status == FederatedPeerStatus.BLOCKED:
        raise FederationError(
            ErrorCode.FederationPeerBlocked, f"Peer is blocked: {domain}"
        )
    if peer.status != FederatedPeerStatus.ACTIVE:
        raise FederationError(
            ErrorCode.FederationPeerSuspended, f"Peer not active: {domain}"
        )
    if not peer.federation_base_url:
        raise FederationError(
            ErrorCode.FederationPeerNotFound,
            f"Peer has no federation base URL: {domain}",
        )
    return peer


# ---------------------------------------------------------------------------
# Cross-domain prekey discovery
# ---------------------------------------------------------------------------


async def serve_prekey_bundle(
    session: AsyncSession, username: str, *, consume: bool = True
) -> Dict[str, Any]:
    """Server-to-server prekey bundle for a **local** ``username``.

    Thin wrapper over :func:`e2ee_keys.get_prekey_bundle` used by the S2S
    endpoint that answers a peer's discovery request. Consumes one one-time
    prekey by default, exactly as a local bundle fetch does.
    """
    return await e2ee_keys.get_prekey_bundle(session, username, consume=consume)


async def fetch_remote_prekey_bundle(
    session: AsyncSession,
    address: str,
    *,
    fetch: Optional[FetchFn] = None,
) -> Dict[str, Any]:
    """Fetch a remote user's X3DH prekey bundle from their home domain.

    ``address`` is a full ``user@domain`` address whose domain is a peer of this
    deployment. Signs an authenticated GET and returns the bundle JSON (public
    key material only). ``fetch`` may be injected for in-process transport.
    """
    local_domain = await _require_federation(session)
    user, domain = split_actor(address)
    if domain == local_domain:
        raise E2EEError(
            ErrorCode.E2EERemoteRecipientRequired,
            "Address is local; use the local prekey directory instead.",
        )
    peer = await _peer_or_raise(session, domain)

    private_key, public_pem = await fed.get_or_create_signing_key(session)
    key_id = fed.build_key_id(local_domain, public_pem)
    path = f"/federation/e2ee/prekeys/{user}"
    headers = fed.sign_request("GET", path, private_key, key_id)
    url = peer.federation_base_url.rstrip("/") + f"/e2ee/prekeys/{user}"

    try:
        if fetch is not None:
            bundle = await fetch(url, headers)
        else:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(url, headers=headers)
                resp.raise_for_status()
                bundle = resp.json()
    except E2EEError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise E2EEError(
            ErrorCode.E2EERemoteBundleUnavailable,
            f"Could not fetch prekey bundle for {address}: {exc}",
        )
    if not isinstance(bundle, dict) or not bundle.get("identity_key_x25519"):
        raise E2EEError(
            ErrorCode.E2EERemoteBundleUnavailable,
            f"Remote bundle for {address} is malformed.",
        )
    # Stamp the fully-qualified address so the client knows who it belongs to.
    bundle["address"] = f"{user}@{domain}"
    return bundle


# ---------------------------------------------------------------------------
# Encrypted-DM relay
# ---------------------------------------------------------------------------


def _validate_opaque(value: str, *, field: str) -> str:
    if not value or not isinstance(value, str):
        raise E2EEError(ErrorCode.E2EERecipientKeyMissing, f"Missing {field}.")
    if len(value) > MAX_CIPHERTEXT_LEN:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial, f"{field} exceeds size limit."
        )
    return value


async def send_remote_encrypted_dm(
    session: AsyncSession,
    *,
    from_user_id: int,
    to_actor: str,
    ciphertext: str,
    wrapped_key: str,
    header: Optional[str] = None,
    algorithm: str = "dr-v1",
    conversation_ref: Optional[str] = None,
    deliver: Optional[DeliverFn] = None,
    do_commit: bool = True,
) -> FederatedEncryptedMessage:
    """Relay an opaque encrypted DM to a remote recipient's home domain.

    Builds and signs an ``EncryptedDM`` envelope (opaque ciphertext + the
    recipient's wrapped content key + ratchet header) and POSTs it to the
    recipient domain's inbound endpoint over the signed S2S transport. Records
    an outbound :class:`FederatedEncryptedMessage`. ``deliver`` may be injected
    for in-process transport in tests.
    """
    local_domain = await _require_federation(session)
    _validate_opaque(ciphertext, field="ciphertext")
    _validate_opaque(wrapped_key, field="wrapped_key")

    sender = await session.get(User, from_user_id)
    if sender is None:
        raise E2EEError(ErrorCode.E2EEKeysNotFound, "Sender not found.")
    from_actor = f"{sender.username}@{local_domain}"

    to_user, to_domain = split_actor(to_actor)
    if to_domain == local_domain:
        raise E2EEError(
            ErrorCode.E2EERemoteRecipientRequired,
            "Recipient is local; use the local encrypted-DM path instead.",
        )
    # Route to the recipient's domain: use it directly if it is a peer, else
    # hand off to a transit peer that carries the DM across the graph. The list
    # is ranked best-first (BGP decision process) so we can fail over to a
    # backup next hop if the primary is unreachable (multi-homing).
    route_peers = await _select_send_routes(session, to_domain, local_domain)

    object_id = fed.make_object_id(local_domain, E2EE_DM_OBJ_TYPE)
    payload = {
        "sender": from_actor,
        "recipient": f"{to_user}@{to_domain}",
        "ciphertext": ciphertext,
        "wrapped_key": wrapped_key,
        "header": header,
        "algorithm": algorithm,
        "conversation_ref": conversation_ref,
    }
    private_key, public_pem = await fed.get_or_create_signing_key(
        session, do_commit=do_commit
    )
    key_id = fed.build_key_id(local_domain, public_pem)
    envelope = fed.build_envelope(
        object_id=object_id,
        origin=local_domain,
        activity=E2EE_DM_ACTIVITY,
        obj_type=E2EE_DM_OBJ_TYPE,
        actor=from_actor,
        audience=[f"{to_user}@{to_domain}"],
        payload=payload,
    )
    signed = fed.sign_envelope(envelope, private_key, key_id)

    record = FederatedEncryptedMessage(
        object_id=object_id,
        direction="out",
        sender=from_actor,
        recipient=f"{to_user}@{to_domain}",
        sender_domain=local_domain,
        recipient_domain=to_domain,
        local_user_id=from_user_id,
        ciphertext=ciphertext,
        wrapped_key=wrapped_key,
        header=header,
        algorithm=algorithm,
        conversation_ref=conversation_ref,
    )
    session.add(record)
    if do_commit:
        await session.commit()
        await session.refresh(record)

    raw = fed._canonical_bytes(signed)
    body_digest = fed.body_sha256_hex(raw)
    headers = fed.sign_request(
        "POST", "/federation/e2ee/dm", private_key, key_id, body_sha256=body_digest
    )
    # Try each ranked next hop until one accepts the DM (failover across
    # multi-homed paths).
    result = {"ok": False, "error": "no route"}
    for peer in route_peers:
        url = peer.federation_base_url.rstrip("/") + "/e2ee/dm"
        try:
            if deliver is not None:
                result = await deliver(url, signed, headers)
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
                    }
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error": str(exc)}
        if result.get("ok"):
            break

    if not result.get("ok"):
        logger.warning(
            "Federated encrypted DM %s to %s not delivered: %s",
            object_id,
            to_actor,
            result.get("error") or result.get("status_code"),
        )
    return record


async def receive_remote_encrypted_dm(
    session: AsyncSession,
    envelope: Dict[str, Any],
    *,
    verified_peer_domain: Optional[str] = None,
    do_commit: bool = True,
) -> FederatedEncryptedMessage:
    """Store an inbound relayed encrypted DM and notify the local recipient.

    Called by the S2S endpoint after the peer request signature is verified.
    Validates that the recipient is a local user, **binds the claimed sender to
    the authenticated peer/origin** (so a peer cannot inject a DM attributed to
    an arbitrary domain), persists the opaque payload as an inbound
    :class:`FederatedEncryptedMessage` (idempotent per Object-ID), and raises a
    ``FEDERATED_DIRECT_MESSAGE`` notification. The body stays opaque.

    ``verified_peer_domain`` is the domain of the peer whose request signature
    was verified by the S2S endpoint (the immediate hop). On a **direct**
    delivery that peer is the origin; on a transit relay the envelope must carry
    the origin end-to-end (validated against the routing path) rather than
    trusting the last hop's re-sign.
    """
    local_domain = await _require_federation(session)
    payload = envelope.get("payload") or {}
    if not isinstance(payload, dict):
        raise E2EEError(ErrorCode.E2EERecipientKeyMissing, "Envelope payload missing.")

    object_id = str(envelope.get("object_id") or "")
    sender = str(payload.get("sender") or envelope.get("actor") or "")
    recipient = str(payload.get("recipient") or "")
    ciphertext = _validate_opaque(payload.get("ciphertext"), field="ciphertext")
    wrapped_key = _validate_opaque(payload.get("wrapped_key"), field="wrapped_key")
    header = payload.get("header")
    algorithm = str(payload.get("algorithm") or "dr-v1")
    conversation_ref = payload.get("conversation_ref")

    _, sender_domain = split_actor(sender)
    to_user, to_domain = split_actor(recipient)
    if to_domain != local_domain:
        raise E2EEError(
            ErrorCode.E2EELocalRecipientRequired,
            f"Recipient {recipient} is not local to {local_domain}.",
        )

    # Origin binding: the sender's domain must be the envelope origin, and that
    # origin must be authorized by the authenticated peer (directly, or via a
    # valid relay path). Reject spoofed senders before storing / notifying.
    origin = _norm_domain(str(envelope.get("origin") or ""))
    if not origin or sender_domain != origin:
        raise FederationError(
            ErrorCode.FederationAuthorityViolation,
            f"DM sender {sender!r} is not from the envelope origin "
            f"{origin or '<unset>'}",
        )
    await fed.check_origin_authority(
        session,
        envelope,
        verified_peer_domain=_norm_domain(verified_peer_domain or ""),
    )

    local_user = (
        await session.exec(select(User).where(User.username == to_user))
    ).first()
    if local_user is None:
        raise E2EEError(
            ErrorCode.E2EELocalRecipientRequired,
            f"No local user for recipient: {recipient}.",
        )

    # Idempotent per Object-ID (a peer may re-deliver after an ambiguous outcome).
    existing = (
        await session.exec(
            select(FederatedEncryptedMessage).where(
                FederatedEncryptedMessage.object_id == object_id
            )
        )
    ).first()
    if existing is not None:
        return existing

    record = FederatedEncryptedMessage(
        object_id=object_id,
        direction="in",
        sender=sender,
        recipient=recipient,
        sender_domain=sender_domain,
        recipient_domain=to_domain,
        local_user_id=local_user.id,
        ciphertext=ciphertext,
        wrapped_key=wrapped_key,
        header=header,
        algorithm=algorithm,
        conversation_ref=conversation_ref,
    )
    session.add(record)
    await session.flush()

    # Local notification (content stays opaque — generic preview).
    try:
        from txwtf.core.notification import create_notification

        await create_notification(
            session,
            user_id=local_user.id,
            notification_type=NotificationType.FEDERATED_DIRECT_MESSAGE,
            message=f"🔐 Encrypted message from {sender}",
            related_id=record.id,
            related_type="federated_encrypted_message",
            extra_data={"sender": sender, "object_id": object_id},
        )
    except Exception as exc:  # notifications must not void the receive
        logger.warning("Federated encrypted DM notification failed: %s", exc)

    if do_commit:
        await session.commit()
        await session.refresh(record)
    return record


async def _select_dm_relay_targets(
    session: AsyncSession,
    envelope: Dict[str, Any],
    to_domain: str,
    local_domain: str,
) -> List["FederatedPeer"]:  # noqa: F821
    """Pick the next-hop peer(s) to forward an opaque encrypted DM toward.

    Consults the BGP-style path-vector RIB first: if a learned/direct route to
    the recipient's home domain exists, its ranked next hops (best first, with
    multi-homed backups) are returned so transit follows the selected best path
    and can fail over. When the RIB has no route yet, falls back to a bounded
    flood across every active, push-capable, sufficiently-trusted peer not
    already in the envelope ``path`` — so the DM still store-and-forwards toward
    a domain that peers with the destination.
    """
    from txwtf.core import propagation as prop
    from txwtf.core import trust
    from txwtf.core import fed_routing
    from txwtf.core.model import (
        FederatedPeerStatus,
        FederationPeeringPolicy,
    )

    # Routing-informed next hops (excludes any domain already on the path).
    ranked = await fed_routing.ranked_next_hops(
        session, to_domain, exclude=list(envelope.get("path", []))
    )
    if ranked:
        return ranked

    peers = await fed.list_peers(session, status=FederatedPeerStatus.ACTIVE)

    def _eligible(peer) -> bool:
        if peer.peering_policy in (
            FederationPeeringPolicy.PULL_ONLY,
            FederationPeeringPolicy.SUSPENDED,
        ):
            return False
        if prop.in_path(envelope, peer.domain):
            return False
        if not peer.federation_base_url:
            return False
        if not trust.passes_trust_gate(peer.effective_trust):
            return False
        return True

    # Direct route to the destination domain wins outright.
    for peer in peers:
        if _norm_domain(peer.domain) == _norm_domain(to_domain) and _eligible(peer):
            return [peer]

    # Otherwise flood toward the destination (bounded fan-out).
    targets = [p for p in peers if _eligible(p)]
    return targets[: prop.MAX_FANOUT]


async def _select_send_routes(
    session: AsyncSession, to_domain: str, local_domain: str
) -> List["FederatedPeer"]:  # noqa: F821
    """Resolve the ranked next-hop peers for an outbound DM to ``to_domain``.

    Uses the BGP-style path-vector RIB (:mod:`txwtf.core.fed_routing`) to pick
    the best next hop and any backups, so a sender can reach a domain it is not
    directly connected to and fail over when the primary next hop is down. Falls
    back to the flood-toward-destination selection when the RIB has no route
    yet (e.g. before the first route advertisement has propagated).
    """
    from txwtf.core import fed_routing

    ranked = await fed_routing.ranked_next_hops(session, to_domain)
    if ranked:
        return ranked
    # No learned/direct route: fall back to a bounded flood toward the dest.
    probe = {"path": [local_domain], "ttl": 6}
    flood = await _select_dm_relay_targets(session, probe, to_domain, local_domain)
    if flood:
        return flood
    raise FederationError(
        ErrorCode.FederationPeerNotFound,
        f"No route to {to_domain} for encrypted DM.",
    )


async def _forward_encrypted_dm(
    session: AsyncSession,
    envelope: Dict[str, Any],
    peer: "FederatedPeer",  # noqa: F821
    local_domain: str,
    *,
    deliver: Optional[DeliverFn] = None,
) -> Dict[str, Any]:
    """Advance, re-sign, and deliver ``envelope`` to the next-hop ``peer``.

    The routing headers (``path``/``hops``/``ttl``) are advanced and the
    envelope is re-signed by this (transit) domain — so loop breaking and TTL
    bounding hold across the whole path — while the opaque ciphertext payload
    and its content digest are forwarded untouched.
    """
    from txwtf.core import propagation as prop

    advanced = prop.advance_envelope(envelope, local_domain)
    private_key, public_pem = await fed.get_or_create_signing_key(session)
    key_id = fed.build_key_id(local_domain, public_pem)
    signed = fed.sign_envelope(advanced, private_key, key_id)

    raw = fed._canonical_bytes(signed)
    body_digest = fed.body_sha256_hex(raw)
    headers = fed.sign_request(
        "POST", "/federation/e2ee/dm", private_key, key_id, body_sha256=body_digest
    )
    url = peer.federation_base_url.rstrip("/") + "/e2ee/dm"
    fn = deliver or _relay_transport
    try:
        if fn is not None:
            result = await fn(url, signed, headers)
        else:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    url,
                    content=raw,
                    headers={**headers, "content-type": "application/json"},
                )
                result = {"ok": resp.is_success, "status_code": resp.status_code}
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": str(exc)}
    result["peer"] = peer.domain
    return result


async def relay_or_receive_encrypted_dm(
    session: AsyncSession,
    envelope: Dict[str, Any],
    *,
    verified_peer_domain: Optional[str] = None,
    deliver: Optional[DeliverFn] = None,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Deliver an inbound encrypted DM locally, or transit it toward its home.

    This is the entry point the peer-facing ``/federation/e2ee/dm`` endpoint
    uses so encrypted DMs reach recipients on domains that are **not directly
    connected** to the sender. If the recipient is local, the opaque message is
    stored and the user notified (:func:`receive_remote_encrypted_dm`), binding
    the claimed sender to the authenticated ``verified_peer_domain``.
    Otherwise this domain acts as a **transit relay**: it dedups by Object-ID,
    checks the ``path`` (loop) and ``ttl`` (hop budget), and forwards the
    still-opaque envelope to the next hop(s) toward the recipient's domain. The
    relay never decrypts — it only moves ciphertext across the graph.
    """
    local_domain = await _require_federation(session)
    payload = envelope.get("payload") or {}
    if not isinstance(payload, dict):
        raise E2EEError(ErrorCode.E2EERecipientKeyMissing, "Envelope payload missing.")
    recipient = str(payload.get("recipient") or "")
    _to_user, to_domain = split_actor(recipient)

    if to_domain == local_domain:
        record = await receive_remote_encrypted_dm(
            session,
            envelope,
            verified_peer_domain=verified_peer_domain,
            do_commit=do_commit,
        )
        return {"status": "delivered", "object_id": record.object_id}

    # --- transit relay ---------------------------------------------------
    from txwtf.core import propagation as prop

    object_id = str(envelope.get("object_id") or "")

    # Loop control: if we are already in the path, this looped back to us.
    if prop.in_path(envelope, local_domain):
        return {"status": "loop", "object_id": object_id, "relayed_to": []}

    # Dedup via the generic Object-ID seen-set so a re-delivered envelope is
    # never forwarded twice (the transit node keeps no plaintext, only the
    # opaque seen-set entry).
    if await prop.seen_object(session, object_id):
        return {"status": "duplicate", "object_id": object_id, "relayed_to": []}

    # Hop budget: advancing must leave at least one hop.
    if prop.clamp_ttl(envelope.get("ttl", 0)) <= 0:
        return {"status": "ttl_exhausted", "object_id": object_id, "relayed_to": []}

    targets = await _select_dm_relay_targets(session, envelope, to_domain, local_domain)
    if not targets:
        raise E2EEError(
            ErrorCode.E2EERemoteBundleUnavailable,
            f"No route to {to_domain} for encrypted DM {object_id}.",
        )

    # Record the opaque envelope in the seen-set (idempotent dedup marker).
    await prop.store_object(session, envelope, is_local=False, do_commit=False)
    if do_commit:
        await session.commit()

    # Follow the best path, failing over to backup next hops (multi-homing):
    # try each ranked next hop until one accepts the relay.
    relayed = []
    delivered = False
    for peer in targets:
        res = await _forward_encrypted_dm(
            session, envelope, peer, local_domain, deliver=deliver
        )
        relayed.append(res)
        if res.get("ok"):
            delivered = True
            break

    return {
        "status": "relayed" if delivered else "relay_failed",
        "object_id": object_id,
        "relayed_to": [r.get("peer") for r in relayed],
        "results": relayed,
    }


def _serialize_fed_dm(row: FederatedEncryptedMessage) -> Dict[str, Any]:
    return {
        "id": row.id,
        "object_id": row.object_id,
        "direction": row.direction,
        "sender": row.sender,
        "recipient": row.recipient,
        "sender_domain": row.sender_domain,
        "recipient_domain": row.recipient_domain,
        "ciphertext": row.ciphertext,
        "wrapped_key": row.wrapped_key,
        "header": row.header,
        "algorithm": row.algorithm,
        "conversation_ref": row.conversation_ref,
        "read_at": row.read_at.isoformat() if row.read_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def list_remote_encrypted_dms(
    session: AsyncSession,
    user_id: int,
    *,
    direction: Optional[str] = None,
    limit: int = 50,
    before_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """List a local user's federated encrypted DMs (newest first).

    ``direction`` filters to ``"in"`` (received) or ``"out"`` (sent); ``None``
    returns both. Each entry carries the opaque ciphertext + the user's wrapped
    key for client-side decryption.
    """
    stmt = select(FederatedEncryptedMessage).where(
        FederatedEncryptedMessage.local_user_id == user_id
    )
    if direction in ("in", "out"):
        stmt = stmt.where(FederatedEncryptedMessage.direction == direction)
    if before_id is not None:
        stmt = stmt.where(FederatedEncryptedMessage.id < before_id)
    stmt = stmt.order_by(FederatedEncryptedMessage.id.desc()).limit(int(limit))
    rows = list((await session.exec(stmt)).all())
    return [_serialize_fed_dm(r) for r in rows]
