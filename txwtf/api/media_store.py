"""Encrypted media store API (see docs/roadmap/ENCRYPTED_MEDIA_STORE.md).

User-authenticated endpoints for uploading opaque client-encrypted media and
managing per-recipient key grants. The server stores only ciphertext and sealed
CEK blobs; it never sees plaintext or keys.

- ``POST   /media/encrypted``                     — upload ciphertext + owner grant.
- ``GET    /media/encrypted/{id}``                — download ciphertext (access-gated;
  streamed, with HEAD and single byte ranges).
- ``GET    /media/encrypted/{id}/meta``           — non-secret metadata.
- ``GET    /media/encrypted/{id}/grant``          — caller's own sealed CEK.
- ``POST   /media/encrypted/{id}/grants``         — grant viewers (owner).
- ``GET    /media/encrypted/{id}/grants``         — list current grants (owner).
- ``DELETE /media/encrypted/{id}/grants/{grantee}`` — revoke a viewer (owner).
- ``POST   /media/encrypted/{id}/rotate``         — rotate CEK + re-issue grants (owner).
- ``DELETE /media/encrypted/{id}``                — delete object (owner).

NOTE: this module must NOT use ``from __future__ import annotations`` — FastAPI
needs live ``Annotated[..., Depends(...)]`` metadata to wire the JWT dependency.
"""

import json
import logging
from typing import Annotated, Optional

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.background import BackgroundTask

from txwtf.api.blob_response import blob_response
from txwtf.core import media_federation, media_store
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.model import MediaKeyGrant, UserFile

logger = logging.getLogger(__name__)


# Map media-store error codes to HTTP status codes.
_ERROR_STATUS = {
    ErrorCode.MediaObjectNotFound: 404,
    ErrorCode.MediaNotEncrypted: 409,
    ErrorCode.MediaAccessDenied: 403,
    ErrorCode.MediaGrantNotFound: 404,
    ErrorCode.MediaGrantExists: 409,
    ErrorCode.MediaSizeLimitExceeded: 413,
    ErrorCode.MediaInvalidInput: 400,
    ErrorCode.MediaVersionConflict: 409,
    ErrorCode.AccessDenied: 403,
    ErrorCode.InvalidInput: 400,
}


def _grant_dict(grant: MediaKeyGrant) -> dict:
    return {
        "grantee": grant.grantee,
        "grantee_domain": grant.grantee_domain,
        "grantee_identity_key_id": grant.grantee_identity_key_id,
        "wrap_algorithm": grant.wrap_algorithm,
        "cek_version": grant.cek_version,
    }


def _object_meta(obj: UserFile) -> dict:
    return {
        "id": obj.id,
        "owner_user_id": obj.user_id,
        "original_name": obj.original_name,
        "file_size": obj.file_size,
        "checksum_sha256": obj.checksum_sha256,
        "encryption_algorithm": obj.encryption_algorithm,
        "encryption_nonce": obj.encryption_nonce,
        "cek_version": obj.cek_version,
    }


# Read the upload body in 1 MiB chunks so an oversized payload is rejected
# mid-stream instead of being fully buffered into memory first.
_UPLOAD_READ_CHUNK = 1024 * 1024


def _relay_ciphertext(
    request: Request, remote: media_federation.RemoteCiphertext, headers: dict
) -> Response:
    """Answer with the origin's ciphertext pull (an open RemoteCiphertext).

    The origin's status (200, 206 or 416) and its Content-Length,
    Content-Range, Accept-Ranges and ETag go out with ``headers``; a GET's
    body streams through as it arrives, and the pull is released when it
    ends. A 416 drops Content-Disposition, as ``blob_response`` does.
    """
    headers = {**headers, **remote.headers}
    if remote.status_code == 416:
        headers.pop("Content-Disposition", None)
        headers.pop("content-length", None)
        return Response(
            status_code=416, headers=headers, background=BackgroundTask(remote.aclose)
        )
    if request.method == "HEAD":
        return Response(
            status_code=remote.status_code,
            headers=headers,
            media_type="application/octet-stream",
            background=BackgroundTask(remote.aclose),
        )
    # The body releases the pull when it ends; the background task also
    # covers a body that never started (the client went away first).
    return StreamingResponse(
        remote.aiter_bytes(),
        status_code=remote.status_code,
        headers=headers,
        media_type="application/octet-stream",
        background=BackgroundTask(remote.aclose),
    )


async def _read_upload_capped(file: UploadFile, max_bytes: int) -> bytes:
    """Read an upload into memory, aborting once ``max_bytes`` is exceeded.

    A plain ``await file.read()`` buffers the entire request body into memory
    with no bound -- a trivial denial-of-service. This reads in chunks and
    raises the media-store size-limit error (mapped to HTTP 413) the moment the
    cap is passed, without ever materializing the oversized payload.
    """
    chunks: list = []
    total = 0
    while True:
        chunk = await file.read(_UPLOAD_READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise media_store.MediaStoreError(
                ErrorCode.MediaSizeLimitExceeded,
                f"encrypted media exceeds the maximum size of {max_bytes} bytes",
            )
        chunks.append(chunk)
    return b"".join(chunks)


def get_media_store_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Create the user-facing encrypted-media-store router."""
    from txwtf.api import JWTBearer, map_txwtf_errors
    from txwtf.core.storage import get_storage_backend

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)
    router = APIRouter(
        tags=["media-store"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Forbidden"},
            404: {"description": "Not found"},
            409: {"description": "Conflict"},
            413: {"description": "Payload Too Large"},
        },
    )

    def _storage():
        try:
            return get_storage_backend()
        except RuntimeError:
            raise HTTPException(503, "Storage backend not available")

    @router.post("/media/encrypted")
    async def upload_encrypted(
        token_payload: Annotated[dict, Depends(jwt)] = None,
        file: UploadFile = File(...),
        original_name: str = Form(...),
        checksum_sha256: str = Form(...),
        encryption_algorithm: str = Form(...),
        encryption_nonce: str = Form(...),
        self_wrapped_cek: str = Form(...),
        grantee_identity_key_id: Optional[str] = Form(default=None),
        description: Optional[str] = Form(default=None),
    ):
        """Upload encrypted media ciphertext and register the owner self-grant."""
        user_id = token_payload["user_id"]
        storage = _storage()
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreUploadAsUser],
            ) as session:
                # Cap the read at the configured ceiling so a huge upload is
                # aborted mid-stream rather than buffered whole into memory.
                max_bytes = await media_store.encrypted_media_max_bytes(session)
                ciphertext = await _read_upload_capped(file, max_bytes)
                obj = await media_store.create_encrypted_object(
                    session,
                    owner_user_id=user_id,
                    storage=storage,
                    ciphertext=ciphertext,
                    original_name=original_name,
                    checksum_sha256=checksum_sha256,
                    encryption_algorithm=encryption_algorithm,
                    encryption_nonce=encryption_nonce,
                    self_wrapped_cek=self_wrapped_cek,
                    grantee_identity_key_id=grantee_identity_key_id,
                    description=description,
                )
                return _object_meta(obj)

    # ------------------------------------------------------------------
    # Federated inbound grants (encrypted media shared by a remote owner).
    #
    # NOTE: these static-prefix ``/federated`` routes MUST be declared before
    # the ``/media/encrypted/{object_id}`` routes below. Otherwise the int
    # path param greedily matches ``federated`` and returns 422 instead of
    # dispatching here.
    # ------------------------------------------------------------------
    _FED_ERROR_STATUS = dict(_ERROR_STATUS)
    _FED_ERROR_STATUS[ErrorCode.MediaFederationDisabled] = 403
    _FED_ERROR_STATUS[ErrorCode.MediaRemoteGranteeRequired] = 400

    @router.get("/media/encrypted/federated")
    async def list_federated_grants(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """List encrypted media objects a remote owner has shared with me."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_FED_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreReadAsUser],
            ) as session:
                rows = await media_federation.list_remote_media_grants(session, user_id)
                return {"grants": [media_federation._grant_meta(r) for r in rows]}

    @router.get("/media/encrypted/federated/{grant_id}")
    async def get_federated_grant(
        grant_id: int,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Return my inbound federated grant's metadata + sealed CEK.

        Open ``wrapped_cek`` locally with ``TxwtfE2EE.unsealCek`` and fetch the
        ciphertext via the ``/blob`` endpoint to decrypt.
        """
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_FED_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreReadAsUser],
            ) as session:
                row = await media_federation.get_remote_media_grant(
                    session, grant_id, user_id
                )
                meta = media_federation._grant_meta(row)
                meta["wrapped_cek"] = row.wrapped_cek
                return meta

    @router.head("/media/encrypted/federated/{grant_id}/blob", include_in_schema=False)
    @router.get("/media/encrypted/federated/{grant_id}/blob")
    async def get_federated_blob(
        grant_id: int,
        request: Request,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Pull the ciphertext for a federated grant from its origin domain.

        Streamed through as the origin sends it, never read whole. A HEAD is
        a HEAD to the origin. ``Range`` and ``If-Range`` go on the origin's
        signed request, and its 206 or 416 and ``Content-Range`` come back
        as they are (an origin without ranges answers 200 with the whole
        ciphertext).
        """
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_FED_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreReadAsUser],
            ) as session:
                row = await media_federation.get_remote_media_grant(
                    session, grant_id, user_id
                )
                remote = await media_federation.open_remote_ciphertext(
                    session,
                    row,
                    method=request.method,
                    range_header=request.headers.get("range"),
                    if_range=request.headers.get("if-range"),
                )
                return _relay_ciphertext(
                    request,
                    remote,
                    {
                        "X-Cek-Version": str(row.cek_version),
                        "X-Encryption-Algorithm": row.encryption_algorithm or "",
                        "X-Encryption-Nonce": row.encryption_nonce or "",
                        "Content-Disposition": ("attachment; filename=encrypted.bin"),
                    },
                )

    @router.get("/media/encrypted/{object_id}/meta")
    async def get_meta(
        object_id: int,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Return non-secret metadata (owner or any current grantee)."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreReadAsUser],
            ) as session:
                if not await media_store.can_read(session, object_id, user_id):
                    raise HTTPException(403, "No access to this media object")
                obj = await media_store.get_object(session, object_id)
                return _object_meta(obj)

    @router.get("/media/encrypted/{object_id}/grant")
    async def get_my_grant(
        object_id: int,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Return the caller's own sealed CEK for the current version."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreReadAsUser],
            ) as session:
                obj = await media_store.get_object(session, object_id)
                grant = await media_store.get_caller_grant(
                    session, object_id, media_store.local_grantee(user_id)
                )
                if grant is None:
                    raise HTTPException(403, "No grant for the current version")
                return {
                    "wrapped_cek": grant.wrapped_cek,
                    "wrap_algorithm": grant.wrap_algorithm,
                    "cek_version": grant.cek_version,
                    "encryption_algorithm": obj.encryption_algorithm,
                    "encryption_nonce": obj.encryption_nonce,
                    "grantee_identity_key_id": grant.grantee_identity_key_id,
                }

    @router.head("/media/encrypted/{object_id}", include_in_schema=False)
    @router.get("/media/encrypted/{object_id}")
    async def download_encrypted(
        object_id: int,
        request: Request,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Download the ciphertext (owner or a current-version grantee only).

        Streamed from storage. HEAD answers the size, and one byte range gets
        206 (txwtf.api.blob_response). There is no ETag, so ``If-Range`` never
        holds: a rotation stores a new blob, and ``X-Cek-Version`` names it.
        """
        user_id = token_payload["user_id"]
        storage = _storage()
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreReadAsUser],
            ) as session:
                if not await media_store.can_read(session, object_id, user_id):
                    raise HTTPException(403, "No access to this media object")
                obj = await media_store.get_object(session, object_id)
                headers = {
                    "X-Cek-Version": str(obj.cek_version),
                    "X-Encryption-Algorithm": obj.encryption_algorithm or "",
                    "X-Encryption-Nonce": obj.encryption_nonce or "",
                    "Content-Disposition": "attachment; filename=encrypted.bin",
                }
                return await blob_response(
                    request,
                    lambda: media_store.open_ciphertext(storage, obj),
                    media_type="application/octet-stream",
                    headers=headers,
                )

    @router.post("/media/encrypted/{object_id}/grants")
    async def add_grants(
        object_id: int,
        body: dict,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Grant one or more viewers (owner only).

        Body: ``{"grants": [{"grantee": "user:8", "wrapped_cek": "<b64>",
        "grantee_identity_key_id": "...", "grantee_domain": null}, ...]}``
        """
        user_id = token_payload["user_id"]
        grants = body.get("grants")
        if not isinstance(grants, list) or not grants:
            raise HTTPException(400, "grants must be a non-empty list")
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreGrantAsUser],
            ) as session:
                created = await media_store.add_grants(
                    session,
                    media_object_id=object_id,
                    owner_user_id=user_id,
                    grants=grants,
                )
                result = {"added": [_grant_dict(g) for g in created]}

        # Relay any federated grants to the grantees' home domains over the
        # signed S2S transport (best-effort; the local grant is already stored).
        federated = [
            g for g in created if media_federation.is_federated_grantee(g.grantee)
        ]
        if federated:
            dispatched = []
            async with get_session(engine, user_id=SYSTEM_USER_ID) as fed_session:
                for g in federated:
                    try:
                        await media_federation.send_remote_media_grant(
                            fed_session,
                            media_object_id=object_id,
                            owner_user_id=user_id,
                            grantee_actor=g.grantee,
                            wrapped_cek=g.wrapped_cek,
                            wrap_algorithm=g.wrap_algorithm,
                            grantee_identity_key_id=g.grantee_identity_key_id,
                        )
                        dispatched.append(g.grantee)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Federated media grant dispatch to %s failed: %s",
                            g.grantee,
                            exc,
                        )
            result["federated_dispatched"] = dispatched
        return result

    @router.get("/media/encrypted/{object_id}/grants")
    async def list_grants(
        object_id: int,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """List grants at the current CEK version (owner only)."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreGrantAsUser],
            ) as session:
                grants = await media_store.list_grants(
                    session, media_object_id=object_id, owner_user_id=user_id
                )
                obj = await media_store.get_object(session, object_id)
                return {
                    "cek_version": obj.cek_version,
                    "grants": [_grant_dict(g) for g in grants],
                }

    @router.delete("/media/encrypted/{object_id}/grants/{grantee:path}")
    async def revoke_grant(
        object_id: int,
        grantee: str,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Revoke a viewer's grants (owner only). Follow with a rotate."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreGrantAsUser],
            ) as session:
                removed = await media_store.revoke_grant(
                    session,
                    media_object_id=object_id,
                    owner_user_id=user_id,
                    grantee=grantee,
                )
                return {"revoked": removed}

    @router.post("/media/encrypted/{object_id}/rotate")
    async def rotate(
        object_id: int,
        token_payload: Annotated[dict, Depends(jwt)] = None,
        file: UploadFile = File(...),
        checksum_sha256: str = Form(...),
        encryption_algorithm: str = Form(...),
        encryption_nonce: str = Form(...),
        grants: str = Form(...),
    ):
        """Rotate the CEK: re-upload ciphertext and re-issue all grants.

        ``grants`` is a JSON array (form field) that MUST include the owner's
        own self-grant (``user:<owner_id>``).
        """
        user_id = token_payload["user_id"]
        try:
            grant_list = json.loads(grants)
        except (ValueError, TypeError):
            raise HTTPException(400, "grants must be a JSON array")
        if not isinstance(grant_list, list) or not grant_list:
            raise HTTPException(400, "grants must be a non-empty JSON array")
        storage = _storage()
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreUploadAsUser],
            ) as session:
                # Cap the read at the configured ceiling so a huge upload is
                # aborted mid-stream rather than buffered whole into memory.
                max_bytes = await media_store.encrypted_media_max_bytes(session)
                ciphertext = await _read_upload_capped(file, max_bytes)
                obj = await media_store.rotate_cek(
                    session,
                    media_object_id=object_id,
                    owner_user_id=user_id,
                    storage=storage,
                    ciphertext=ciphertext,
                    checksum_sha256=checksum_sha256,
                    encryption_algorithm=encryption_algorithm,
                    encryption_nonce=encryption_nonce,
                    grants=grant_list,
                )
                return _object_meta(obj)

    @router.delete("/media/encrypted/{object_id}")
    async def delete_object(
        object_id: int,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Delete an encrypted media object and all its grants (owner only)."""
        user_id = token_payload["user_id"]
        storage = _storage()
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.MediaStoreUploadAsUser],
            ) as session:
                await media_store.delete_object(
                    session,
                    storage=storage,
                    media_object_id=object_id,
                    owner_user_id=user_id,
                )
                return {"deleted": True}

    return router
