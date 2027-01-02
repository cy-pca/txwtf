"""Cross-domain encrypted-media grants (Encrypted Media Store — M4).

See ``docs/roadmap/ENCRYPTED_MEDIA_STORE.md``. This module federates the
envelope-encrypted media store so an owner on one domain can authorize a
*federated* viewer ``@bob@peer`` to decrypt a locally-hosted (or peer-cached)
ciphertext blob, without any domain in the path ever holding the
content-encryption key (CEK) or the plaintext:

- **Grant relay.** :func:`send_remote_media_grant` builds and signs an opaque
  ``EncryptedMediaGrant`` envelope (the grantee's ``wrapped_cek`` sealed to
  their published X25519 identity key, plus the non-secret decryption metadata
  and a reference to the origin-hosted blob) and POSTs it to the grantee's home
  domain over the same signed server-to-server transport used for every other
  federated activity.
- **Inbound delivery.** :func:`receive_remote_media_grant` verifies the grantee
  is a local user, stores the opaque grant as a
  :class:`~txwtf.core.model.FederatedMediaGrant`, and raises a local
  ``FEDERATED_MEDIA_GRANT`` notification.
- **Ciphertext pull.** Because encrypted media can be far larger than the
  256 KiB opaque cap on a relayed DM, the ciphertext is **not** inlined in the
  grant. The grantee's home domain lazily pulls it from the origin with a
  signed S2S GET (:func:`open_remote_ciphertext`, streamed, with the
  grantee's Range); the origin authorizes the request against the actual
  :class:`~txwtf.core.model.MediaKeyGrant` for that peer domain
  (:func:`authorize_ciphertext_pull`) and streams opaque bytes. The grantee
  then ``unseal``s their ``wrapped_cek`` and decrypts entirely client-side.

Transit/relay and caching peers only ever move opaque ciphertext and opaque
wraps, consistent with the multi-hop DM/value transit design in FEDERATION.md.

This module never imports FastAPI; HTTP concerns live in
``txwtf.api.federation`` (S2S endpoints) and ``txwtf.api.media_store``
(user-facing endpoints).
"""

import logging
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

import httpx
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core import federation as fed
from txwtf.core import media_store
from txwtf.core.codes import ErrorCode
from txwtf.core.errors import FederationError, MediaStoreError
from txwtf.core.e2ee_federation import split_actor
from txwtf.core.model import (
    FederatedMediaGrant,
    FederatedPeerStatus,
    NotificationType,
    User,
    UserFile,
)

logger = logging.getLogger(__name__)

# Federation activity verb + object type for a relayed media grant.
MEDIA_GRANT_ACTIVITY = "EncryptedMediaGrant"
MEDIA_GRANT_OBJ_TYPE = "encrypted-media-grant"

# Injectable transports for in-process routing in tests.
# Grant relay: deliver(url, envelope, headers) -> {"ok", "status_code", "body"}.
DeliverFn = Callable[[str, Dict[str, Any], Dict[str, str]], Any]

# Blob pull: the httpx transport for the signed request to the origin. Tests
# route it in-process (the mesh, or a fake origin); production leaves it None.
_blob_transport: Optional[httpx.AsyncBaseTransport] = None

# The origin's response headers a pull passes on to the grantee.
_RELAYED_BLOB_HEADERS = ("content-length", "content-range", "accept-ranges", "etag")


def set_blob_transport(transport: Optional[httpx.AsyncBaseTransport]) -> None:
    """Install (or clear) the httpx transport used to pull ciphertext."""
    global _blob_transport
    _blob_transport = transport


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _norm_domain(domain: str) -> str:
    return (domain or "").strip().lower()


async def _require_federation(session: AsyncSession) -> str:
    """Ensure federation is enabled and return the local domain."""
    if not await fed.is_federation_enabled(session):
        raise MediaStoreError(
            ErrorCode.MediaFederationDisabled,
            "Federation is disabled on this domain.",
        )
    local_domain = await fed.get_local_domain(session)
    if not local_domain:
        raise MediaStoreError(
            ErrorCode.MediaFederationDisabled,
            "Local domain is not configured.",
        )
    return _norm_domain(local_domain)


async def _peer_or_raise(session: AsyncSession, domain: str):
    peer = await fed.get_peer(session, domain)
    if peer is None:
        raise MediaStoreError(ErrorCode.MediaAccessDenied, f"Unknown peer: {domain}")
    if peer.status != FederatedPeerStatus.ACTIVE:
        raise MediaStoreError(ErrorCode.MediaAccessDenied, f"Peer not active: {domain}")
    return peer


def is_federated_grantee(grantee: str) -> bool:
    """True if ``grantee`` is a federated actor (``@user@domain``)."""
    return isinstance(grantee, str) and grantee.strip().startswith("@")


def _grant_meta(row: FederatedMediaGrant) -> Dict[str, Any]:
    """Serialize an inbound federated media grant for the grantee client."""
    return {
        "id": row.id,
        "object_id": row.object_id,
        "origin_domain": row.origin_domain,
        "media_object_id": row.media_object_id,
        "cek_version": row.cek_version,
        "owner": row.owner,
        "grantee": row.grantee,
        "wrap_algorithm": row.wrap_algorithm,
        "grantee_identity_key_id": row.grantee_identity_key_id,
        "encryption_algorithm": row.encryption_algorithm,
        "encryption_nonce": row.encryption_nonce,
        "checksum_sha256": row.checksum_sha256,
        "file_size": row.file_size,
        "original_name": row.original_name,
        "mime_type": row.mime_type,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


# ---------------------------------------------------------------------------
# Outbound: relay a grant to the grantee's home domain
# ---------------------------------------------------------------------------


async def send_remote_media_grant(
    session: AsyncSession,
    *,
    media_object_id: int,
    owner_user_id: int,
    grantee_actor: str,
    wrapped_cek: str,
    wrap_algorithm: str = "crypto_box_seal",
    grantee_identity_key_id: Optional[str] = None,
    deliver: Optional[DeliverFn] = None,
    do_commit: bool = True,
) -> FederatedMediaGrant:
    """Relay an opaque wrapped-CEK grant to a remote grantee's home domain.

    Builds and signs an ``EncryptedMediaGrant`` envelope carrying the grantee's
    sealed ``wrapped_cek`` plus the non-secret decryption metadata and a
    reference to the origin-hosted blob, then POSTs it to the grantee domain's
    inbound endpoint over the signed S2S transport. Records a symmetric outbound
    :class:`FederatedMediaGrant`. ``deliver`` may be injected for in-process
    transport in tests. The ciphertext itself is never sent here — the grantee
    pulls it lazily with :func:`open_remote_ciphertext`.
    """
    local_domain = await _require_federation(session)
    if not wrapped_cek:
        raise MediaStoreError(ErrorCode.MediaInvalidInput, "Missing wrapped CEK")

    grantee_user, grantee_domain = split_actor(grantee_actor)
    if grantee_domain == local_domain:
        raise MediaStoreError(
            ErrorCode.MediaRemoteGranteeRequired,
            "Grantee is local; use the local grant path instead.",
        )
    peer = await _peer_or_raise(session, grantee_domain)

    obj = await media_store.get_object(session, media_object_id)
    media_store._require_owner(obj, owner_user_id)

    owner = await session.get(User, owner_user_id)
    if owner is None:
        raise MediaStoreError(ErrorCode.MediaAccessDenied, "Owner not found")
    owner_actor = f"@{owner.username}@{local_domain}"
    grantee_full = f"@{grantee_user}@{grantee_domain}"

    object_id = fed.make_object_id(local_domain, MEDIA_GRANT_OBJ_TYPE)
    payload = {
        "owner": owner_actor,
        "grantee": grantee_full,
        "origin_domain": local_domain,
        "media_object_id": int(media_object_id),
        "cek_version": int(obj.cek_version),
        "wrapped_cek": wrapped_cek,
        "wrap_algorithm": wrap_algorithm,
        "grantee_identity_key_id": grantee_identity_key_id,
        "encryption_algorithm": obj.encryption_algorithm,
        "encryption_nonce": obj.encryption_nonce,
        "checksum_sha256": obj.checksum_sha256,
        "file_size": obj.file_size,
        "original_name": obj.original_name,
        "mime_type": obj.mime_type,
    }
    private_key, public_pem = await fed.get_or_create_signing_key(
        session, do_commit=do_commit
    )
    key_id = fed.build_key_id(local_domain, public_pem)
    envelope = fed.build_envelope(
        object_id=object_id,
        origin=local_domain,
        activity=MEDIA_GRANT_ACTIVITY,
        obj_type=MEDIA_GRANT_OBJ_TYPE,
        actor=owner_actor,
        audience=[grantee_full],
        payload=payload,
    )
    signed = fed.sign_envelope(envelope, private_key, key_id)

    record = FederatedMediaGrant(
        object_id=object_id,
        direction="out",
        origin_domain=local_domain,
        media_object_id=int(media_object_id),
        cek_version=int(obj.cek_version),
        owner=owner_actor,
        grantee=grantee_full,
        grantee_domain=grantee_domain,
        local_user_id=owner_user_id,
        wrapped_cek=wrapped_cek,
        wrap_algorithm=wrap_algorithm,
        grantee_identity_key_id=grantee_identity_key_id,
        encryption_algorithm=obj.encryption_algorithm,
        encryption_nonce=obj.encryption_nonce,
        checksum_sha256=obj.checksum_sha256,
        file_size=obj.file_size,
        original_name=obj.original_name,
        mime_type=obj.mime_type,
    )
    session.add(record)
    if do_commit:
        await session.commit()
        await session.refresh(record)

    raw = fed._canonical_bytes(signed)
    body_digest = fed.body_sha256_hex(raw)
    headers = fed.sign_request(
        "POST",
        "/federation/media/grant",
        private_key,
        key_id,
        body_sha256=body_digest,
    )
    url = peer.federation_base_url.rstrip("/") + "/media/grant"
    result: Dict[str, Any] = {"ok": False, "error": "not delivered"}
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
                result = {"ok": resp.is_success, "status_code": resp.status_code}
    except Exception as exc:  # noqa: BLE001
        result = {"ok": False, "error": str(exc)}

    if not result.get("ok"):
        logger.warning(
            "Federated media grant %s to %s not delivered: %s",
            object_id,
            grantee_actor,
            result.get("error") or result.get("status_code"),
        )
    return record


# ---------------------------------------------------------------------------
# Inbound: store a relayed grant for a local grantee
# ---------------------------------------------------------------------------


async def receive_remote_media_grant(
    session: AsyncSession,
    envelope: Dict[str, Any],
    *,
    verified_peer_domain: Optional[str] = None,
    do_commit: bool = True,
) -> FederatedMediaGrant:
    """Store an inbound relayed media grant and notify the local grantee.

    Called by the S2S endpoint after the peer request signature and the
    envelope's own signature are verified. Validates that the grantee is a local
    user, **binds the claimed grant owner to the authenticated peer/origin** (so
    a peer cannot inject a grant attributed to an arbitrary domain), persists the
    opaque grant as an inbound :class:`FederatedMediaGrant` (idempotent per
    Object-ID), and raises a ``FEDERATED_MEDIA_GRANT`` notification. The
    ``wrapped_cek`` stays opaque.

    ``verified_peer_domain`` is the domain of the peer whose request signature
    was verified by the S2S endpoint (the immediate hop). On a **direct**
    delivery that peer is the origin; on a transit relay the envelope must carry
    the origin end-to-end (validated against the routing path) rather than
    trusting the last hop's re-sign.
    """
    local_domain = await _require_federation(session)
    payload = envelope.get("payload") or {}
    if not isinstance(payload, dict):
        raise MediaStoreError(ErrorCode.MediaInvalidInput, "Envelope payload missing.")

    object_id = str(envelope.get("object_id") or "")
    owner = str(payload.get("owner") or envelope.get("actor") or "")
    grantee = str(payload.get("grantee") or "")
    wrapped_cek = payload.get("wrapped_cek") or ""
    if not object_id or not grantee or not wrapped_cek:
        raise MediaStoreError(
            ErrorCode.MediaInvalidInput, "Grant envelope is incomplete."
        )

    grantee_user, grantee_domain = split_actor(grantee)
    if grantee_domain != local_domain:
        raise MediaStoreError(
            ErrorCode.MediaRemoteGranteeRequired,
            f"Grantee {grantee} is not local to {local_domain}.",
        )

    # Origin binding: the grant owner's domain must be the envelope origin, and
    # that origin must be authorized by the authenticated peer (directly, or via
    # a valid relay path). Reject spoofed owners before storing / notifying — a
    # peer must not be able to inject a grant attributed to an arbitrary domain.
    _, owner_domain = split_actor(owner)
    origin = _norm_domain(str(envelope.get("origin") or ""))
    if not origin or owner_domain != origin:
        raise FederationError(
            ErrorCode.FederationAuthorityViolation,
            f"Media grant owner {owner!r} is not from the envelope origin "
            f"{origin or '<unset>'}",
        )
    await fed.check_origin_authority(
        session,
        envelope,
        verified_peer_domain=_norm_domain(verified_peer_domain or ""),
    )

    local_user = (
        await session.exec(select(User).where(User.username == grantee_user))
    ).first()
    if local_user is None:
        raise MediaStoreError(
            ErrorCode.MediaRemoteGranteeRequired,
            f"No local user for grantee: {grantee}.",
        )

    # Store the *verified* envelope origin (bound above), not the self-asserted
    # ``payload.origin_domain`` which a relay could set independently.
    origin_domain = origin

    # Idempotent per Object-ID (a peer may re-deliver after an ambiguous outcome).
    existing = (
        await session.exec(
            select(FederatedMediaGrant).where(
                FederatedMediaGrant.object_id == object_id
            )
        )
    ).first()
    if existing is not None:
        return existing

    def _int_or_none(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None

    record = FederatedMediaGrant(
        object_id=object_id,
        direction="in",
        origin_domain=origin_domain,
        media_object_id=int(payload.get("media_object_id") or 0),
        cek_version=int(payload.get("cek_version") or 1),
        owner=owner,
        grantee=grantee,
        grantee_domain=local_domain,
        local_user_id=local_user.id,
        wrapped_cek=wrapped_cek,
        wrap_algorithm=str(payload.get("wrap_algorithm") or "crypto_box_seal"),
        grantee_identity_key_id=payload.get("grantee_identity_key_id"),
        encryption_algorithm=payload.get("encryption_algorithm"),
        encryption_nonce=payload.get("encryption_nonce"),
        checksum_sha256=payload.get("checksum_sha256"),
        file_size=_int_or_none(payload.get("file_size")),
        original_name=payload.get("original_name"),
        mime_type=payload.get("mime_type"),
    )
    session.add(record)
    await session.flush()

    # Local notification (content stays opaque — generic preview).
    try:
        from txwtf.core.notification import create_notification

        await create_notification(
            session,
            user_id=local_user.id,
            notification_type=NotificationType.FEDERATED_MEDIA_GRANT,
            message=f"🔐 Encrypted media shared by {owner}",
            related_id=record.id,
            related_type="federated_media_grant",
            extra_data={"owner": owner, "object_id": object_id},
        )
    except Exception as exc:  # notifications must not void the receive
        logger.warning("Federated media grant notification failed: %s", exc)

    if do_commit:
        await session.commit()
        await session.refresh(record)
    return record


# ---------------------------------------------------------------------------
# Discovery + pull (grantee home domain, user-facing)
# ---------------------------------------------------------------------------


async def list_remote_media_grants(
    session: AsyncSession, user_id: int
) -> List[FederatedMediaGrant]:
    """List a local user's inbound federated media grants (newest first)."""
    result = await session.exec(
        select(FederatedMediaGrant)
        .where(
            FederatedMediaGrant.direction == "in",
            FederatedMediaGrant.local_user_id == int(user_id),
        )
        .order_by(FederatedMediaGrant.created_at.desc())
    )
    return list(result.all())


async def get_remote_media_grant(
    session: AsyncSession, grant_id: int, user_id: int
) -> FederatedMediaGrant:
    """Return an inbound federated grant owned by ``user_id`` or raise."""
    row = await session.get(FederatedMediaGrant, int(grant_id))
    if row is None or row.direction != "in" or row.local_user_id != int(user_id):
        raise MediaStoreError(
            ErrorCode.MediaGrantNotFound, "Federated media grant not found"
        )
    return row


class RemoteCiphertext:
    """The origin's answer to a ciphertext pull, its body not read yet.

    ``status_code`` is 200, 206, or 416 (the last two only for a Range).
    ``headers`` holds those of Content-Length, Content-Range, Accept-Ranges
    and ETag the origin sent, lower-cased; ``content_coding`` its
    Content-Encoding ("identity" when absent). ``aiter_bytes`` streams the
    body as it arrives and releases the connection when it ends; ``aclose``
    releases it early, and is safe to call more than once.
    """

    def __init__(self, response: httpx.Response, client: httpx.AsyncClient):
        self.status_code = response.status_code
        self.content_coding = response.headers.get("content-encoding", "identity")
        self.headers = {
            name: response.headers[name]
            for name in _RELAYED_BLOB_HEADERS
            if name in response.headers
        }
        self._response = response
        self._client = client

    async def aiter_bytes(self) -> AsyncIterator[bytes]:
        try:
            # As they come off the socket: an answer with a content coding
            # is refused, so these are the stored bytes.
            async for chunk in self._response.aiter_bytes():
                yield chunk
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        await self._response.aclose()
        await self._client.aclose()


def _unusable_blob_answer(remote: RemoteCiphertext, ranged: bool) -> Optional[str]:
    """Why the origin's answer can't be passed on, or None if it can."""
    if remote.status_code not in (200, 206, 416):
        return f"HTTP {remote.status_code}"
    if remote.content_coding.strip().lower() != "identity":
        return f"content coding {remote.content_coding!r}"
    if remote.status_code == 200:
        return None
    if not ranged:
        return f"HTTP {remote.status_code} to a request without Range"
    if remote.status_code == 206 and "content-range" not in remote.headers:
        return "HTTP 206 without Content-Range"
    return None


async def open_remote_ciphertext(
    session: AsyncSession,
    grant: FederatedMediaGrant,
    *,
    method: str = "GET",
    range_header: Optional[str] = None,
    if_range: Optional[str] = None,
) -> RemoteCiphertext:
    """Open the ciphertext for an inbound federated grant at its origin.

    Signs a GET (or HEAD) to the origin's
    ``/federation/media/blob/{media_object_id}`` endpoint (identifying the
    grantee + CEK version) and returns once the origin's status and headers
    are in, with the body still to stream (:class:`RemoteCiphertext`). The
    origin authorizes the request against the real :class:`MediaKeyGrant` for
    this peer domain. ``range_header`` and ``if_range`` are sent as the
    grantee's client sent them; the origin answers them (206 or 416, see
    ``txwtf.api.blob_response``), or ignores them (200) if it predates ranges.

    Raises MediaStoreError(MediaObjectNotFound) when the origin can't be
    reached or answers anything else: an error, or a 206 or 416 that doesn't
    fit the request.
    """
    local_domain = await _require_federation(session)
    origin = _norm_domain(grant.origin_domain)
    if not origin or origin == local_domain:
        raise MediaStoreError(
            ErrorCode.MediaInvalidInput, "Grant has no remote origin domain."
        )
    peer = await _peer_or_raise(session, origin)

    private_key, public_pem = await fed.get_or_create_signing_key(session)
    key_id = fed.build_key_id(local_domain, public_pem)
    path = f"/federation/media/blob/{grant.media_object_id}"
    headers = fed.sign_request(method, path, private_key, key_id)
    # The stored bytes, uncoded: a content coding would change Content-Length
    # and what a byte range counts.
    headers["Accept-Encoding"] = "identity"
    if range_header is not None:
        headers["Range"] = range_header
    if if_range is not None:
        headers["If-Range"] = if_range
    query = f"?cek_version={grant.cek_version}&for={grant.grantee}"
    url = peer.federation_base_url.rstrip("/") + f"/media/blob/{grant.media_object_id}"

    client = httpx.AsyncClient(timeout=30.0, transport=_blob_transport)
    try:
        request = client.build_request(method, url + query, headers=headers)
        response = await client.send(request, stream=True)
    except Exception as exc:  # noqa: BLE001
        await client.aclose()
        raise MediaStoreError(
            ErrorCode.MediaObjectNotFound,
            f"Could not fetch ciphertext from {origin}: {exc}",
        )
    remote = RemoteCiphertext(response, client)
    problem = _unusable_blob_answer(remote, ranged=range_header is not None)
    if problem is not None:
        await remote.aclose()
        raise MediaStoreError(
            ErrorCode.MediaObjectNotFound,
            f"Could not fetch ciphertext from {origin}: {problem}",
        )
    return remote


# ---------------------------------------------------------------------------
# Serve (origin domain, S2S)
# ---------------------------------------------------------------------------


async def authorize_ciphertext_pull(
    session: AsyncSession,
    *,
    media_object_id: int,
    cek_version: int,
    requester_domain: str,
    grantee_actor: str,
) -> UserFile:
    """Return the media object a remote grantee may pull (origin-side).

    Authorizes strictly against the real :class:`MediaKeyGrant`: a row must
    exist for this ``media_object_id`` + ``cek_version`` whose ``grantee``
    matches ``grantee_actor`` and whose ``grantee_domain`` matches the
    authenticated ``requester_domain``. The caller then streams the ciphertext
    (``media_store.open_ciphertext``). The plaintext/CEK is never touched.
    """
    requester_domain = _norm_domain(requester_domain)
    obj = await media_store.get_object(session, media_object_id)

    grant = await media_store._grant_for(
        session, obj.id, int(cek_version), grantee_actor
    )
    if grant is None:
        raise MediaStoreError(
            ErrorCode.MediaAccessDenied,
            "No federated grant for this object/version",
        )
    if _norm_domain(grant.grantee_domain or "") != requester_domain:
        raise MediaStoreError(
            ErrorCode.MediaAccessDenied,
            "Requesting peer is not the grantee's home domain",
        )
    if int(obj.cek_version) != int(cek_version):
        # A stale version's blob is gone after rotation; force a re-pull.
        raise MediaStoreError(
            ErrorCode.MediaVersionConflict,
            "Requested CEK version is no longer current",
        )
    return obj
