"""End-to-end-encryption key-directory API (see docs/roadmap/E2EE.md).

User-authenticated endpoints backing the zero-knowledge key directory that the
client-side X3DH + Double Ratchet implementation relies on:

- ``POST   /e2ee/keys``            — publish / rotate identity + signed prekey +
                                     one-time prekey pool.
- ``POST   /e2ee/keys/one-time``   — replenish the one-time prekey pool.
- ``GET    /e2ee/keys/me``         — the caller's own published public keys.
- ``GET    /e2ee/keys/identity/{user_id}`` — a user's identity keys only
                                     (no prekeys; consumes nothing).
- ``GET    /e2ee/keys/{username}`` — fetch another user's X3DH prekey bundle
                                     (consumes one one-time prekey).
- ``GET/PUT/DELETE /e2ee/backup``  — the passphrase-wrapped PRIVATE key backup
                                     blob (opaque to the server).
- ``POST   /e2ee/devices``         — register a device (or claim device 1, the
                                     legacy identity).
- ``GET    /e2ee/devices``         — the caller's devices.
- ``POST   /e2ee/devices/{id}/keys`` — rotate one device's signed prekey or add
                                     to its one-time prekeys.
- ``DELETE /e2ee/devices/{id}``    — revoke a device without the account key.
- ``POST/GET /e2ee/devices/{id}/messages`` — opaque blobs for one of the
                                     caller's own devices (linking).
- ``PUT    /e2ee/account``         — set the account key, box key and a signed
                                     device list (first time, rotation, reset).
- ``PUT    /e2ee/account/devices`` — upload a newer signed device list.
- ``GET    /e2ee/account[/{username}]`` — an account's key and signed list.
- ``GET    /e2ee/keys/{username}?devices=all`` — every active device's bundle.
- ``POST   /e2ee/dm/messages/keys`` — ``rewrap-v2`` keys for the caller's own
                                     devices.
- ``POST   /e2ee/dm/conversations/{id}/read`` — one device's read receipts.

The DM calls take ``device_id`` (query) or ``X-E2EE-Device`` (header): the
caller's device making the call. Without it they act as device 1.

The single-device ``/e2ee/keys`` endpoints act on device 1 (see
docs/roadmap/MULTI_DEVICE_E2EE.md).

The server only ever stores public keys and an opaque, passphrase-wrapped
backup it holds no key for. It never sees a plaintext private key or a message.

NOTE: this module must NOT use ``from __future__ import annotations`` — FastAPI
needs live ``Annotated[..., Depends(...)]`` metadata to wire the JWT dependency.
"""

import logging
from contextlib import asynccontextmanager
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import e2ee_keys
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_session
from txwtf.core.errors import E2EEDeviceMismatchError

logger = logging.getLogger(__name__)


# Map E2EE error codes to HTTP status codes.
_ERROR_STATUS = {
    ErrorCode.E2EEKeysNotFound: 404,
    ErrorCode.E2EEBundleUnavailable: 409,
    ErrorCode.E2EEInvalidKeyMaterial: 400,
    ErrorCode.E2EEBackupNotFound: 404,
    ErrorCode.E2EEIdentityMismatch: 409,
    # Phase E2 encrypted-DM codes.
    ErrorCode.E2EEMessageNotFound: 404,
    ErrorCode.E2EEKeyNotReleased: 402,
    ErrorCode.E2EEConversationNotEncrypted: 409,
    ErrorCode.E2EERecipientKeyMissing: 400,
    ErrorCode.ConversationAccessDenied: 403,
    ErrorCode.InvalidInput: 400,
    # Phase E4 cross-domain (federated) encrypted-DM codes.
    ErrorCode.E2EEFederationDisabled: 403,
    ErrorCode.E2EERemoteRecipientRequired: 400,
    ErrorCode.E2EELocalRecipientRequired: 400,
    ErrorCode.E2EERemoteBundleUnavailable: 502,
    ErrorCode.FederationPeerNotFound: 404,
    ErrorCode.FederationPeerBlocked: 403,
    ErrorCode.FederationPeerSuspended: 403,
    ErrorCode.FederationInvalidEnvelope: 400,
    ErrorCode.FederationUntrustedPeer: 403,
    # Multi-device E2EE.
    ErrorCode.E2EEDeviceNotFound: 404,
    ErrorCode.E2EEDeviceConflict: 409,
    ErrorCode.E2EEDeviceLimitExceeded: 409,
    ErrorCode.E2EEAccountNotFound: 404,
    ErrorCode.E2EEDeviceListInvalid: 400,
    ErrorCode.E2EEDeviceListStale: 409,
    ErrorCode.E2EEDeviceMessageLimitExceeded: 409,
    ErrorCode.E2EEDeviceMismatch: 409,
}


def calling_device(
    device_id: Optional[int] = Query(
        None, ge=1, description="The caller's device making the call"
    ),
    x_e2ee_device: Optional[str] = Header(None, alias="X-E2EE-Device"),
) -> Optional[int]:
    """The device a DM call names: ``device_id`` or ``X-E2EE-Device``.

    None means device 1's view, as for old clients. Whether the device is
    the caller's is checked by the core functions.
    """
    header_id = None
    if x_e2ee_device is not None:
        value = x_e2ee_device.strip()
        if not value.isdigit() or int(value) < 1:
            raise HTTPException(
                status_code=400, detail="X-E2EE-Device must be a device id"
            )
        header_id = int(value)
    if device_id is not None and header_id is not None and device_id != header_id:
        raise HTTPException(
            status_code=400, detail="device_id and X-E2EE-Device name different devices"
        )
    return device_id if device_id is not None else header_id


class _Mismatch(Exception):
    def __init__(self, error: E2EEDeviceMismatchError):
        self.error = error


@asynccontextmanager
async def _catch_mismatch():
    """Carry a device mismatch past ``map_txwtf_errors``, which flattens it."""
    try:
        yield
    except E2EEDeviceMismatchError as exc:
        raise _Mismatch(exc)


def _mismatch_response(error: E2EEDeviceMismatchError) -> JSONResponse:
    """409 ``E2EEDeviceMismatch`` with the devices to add and to drop."""
    code, msg = error.args
    return JSONResponse(
        status_code=409,
        content={
            "detail": "{} ({})".format(msg, code.name),
            "missing": error.missing,
            "extra": error.extra,
        },
    )


def get_e2ee_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Create the user-facing E2EE key-directory router."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)
    router = APIRouter(
        tags=["e2ee"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
            409: {"description": "Conflict"},
        },
    )

    @router.post("/e2ee/keys")
    async def publish_keys(
        body: dict,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Publish or rotate the caller's E2EE public keys.

        Body::

            {
              "identity_key_ed25519": "<b64 32-byte Ed25519 public>",
              "identity_key_x25519":  "<b64 32-byte X25519 public>",
              "registration_id": 12345,
              "signed_prekey": {"key_id": 1, "public_key": "<b64>",
                                 "signature": "<b64 64-byte Ed25519 sig>"},
              "one_time_prekeys": [{"key_id": 1, "public_key": "<b64>"}, ...]
            }
        """
        user_id = token_payload["user_id"]
        signed_prekey = body.get("signed_prekey")
        if not isinstance(signed_prekey, dict):
            raise HTTPException(
                status_code=400, detail="signed_prekey object is required"
            )
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                await e2ee_keys.publish_identity(
                    session,
                    user_id,
                    identity_key_ed25519=str(body.get("identity_key_ed25519") or ""),
                    identity_key_x25519=str(body.get("identity_key_x25519") or ""),
                    registration_id=int(body.get("registration_id") or 0),
                    signed_prekey=signed_prekey,
                    one_time_prekeys=body.get("one_time_prekeys") or [],
                )
                available = await e2ee_keys.count_one_time_prekeys(session, user_id)
                return {"published": True, "available_one_time_prekeys": available}

    @router.post("/e2ee/keys/one-time")
    async def add_one_time_keys(
        body: dict,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Replenish the caller's one-time prekey pool.

        Body: ``{"one_time_prekeys": [{"key_id": int, "public_key": b64}, ...]}``
        """
        user_id = token_payload["user_id"]
        prekeys = body.get("one_time_prekeys") or []
        if not isinstance(prekeys, list):
            raise HTTPException(
                status_code=400, detail="one_time_prekeys must be a list"
            )
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                added = await e2ee_keys.add_one_time_prekeys(session, user_id, prekeys)
                available = await e2ee_keys.count_one_time_prekeys(session, user_id)
                return {"added": added, "available_one_time_prekeys": available}

    @router.get("/e2ee/keys/me")
    async def my_keys(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Return the caller's own published public keys (no OPK consumption)."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_keys.get_public_keys(session, user_id)

    @router.get("/e2ee/keys/identity/{target_user_id}")
    async def identity_keys(
        target_user_id: int,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Return a user's published identity keys by user id (no prekeys,
        no OPK consumption), for checking an X3DH initiator's identity."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_keys.get_identity_keys(session, target_user_id)

    @router.get("/e2ee/keys/{username}")
    async def prekey_bundle(
        username: str,
        devices: str = Query(None, description="'all' for every device's bundle"),
        device_ids: str = Query(None, description="with devices=all: e.g. 2,5"),
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Fetch a user's X3DH prekey bundle, consuming one one-time prekey.

        Without ``devices`` it is device 1's bundle, as before. With
        ``devices=all`` it is every active device's bundle (one OPK consumed
        per device) plus the account key and signed device list;
        ``device_ids`` limits it to those devices.
        """
        from txwtf.core import e2ee_account

        user_id = token_payload["user_id"]
        if devices is not None and devices != "all":
            raise HTTPException(status_code=400, detail="devices must be 'all'")
        if devices is None and device_ids is not None:
            raise HTTPException(status_code=400, detail="device_ids needs devices=all")
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                if devices == "all":
                    return await e2ee_account.get_device_bundles(
                        session,
                        username,
                        device_ids=e2ee_account.parse_device_ids(device_ids),
                    )
                return await e2ee_keys.get_prekey_bundle(session, username)

    @router.put("/e2ee/backup")
    async def put_backup(
        body: dict,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Store the caller's passphrase-wrapped private-key backup blob.

        Body::

            {
              "ciphertext": "<b64 AEAD ciphertext of the private key bundle>",
              "kdf": "argon2id",
              "kdf_salt": "<b64 salt>",
              "kdf_params": {"opslimit": 3, "memlimit": 67108864},
              "nonce": "<b64 AEAD nonce>",
              "version": 1
            }
        """
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                await e2ee_keys.put_key_backup(
                    session,
                    user_id,
                    ciphertext=str(body.get("ciphertext") or ""),
                    kdf=str(body.get("kdf") or "argon2id"),
                    kdf_salt=str(body.get("kdf_salt") or ""),
                    kdf_params=body.get("kdf_params") or {},
                    nonce=str(body.get("nonce") or ""),
                    version=int(body.get("version") or 1),
                )
                return {"stored": True}

    @router.get("/e2ee/backup")
    async def get_backup(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Return the caller's passphrase-wrapped private-key backup blob."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_keys.get_key_backup(session, user_id)

    @router.delete("/e2ee/backup")
    async def delete_backup(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Delete the caller's private-key backup blob."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                deleted = await e2ee_keys.delete_key_backup(session, user_id)
                return {"deleted": deleted}

    # ------------------------------------------------------------------ #
    # Devices (multi-device E2EE, phase S1).                             #
    # ------------------------------------------------------------------ #

    @router.post("/e2ee/devices")
    async def register_device(
        body: dict,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Register a device of the caller's account, or claim device 1.

        A new device::

            {
              "identity_key_ed25519": "<b64>", "identity_key_x25519": "<b64>",
              "registration_id": 12345,
              "signed_prekey": {"key_id": 1, "public_key": "<b64>",
                                "signature": "<b64>"},
              "one_time_prekeys": [{"key_id": 1, "public_key": "<b64>"}, ...],
              "name": "Firefox on laptop",    # optional
              "protocols": ["dr-v2"]           # optional
            }

        gets a new ``device_id`` and status ``pending``. A store holding the
        legacy identity claims device 1 instead::

            {"claim_legacy": true, "claim_id": "<random, kept by the store>",
             "identity_key_ed25519": "<device 1's>", "name": "...",
             "protocols": ["dr-v1", "dr-v2"]}

        The first claim wins; a repeat with the same ``claim_id`` returns the
        same answer, and another ``claim_id`` gets 409 ``E2EEDeviceConflict``.
        """
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                if body.get("claim_legacy"):
                    device = await e2ee_keys.claim_legacy_device(
                        session,
                        user_id,
                        claim_id=body.get("claim_id"),
                        identity_key_ed25519=str(
                            body.get("identity_key_ed25519") or ""
                        ),
                        name=body.get("name"),
                        protocols=body.get("protocols"),
                    )
                else:
                    signed_prekey = body.get("signed_prekey")
                    if not isinstance(signed_prekey, dict):
                        raise HTTPException(
                            status_code=400, detail="signed_prekey object is required"
                        )
                    prekeys = body.get("one_time_prekeys") or []
                    if not isinstance(prekeys, list):
                        raise HTTPException(
                            status_code=400, detail="one_time_prekeys must be a list"
                        )
                    registration_id = body.get("registration_id")
                    device = await e2ee_keys.register_device(
                        session,
                        user_id,
                        identity_key_ed25519=str(
                            body.get("identity_key_ed25519") or ""
                        ),
                        identity_key_x25519=str(body.get("identity_key_x25519") or ""),
                        registration_id=(
                            registration_id if registration_id is not None else 0
                        ),
                        signed_prekey=signed_prekey,
                        one_time_prekeys=prekeys,
                        name=body.get("name"),
                        protocols=body.get("protocols"),
                    )
                return await e2ee_keys.serialize_device(session, device)

    @router.get("/e2ee/devices")
    async def list_devices(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """The caller's devices, pending ones included, oldest first."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return {"devices": await e2ee_keys.list_devices(session, user_id)}

    @router.post("/e2ee/devices/{device_id}/keys")
    async def publish_device_keys(
        device_id: int,
        body: dict,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Rotate one of the caller's devices' SPK, or add to its OPKs.

        Body: ``{"signed_prekey": {...}, "one_time_prekeys": [...]}``, either or
        both. Never touches another device's prekeys.
        """
        user_id = token_payload["user_id"]
        prekeys = body.get("one_time_prekeys") or []
        if not isinstance(prekeys, list):
            raise HTTPException(
                status_code=400, detail="one_time_prekeys must be a list"
            )
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_keys.publish_device_keys(
                    session,
                    user_id,
                    device_id,
                    signed_prekey=body.get("signed_prekey"),
                    one_time_prekeys=prekeys,
                )

    @router.delete("/e2ee/devices/{device_id}")
    async def revoke_device(
        device_id: int,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Revoke one of the caller's devices without the account key.

        The server stops serving and accepting keys for it at once. A signed
        device list without it (``PUT /e2ee/account/devices``, with it in
        ``revoked``) should follow.
        """
        from txwtf.core import e2ee_account

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                device = await e2ee_account.revoke_device_unsigned(
                    session, user_id, device_id
                )
                return await e2ee_keys.serialize_device(session, device)

    @router.post("/e2ee/devices/{device_id}/messages")
    async def leave_device_message(
        device_id: int,
        body: dict,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Leave an opaque blob for one of the caller's own devices.

        Body: ``{"body": "<opaque, e.g. a crypto_box>", "from_device_id": 1}``
        (``from_device_id`` optional). Kept until fetched, or a day.
        """
        from txwtf.core import e2ee_account

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_account.leave_device_message(
                    session,
                    user_id,
                    device_id,
                    body=body.get("body"),
                    from_device_id=body.get("from_device_id"),
                )

    @router.get("/e2ee/devices/{device_id}/messages")
    async def take_device_messages(
        device_id: int,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Fetch, and delete, the blobs waiting for one of the caller's devices."""
        from txwtf.core import e2ee_account

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return {
                    "messages": await e2ee_account.take_device_messages(
                        session, user_id, device_id
                    )
                }

    @router.put("/e2ee/account")
    async def put_account(
        body: dict,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Set the caller's account key (AK), box key (ABK) and device list.

        Body::

            {
              "account_key_ed25519": "<b64>", "account_box_x25519": "<b64>",
              "device_list": "<the signed JSON statement, as a string>",
              "device_list_signature": "<b64 Ed25519 by the AK>",
              "reset": false,                  # optional (section 8.3)
              "rotation": {"statement": "...", # only when the AK changes
                           "old_signature": "<b64>", "new_signature": "<b64>"}
            }

        The first time, the AK and ABK must be device 1's identity keys
        (if the account has one), unless ``reset``.
        """
        from txwtf.core import e2ee_account

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_account.put_account(
                    session,
                    user_id,
                    account_key_ed25519=body.get("account_key_ed25519"),
                    account_box_x25519=body.get("account_box_x25519"),
                    device_list=body.get("device_list"),
                    device_list_signature=body.get("device_list_signature"),
                    reset=body.get("reset") is True,
                    rotation=body.get("rotation"),
                )

    @router.put("/e2ee/account/devices")
    async def put_device_list(
        body: dict,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Upload a newer device list signed by the caller's account key.

        Body: ``{"device_list": "<JSON string>", "device_list_signature":
        "<b64>"}``. Devices on it become active; devices in its ``revoked``
        become revoked.
        """
        from txwtf.core import e2ee_account

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_account.put_device_list(
                    session,
                    user_id,
                    device_list=body.get("device_list"),
                    device_list_signature=body.get("device_list_signature"),
                )

    @router.get("/e2ee/account")
    async def my_account(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """The caller's account key, box key, signed device list and rotations."""
        from txwtf.core import e2ee_account

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_account.get_account(session, user_id)

    @router.get("/e2ee/account/{username}")
    async def user_account(
        username: str,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """A user's account key and signed device list, consuming nothing."""
        from txwtf.core import e2ee_account

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_account.get_account(session, username)

    # ------------------------------------------------------------------ #
    # Encrypted direct messages (Phase E2).                              #
    # ------------------------------------------------------------------ #

    @router.post("/e2ee/dm/conversations/{conversation_id}/encrypt")
    async def encrypt_conversation(
        conversation_id: int,
        device_id: Annotated[Optional[int], Depends(calling_device)] = None,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Cut a conversation over to end-to-end-encrypted mode.

        Hides any legacy plaintext history. Idempotent.
        """
        from txwtf.core import e2ee_dm

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                await e2ee_dm.touch_device(session, user_id, device_id)
                conv = await e2ee_dm.mark_conversation_encrypted(
                    session, conversation_id, user_id
                )
                return {
                    "conversation_id": conv.id,
                    "is_encrypted": conv.is_encrypted,
                }

    @router.post("/e2ee/dm/conversations/{conversation_id}/messages")
    async def send_message(
        conversation_id: int,
        body: dict,
        device_id: Annotated[Optional[int], Depends(calling_device)] = None,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Send an end-to-end-encrypted direct message.

        Body::

            {
              "ciphertext": "<opaque client-encrypted body>",
              "recipient_keys": [
                 {"recipient": <id|username>, "wrapped_key": "<b64>",
                  "header": "<b64 ratchet header>"}, ...
              ],
              "algorithm": "dr-v1",          # optional
              "envelope": "<opaque>",        # optional
              "price_scrip": "1.5",          # optional paid content
              "expires_in": 3600             # optional disappearing TTL seconds
            }

        A ``dr-v2`` send names its device (``device_id`` or
        ``X-E2EE-Device``), and each key names a device and its format::

            {"recipient": 7, "device_id": 2, "algorithm": "dr-v2",
             "wrapped_key": "<b64>", "header": "<b64>"}
            {"recipient": 8, "device_id": 1, "algorithm": "dr-v1",
             "wrapped_key": "<b64>", "header": "<b64>", "envelope": "<b64>"}

        with ``"unreachable": [user ids]`` for participants with no ``dr-v2``
        device who get nothing. Keys that don't cover the devices get 409
        ``E2EEDeviceMismatch`` with ``missing`` and ``extra``, and nothing
        is stored.
        """
        from decimal import Decimal

        from txwtf.core import e2ee_dm

        user_id = token_payload["user_id"]
        ciphertext = str(body.get("ciphertext") or "")
        recipient_keys = body.get("recipient_keys") or []
        if not isinstance(recipient_keys, list):
            raise HTTPException(status_code=400, detail="recipient_keys must be a list")
        price = body.get("price_scrip")
        price_scrip = Decimal(str(price)) if price is not None else None
        expires_in = body.get("expires_in")
        expires_in = int(expires_in) if expires_in is not None else None

        try:
            async with map_txwtf_errors(code_map=_ERROR_STATUS):
                async with get_session(engine, user_id=user_id) as session:
                    async with _catch_mismatch():
                        message = await e2ee_dm.send_encrypted_message(
                            session,
                            conversation_id,
                            user_id,
                            ciphertext=ciphertext,
                            recipient_keys=recipient_keys,
                            algorithm=str(body.get("algorithm") or "dr-v1"),
                            envelope=body.get("envelope"),
                            price_scrip=price_scrip,
                            expires_in=expires_in,
                            device_id=device_id,
                            unreachable=body.get("unreachable"),
                        )
                    return {
                        "id": message.id,
                        "conversation_id": message.conversation_id,
                        "sender_id": message.sender_id,
                        "sender_device_id": message.sender_device_id,
                        "algorithm": message.algorithm,
                        "is_paid_content": message.is_paid_content,
                        "is_ephemeral": message.is_ephemeral,
                        "created_at": (
                            message.created_at.isoformat()
                            if message.created_at
                            else None
                        ),
                    }
        except _Mismatch as exc:
            return _mismatch_response(exc.error)

    @router.get("/e2ee/dm/conversations/{conversation_id}/messages")
    async def list_messages(
        conversation_id: int,
        limit: int = Query(50, ge=1, le=200),
        before_id: int = Query(None),
        device_id: Annotated[Optional[int], Depends(calling_device)] = None,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """List encrypted messages (newest first) for the caller.

        With ``device_id`` each message carries that device's key row, and
        ``for_other_device`` when only the caller's other devices have one.
        Without it the view is device 1's, as before.
        """
        from txwtf.core import e2ee_dm

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                messages = await e2ee_dm.list_encrypted_messages(
                    session,
                    conversation_id,
                    user_id,
                    limit=limit,
                    before_id=before_id,
                    device_id=device_id,
                )
                return {"messages": messages}

    @router.post("/e2ee/dm/conversations/{conversation_id}/read")
    async def mark_messages_read(
        conversation_id: int,
        body: Optional[dict] = None,
        device_id: Annotated[Optional[int], Depends(calling_device)] = None,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Read receipts for the calling device (device 1 without one).

        Body (optional): ``{"up_to_id": <message id>}``.
        """
        from txwtf.core import e2ee_dm

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_dm.mark_encrypted_messages_read(
                    session,
                    conversation_id,
                    user_id,
                    device_id=device_id,
                    up_to_id=(body or {}).get("up_to_id"),
                )

    @router.post("/e2ee/dm/messages/keys")
    async def add_message_keys(
        body: dict,
        device_id: Annotated[Optional[int], Depends(calling_device)] = None,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Add ``rewrap-v2`` keys for the caller's own devices.

        Body::

            {"keys": [{"message_id": 41, "device_id": 3,
                       "wrapped_key": "<b64 crypto_box>", "header": "<b64>"},
                      ...]}

        Only for active ``dr-v2`` devices of the caller, on messages the
        caller can read (sent, or holding a released key), never on
        disappearing ones. A device that already has a key for a message
        keeps it (``skipped``).
        """
        from txwtf.core import e2ee_dm

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_dm.add_rewrapped_keys(
                    session, user_id, body.get("keys"), device_id=device_id
                )

    @router.get("/e2ee/dm/messages/{message_id}/key")
    async def get_message_key(
        message_id: int,
        device_id: Annotated[Optional[int], Depends(calling_device)] = None,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Return the caller's wrapped key + header for a message, if released."""
        from txwtf.core import e2ee_dm

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_dm.get_message_key(
                    session, message_id, user_id, device_id=device_id
                )

    @router.post("/e2ee/dm/messages/{message_id}/unlock")
    async def unlock_message(
        message_id: int,
        device_id: Annotated[Optional[int], Depends(calling_device)] = None,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Pay to unlock a paid encrypted DM, releasing all the caller's keys."""
        from txwtf.core import e2ee_dm

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_dm.unlock_encrypted_message(
                    session, user_id, message_id, device_id=device_id
                )

    # -- Phase E4: cross-domain (federated) encrypted DMs ------------------

    @router.get("/e2ee/keys/remote/{address}")
    async def get_remote_prekey_bundle(
        address: str,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Fetch a remote user's X3DH prekey bundle from their home domain.

        ``address`` is a full ``user@domain`` address whose domain is a peer of
        this deployment. The returned bundle is public key material only.
        """
        from txwtf.core import e2ee_federation

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                return await e2ee_federation.fetch_remote_prekey_bundle(
                    session, address
                )

    @router.post("/e2ee/dm/federated")
    async def send_federated_dm(
        body: dict,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Relay an opaque encrypted DM to a remote recipient's home domain.

        Body::

            {
              "to": "bob@peer.example",
              "ciphertext": "<opaque client-encrypted body>",
              "wrapped_key": "<b64 content key wrapped to bob's ratchet>",
              "header": "<b64 ratchet header>",
              "algorithm": "dr-v1",
              "conversation_ref": "<optional opaque correlation tag>"
            }
        """
        from txwtf.core import e2ee_federation

        user_id = token_payload["user_id"]
        to_actor = str(body.get("to") or "")
        if not to_actor:
            raise HTTPException(status_code=400, detail="'to' address is required")
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                record = await e2ee_federation.send_remote_encrypted_dm(
                    session,
                    from_user_id=user_id,
                    to_actor=to_actor,
                    ciphertext=str(body.get("ciphertext") or ""),
                    wrapped_key=str(body.get("wrapped_key") or ""),
                    header=body.get("header"),
                    algorithm=str(body.get("algorithm") or "dr-v1"),
                    conversation_ref=body.get("conversation_ref"),
                )
                return {
                    "sent": True,
                    "object_id": record.object_id,
                    "recipient": record.recipient,
                }

    @router.get("/e2ee/dm/federated")
    async def list_federated_dms(
        direction: str = Query(None, description="'in', 'out', or omit for both"),
        limit: int = Query(50, ge=1, le=200),
        before_id: int = Query(None),
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """List the caller's federated encrypted DMs (newest first)."""
        from txwtf.core import e2ee_federation

        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                messages = await e2ee_federation.list_remote_encrypted_dms(
                    session,
                    user_id,
                    direction=direction,
                    limit=limit,
                    before_id=before_id,
                )
                return {"messages": messages}

    return router
