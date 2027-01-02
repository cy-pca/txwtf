"""End-to-end-encryption key directory (zero-knowledge server side).

Direct messages use a Signal-style X3DH + Double Ratchet scheme that runs
*entirely on the client*. The server's only job here is to be a faithful,
zero-knowledge directory and relay of **public** key material plus an opaque,
passphrase-wrapped **private**-key backup blob it can never decrypt.

Responsibilities:

- **Publish / rotate** a user's public identity keys, signed prekey (SPK), and
  a replenishable pool of one-time prekeys (OPK).
- **Serve a prekey bundle** for X3DH, consuming exactly one one-time prekey so
  no two initiators reuse the same OPK.
- **Store & serve** the passphrase-wrapped private-key backup so a user can
  recover their identity (and thus decrypt history) on a new device.
- **Devices** (docs/roadmap/MULTI_DEVICE_E2EE.md, phase S1): each device of an
  account has its own identity keys and prekeys. Device 1 is the legacy
  identity in ``user_identity_key``; the single-device functions
  (``publish_identity``, ``add_one_time_prekeys``, ``get_prekey_bundle``,
  ``get_public_keys``) act on it alone. Publishing one device's keys never
  touches another device's.

Everything stored here is either a *public* key or ciphertext the server holds
no key for. The server never sees a plaintext private key or a message body.

Validation is deliberately shallow: we check that submitted key material is
well-formed base64 of the expected length (32-byte X25519/Ed25519 public keys,
64-byte Ed25519 signatures). The legacy publish does **not** verify the SPK
signature server-side — that is the *recipient* client's responsibility during
X3DH, and doing it here would add no security (a malicious server could lie
anyway; clients must verify regardless). The device endpoints do check it, only
so that a buggy client fails at upload.
"""

import base64
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Union

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from sqlmodel import select
from sqlalchemy import func as _func
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core.codes import ErrorCode
from txwtf.core.errors import E2EEError
from txwtf.core.model import (
    E2EEDevice,
    User,
    UserAccountKey,
    UserIdentityKey,
    UserKeyBackup,
    UserOneTimePreKey,
    UserSignedPreKey,
)

# Expected raw byte lengths for the various key materials.
_KEY_LEN = 32  # X25519 / Ed25519 public keys
_SIG_LEN = 64  # Ed25519 signatures

# Cap the one-time prekey pool a client may upload in one request to bound
# storage and prevent abuse.
MAX_ONE_TIME_PREKEYS_PER_UPLOAD = 200

# The legacy identity's device: the one the single-device endpoints act on.
LEGACY_DEVICE_ID = 1

# Devices an account may have that aren't revoked (D7 in
# docs/roadmap/MULTI_DEVICE_E2EE.md).
MAX_DEVICES = 16

PROTOCOLS = ("dr-v1", "dr-v2")

# Key backup formats (docs/roadmap/MULTI_DEVICE_E2EE.md section 7): 1 holds an
# identity and SPK, 2 the account key and box key. Opaque to the server.
BACKUP_VERSIONS = (1, 2)
MAX_DEVICE_NAME_LEN = 64
MAX_CLAIM_ID_LEN = 128


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _decode_b64(value: str) -> bytes:
    try:
        # validate=True rejects non-alphabet chars; accept standard + urlsafe.
        raw = value.replace("-", "+").replace("_", "/")
        pad = (-len(raw)) % 4
        return base64.b64decode(raw + ("=" * pad), validate=True)
    except Exception:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial, "Key material is not valid base64."
        )


def _validate_key(value: str, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial, f"Missing key material: {field}."
        )
    raw = _decode_b64(value)
    if len(raw) != _KEY_LEN:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial,
            f"{field} must be a {_KEY_LEN}-byte public key.",
        )
    return value


def _validate_sig(value: str, *, field: str) -> str:
    if not isinstance(value, str) or not value:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial, f"Missing signature: {field}."
        )
    raw = _decode_b64(value)
    if len(raw) != _SIG_LEN:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial,
            f"{field} must be a {_SIG_LEN}-byte signature.",
        )
    return value


async def _resolve_user(session: AsyncSession, user: Union[int, str]) -> User:
    """Resolve a user by id or (local) username."""
    if isinstance(user, int):
        row = await session.get(User, user)
    else:
        row = (await session.exec(select(User).where(User.username == user))).first()
    if row is None:
        raise E2EEError(ErrorCode.E2EEKeysNotFound, "User not found.")
    return row


async def get_identity(
    session: AsyncSession, user_id: int
) -> Optional[UserIdentityKey]:
    return (
        await session.exec(
            select(UserIdentityKey).where(UserIdentityKey.user_id == user_id)
        )
    ).first()


def _validate_registration_id(registration_id: Any) -> int:
    if not isinstance(registration_id, int) or registration_id < 0:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial,
            "registration_id must be a non-negative int.",
        )
    return registration_id


def _validate_signed_prekey(signed_prekey: Dict[str, Any]) -> tuple:
    """Return ``(key_id, public_key, signature)`` from an SPK object."""
    spk_public = _validate_key(
        signed_prekey.get("public_key", ""), field="signed_prekey.public_key"
    )
    spk_sig = _validate_sig(
        signed_prekey.get("signature", ""), field="signed_prekey.signature"
    )
    return int(signed_prekey.get("key_id", 0)), spk_public, spk_sig


def _verify_signed_prekey(identity_key_ed25519: str, spk_public: str, spk_sig: str):
    """Check an SPK's signature against its device's identity key.

    The device endpoints check it so a buggy client fails at upload. Clients
    verify it again during X3DH; this adds no security (section 3.2 of
    docs/roadmap/MULTI_DEVICE_E2EE.md). The legacy ``POST /e2ee/keys`` keeps
    not checking it.
    """
    try:
        Ed25519PublicKey.from_public_bytes(_decode_b64(identity_key_ed25519)).verify(
            _decode_b64(spk_sig), _decode_b64(spk_public)
        )
    except InvalidSignature:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial,
            "signed_prekey.signature does not verify against the identity key.",
        )


async def _install_signed_prekey(
    session: AsyncSession,
    user_id: int,
    device_id: int,
    *,
    key_id: int,
    public_key: str,
    signature: str,
) -> None:
    """Make ``key_id`` the device's only active SPK."""
    for spk in (
        await session.exec(
            select(UserSignedPreKey).where(
                UserSignedPreKey.user_id == user_id,
                UserSignedPreKey.device_id == device_id,
                UserSignedPreKey.active == True,  # noqa: E712
            )
        )
    ).all():
        spk.active = False
        session.add(spk)

    existing_spk = (
        await session.exec(
            select(UserSignedPreKey).where(
                UserSignedPreKey.user_id == user_id,
                UserSignedPreKey.device_id == device_id,
                UserSignedPreKey.key_id == key_id,
            )
        )
    ).first()
    if existing_spk is None:
        session.add(
            UserSignedPreKey(
                user_id=user_id,
                device_id=device_id,
                key_id=key_id,
                public_key=public_key,
                signature=signature,
                active=True,
            )
        )
    else:
        existing_spk.public_key = public_key
        existing_spk.signature = signature
        existing_spk.active = True
        session.add(existing_spk)


async def _wipe_prekeys(session: AsyncSession, user_id: int, device_id: int) -> None:
    """Delete every signed and one-time prekey of one device."""
    for model in (UserSignedPreKey, UserOneTimePreKey):
        for row in (
            await session.exec(
                select(model).where(
                    model.user_id == user_id, model.device_id == device_id
                )
            )
        ).all():
            await session.delete(row)


def _check_one_time_prekey_batch(prekeys: Optional[List[Dict[str, Any]]]) -> None:
    if prekeys and len(prekeys) > MAX_ONE_TIME_PREKEYS_PER_UPLOAD:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial,
            f"Too many one-time prekeys (max {MAX_ONE_TIME_PREKEYS_PER_UPLOAD}).",
        )


async def _add_one_time_prekeys(
    session: AsyncSession,
    user_id: int,
    device_id: int,
    prekeys: List[Dict[str, Any]],
) -> int:
    """Append OPKs to one device's pool, skipping key ids it already has."""
    if not prekeys:
        return 0
    _check_one_time_prekey_batch(prekeys)

    existing_ids = {
        row.key_id
        for row in (
            await session.exec(
                select(UserOneTimePreKey).where(
                    UserOneTimePreKey.user_id == user_id,
                    UserOneTimePreKey.device_id == device_id,
                )
            )
        ).all()
    }
    added = 0
    seen: set = set()
    for pk in prekeys:
        key_id = int(pk.get("key_id", -1))
        public_key = _validate_key(
            pk.get("public_key", ""), field="one_time_prekey.public_key"
        )
        if key_id < 0 or key_id in existing_ids or key_id in seen:
            continue
        seen.add(key_id)
        session.add(
            UserOneTimePreKey(
                user_id=user_id,
                device_id=device_id,
                key_id=key_id,
                public_key=public_key,
            )
        )
        added += 1
    return added


async def _has_account(session: AsyncSession, user_id: int) -> bool:
    return (
        await session.exec(
            select(UserAccountKey.id).where(UserAccountKey.user_id == user_id)
        )
    ).first() is not None


async def _legacy_device_revoked(session: AsyncSession, user_id: int) -> bool:
    device = await get_device(session, user_id, LEGACY_DEVICE_ID)
    return device is not None and device.status == "revoked"


def _legacy_revoked_error() -> E2EEError:
    return E2EEError(
        ErrorCode.E2EEDeviceNotFound,
        "Device 1 (this account's legacy identity) has been revoked.",
    )


async def _sync_legacy_device(
    session: AsyncSession, identity: UserIdentityKey, *, identity_rotated: bool
) -> E2EEDevice:
    """Keep device 1's ``e2ee_device`` row equal to the legacy identity row."""
    device = await get_device(session, identity.user_id, LEGACY_DEVICE_ID)
    if device is None:
        device = E2EEDevice(
            user_id=identity.user_id,
            device_id=LEGACY_DEVICE_ID,
            identity_key_ed25519=identity.identity_key_ed25519,
            identity_key_x25519=identity.identity_key_x25519,
            registration_id=identity.registration_id,
            protocols="dr-v1",
            status="active",
        )
    else:
        device.identity_key_ed25519 = identity.identity_key_ed25519
        device.identity_key_x25519 = identity.identity_key_x25519
        device.registration_id = identity.registration_id
        if identity_rotated:
            # A new identity is a new device 1; an old claim was on the old one.
            device.claim_id = None
            # Its new keys aren't on the account's signed device list (S2), so
            # it waits, like any new device, until a list names them.
            if await _has_account(session, identity.user_id):
                device.status = "pending"
    device.last_seen_at = _now()
    session.add(device)
    return device


async def publish_identity(
    session: AsyncSession,
    user_id: int,
    *,
    identity_key_ed25519: str,
    identity_key_x25519: str,
    registration_id: int,
    signed_prekey: Dict[str, Any],
    one_time_prekeys: Optional[List[Dict[str, Any]]] = None,
    do_commit: bool = True,
) -> UserIdentityKey:
    """Publish (or rotate) a user's public identity + signed prekey + OPK pool.

    This is the single-device call, and it acts on device 1 only (the legacy
    identity, which ``user_identity_key`` holds and device 1 mirrors).

    ``signed_prekey`` is ``{"key_id": int, "public_key": b64, "signature": b64}``.
    ``one_time_prekeys`` is a list of ``{"key_id": int, "public_key": b64}``.

    Rotating the identity key (different from a previously published one)
    invalidates all of device 1's existing prekeys — a fresh identity means a
    fresh key directory. Other devices' prekeys are left alone. Republishing
    the *same* identity key is treated as a signed-prekey rotation + OPK
    top-up.
    """
    identity_key_ed25519 = _validate_key(
        identity_key_ed25519, field="identity_key_ed25519"
    )
    identity_key_x25519 = _validate_key(
        identity_key_x25519, field="identity_key_x25519"
    )
    _validate_registration_id(registration_id)
    spk_key_id, spk_public, spk_sig = _validate_signed_prekey(signed_prekey)
    if await _legacy_device_revoked(session, user_id):
        raise _legacy_revoked_error()

    existing = await get_identity(session, user_id)
    identity_rotated = (
        existing is not None and existing.identity_key_ed25519 != identity_key_ed25519
    )

    if existing is None:
        identity = UserIdentityKey(
            user_id=user_id,
            identity_key_ed25519=identity_key_ed25519,
            identity_key_x25519=identity_key_x25519,
            registration_id=registration_id,
        )
        session.add(identity)
    else:
        existing.identity_key_ed25519 = identity_key_ed25519
        existing.identity_key_x25519 = identity_key_x25519
        existing.registration_id = registration_id
        existing.updated_at = _now()
        session.add(existing)
        identity = existing
    await _sync_legacy_device(session, identity, identity_rotated=identity_rotated)

    # If the identity key changed, wipe stale prekeys tied to the old identity.
    if identity_rotated:
        await _wipe_prekeys(session, user_id, LEGACY_DEVICE_ID)

    await _install_signed_prekey(
        session,
        user_id,
        LEGACY_DEVICE_ID,
        key_id=spk_key_id,
        public_key=spk_public,
        signature=spk_sig,
    )

    if one_time_prekeys:
        await add_one_time_prekeys(session, user_id, one_time_prekeys, do_commit=False)

    if do_commit:
        await session.commit()
        await session.refresh(identity)
    return identity


async def add_one_time_prekeys(
    session: AsyncSession,
    user_id: int,
    prekeys: List[Dict[str, Any]],
    *,
    do_commit: bool = True,
) -> int:
    """Append one-time prekeys to device 1's pool. Returns the number added.

    Duplicate ``key_id`` values (already present for this user) are skipped so
    the operation is idempotent on retry.
    """
    if prekeys and await _legacy_device_revoked(session, user_id):
        raise _legacy_revoked_error()
    added = await _add_one_time_prekeys(session, user_id, LEGACY_DEVICE_ID, prekeys)
    if do_commit:
        await session.commit()
    return added


async def count_one_time_prekeys(
    session: AsyncSession,
    user_id: int,
    *,
    available_only: bool = True,
    device_id: int = LEGACY_DEVICE_ID,
) -> int:
    stmt = (
        select(_func.count())
        .select_from(UserOneTimePreKey)
        .where(
            UserOneTimePreKey.user_id == user_id,
            UserOneTimePreKey.device_id == device_id,
        )
    )
    if available_only:
        stmt = stmt.where(UserOneTimePreKey.consumed == False)  # noqa: E712
    return int((await session.exec(stmt)).one())


async def get_prekey_bundle(
    session: AsyncSession,
    user: Union[int, str],
    *,
    consume: bool = True,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Return device 1's X3DH prekey bundle for ``user`` (id or local username).

    Consumes one unconsumed one-time prekey (if any remain). X3DH permits a
    bundle without an OPK — the handshake is still secure, just without the
    extra one-time-key contribution — so an empty pool is not an error.
    """
    row = await _resolve_user(session, user)
    identity = await get_identity(session, row.id)
    if identity is None or await _legacy_device_revoked(session, row.id):
        raise E2EEError(
            ErrorCode.E2EEKeysNotFound,
            "User has not published encryption keys.",
        )

    spk = (
        await session.exec(
            select(UserSignedPreKey).where(
                UserSignedPreKey.user_id == row.id,
                UserSignedPreKey.device_id == LEGACY_DEVICE_ID,
                UserSignedPreKey.active == True,  # noqa: E712
            )
        )
    ).first()
    if spk is None:
        raise E2EEError(
            ErrorCode.E2EEBundleUnavailable,
            "User has no active signed prekey.",
        )

    one_time_prekey: Optional[Dict[str, Any]] = None
    if consume:
        opk = (
            await session.exec(
                select(UserOneTimePreKey)
                .where(
                    UserOneTimePreKey.user_id == row.id,
                    UserOneTimePreKey.device_id == LEGACY_DEVICE_ID,
                    UserOneTimePreKey.consumed == False,  # noqa: E712
                )
                .order_by(UserOneTimePreKey.key_id)
                .limit(1)
            )
        ).first()
        if opk is not None:
            opk.consumed = True
            opk.consumed_at = _now()
            session.add(opk)
            one_time_prekey = {"key_id": opk.key_id, "public_key": opk.public_key}
            if do_commit:
                await session.commit()

    return {
        "user_id": row.id,
        "username": row.username,
        "registration_id": identity.registration_id,
        "identity_key_ed25519": identity.identity_key_ed25519,
        "identity_key_x25519": identity.identity_key_x25519,
        "signed_prekey": {
            "key_id": spk.key_id,
            "public_key": spk.public_key,
            "signature": spk.signature,
        },
        "one_time_prekey": one_time_prekey,
    }


async def get_identity_keys(
    session: AsyncSession, user: Union[int, str]
) -> Dict[str, Any]:
    """Return only a user's published identity keys.

    No prekeys, and nothing is consumed: a client uses this to check that the
    identity in an X3DH envelope is the sender's published one before it
    answers, without spending one of the sender's one-time prekeys.
    """
    row = await _resolve_user(session, user)
    identity = await get_identity(session, row.id)
    if identity is None or await _legacy_device_revoked(session, row.id):
        raise E2EEError(
            ErrorCode.E2EEKeysNotFound,
            "User has not published encryption keys.",
        )
    return {
        "user_id": row.id,
        "username": row.username,
        "registration_id": identity.registration_id,
        "identity_key_ed25519": identity.identity_key_ed25519,
        "identity_key_x25519": identity.identity_key_x25519,
    }


async def get_public_keys(
    session: AsyncSession, user: Union[int, str]
) -> Dict[str, Any]:
    """Return a user's published public identity (no OPK consumption)."""
    bundle = await get_prekey_bundle(session, user, consume=False, do_commit=False)
    bundle["available_one_time_prekeys"] = await count_one_time_prekeys(
        session, bundle["user_id"]
    )
    return bundle


# ---------------------------------------------------------------------------
# Devices (multi-device E2EE, phase S1 of docs/roadmap/MULTI_DEVICE_E2EE.md)
# ---------------------------------------------------------------------------


def _parse_protocols(value: Any, *, allowed: tuple, default: tuple) -> List[str]:
    if value is None:
        return list(default)
    if not isinstance(value, list) or not value:
        raise E2EEError(
            ErrorCode.InvalidInput, "protocols must be a non-empty list of strings."
        )
    protocols = []
    for item in value:
        if item not in allowed:
            raise E2EEError(
                ErrorCode.InvalidInput,
                f"Unsupported protocol {item!r} (allowed: {', '.join(allowed)}).",
            )
        if item not in protocols:
            protocols.append(item)
    return protocols


def _validate_device_name(name: Any) -> Optional[str]:
    if name is None:
        return None
    if not isinstance(name, str):
        raise E2EEError(ErrorCode.InvalidInput, "name must be a string.")
    name = name.strip()
    if len(name) > MAX_DEVICE_NAME_LEN:
        raise E2EEError(
            ErrorCode.InvalidInput,
            f"name must be at most {MAX_DEVICE_NAME_LEN} characters.",
        )
    return name or None


async def get_device(
    session: AsyncSession, user_id: int, device_id: int
) -> Optional[E2EEDevice]:
    return (
        await session.exec(
            select(E2EEDevice).where(
                E2EEDevice.user_id == user_id, E2EEDevice.device_id == device_id
            )
        )
    ).first()


async def _require_device(
    session: AsyncSession, user_id: int, device_id: int
) -> E2EEDevice:
    device = await get_device(session, user_id, device_id)
    if device is None or device.status == "revoked":
        raise E2EEError(ErrorCode.E2EEDeviceNotFound, "No such device.")
    return device


def _iso(value: Optional[datetime]) -> Optional[str]:
    return value.isoformat() if value else None


async def serialize_device(session: AsyncSession, device: E2EEDevice) -> Dict[str, Any]:
    """A device as the API returns it (never its ``claim_id``)."""
    spk = (
        await session.exec(
            select(UserSignedPreKey).where(
                UserSignedPreKey.user_id == device.user_id,
                UserSignedPreKey.device_id == device.device_id,
                UserSignedPreKey.active == True,  # noqa: E712
            )
        )
    ).first()
    return {
        "device_id": device.device_id,
        "name": device.name,
        "identity_key_ed25519": device.identity_key_ed25519,
        "identity_key_x25519": device.identity_key_x25519,
        "registration_id": device.registration_id,
        "protocols": [p for p in (device.protocols or "").split(",") if p],
        "status": device.status,
        "claimed": device.claim_id is not None,
        "created_at": _iso(device.created_at),
        "last_seen_at": _iso(device.last_seen_at),
        "revoked_at": _iso(device.revoked_at),
        "signed_prekey": (
            {
                "key_id": spk.key_id,
                "public_key": spk.public_key,
                "signature": spk.signature,
            }
            if spk is not None
            else None
        ),
        "available_one_time_prekeys": await count_one_time_prekeys(
            session, device.user_id, device_id=device.device_id
        ),
    }


async def list_devices(session: AsyncSession, user_id: int) -> List[Dict[str, Any]]:
    """Every device of a user, pending and revoked ones included."""
    devices = (
        await session.exec(
            select(E2EEDevice)
            .where(E2EEDevice.user_id == user_id)
            .order_by(E2EEDevice.device_id)
        )
    ).all()
    return [await serialize_device(session, d) for d in devices]


async def register_device(
    session: AsyncSession,
    user_id: int,
    *,
    identity_key_ed25519: str,
    identity_key_x25519: str,
    registration_id: int,
    signed_prekey: Dict[str, Any],
    one_time_prekeys: Optional[List[Dict[str, Any]]] = None,
    name: Optional[str] = None,
    protocols: Optional[List[str]] = None,
    do_commit: bool = True,
) -> E2EEDevice:
    """Register a new device with its own keys. It starts ``pending``.

    The server picks the device id: one more than the highest the user has
    had, and never 1, which is only ever the legacy identity (see
    :func:`claim_legacy_device`). A new device speaks ``dr-v2`` only; just
    device 1 may send ``dr-v1`` (section 8.2).
    """
    identity_key_ed25519 = _validate_key(
        identity_key_ed25519, field="identity_key_ed25519"
    )
    identity_key_x25519 = _validate_key(
        identity_key_x25519, field="identity_key_x25519"
    )
    _validate_registration_id(registration_id)
    spk_key_id, spk_public, spk_sig = _validate_signed_prekey(signed_prekey)
    _verify_signed_prekey(identity_key_ed25519, spk_public, spk_sig)
    _check_one_time_prekey_batch(one_time_prekeys)
    name = _validate_device_name(name)
    protocols = _parse_protocols(protocols, allowed=("dr-v2",), default=("dr-v2",))

    devices = (
        await session.exec(select(E2EEDevice).where(E2EEDevice.user_id == user_id))
    ).all()
    live = [d for d in devices if d.status != "revoked"]
    if len(live) >= MAX_DEVICES:
        raise E2EEError(
            ErrorCode.E2EEDeviceLimitExceeded,
            f"An account can have at most {MAX_DEVICES} devices.",
        )
    for d in live:
        if identity_key_ed25519 == d.identity_key_ed25519 or (
            identity_key_x25519 == d.identity_key_x25519
        ):
            # Two copies of one store (one backup restored twice): the copy
            # that lost the claim must make fresh device keys (section 8.3).
            raise E2EEError(
                ErrorCode.E2EEIdentityMismatch,
                f"These identity keys are already device {d.device_id}; "
                "a new device needs its own keys.",
            )

    device_id = max([LEGACY_DEVICE_ID] + [d.device_id for d in devices]) + 1
    now = _now()
    device = E2EEDevice(
        user_id=user_id,
        device_id=device_id,
        name=name,
        identity_key_ed25519=identity_key_ed25519,
        identity_key_x25519=identity_key_x25519,
        registration_id=registration_id,
        protocols=",".join(protocols),
        status="pending",
        created_at=now,
        last_seen_at=now,
    )
    session.add(device)
    try:
        await session.flush()
    except IntegrityError:
        # A concurrent registration took the same device id.
        await session.rollback()
        raise E2EEError(
            ErrorCode.E2EEDeviceConflict,
            "Another device registered at the same time; try again.",
        )

    await _install_signed_prekey(
        session,
        user_id,
        device_id,
        key_id=spk_key_id,
        public_key=spk_public,
        signature=spk_sig,
    )
    await _add_one_time_prekeys(session, user_id, device_id, one_time_prekeys or [])

    if do_commit:
        await session.commit()
        await session.refresh(device)
    return device


async def claim_legacy_device(
    session: AsyncSession,
    user_id: int,
    *,
    claim_id: str,
    identity_key_ed25519: str,
    name: Optional[str] = None,
    protocols: Optional[List[str]] = None,
    do_commit: bool = True,
) -> E2EEDevice:
    """Claim device 1 for a store that holds the legacy identity (section 8.3).

    The first claim wins and records ``claim_id``. Repeating it with the same
    ``claim_id`` is a no-op (a retry); any other ``claim_id`` gets
    ``E2EEDeviceConflict``, and that store must register as a new device.
    The claimer must name device 1's identity key. Device 1 keeps ``dr-v1``
    and may add ``dr-v2`` (it becomes dual-stack).
    """
    if not isinstance(claim_id, str) or not claim_id.strip():
        raise E2EEError(ErrorCode.InvalidInput, "claim_id is required.")
    claim_id = claim_id.strip()
    if len(claim_id) > MAX_CLAIM_ID_LEN:
        raise E2EEError(
            ErrorCode.InvalidInput,
            f"claim_id must be at most {MAX_CLAIM_ID_LEN} characters.",
        )
    identity_key_ed25519 = _validate_key(
        identity_key_ed25519, field="identity_key_ed25519"
    )
    name = _validate_device_name(name)
    protocols = _parse_protocols(protocols, allowed=PROTOCOLS, default=("dr-v1",))
    if "dr-v1" not in protocols:
        protocols.insert(0, "dr-v1")

    device = await get_device(session, user_id, LEGACY_DEVICE_ID)
    if device is None:
        # Published by the old endpoint but never mirrored (not expected
        # after the migration); mirror it now.
        identity = await get_identity(session, user_id)
        if identity is not None:
            device = await _sync_legacy_device(
                session, identity, identity_rotated=False
            )
            await session.flush()
    if device is None or device.status == "revoked":
        raise E2EEError(
            ErrorCode.E2EEDeviceNotFound,
            "This account has no legacy identity to claim.",
        )
    if device.identity_key_ed25519 != identity_key_ed25519:
        raise E2EEError(
            ErrorCode.E2EEIdentityMismatch,
            "identity_key_ed25519 is not device 1's identity key.",
        )

    # The claim is one conditional UPDATE, so of two racing claims exactly
    # one changes the row.
    result = await session.exec(
        update(E2EEDevice)
        .where(
            E2EEDevice.user_id == user_id,
            E2EEDevice.device_id == LEGACY_DEVICE_ID,
            E2EEDevice.claim_id.is_(None),
        )
        .values(claim_id=claim_id)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await session.refresh(device)
        if device.claim_id != claim_id:
            await session.rollback()
            raise E2EEError(
                ErrorCode.E2EEDeviceConflict,
                "Device 1 has already been claimed by another store; "
                "register as a new device.",
            )
    await session.refresh(device)

    if name is not None:
        device.name = name
    device.protocols = ",".join(protocols)
    device.last_seen_at = _now()
    session.add(device)
    if do_commit:
        await session.commit()
        await session.refresh(device)
    return device


async def publish_device_keys(
    session: AsyncSession,
    user_id: int,
    device_id: int,
    *,
    signed_prekey: Optional[Dict[str, Any]] = None,
    one_time_prekeys: Optional[List[Dict[str, Any]]] = None,
    do_commit: bool = True,
) -> Dict[str, Any]:
    """Rotate one device's SPK and/or add to its OPK pool.

    Touches only that device's prekeys, never another device's. The SPK
    signature must verify against the device's identity key. Returns
    ``{"device_id", "added", "available_one_time_prekeys"}``.
    """
    if signed_prekey is None and not one_time_prekeys:
        raise E2EEError(
            ErrorCode.InvalidInput,
            "Send a signed_prekey, one_time_prekeys, or both.",
        )
    if signed_prekey is not None and not isinstance(signed_prekey, dict):
        raise E2EEError(ErrorCode.InvalidInput, "signed_prekey must be an object.")
    _check_one_time_prekey_batch(one_time_prekeys)
    device = await _require_device(session, user_id, device_id)

    if signed_prekey is not None:
        spk_key_id, spk_public, spk_sig = _validate_signed_prekey(signed_prekey)
        _verify_signed_prekey(device.identity_key_ed25519, spk_public, spk_sig)
        await _install_signed_prekey(
            session,
            user_id,
            device_id,
            key_id=spk_key_id,
            public_key=spk_public,
            signature=spk_sig,
        )
    added = await _add_one_time_prekeys(
        session, user_id, device_id, one_time_prekeys or []
    )
    device.last_seen_at = _now()
    session.add(device)
    if do_commit:
        await session.commit()
    return {
        "device_id": device_id,
        "added": added,
        "available_one_time_prekeys": await count_one_time_prekeys(
            session, user_id, device_id=device_id
        ),
    }


async def put_key_backup(
    session: AsyncSession,
    user_id: int,
    *,
    ciphertext: str,
    kdf_salt: str,
    kdf_params: Dict[str, Any],
    nonce: str,
    kdf: str = "argon2id",
    version: int = 1,
    do_commit: bool = True,
) -> UserKeyBackup:
    """Upsert the passphrase-wrapped private-key backup blob for a user.

    ``version`` is the blob's format, 1 or 2; the server never reads it.
    """
    if version not in BACKUP_VERSIONS or isinstance(version, bool):
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial,
            f"Backup version must be one of {', '.join(map(str, BACKUP_VERSIONS))}.",
        )
    if not ciphertext or not kdf_salt or not nonce:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial,
            "Backup requires ciphertext, kdf_salt, and nonce.",
        )
    # Sanity: salt/nonce must be valid base64.
    _decode_b64(kdf_salt)
    _decode_b64(nonce)
    params_json = json.dumps(kdf_params or {}, default=str)

    existing = (
        await session.exec(
            select(UserKeyBackup).where(UserKeyBackup.user_id == user_id)
        )
    ).first()
    if existing is None:
        backup = UserKeyBackup(
            user_id=user_id,
            ciphertext=ciphertext,
            kdf=kdf,
            kdf_salt=kdf_salt,
            kdf_params=params_json,
            nonce=nonce,
            version=version,
        )
        session.add(backup)
    else:
        existing.ciphertext = ciphertext
        existing.kdf = kdf
        existing.kdf_salt = kdf_salt
        existing.kdf_params = params_json
        existing.nonce = nonce
        existing.version = version
        existing.updated_at = _now()
        session.add(existing)
        backup = existing

    if do_commit:
        await session.commit()
        await session.refresh(backup)
    return backup


async def get_key_backup(session: AsyncSession, user_id: int) -> Dict[str, Any]:
    """Return the passphrase-wrapped private-key backup for a user."""
    backup = (
        await session.exec(
            select(UserKeyBackup).where(UserKeyBackup.user_id == user_id)
        )
    ).first()
    if backup is None:
        raise E2EEError(
            ErrorCode.E2EEBackupNotFound, "No key backup exists for this user."
        )
    try:
        params = json.loads(backup.kdf_params)
    except Exception:
        params = {}
    return {
        "ciphertext": backup.ciphertext,
        "kdf": backup.kdf,
        "kdf_salt": backup.kdf_salt,
        "kdf_params": params,
        "nonce": backup.nonce,
        "version": backup.version,
    }


async def delete_key_backup(
    session: AsyncSession, user_id: int, *, do_commit: bool = True
) -> bool:
    backup = (
        await session.exec(
            select(UserKeyBackup).where(UserKeyBackup.user_id == user_id)
        )
    ).first()
    if backup is None:
        return False
    await session.delete(backup)
    if do_commit:
        await session.commit()
    return True
