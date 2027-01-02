"""Federation discovery & key endpoints (see docs/roadmap/FEDERATION.md).

This router exposes the *identity & discovery* surface other domains use to
find and authenticate this deployment:

- ``GET /.well-known/txwtf`` — federation descriptor (software, API base,
  signing key, supported types, peering policy).
- ``GET /.well-known/webfinger`` — WebFinger (RFC 7033) account resolution.
- ``GET /federation/keys/{fingerprint}`` — the published Ed25519 public signing
  key for envelope verification and key rotation.

All endpoints are public and unauthenticated; they never expose private key
material.
"""

import logging
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Annotated

import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import federation as fed
from txwtf.core import propagation as prop
from txwtf.core import trust
from txwtf.core import fed_value
from txwtf.core import fed_search
from txwtf.core import fed_routing
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.defaults import FEDERATION_REQUEST_MAX_SKEW_SECONDS
from txwtf.core.errors import FederationError
from txwtf.core.model import FederatedPeer, FederatedPeerStatus

logger = logging.getLogger(__name__)


# Map federation error codes to HTTP status codes.
_ERROR_STATUS = {
    ErrorCode.FederationDisabled: 403,
    ErrorCode.FederationLocalDomainUnset: 400,
    ErrorCode.FederationPeerNotFound: 404,
    ErrorCode.FederationPeerExists: 409,
    ErrorCode.FederationPeerBlocked: 403,
    ErrorCode.FederationPeerSuspended: 403,
    ErrorCode.FederationUntrustedPeer: 403,
    ErrorCode.FederationInvalidSignature: 401,
    ErrorCode.FederationKeyNotFound: 401,
    ErrorCode.FederationInvalidEnvelope: 400,
    ErrorCode.FederationLoopDetected: 409,
    ErrorCode.FederationResourceLimitExceeded: 413,
    ErrorCode.FederationAuthorityViolation: 403,
    ErrorCode.FederationObjectUnavailable: 502,
    # Phase 9 cross-domain value & swap codes.
    ErrorCode.FederationCurrencyUnsupported: 422,
    ErrorCode.FederationTransferLimitExceeded: 429,
    ErrorCode.FederationReserveLimitExceeded: 429,
    ErrorCode.FederationSwapRateUnavailable: 422,
    ErrorCode.FederationTransferNotFound: 404,
    # Phase 11 federated-search code.
    ErrorCode.FederationRateLimited: 429,
    # Federated authentication (docs/roadmap/FEDERATED_AUTH.md).
    ErrorCode.FederationAuthDisabled: 403,
    ErrorCode.FederationAuthProviderNotFound: 404,
    ErrorCode.FederationAuthProviderExists: 409,
    ErrorCode.FederationAuthStateInvalid: 400,
    ErrorCode.FederationAuthTokenInvalid: 401,
    ErrorCode.FederationAuthIssuerMismatch: 502,
    ErrorCode.FederationAuthProvisioningDenied: 403,
    ErrorCode.FederationAuthUpstreamError: 502,
    ErrorCode.FederationAuthIdentityDisabled: 403,
}


def _http_exc(err: FederationError) -> HTTPException:
    code = err.args[0] if err.args else None
    msg = err.args[1] if len(err.args) > 1 else "Federation error"
    return HTTPException(status_code=_ERROR_STATUS.get(code, 400), detail=msg)


def _dec_str(value) -> str:
    """Serialize a Decimal without trailing zeros or scientific notation."""
    return format(Decimal(str(value)).normalize(), "f")


async def verify_peer_request(
    session, request: Request, method: str, path: str, raw_body: bytes = b""
) -> FederatedPeer:
    """Authenticate a server-to-server request by its detached Ed25519 signature.

    Checks the signature headers, rejects stale timestamps (replay), resolves
    the signer to a registered peer, requires that peer to be ``active`` and
    above the trust floor, and demotes trust on a signature failure.

    Module-level rather than a closure so every S2S surface -- this router and
    the federated-auth router -- authenticates by identical rules. One copy is
    the point: a second implementation is a second place to get it wrong.
    """
    key_id = request.headers.get(fed.REQUEST_KEY_ID_HEADER)
    date_str = request.headers.get(fed.REQUEST_DATE_HEADER)
    sig = request.headers.get(fed.REQUEST_SIGNATURE_HEADER)
    if not key_id or not date_str or not sig:
        raise FederationError(
            ErrorCode.FederationInvalidSignature,
            "Missing request signature headers",
        )
    dt = prop._parse_dt(date_str)
    if dt is None:
        raise FederationError(
            ErrorCode.FederationInvalidEnvelope, "Invalid request date"
        )
    skew = abs((datetime.now(timezone.utc) - dt).total_seconds())
    if skew > int(FEDERATION_REQUEST_MAX_SKEW_SECONDS):
        raise FederationError(
            ErrorCode.FederationInvalidSignature, "Request signature expired"
        )
    signer = fed.signer_domain_from_key_id(key_id)
    peer = await fed.get_peer(session, signer)
    if peer is None:
        raise FederationError(
            ErrorCode.FederationPeerNotFound, f"Unknown peer: {signer}"
        )
    if peer.status == FederatedPeerStatus.BLOCKED:
        raise FederationError(
            ErrorCode.FederationPeerBlocked, f"Peer is blocked: {signer}"
        )
    if peer.status != FederatedPeerStatus.ACTIVE:
        raise FederationError(
            ErrorCode.FederationPeerSuspended, f"Peer not active: {signer}"
        )
    if not peer.public_key:
        raise FederationError(
            ErrorCode.FederationKeyNotFound, f"Peer has no key: {signer}"
        )
    body_digest = fed.body_sha256_hex(raw_body) if raw_body else ""
    if not fed.verify_request_sig(
        method, path, date_str, sig, peer.public_key, body_digest
    ):
        await trust.record_signature_failure(session, peer)
        raise FederationError(
            ErrorCode.FederationInvalidSignature,
            f"Invalid request signature from {signer}",
        )
    if not trust.passes_trust_gate(peer.effective_trust):
        raise FederationError(
            ErrorCode.FederationUntrustedPeer,
            f"Peer below trust floor: {signer}",
        )
    return peer


def get_federation_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Create the public federation discovery/key + server-to-server router."""

    router = APIRouter(
        tags=["federation"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Forbidden"},
            404: {"description": "Not found"},
        },
    )

    async def _require_enabled(session) -> None:
        if not await fed.is_federation_enabled(session):
            raise FederationError(
                ErrorCode.FederationDisabled, "Federation is disabled on this domain"
            )

    async def _verify_peer_request(
        session, request: Request, method: str, path: str, raw_body: bytes = b""
    ) -> FederatedPeer:
        return await verify_peer_request(session, request, method, path, raw_body)

    @router.get("/.well-known/txwtf")
    async def federation_descriptor():
        """Return the federation descriptor for this domain."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            descriptor = await fed.build_descriptor(session)
        return JSONResponse(content=descriptor)

    @router.get("/.well-known/webfinger")
    async def webfinger(
        resource: str = Query(..., description="acct:user@domain to resolve"),
    ):
        """Resolve an ``acct:user@domain`` resource to its actor links."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                doc = await fed.build_webfinger(session, resource)
            except FederationError as e:
                code, msg = e.args[0], e.args[1]
                if code == ErrorCode.FederationPeerNotFound:
                    raise HTTPException(status_code=404, detail=msg)
                raise HTTPException(status_code=400, detail=msg)
        return JSONResponse(content=doc, media_type="application/jrd+json")

    @router.get("/federation/keys/{fingerprint}")
    async def federation_key(fingerprint: str):
        """Return the published public signing key for ``fingerprint``."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            public_pem = await fed.get_public_key_pem(session)
            key_id = await fed.get_key_id(session)
        if fed.key_fingerprint(public_pem) != fingerprint:
            raise HTTPException(status_code=404, detail="Unknown key fingerprint")
        return {
            "key_id": key_id,
            "alg": fed.SIGNATURE_ALG,
            "public_key": public_pem,
        }

    # -- Server-to-server protocol -----------------------------------------

    @router.post("/federation/inbox")
    async def federation_inbox(request: Request):
        """Receive a signed activity (push). Verify → dedup → trust gate →
        idempotent apply → (lazy cache) → compute relay targets."""
        try:
            envelope = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Body is not valid JSON")
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                local_domain = await fed.get_local_domain(session)
                result = await prop.process_inbound(
                    session, envelope, local_domain=local_domain
                )
            except FederationError as e:
                raise _http_exc(e)
        return result

    @router.post("/federation/offer")
    async def federation_offer(request: Request):
        """Usenet ``IHAVE``: a peer offers Object-IDs; we reply with the subset
        we do not yet have (``SENDME``)."""
        raw = await request.body()
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Body is not valid JSON")
        object_ids = body.get("object_ids", [])
        if not isinstance(object_ids, list):
            raise HTTPException(status_code=400, detail="object_ids must be a list")
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                await _verify_peer_request(
                    session, request, "POST", "/federation/offer", raw
                )
                wanted = [
                    oid
                    for oid in object_ids
                    if isinstance(oid, str) and not await prop.seen_object(session, oid)
                ]
            except FederationError as e:
                raise _http_exc(e)
        return {"sendme": wanted}

    @router.post("/federation/subscribe")
    async def federation_subscribe(request: Request):
        """Establish/refresh a peer feed subscription (categories the peer
        wants pushed to it)."""
        raw = await request.body()
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Body is not valid JSON")
        categories = body.get("categories")
        active = bool(body.get("active", True))
        if categories is not None and not isinstance(categories, str):
            if isinstance(categories, list):
                categories = ",".join(str(c) for c in categories)
            else:
                raise HTTPException(
                    status_code=400, detail="categories must be a string or list"
                )
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                peer = await _verify_peer_request(
                    session, request, "POST", "/federation/subscribe", raw
                )
                sub = await prop.upsert_subscription(
                    session, peer.domain, categories, active=active
                )
            except FederationError as e:
                raise _http_exc(e)
            return {
                "peer": peer.domain,
                "categories": sub.categories,
                "active": sub.active,
            }

    @router.post("/federation/routes")
    async def federation_routes_advertise(request: Request):
        """Receive a peer's path-vector route advertisements (BGP-inspired).

        Authenticated as a signed peer request. The body is
        ``{"advertisements": [{"dest", "as_path", "origin", "withdrawn"}, ...]}``.
        Each advertisement teaches this domain how to reach ``dest`` through the
        advertising neighbor; loops (our domain already on the ``as_path``) and
        over-long paths are rejected, and the affected destinations' best paths
        are recomputed. In reply we return *our* advertisements so the exchange
        is bidirectional."""
        raw = await request.body()
        try:
            body = json.loads(raw)
        except Exception:
            raise HTTPException(status_code=400, detail="Body is not valid JSON")
        advertisements = body.get("advertisements", [])
        if not isinstance(advertisements, list):
            raise HTTPException(status_code=400, detail="advertisements must be a list")
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                peer = await _verify_peer_request(
                    session, request, "POST", "/federation/routes", raw
                )
                summary = await fed_routing.import_advertisements(
                    session,
                    from_peer_domain=peer.domain,
                    advertisements=advertisements,
                )
                ours = await fed_routing.build_advertisements(
                    session, to_peer_domain=peer.domain
                )
            except FederationError as e:
                raise _http_exc(e)
            return {"imported": summary, "advertisements": ours}

    @router.get("/federation/routes")
    async def federation_routes_list(request: Request):
        """Serve this domain's current route advertisements to a peer.

        Authenticated as a signed peer request. Returns the advertisements this
        domain would push to the requesting neighbor (itself plus best routes,
        with split-horizon/poison-reverse applied) so peers can pull routing
        state during anti-entropy."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                peer = await _verify_peer_request(
                    session, request, "GET", "/federation/routes"
                )
                ours = await fed_routing.build_advertisements(
                    session, to_peer_domain=peer.domain
                )
            except FederationError as e:
                raise _http_exc(e)
            return {"advertisements": ours}

    @router.get("/federation/object/{object_id:path}")
    async def federation_object(object_id: str, request: Request):
        """Fetch a single object body (pull / lazy cache fill)."""
        path = f"/federation/object/{object_id}"
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                await _verify_peer_request(session, request, "GET", path)
            except FederationError as e:
                raise _http_exc(e)
            obj = await prop.get_object(session, object_id)
            # Non-public objects answer exactly like missing ones.
            if not prop.is_pull_servable(obj):
                raise HTTPException(status_code=404, detail="Unknown object")
            return JSONResponse(content=json.loads(obj.envelope))

    @router.get("/federation/thread/{object_id:path}")
    async def federation_thread(object_id: str, request: Request):
        """Fetch a thread/conversation (root object plus its direct replies)."""
        path = f"/federation/thread/{object_id}"
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                await _verify_peer_request(session, request, "GET", path)
            except FederationError as e:
                raise _http_exc(e)
            root = await prop.get_object(session, object_id)
            if not prop.is_pull_servable(root):
                raise HTTPException(status_code=404, detail="Unknown object")
            replies = await prop.list_thread_replies(session, object_id)
            return {
                "root": json.loads(root.envelope),
                "replies": [json.loads(r.envelope) for r in replies],
            }

    @router.get("/federation/anti-entropy")
    async def federation_anti_entropy(
        request: Request,
        since: str = Query(None, description="ISO timestamp watermark"),
        limit: int = Query(prop.ANTI_ENTROPY_LIMIT),
        types: str = Query(None, description="Comma-separated object types"),
    ):
        """Gossip sync: list Object-IDs received since a watermark so a peer can
        pull anything it missed during an outage. Lists only public posts,
        replies and reactions (:data:`propagation.PULL_OBJECT_TYPES`)."""
        path = "/federation/anti-entropy"
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                await _verify_peer_request(session, request, "GET", path)
            except FederationError as e:
                raise _http_exc(e)
            since_dt = prop._parse_dt(since) if since else None
            obj_types = (
                [t.strip().lower() for t in types.split(",") if t.strip()]
                if types
                else None
            )
            objects = await prop.list_objects_since(
                session, since_dt, limit=limit, obj_types=obj_types
            )
            return {
                "object_ids": [o.object_id for o in objects],
                "watermark": (objects[-1].received_at.isoformat() if objects else None),
            }

    @router.get("/federation/search")
    async def federation_search(
        request: Request,
        q: str = Query(..., description="Search query"),
        types: str = Query(None, description="Comma-separated object types"),
        limit: int = Query(None, description="Max results"),
    ):
        """Return this domain's **public** locally-originated content matching a
        peer's query (the peer-facing side of federated search).

        Authenticated as a signed peer request, subject to the trust gate and a
        per-peer inbound rate limit. Only public content is ever returned;
        private/group/follower-only objects are never federated in search."""
        path = "/federation/search"
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                peer = await _verify_peer_request(session, request, "GET", path)
                await fed_search.check_search_rate(session, peer.domain)
                obj_types = (
                    [t.strip() for t in types.split(",") if t.strip()]
                    if types
                    else None
                )
                results = await fed_search.search_local_public(
                    session, q, obj_types=obj_types, limit=limit
                )
            except FederationError as e:
                raise _http_exc(e)
            return {"results": results, "count": len(results)}

    @router.post("/federation/transfer")
    async def federation_transfer(request: Request):
        """Receive a signed cross-domain value transfer (Phase 9).

        The request is authenticated as a signed peer request (detached Ed25519
        headers over the raw body) *and* the transfer envelope's own signature
        is verified against the peer's published key, then the recipient is
        credited idempotently and a signed receipt returned."""
        raw = await request.body()
        try:
            envelope = json.loads(raw)
        except Exception:
            raise HTTPException(status_code=400, detail="Body is not valid JSON")
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                peer = await _verify_peer_request(
                    session, request, "POST", "/federation/transfer", raw
                )
                # The transfer envelope must itself be signed by the peer.
                if not fed.verify_envelope(envelope, peer.public_key):
                    await trust.record_signature_failure(session, peer)
                    raise FederationError(
                        ErrorCode.FederationInvalidSignature,
                        "Transfer envelope signature invalid",
                    )
                receipt = await fed_value.receive_transfer(session, envelope, peer)
            except FederationError as e:
                raise _http_exc(e)
        return receipt

    # -- E2EE cross-domain (Phase E4) --------------------------------------

    @router.get("/federation/e2ee/prekeys/{username}")
    async def federation_e2ee_prekeys(username: str, request: Request):
        """Serve a **local** user's X3DH prekey bundle to a peer (consumes one
        one-time prekey). Public key material only; authenticated as a signed
        peer request and subject to the trust gate."""
        from txwtf.core import e2ee_federation
        from txwtf.core.errors import E2EEError

        path = f"/federation/e2ee/prekeys/{username}"
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                await _verify_peer_request(session, request, "GET", path)
            except FederationError as e:
                raise _http_exc(e)
            try:
                return await e2ee_federation.serve_prekey_bundle(session, username)
            except E2EEError as e:
                code = e.args[0] if e.args else None
                msg = e.args[1] if len(e.args) > 1 else "E2EE error"
                status = 404 if code == ErrorCode.E2EEKeysNotFound else 409
                raise HTTPException(status_code=status, detail=msg)

    @router.post("/federation/e2ee/dm")
    async def federation_e2ee_dm(request: Request):
        """Receive a signed, opaque encrypted DM relayed from a peer (Phase E4).

        Authenticated as a signed peer request (detached Ed25519 headers over
        the raw body) *and* the ``EncryptedDM`` envelope's own signature is
        verified against the peer's published key. The opaque payload is stored
        for the local recipient and a notification is raised; the body is never
        decrypted."""
        from txwtf.core import e2ee_federation
        from txwtf.core.errors import E2EEError

        raw = await request.body()
        try:
            envelope = json.loads(raw)
        except Exception:
            raise HTTPException(status_code=400, detail="Body is not valid JSON")
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                peer = await _verify_peer_request(
                    session, request, "POST", "/federation/e2ee/dm", raw
                )
                if not fed.verify_envelope(envelope, peer.public_key):
                    await trust.record_signature_failure(session, peer)
                    raise FederationError(
                        ErrorCode.FederationInvalidSignature,
                        "Encrypted DM envelope signature invalid",
                    )
            except FederationError as e:
                raise _http_exc(e)
            try:
                # Bind the DM's claimed sender/origin to the authenticated
                # relaying peer (the immediate hop whose request we verified).
                record = await e2ee_federation.relay_or_receive_encrypted_dm(
                    session, envelope, verified_peer_domain=peer.domain
                )
            except FederationError as e:
                raise _http_exc(e)
            except E2EEError as e:
                code = e.args[0] if e.args else None
                msg = e.args[1] if len(e.args) > 1 else "E2EE error"
                status = _ERROR_STATUS.get(code, 400)
                raise HTTPException(status_code=status, detail=msg)
            return {"accepted": True, **record}

    # ------------------------------------------------------------------
    # Encrypted media store — federated grants + ciphertext pull (M4).
    # See docs/roadmap/ENCRYPTED_MEDIA_STORE.md.
    # ------------------------------------------------------------------
    _MEDIA_ERROR_STATUS = {
        ErrorCode.MediaObjectNotFound: 404,
        ErrorCode.MediaNotEncrypted: 409,
        ErrorCode.MediaAccessDenied: 403,
        ErrorCode.MediaGrantNotFound: 404,
        ErrorCode.MediaGrantExists: 409,
        ErrorCode.MediaSizeLimitExceeded: 413,
        ErrorCode.MediaInvalidInput: 400,
        ErrorCode.MediaVersionConflict: 409,
        ErrorCode.MediaFederationDisabled: 403,
        ErrorCode.MediaRemoteGranteeRequired: 400,
    }

    @router.post("/federation/media/grant")
    async def federation_media_grant(request: Request):
        """Receive a signed, opaque encrypted-media grant relayed from a peer.

        Authenticated as a signed peer request (detached Ed25519 headers over
        the raw body) *and* the ``EncryptedMediaGrant`` envelope's own signature
        is verified against the peer's published key. The opaque wrapped CEK +
        blob reference are stored for the local grantee and a notification is
        raised; the CEK/plaintext is never touched."""
        from txwtf.core import media_federation
        from txwtf.core.errors import MediaStoreError

        raw = await request.body()
        try:
            envelope = json.loads(raw)
        except Exception:
            raise HTTPException(status_code=400, detail="Body is not valid JSON")
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                peer = await _verify_peer_request(
                    session, request, "POST", "/federation/media/grant", raw
                )
                if not fed.verify_envelope(envelope, peer.public_key):
                    await trust.record_signature_failure(session, peer)
                    raise FederationError(
                        ErrorCode.FederationInvalidSignature,
                        "Media grant envelope signature invalid",
                    )
            except FederationError as e:
                raise _http_exc(e)
            try:
                # Bind the grant's claimed owner/origin to the authenticated
                # relaying peer (the immediate hop whose request we verified).
                record = await media_federation.receive_remote_media_grant(
                    session, envelope, verified_peer_domain=peer.domain
                )
            except FederationError as e:
                raise _http_exc(e)
            except MediaStoreError as e:
                code = e.args[0] if e.args else None
                msg = e.args[1] if len(e.args) > 1 else "Media store error"
                status = _MEDIA_ERROR_STATUS.get(code, 400)
                raise HTTPException(status_code=status, detail=msg)
            return {
                "accepted": True,
                "object_id": record.object_id,
                "grant_id": record.id,
            }

    @router.head("/federation/media/blob/{object_id}", include_in_schema=False)
    @router.get("/federation/media/blob/{object_id}")
    async def federation_media_blob(
        object_id: int,
        request: Request,
        cek_version: int = Query(...),
        for_: str = Query(..., alias="for"),
    ):
        """Serve opaque ciphertext for an authorized remote grantee (M4).

        Authenticated as a signed peer request (signed for the method it
        uses, GET or HEAD); the origin authorizes strictly against the real
        ``MediaKeyGrant`` for the requesting peer's domain + the named grantee
        + CEK version, then streams the ciphertext from storage. HEAD answers
        the size, and one byte range gets 206 (an unsatisfiable one 416), as
        on ``/media/encrypted/{id}`` (txwtf.api.blob_response); with no ETag,
        ``If-Range`` never holds. The plaintext/CEK is never touched by any
        domain in the path."""
        from txwtf.api.blob_response import blob_response
        from txwtf.core import media_federation, media_store
        from txwtf.core.errors import MediaStoreError
        from txwtf.core.storage import get_storage_backend

        path = f"/federation/media/blob/{object_id}"
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                peer = await _verify_peer_request(
                    session, request, request.method, path
                )
            except FederationError as e:
                raise _http_exc(e)
            try:
                storage = get_storage_backend()
            except RuntimeError:
                raise HTTPException(503, "Storage backend not available")
            try:
                obj = await media_federation.authorize_ciphertext_pull(
                    session,
                    media_object_id=object_id,
                    cek_version=cek_version,
                    requester_domain=peer.domain,
                    grantee_actor=for_,
                )
            except MediaStoreError as e:
                code = e.args[0] if e.args else None
                msg = e.args[1] if len(e.args) > 1 else "Media store error"
                status = _MEDIA_ERROR_STATUS.get(code, 400)
                raise HTTPException(status_code=status, detail=msg)
            return await blob_response(
                request,
                lambda: media_store.open_ciphertext(storage, obj),
                media_type="application/octet-stream",
                headers={
                    "X-Cek-Version": str(cek_version),
                    "Content-Disposition": "attachment; filename=encrypted.bin",
                },
            )

    @router.get("/federation/swap-rates")
    async def federation_swap_rates(request: Request):
        """Return the published currency-swap rates this domain honors."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                await _require_enabled(session)
                rates = await fed_value.list_swap_rates(session)
            except FederationError as e:
                raise _http_exc(e)
            return {
                "rates": [
                    {
                        "from_currency": r.from_currency,
                        "to_currency": r.to_currency,
                        "rate": _dec_str(r.rate),
                        "spread": _dec_str(r.spread),
                        "enabled": r.enabled,
                        "effective_at": (
                            r.effective_at.isoformat() if r.effective_at else None
                        ),
                    }
                    for r in rates
                    if r.enabled
                ]
            }

    # ------------------------------------------------------------------
    # User-facing wallet endpoints (Phase 9 follow-up)
    #
    # These let an authenticated *user* initiate and inspect their own
    # cross-domain transfers. They wrap ``fed_value.send_transfer`` (escrow →
    # signed Transfer envelope → POST to the peer's ``/federation/transfer`` →
    # settle on receipt / refund on failure) so a wallet UI can send value to
    # ``user@remote.domain`` without any server-to-server credentials.
    # ------------------------------------------------------------------
    from txwtf.api import JWTBearer, map_txwtf_errors

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)

    def _transfer_out(record) -> dict:
        return {
            "object_id": record.object_id,
            "direction": record.direction,
            "status": (
                record.status.value
                if hasattr(record.status, "value")
                else record.status
            ),
            "sender": record.sender,
            "recipient": record.recipient,
            "sender_domain": record.sender_domain,
            "recipient_domain": record.recipient_domain,
            "currency": record.currency,
            "amount": _dec_str(record.amount),
            "memo": record.memo,
            "credited_currency": record.credited_currency,
            "credited_amount": (
                _dec_str(record.credited_amount)
                if record.credited_amount is not None
                else None
            ),
            "swap_rate": (
                _dec_str(record.swap_rate) if record.swap_rate is not None else None
            ),
            "receipt_id": record.receipt_id,
            "error": record.error,
            "created_time": (
                record.created_time.isoformat() if record.created_time else None
            ),
            "settled_time": (
                record.settled_time.isoformat() if record.settled_time else None
            ),
        }

    @router.post("/wallet/federation/transfer")
    async def wallet_federation_transfer(
        body: dict,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Initiate a cross-domain transfer from the authenticated user.

        Body: ``{"to_actor": "user@remote.domain", "amount": "10", "currency":
        "SCRIP", "memo": "..."}``. The sender actor is derived from the logged-in
        user's username and this domain, so a user can only spend from their own
        wallet.
        """
        user_id = token_payload["user_id"]
        to_actor = str(body.get("to_actor") or "").strip()
        currency = str(body.get("currency") or "").strip()
        memo = body.get("memo")
        if not to_actor or not currency:
            raise HTTPException(
                status_code=400, detail="to_actor and currency are required"
            )
        try:
            amount = Decimal(str(body.get("amount")))
        except (InvalidOperation, TypeError, ValueError):
            raise HTTPException(status_code=400, detail="amount must be a number")

        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                await _require_enabled(session)
                from txwtf.core.model import User

                user = await session.get(User, user_id)
                if user is None or not user.username:
                    raise HTTPException(status_code=404, detail="User not found")
                local_domain = await fed.get_local_domain(session)
                from_actor = f"{user.username}@{local_domain}"
                record = await fed_value.send_transfer(
                    session,
                    from_user_id=user_id,
                    from_actor=from_actor,
                    to_actor=to_actor,
                    amount=amount,
                    currency=currency,
                    memo=memo,
                )
                return _transfer_out(record)

    @router.get("/wallet/federation/transfers")
    async def wallet_federation_transfers(
        token_payload: Annotated[dict, Depends(jwt)] = None,
        limit: int = Query(default=50, ge=1, le=200),
    ):
        """List the authenticated user's own outbound cross-domain transfers."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                from txwtf.core.model import User

                user = await session.get(User, user_id)
                if user is None or not user.username:
                    raise HTTPException(status_code=404, detail="User not found")
                local_domain = await fed.get_local_domain(session)
                from_actor = f"{user.username}@{local_domain}"
                records = await fed_value.list_transfers(
                    session, direction="out", sender=from_actor, limit=limit
                )
                return {"transfers": [_transfer_out(r) for r in records]}

    return router
