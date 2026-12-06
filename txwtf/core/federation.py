"""Instance-federation core (see docs/roadmap/FEDERATION.md).

This module implements the *foundation* the federated-search hook and the
peering protocol build on:

- **Local domain identity** — the configured home domain for this deployment.
- **Per-domain signing keys** — an Ed25519 keypair persisted in settings, used
  to sign and verify inter-domain envelopes (RFC 9421-style detached signature
  over a canonical JSON serialization).
- **Discovery documents** — the ``.well-known/txwtf`` federation descriptor and
  WebFinger account resolution.
- **Object identity** — globally-unique, immutable Object-IDs and content
  digests for dedup / loop detection.
- **Peer registry helpers** — minimal CRUD over :class:`FederatedPeer`.

Configuration and key material are stored as flat, namespaced rows in
``GlobalSettings`` (``parent_id IS NULL``) accessed directly here so anonymous
discovery requests are not blocked by the permissioned settings layer.
"""

import base64
import hashlib
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from decouple import config
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core.codes import ErrorCode
from txwtf.core.defaults import (
    FEDERATION_ENABLED,
    FEDERATION_LOCAL_DOMAIN,
    FEDERATION_PEERING_POLICY,
    FEDERATION_SOFTWARE,
)
from txwtf.core.errors import FederationError
from txwtf.core.model import (
    FederatedPeer,
    FederatedPeerStatus,
    FederationPeeringPolicy,
    GlobalSettings,
    User,
)
from txwtf.version import version as TXWTF_VERSION

logger = logging.getLogger(__name__)


# Setting var names (flat, namespaced, parent_id IS NULL).
_VAR_LOCAL_DOMAIN = "federation.local_domain"
_VAR_ENABLED = "federation.enabled"
_VAR_PEERING_POLICY = "federation.peering_policy"
_VAR_SIGNING_PRIVATE_PEM = "federation.signing_private_pem"

SUPPORTED_OBJECT_TYPES = [
    "post",
    "reply",
    "dm",
    "reaction",
    "user",
    "group",
    "hashtag",
    "currency",
    "swap_rate",
    "price",
    "trust",
]

SUPPORTED_ACTIVITIES = [
    "Create",
    "Update",
    "Delete",
    "Announce",
    "Like",
    "Follow",
    "Tip",
    "Swap",
]

SIGNATURE_ALG = "ed25519"


# ---------------------------------------------------------------------------
# Low-level flat-setting access (bypasses the permissioned settings layer)
# ---------------------------------------------------------------------------


async def _fed_get(session: AsyncSession, var: str) -> Optional[str]:
    row = (
        await session.exec(
            select(GlobalSettings).where(
                GlobalSettings.var == var,
                GlobalSettings.parent_id == None,  # noqa: E711
            )
        )
    ).first()
    return row.val if row is not None else None


async def _fed_set(
    session: AsyncSession, var: str, val: str, do_commit: bool = True
) -> GlobalSettings:
    row = (
        await session.exec(
            select(GlobalSettings).where(
                GlobalSettings.var == var,
                GlobalSettings.parent_id == None,  # noqa: E711
            )
        )
    ).first()
    if row is None:
        row = GlobalSettings(var=var, val=str(val))
        session.add(row)
    else:
        row.val = str(val)
        row.modified_time = datetime.now(timezone.utc)
    if do_commit:
        await session.commit()
        await session.refresh(row)
    return row


# ---------------------------------------------------------------------------
# Local domain & federation config
# ---------------------------------------------------------------------------


async def get_local_domain(session: AsyncSession) -> str:
    """Return this deployment's home domain.

    Precedence: the ``federation.local_domain`` setting, then the
    ``TXWTF_LOCAL_DOMAIN`` environment variable, then the default.
    """
    val = await _fed_get(session, _VAR_LOCAL_DOMAIN)
    if val:
        return val
    return config("TXWTF_LOCAL_DOMAIN", default=FEDERATION_LOCAL_DOMAIN)


async def set_local_domain(
    session: AsyncSession, domain: str, do_commit: bool = True
) -> str:
    domain = (domain or "").strip().lower()
    if not domain:
        raise FederationError(
            ErrorCode.FederationLocalDomainUnset, "Local domain cannot be empty"
        )
    await _fed_set(session, _VAR_LOCAL_DOMAIN, domain, do_commit=do_commit)
    return domain


async def is_federation_enabled(session: AsyncSession) -> bool:
    val = await _fed_get(session, _VAR_ENABLED)
    if val is None:
        env = os.environ.get("TXWTF_FEDERATION_ENABLED")
        if env is not None:
            return env.strip().lower() in ("1", "true", "yes")
        return bool(int(FEDERATION_ENABLED))
    return val.strip().lower() in ("1", "true", "yes")


async def set_federation_enabled(
    session: AsyncSession, enabled: bool, do_commit: bool = True
) -> bool:
    await _fed_set(session, _VAR_ENABLED, "1" if enabled else "0", do_commit=do_commit)
    return enabled


async def get_peering_policy(session: AsyncSession) -> str:
    val = await _fed_get(session, _VAR_PEERING_POLICY)
    return val or FEDERATION_PEERING_POLICY


async def set_peering_policy(
    session: AsyncSession, policy: str, do_commit: bool = True
) -> str:
    if policy not in ("open", "allowlist", "closed"):
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope,
            f"Invalid peering policy: {policy}",
        )
    await _fed_set(session, _VAR_PEERING_POLICY, policy, do_commit=do_commit)
    return policy


# ---------------------------------------------------------------------------
# Signing keys (Ed25519)
# ---------------------------------------------------------------------------


def _public_pem(private_key: Ed25519PrivateKey) -> str:
    return (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )


def key_fingerprint(public_pem: str) -> str:
    """Stable short fingerprint of a public key (first 16 hex of sha256)."""
    digest = hashlib.sha256(public_pem.strip().encode("utf-8")).hexdigest()
    return digest[:16]


def build_key_id(domain: str, public_pem: str) -> str:
    """Construct a key id of the form ``<domain>/keys/<fingerprint>``."""
    return f"{domain}/keys/{key_fingerprint(public_pem)}"


async def _load_private_key(session: AsyncSession) -> Optional[Ed25519PrivateKey]:
    pem = await _fed_get(session, _VAR_SIGNING_PRIVATE_PEM)
    if not pem:
        return None
    return serialization.load_pem_private_key(pem.encode("utf-8"), password=None)


async def get_or_create_signing_key(
    session: AsyncSession, do_commit: bool = True
) -> Tuple[Ed25519PrivateKey, str]:
    """Return ``(private_key, public_pem)`` generating a new keypair if needed."""
    private_key = await _load_private_key(session)
    if private_key is None:
        private_key = Ed25519PrivateKey.generate()
        pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode("ascii")
        await _fed_set(session, _VAR_SIGNING_PRIVATE_PEM, pem, do_commit=do_commit)
    return private_key, _public_pem(private_key)


async def get_public_key_pem(session: AsyncSession) -> str:
    _, public_pem = await get_or_create_signing_key(session)
    return public_pem


async def get_key_id(session: AsyncSession) -> str:
    domain = await get_local_domain(session)
    public_pem = await get_public_key_pem(session)
    return build_key_id(domain, public_pem)


# ---------------------------------------------------------------------------
# Object identity, digests, and signed envelopes
# ---------------------------------------------------------------------------


def make_object_id(origin_domain: str, obj_type: str, obj_uuid: str = None) -> str:
    """Build a globally-unique, immutable Object-ID.

    Format: ``<origin-domain>/<type>/<uuid>``.
    """
    if obj_uuid is None:
        obj_uuid = str(uuid.uuid4())
    return f"{origin_domain}/{obj_type}/{obj_uuid}"


def _canonical_bytes(obj: Any) -> bytes:
    """Deterministic JSON serialization for signing/digesting."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode(
        "utf-8"
    )


def content_digest(payload: Any) -> str:
    """Return ``sha256:<hex>`` over a canonical serialization of ``payload``."""
    digest = hashlib.sha256(_canonical_bytes(payload)).hexdigest()
    return f"sha256:{digest}"


def _envelope_signing_bytes(envelope: Dict[str, Any]) -> bytes:
    unsigned = {k: v for k, v in envelope.items() if k != "signature"}
    return _canonical_bytes(unsigned)


def build_envelope(
    *,
    object_id: str,
    origin: str,
    activity: str,
    obj_type: str,
    actor: Optional[str] = None,
    audience: Optional[List[str]] = None,
    payload: Optional[Dict[str, Any]] = None,
    ref: Optional[str] = None,
    ttl: int = 6,
    created_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Construct an unsigned federation envelope.

    The envelope carries Usenet-style routing headers (``path``, ``hops``,
    ``ttl``) and an integrity ``digest`` of the payload.
    """
    if created_at is None:
        created_at = datetime.now(timezone.utc)
    envelope: Dict[str, Any] = {
        "object_id": object_id,
        "origin": origin,
        "activity": activity,
        "type": obj_type,
        "actor": actor,
        "audience": audience or ["public"],
        "created_at": created_at.astimezone(timezone.utc).isoformat(),
        "path": [origin],
        "hops": 0,
        "ttl": int(ttl),
        "ref": ref,
        "digest": content_digest(payload or {}),
    }
    if payload is not None:
        envelope["payload"] = payload
    return envelope


# Envelope fields no relay changes. The origin signs these, so a relayed
# envelope still proves who authored it after every hop has re-signed the
# routing fields (``path``, ``hops``, ``ttl``). The payload is covered through
# ``digest``, which propagation checks against the payload.
ORIGIN_SIGNED_FIELDS = (
    "object_id",
    "origin",
    "activity",
    "type",
    "actor",
    "audience",
    "created_at",
    "ref",
    "digest",
)


def _origin_signing_bytes(envelope: Dict[str, Any]) -> bytes:
    return _canonical_bytes({k: envelope.get(k) for k in ORIGIN_SIGNED_FIELDS})


def sign_envelope(
    envelope: Dict[str, Any], private_key: Ed25519PrivateKey, key_id: str
) -> Dict[str, Any]:
    """Attach an Ed25519 signature over the canonical envelope bytes.

    When the signer is the envelope's origin it also attaches
    ``origin_signature`` over :data:`ORIGIN_SIGNED_FIELDS`. A relay signing
    with its own key keeps the origin's signature as it is.
    """
    envelope = dict(envelope)
    origin = (envelope.get("origin") or "").strip().lower()
    if origin and signer_domain_from_key_id(key_id) == origin:
        envelope["origin_signature"] = {
            "key_id": key_id,
            "alg": SIGNATURE_ALG,
            "sig": base64.b64encode(
                private_key.sign(_origin_signing_bytes(envelope))
            ).decode("ascii"),
        }
    signature = private_key.sign(_envelope_signing_bytes(envelope))
    envelope["signature"] = {
        "key_id": key_id,
        "alg": SIGNATURE_ALG,
        "sig": base64.b64encode(signature).decode("ascii"),
    }
    return envelope


def verify_envelope(envelope: Dict[str, Any], public_pem: str) -> bool:
    """Verify an envelope's Ed25519 signature against ``public_pem``.

    Returns ``True`` when valid, ``False`` for any signature mismatch. Raises
    :class:`FederationError` when the envelope is structurally invalid.
    """
    sig_block = envelope.get("signature")
    if not isinstance(sig_block, dict) or "sig" not in sig_block:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope, "Envelope is not signed"
        )
    if sig_block.get("alg", SIGNATURE_ALG) != SIGNATURE_ALG:
        raise FederationError(
            ErrorCode.FederationInvalidSignature,
            f"Unsupported signature algorithm: {sig_block.get('alg')}",
        )
    try:
        public_key = serialization.load_pem_public_key(public_pem.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise FederationError(
            ErrorCode.FederationKeyNotFound, f"Invalid public key: {exc}"
        )
    if not isinstance(public_key, Ed25519PublicKey):
        raise FederationError(
            ErrorCode.FederationKeyNotFound, "Public key is not Ed25519"
        )
    try:
        signature = base64.b64decode(sig_block["sig"])
    except Exception:  # noqa: BLE001
        raise FederationError(
            ErrorCode.FederationInvalidSignature, "Signature is not valid base64"
        )
    try:
        public_key.verify(signature, _envelope_signing_bytes(envelope))
        return True
    except InvalidSignature:
        return False


def verify_origin_signature(envelope: Dict[str, Any], public_pem: str) -> bool:
    """Whether ``origin_signature`` is the origin's valid signature over
    :data:`ORIGIN_SIGNED_FIELDS`, checked against ``public_pem``."""
    sig_block = envelope.get("origin_signature")
    if not isinstance(sig_block, dict) or not sig_block.get("sig"):
        return False
    if sig_block.get("alg", SIGNATURE_ALG) != SIGNATURE_ALG:
        return False
    try:
        public_key = serialization.load_pem_public_key(public_pem.encode("utf-8"))
        signature = base64.b64decode(sig_block["sig"])
    except Exception:  # noqa: BLE001
        return False
    if not isinstance(public_key, Ed25519PublicKey):
        return False
    try:
        public_key.verify(signature, _origin_signing_bytes(envelope))
        return True
    except InvalidSignature:
        return False


# ---------------------------------------------------------------------------
# Origin authority — bind self-asserted attribution to the authenticated peer
# ---------------------------------------------------------------------------


def address_domain(address: Optional[str]) -> Optional[str]:
    """Return the lowercased domain of an ``@user@domain`` / ``user@domain``
    address, or ``None`` when it carries no domain part."""
    if not address:
        return None
    a = str(address).lstrip("@")
    if "@" not in a:
        return None
    return a.rsplit("@", 1)[1].strip().lower() or None


def object_id_origin(object_id: Optional[str]) -> Optional[str]:
    """Return the origin-domain segment of an ``<origin>/<type>/<uuid>``
    Object-ID (lowercased), or ``None`` when it is unset/malformed."""
    if not object_id or "/" not in str(object_id):
        return None
    return str(object_id).split("/", 1)[0].strip().lower() or None


def verify_origin_authority(
    envelope: Dict[str, Any],
    *,
    verified_peer_domain: Optional[str],
    origin_public_key: Optional[str] = None,
) -> None:
    """Bind an inbound envelope's self-asserted ``origin`` to the peer that
    actually delivered (and signed) it.

    ``verified_peer_domain`` is the domain of the peer authenticated by the
    signature-verification path — ``_verify_peer_request`` for S2S control
    requests, or the envelope-signature ``key_id`` (:func:`signer_domain_from_key_id`)
    for pushed activities. It is the only trustworthy answer to *who actually
    sent this*; the envelope's ``origin`` / ``object_id`` fields are
    attacker-controlled and must not be trusted on their own.

    Enforcement:

    * ``origin`` must be present and must equal the Object-ID's origin segment —
      an object's identity binds its origin, so a relay cannot re-attribute an
      existing object without minting a fresh (and unrelated) Object-ID.
    * When ``origin`` equals the delivering peer this is a **direct** delivery and
      the transport/envelope signature already proves authorship.
    * Otherwise the delivery is a **relay/transit**: the envelope must evidence a
      genuine route — ``origin`` at the head of ``path`` and the delivering peer
      present on ``path`` (a hop may only vouch for a route it is itself on) —
      and carry the origin's own ``origin_signature``, which must verify
      against ``origin_public_key``. The route alone is self-asserted by the
      relaying peer, so it cannot prove authorship. Callers resolve the key
      with :func:`check_origin_authority`; without one a relay is refused.

    When ``verified_peer_domain`` is falsy (no authenticated peer to bind
    against, e.g. an internal call) only the origin/Object-ID consistency is
    enforced. Raises :class:`FederationError` (``FederationAuthorityViolation``)
    on any mismatch.
    """
    origin = (envelope.get("origin") or "").strip().lower()
    if not origin:
        raise FederationError(
            ErrorCode.FederationAuthorityViolation, "Envelope has no origin"
        )
    oid_origin = object_id_origin(envelope.get("object_id"))
    if oid_origin is not None and oid_origin != origin:
        raise FederationError(
            ErrorCode.FederationAuthorityViolation,
            f"Object-ID origin {oid_origin} does not match envelope origin {origin}",
        )
    vpd = (verified_peer_domain or "").strip().lower()
    if not vpd:
        return  # no authenticated peer supplied — consistency only
    if origin == vpd:
        return  # direct delivery: transport signature proves authorship
    # Relay/transit: the delivering peer must be on a route that starts at the
    # claimed origin, and the origin itself must have signed the object. The
    # route is self-asserted by the relaying peer, so it is not proof on its
    # own: a trusted peer could forge [victim, itself].
    path = [str(d).strip().lower() for d in (envelope.get("path") or []) if d]
    if not path or path[0] != origin:
        raise FederationError(
            ErrorCode.FederationAuthorityViolation,
            f"Origin {origin} is not the head of the relay path (signer {vpd})",
        )
    if vpd not in path:
        raise FederationError(
            ErrorCode.FederationAuthorityViolation,
            f"Relaying peer {vpd} is not on the envelope path",
        )
    sig_block = envelope.get("origin_signature")
    sig_key_id = sig_block.get("key_id") if isinstance(sig_block, dict) else None
    try:
        sig_domain = signer_domain_from_key_id(sig_key_id or "")
    except FederationError:
        sig_domain = None
    if sig_domain != origin:
        raise FederationError(
            ErrorCode.FederationAuthorityViolation,
            f"Relayed envelope from {origin} has no origin signature",
        )
    if not origin_public_key or not verify_origin_signature(
        envelope, origin_public_key
    ):
        raise FederationError(
            ErrorCode.FederationAuthorityViolation,
            f"Relayed envelope's origin signature does not verify for {origin}",
        )


# Origin keys for relayed envelopes. A relay receiver may not peer with the
# origin, so the key named by ``origin_signature.key_id`` is fetched from the
# origin itself (``https://<origin>/federation/keys/<fingerprint>``, over
# HTTPS, so the origin's own domain vouches for it) and checked against the
# fingerprint in the key id. Fetched keys are cached per process.
_ORIGIN_KEY_TTL_SECONDS = 24 * 3600
_ORIGIN_KEY_FAILURE_TTL_SECONDS = 60
_ORIGIN_KEY_MAX_BYTES = 16 * 1024
_origin_key_cache: Dict[str, Tuple[Optional[str], float]] = {}
_KEY_DOMAIN_RE = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)+"
)
_KEY_FP_RE = re.compile(r"[0-9a-f]{16}")

# Optional ``async fetch(url) -> dict | None`` used instead of an HTTPS GET.
# Tests route it over the in-process ASGI mesh; production leaves it None.
_key_fetch_transport = None


def set_key_fetch_transport(fn) -> None:
    """Install (or clear) the transport used to fetch origin keys."""
    global _key_fetch_transport
    _key_fetch_transport = fn


def reset_origin_key_cache() -> None:
    _origin_key_cache.clear()


async def _fetch_key_document(url: str) -> Optional[Dict[str, Any]]:
    if _key_fetch_transport is not None:
        return await _key_fetch_transport(url)
    from txwtf.core import net_guard

    resp = await net_guard.safe_get(
        url, max_bytes=_ORIGIN_KEY_MAX_BYTES, allow_schemes=("https",)
    )
    if resp.status_code != 200:
        return None
    return resp.json()


async def resolve_origin_key(session: AsyncSession, key_id: str) -> Optional[str]:
    """The public key PEM for ``key_id`` (``<domain>/keys/<fingerprint>``).

    Our own key, then a known peer's key when its fingerprint matches, then a
    cached or freshly fetched key published by the domain itself. Returns
    ``None`` for a blocked domain, a malformed key id, or a key that cannot be
    fetched or does not match its fingerprint.
    """
    try:
        domain = signer_domain_from_key_id(key_id)
    except FederationError:
        return None
    fingerprint = key_id.rsplit("/", 1)[-1]
    if key_id != f"{domain}/keys/{fingerprint}":
        return None
    # Both end up in a URL we fetch, so allow only a hostname and a hex
    # fingerprint (no userinfo, port, path or query smuggled in).
    if not _KEY_DOMAIN_RE.fullmatch(domain) or not _KEY_FP_RE.fullmatch(fingerprint):
        return None

    if domain == (await get_local_domain(session) or "").strip().lower():
        pem = await get_public_key_pem(session)
        return pem if key_fingerprint(pem) == fingerprint else None

    peer = await get_peer(session, domain)
    if peer is not None:
        if peer.status == FederatedPeerStatus.BLOCKED:
            return None
        if peer.public_key and key_fingerprint(peer.public_key) == fingerprint:
            return peer.public_key

    now = time.monotonic()
    cached = _origin_key_cache.get(key_id)
    if cached is not None:
        pem, expires = cached
        if now < expires:
            return pem

    pem = None
    try:
        doc = await _fetch_key_document(
            f"https://{domain}/federation/keys/{fingerprint}"
        )
        candidate = doc.get("public_key") if isinstance(doc, dict) else None
        if (
            isinstance(candidate, str)
            and key_fingerprint(candidate) == fingerprint
            and (doc.get("key_id") or "").strip().lower() == key_id
        ):
            pem = candidate
    except Exception as exc:  # noqa: BLE001 -- unreachable or malformed origin
        logger.info("Could not fetch origin key %s: %s", key_id, exc)
    ttl = _ORIGIN_KEY_TTL_SECONDS if pem else _ORIGIN_KEY_FAILURE_TTL_SECONDS
    _origin_key_cache[key_id] = (pem, now + ttl)
    return pem


async def check_origin_authority(
    session: AsyncSession,
    envelope: Dict[str, Any],
    verified_peer_domain: Optional[str] = None,
) -> None:
    """:func:`verify_origin_authority`, resolving the origin's key for a
    relayed envelope (see :func:`resolve_origin_key`)."""
    origin = (envelope.get("origin") or "").strip().lower()
    vpd = (verified_peer_domain or "").strip().lower()
    origin_public_key = None
    if vpd and origin and origin != vpd:
        sig_block = envelope.get("origin_signature")
        key_id = sig_block.get("key_id") if isinstance(sig_block, dict) else None
        if isinstance(key_id, str):
            origin_public_key = await resolve_origin_key(
                session, key_id.strip().lower()
            )
    verify_origin_authority(
        envelope,
        verified_peer_domain=vpd,
        origin_public_key=origin_public_key,
    )


# ---------------------------------------------------------------------------
# Signed pull-requests (RFC 9421-lite) for authenticated GET endpoints
# ---------------------------------------------------------------------------

# HTTP header names carrying the detached request signature.
REQUEST_KEY_ID_HEADER = "x-txwtf-key-id"
REQUEST_DATE_HEADER = "x-txwtf-date"
REQUEST_SIGNATURE_HEADER = "x-txwtf-signature"


def signer_domain_from_key_id(key_id: str) -> str:
    """Extract the signing domain from a ``<domain>/keys/<fp>`` key id."""
    if not key_id or "/" not in key_id:
        raise FederationError(
            ErrorCode.FederationKeyNotFound, f"Malformed key id: {key_id!r}"
        )
    return key_id.split("/", 1)[0].strip().lower()


def request_signing_bytes(
    method: str, path: str, date_str: str, body_sha256: str = ""
) -> bytes:
    """Canonical bytes signed for an authenticated peer request.

    Binds the HTTP method, request path, a timestamp, and (for requests with a
    body) the SHA-256 hex digest of the raw body, so a captured signature cannot
    be replayed against a different resource, body, or indefinitely.
    """
    canonical = f"{method.upper()}\n{path}\n{date_str}\n{body_sha256}"
    return canonical.encode("utf-8")


def sign_request(
    method: str,
    path: str,
    private_key: Ed25519PrivateKey,
    key_id: str,
    date_str: Optional[str] = None,
    body_sha256: str = "",
) -> Dict[str, str]:
    """Return the signed-request headers a peer attaches to a control call."""
    if date_str is None:
        date_str = datetime.now(timezone.utc).isoformat()
    signature = private_key.sign(
        request_signing_bytes(method, path, date_str, body_sha256)
    )
    return {
        REQUEST_KEY_ID_HEADER: key_id,
        REQUEST_DATE_HEADER: date_str,
        REQUEST_SIGNATURE_HEADER: base64.b64encode(signature).decode("ascii"),
    }


def verify_request_sig(
    method: str,
    path: str,
    date_str: str,
    sig_b64: str,
    public_pem: str,
    body_sha256: str = "",
) -> bool:
    """Verify a detached request signature against ``public_pem``."""
    try:
        public_key = serialization.load_pem_public_key(public_pem.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise FederationError(
            ErrorCode.FederationKeyNotFound, f"Invalid public key: {exc}"
        )
    if not isinstance(public_key, Ed25519PublicKey):
        raise FederationError(
            ErrorCode.FederationKeyNotFound, "Public key is not Ed25519"
        )
    try:
        signature = base64.b64decode(sig_b64)
    except Exception:  # noqa: BLE001
        raise FederationError(
            ErrorCode.FederationInvalidSignature, "Signature is not valid base64"
        )
    try:
        public_key.verify(
            signature, request_signing_bytes(method, path, date_str, body_sha256)
        )
        return True
    except InvalidSignature:
        return False


def body_sha256_hex(raw_body: bytes) -> str:
    """SHA-256 hex digest of a raw request body for signature binding."""
    return hashlib.sha256(raw_body or b"").hexdigest()


# ---------------------------------------------------------------------------
# Discovery documents
# ---------------------------------------------------------------------------


def peer_origin(federation_base_url: Optional[str]) -> str:
    """Return a peer's origin (``https://<peer>``) from its federation base URL.

    ``federation_base_url`` points at the peer's federation API
    (``https://<peer>/federation``); callers append API paths like ``/inbox``
    to it directly. Rooted paths such as ``/.well-known/txwtf`` live at the
    origin, so strip a trailing ``/federation`` before appending them.
    """
    base = (federation_base_url or "").rstrip("/")
    if base.endswith("/federation"):
        base = base[: -len("/federation")]
    return base


async def build_descriptor(session: AsyncSession) -> Dict[str, Any]:
    """Build the ``.well-known/txwtf`` federation descriptor."""
    domain = await get_local_domain(session)
    key_id = await get_key_id(session)
    base = f"https://{domain}"
    return {
        "software": FEDERATION_SOFTWARE,
        "version": TXWTF_VERSION,
        "domain": domain,
        "federation_enabled": await is_federation_enabled(session),
        "federation_api_base": f"{base}/federation",
        "signing_key_endpoint": f"{base}/federation/keys/{key_fingerprint(await get_public_key_pem(session))}",  # noqa: E501
        "key_id": key_id,
        "supported_object_types": SUPPORTED_OBJECT_TYPES,
        "supported_activities": SUPPORTED_ACTIVITIES,
        "peering_policy": await get_peering_policy(session),
        # Whether this domain will broker logins for peers, so a peer can tell
        # before asking. Imported locally: fed_auth imports this module.
        "federated_auth": await _federated_auth_descriptor(session, base),
        "well_known": {
            "webfinger": f"{base}/.well-known/webfinger",
            "descriptor": f"{base}/.well-known/txwtf",
        },
    }


async def _federated_auth_descriptor(
    session: AsyncSession, base: str
) -> Dict[str, Any]:
    from txwtf.core import fed_auth

    return {
        "enabled": await fed_auth.is_auth_enabled(session),
        "metadata": f"{base}/federation/auth/metadata",
        "client_registration_endpoint": (f"{base}{fed_auth.CLIENT_REGISTRATION_PATH}"),
    }


def _parse_acct(resource: str) -> Tuple[str, str]:
    """Parse ``acct:user@domain`` -> ``(user, domain)``."""
    res = resource.strip()
    if res.startswith("acct:"):
        res = res[len("acct:") :]
    if res.startswith("@"):
        res = res[1:]
    if "@" not in res:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope,
            f"Invalid acct resource: {resource}",
        )
    local, _, domain = res.rpartition("@")
    return local, domain.lower()


async def build_webfinger(session: AsyncSession, resource: str) -> Dict[str, Any]:
    """Resolve ``acct:user@domain`` to a WebFinger JRD (RFC 7033).

    Only local accounts on this deployment's domain are resolved.
    """
    username, req_domain = _parse_acct(resource)
    local_domain = await get_local_domain(session)
    if req_domain != local_domain:
        raise FederationError(
            ErrorCode.FederationPeerNotFound,
            f"Domain {req_domain} is not served here",
        )
    user = (await session.exec(select(User).where(User.username == username))).first()
    if user is None:
        raise FederationError(
            ErrorCode.FederationPeerNotFound,
            f"No such account: {username}@{local_domain}",
        )
    base = f"https://{local_domain}"
    return {
        "subject": f"acct:{username}@{local_domain}",
        "aliases": [
            f"{base}/app/profile/{user.id}",
            f"{base}/federation/actor/{username}",
        ],
        "links": [
            {
                "rel": "self",
                "type": "application/activity+json",
                "href": f"{base}/federation/actor/{username}",
            },
            {
                "rel": "http://webfinger.net/rel/profile-page",
                "type": "text/html",
                "href": f"{base}/app/profile/{user.id}",
            },
        ],
    }


def federated_address(local_name: str, domain: str, sigil: str = "@") -> str:
    """Render a federated address such as ``@alice@tx.wtf`` or ``$SCRIP@tx.wtf``."""
    name = local_name.lstrip("@!#$")
    return f"{sigil}{name}@{domain}"


# ---------------------------------------------------------------------------
# Peer registry helpers (minimal CRUD)
# ---------------------------------------------------------------------------


async def get_peer(session: AsyncSession, domain: str) -> Optional[FederatedPeer]:
    return (
        await session.exec(
            select(FederatedPeer).where(FederatedPeer.domain == domain.lower())
        )
    ).first()


async def list_peers(
    session: AsyncSession, status: Optional[FederatedPeerStatus] = None
) -> List[FederatedPeer]:
    stmt = select(FederatedPeer)
    if status is not None:
        stmt = stmt.where(FederatedPeer.status == status)
    return list((await session.exec(stmt)).all())


async def add_peer(
    session: AsyncSession,
    domain: str,
    *,
    base_trust: Decimal = Decimal("0.5"),
    status: FederatedPeerStatus = FederatedPeerStatus.PENDING,
    federation_base_url: Optional[str] = None,
    public_key: Optional[str] = None,
    public_key_id: Optional[str] = None,
    peering_policy: FederationPeeringPolicy = FederationPeeringPolicy.PUSH_PULL,
    subscribed_categories: Optional[str] = None,
    do_commit: bool = True,
) -> FederatedPeer:
    """Register a new peer domain.

    The effective trust is initialized to the admin-set base trust; it is
    refined over time by behavior collectors (see ``txwtf/core/trust.py``).
    """
    domain = domain.strip().lower()
    if not domain:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope, "Peer domain cannot be empty"
        )
    existing = await get_peer(session, domain)
    if existing is not None:
        raise FederationError(
            ErrorCode.FederationPeerExists, f"Peer already exists: {domain}"
        )
    base_trust = _clamp_trust(base_trust)
    peer = FederatedPeer(
        domain=domain,
        status=status,
        peering_policy=peering_policy,
        federation_base_url=federation_base_url,
        public_key=public_key,
        public_key_id=public_key_id,
        subscribed_categories=subscribed_categories,
        base_trust=base_trust,
        effective_trust=base_trust,
    )
    session.add(peer)
    if do_commit:
        await session.commit()
        await session.refresh(peer)
    return peer


async def set_peer_status(
    session: AsyncSession,
    domain: str,
    status: FederatedPeerStatus,
    do_commit: bool = True,
) -> FederatedPeer:
    peer = await get_peer(session, domain)
    if peer is None:
        raise FederationError(
            ErrorCode.FederationPeerNotFound, f"No such peer: {domain}"
        )
    peer.status = status
    session.add(peer)
    if do_commit:
        await session.commit()
        await session.refresh(peer)

    # Withdrawing trust has to withdraw access, not merely stop new logins:
    # anyone signed in through this peer keeps a live local session otherwise.
    # Deliberately after the commit, so the status change lands even if the
    # cleanup does not.
    if status in (FederatedPeerStatus.SUSPENDED, FederatedPeerStatus.BLOCKED):
        from txwtf.core import fed_auth

        try:
            provider = await fed_auth.get_provider(session, domain)
            if provider is not None and provider.enabled:
                await fed_auth.set_provider_enabled(session, domain, False)
            ended = await fed_auth.suspend_provider_identities(session, domain)
            if ended:
                logger.info(
                    "Peer %s %s: ended %s brokered session(s)",
                    domain,
                    status.value,
                    ended,
                )
        except Exception:  # noqa: BLE001
            logger.warning(
                "Could not terminate brokered sessions for peer %s",
                domain,
                exc_info=True,
            )
    return peer


def _clamp_trust(value: Decimal) -> Decimal:
    value = Decimal(value)
    if value < Decimal("0"):
        return Decimal("0")
    if value > Decimal("1"):
        return Decimal("1")
    return value
