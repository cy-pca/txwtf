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

Everything stored here is either a *public* key or ciphertext the server holds
no key for. The server never sees a plaintext private key or a message body.

Validation is deliberately shallow: we check that submitted key material is
well-formed base64 of the expected length (32-byte X25519/Ed25519 public keys,
64-byte Ed25519 signatures). We do **not** verify the SPK signature server-side
— that is the *recipient* client's responsibility during X3DH, and doing it
here would add no security (a malicious server could lie anyway; clients must
verify regardless).
"""

import base64
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Union

from sqlmodel import select
from sqlalchemy import func as _func
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core.codes import ErrorCode
from txwtf.core.errors import E2EEError
from txwtf.core.model import (
    User,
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

    ``signed_prekey`` is ``{"key_id": int, "public_key": b64, "signature": b64}``.
    ``one_time_prekeys`` is a list of ``{"key_id": int, "public_key": b64}``.

    Rotating the identity key (different from a previously published one)
    invalidates all existing prekeys for the user — a fresh identity means a
    fresh key directory. Republishing the *same* identity key is treated as a
    signed-prekey rotation + OPK top-up.
    """
    identity_key_ed25519 = _validate_key(
        identity_key_ed25519, field="identity_key_ed25519"
    )
    identity_key_x25519 = _validate_key(
        identity_key_x25519, field="identity_key_x25519"
    )
    if not isinstance(registration_id, int) or registration_id < 0:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial,
            "registration_id must be a non-negative int.",
        )
    spk_public = _validate_key(
        signed_prekey.get("public_key", ""), field="signed_prekey.public_key"
    )
    spk_sig = _validate_sig(
        signed_prekey.get("signature", ""), field="signed_prekey.signature"
    )
    spk_key_id = int(signed_prekey.get("key_id", 0))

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

    # If the identity key changed, wipe stale prekeys tied to the old identity.
    if identity_rotated:
        for spk in (
            await session.exec(
                select(UserSignedPreKey).where(UserSignedPreKey.user_id == user_id)
            )
        ).all():
            await session.delete(spk)
        for opk in (
            await session.exec(
                select(UserOneTimePreKey).where(UserOneTimePreKey.user_id == user_id)
            )
        ).all():
            await session.delete(opk)

    # Deactivate any prior SPKs, then install the new active one.
    for spk in (
        await session.exec(
            select(UserSignedPreKey).where(
                UserSignedPreKey.user_id == user_id,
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
                UserSignedPreKey.key_id == spk_key_id,
            )
        )
    ).first()
    if existing_spk is None:
        session.add(
            UserSignedPreKey(
                user_id=user_id,
                key_id=spk_key_id,
                public_key=spk_public,
                signature=spk_sig,
                active=True,
            )
        )
    else:
        existing_spk.public_key = spk_public
        existing_spk.signature = spk_sig
        existing_spk.active = True
        session.add(existing_spk)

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
    """Append one-time prekeys to a user's pool. Returns the number added.

    Duplicate ``key_id`` values (already present for this user) are skipped so
    the operation is idempotent on retry.
    """
    if not prekeys:
        return 0
    if len(prekeys) > MAX_ONE_TIME_PREKEYS_PER_UPLOAD:
        raise E2EEError(
            ErrorCode.E2EEInvalidKeyMaterial,
            f"Too many one-time prekeys (max {MAX_ONE_TIME_PREKEYS_PER_UPLOAD}).",
        )

    existing_ids = {
        row.key_id
        for row in (
            await session.exec(
                select(UserOneTimePreKey).where(UserOneTimePreKey.user_id == user_id)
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
            UserOneTimePreKey(user_id=user_id, key_id=key_id, public_key=public_key)
        )
        added += 1

    if do_commit:
        await session.commit()
    return added


async def count_one_time_prekeys(
    session: AsyncSession, user_id: int, *, available_only: bool = True
) -> int:
    stmt = (
        select(_func.count())
        .select_from(UserOneTimePreKey)
        .where(UserOneTimePreKey.user_id == user_id)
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
    """Return an X3DH prekey bundle for ``user`` (id or local username).

    Consumes one unconsumed one-time prekey (if any remain). X3DH permits a
    bundle without an OPK — the handshake is still secure, just without the
    extra one-time-key contribution — so an empty pool is not an error.
    """
    row = await _resolve_user(session, user)
    identity = await get_identity(session, row.id)
    if identity is None:
        raise E2EEError(
            ErrorCode.E2EEKeysNotFound,
            "User has not published encryption keys.",
        )

    spk = (
        await session.exec(
            select(UserSignedPreKey).where(
                UserSignedPreKey.user_id == row.id,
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
    if identity is None:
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
    """Upsert the passphrase-wrapped private-key backup blob for a user."""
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
