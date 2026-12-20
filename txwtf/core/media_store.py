"""Encrypted media store — envelope-encrypted, per-recipient key grants.

See ``docs/roadmap/ENCRYPTED_MEDIA_STORE.md``.

The server stores only opaque client-produced ciphertext (a :class:`UserFile`
with ``is_encrypted=True``) plus, for every authorized viewer, a
:class:`MediaKeyGrant` holding the file's content-encryption key (CEK) *sealed*
to that viewer's published public key. The server can never recover the CEK or
the plaintext: it merely gates who may download the ciphertext and hands each
caller back their own sealed CEK to open locally.

Design constraints:

* **Size cap.** Encrypted media is downloaded whole and decrypted in a single
  AEAD pass on the client, so ciphertext size is capped far below the general
  upload limit (default 25 MiB) to avoid forcing clients to buffer/decrypt huge
  blobs. Admin-overridable via the ``media_store`` settings group.
* **Rotation.** Revoking a viewer deletes their grant *and* bumps the object's
  ``cek_version``; the owner re-uploads ciphertext under a fresh CEK and issues
  new grants for the remaining viewers, so a revoked viewer's stale wrap cannot
  open the newer version.

This module never imports FastAPI. HTTP concerns live in
``txwtf.api.media_store``.
"""

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core import create_system_object, get_setting_record
from txwtf.core.codes import ErrorCode
from txwtf.core.defaults import (
    MEDIA_STORE_MAX_ENCRYPTED_BYTES,
    MEDIA_STORE_MAX_GRANTS_PER_OBJECT,
    MEDIA_STORE_SETTINGS_GROUP,
)
from txwtf.core.errors import MediaStoreError
from txwtf.core.model import MediaKeyGrant, StorageBackendType, UserFile
from txwtf.core.scrip import _root_context

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Grantee identity helpers
# ---------------------------------------------------------------------------


def local_grantee(user_id: int) -> str:
    """Canonical grantee string for a local user."""
    return f"user:{int(user_id)}"


def federated_grantee(handle: str) -> str:
    """Canonical grantee string for a federated actor ``@user@domain``."""
    h = (handle or "").strip().lower()
    if not h.startswith("@"):
        h = "@" + h
    return h


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Admin-tunable settings (global; read/created lazily as root)
# ---------------------------------------------------------------------------


async def _setting_int(session: AsyncSession, key: str, default: int) -> int:
    """Read an integer media-store setting (global config, created lazily)."""
    with _root_context(session):
        rec = await get_setting_record(
            session,
            MEDIA_STORE_SETTINGS_GROUP,
            key,
            default=str(default),
            create=True,
            check_ownership=False,
        )
    try:
        return int(rec.val) if rec is not None else int(default)
    except (TypeError, ValueError):
        return int(default)


async def encrypted_media_max_bytes(session: AsyncSession) -> int:
    """Maximum accepted ciphertext size (bytes) for an encrypted media object."""
    return await _setting_int(
        session, "max_encrypted_bytes", MEDIA_STORE_MAX_ENCRYPTED_BYTES
    )


async def max_grants_per_object(session: AsyncSession) -> int:
    """Maximum key grants attachable to one object at a single CEK version."""
    return await _setting_int(
        session, "max_grants_per_object", MEDIA_STORE_MAX_GRANTS_PER_OBJECT
    )


# ---------------------------------------------------------------------------
# Object lookup / access control
# ---------------------------------------------------------------------------


async def get_object(session: AsyncSession, media_object_id: int) -> UserFile:
    """Return an encrypted media object or raise.

    Raises :class:`MediaStoreError` with ``MediaObjectNotFound`` if the file is
    absent or soft-deleted, or ``MediaNotEncrypted`` if the file exists but is
    not an encrypted-media object (guards against pointing the media-store API
    at ordinary public uploads).
    """
    obj = await session.get(UserFile, media_object_id)
    if obj is None or obj.deleted:
        raise MediaStoreError(
            ErrorCode.MediaObjectNotFound, "Encrypted media object not found"
        )
    if not obj.is_encrypted:
        raise MediaStoreError(
            ErrorCode.MediaNotEncrypted, "Media object is not encrypted"
        )
    return obj


def _require_owner(obj: UserFile, owner_user_id: int) -> None:
    if obj.user_id != int(owner_user_id):
        raise MediaStoreError(
            ErrorCode.MediaAccessDenied,
            "Only the owner may manage this media object",
        )


async def _grant_for(
    session: AsyncSession,
    media_object_id: int,
    cek_version: int,
    grantee: str,
) -> Optional[MediaKeyGrant]:
    result = await session.exec(
        select(MediaKeyGrant).where(
            MediaKeyGrant.media_object_id == media_object_id,
            MediaKeyGrant.cek_version == cek_version,
            MediaKeyGrant.grantee == grantee,
        )
    )
    return result.first()


async def get_caller_grant(
    session: AsyncSession, media_object_id: int, grantee: str
) -> Optional[MediaKeyGrant]:
    """Return the caller's grant at the object's *current* CEK version, if any."""
    obj = await get_object(session, media_object_id)
    return await _grant_for(session, obj.id, obj.cek_version, grantee)


async def can_read(session: AsyncSession, media_object_id: int, user_id: int) -> bool:
    """True if ``user_id`` owns the object or holds a current-version grant."""
    obj = await get_object(session, media_object_id)
    if obj.user_id == int(user_id):
        return True
    grant = await _grant_for(session, obj.id, obj.cek_version, local_grantee(user_id))
    return grant is not None


# ---------------------------------------------------------------------------
# Creation
# ---------------------------------------------------------------------------


async def create_encrypted_object(
    session: AsyncSession,
    *,
    owner_user_id: int,
    storage,
    ciphertext: bytes,
    original_name: str,
    checksum_sha256: str,
    encryption_algorithm: str,
    encryption_nonce: str,
    self_wrapped_cek: str,
    grantee_identity_key_id: Optional[str] = None,
    description: Optional[str] = None,
) -> UserFile:
    """Store ciphertext and register the owner's self-grant at CEK version 1.

    ``storage`` is a storage backend (``txwtf.core.storage.StorageBackend``).
    ``self_wrapped_cek`` is the CEK sealed to the owner's own public key so the
    owner can later decrypt their own upload.
    """
    if not ciphertext:
        raise MediaStoreError(ErrorCode.MediaInvalidInput, "Empty ciphertext")
    limit = await encrypted_media_max_bytes(session)
    if len(ciphertext) > limit:
        raise MediaStoreError(
            ErrorCode.MediaSizeLimitExceeded,
            f"Encrypted media exceeds the {limit} byte limit",
        )
    if not self_wrapped_cek:
        raise MediaStoreError(ErrorCode.MediaInvalidInput, "Missing owner wrapped CEK")

    stored = await storage.store(
        ciphertext,
        original_name or "encrypted.bin",
        "application/octet-stream",
        int(owner_user_id),
    )

    obj = await create_system_object(
        session,
        UserFile,
        user_id=int(owner_user_id),
        original_name=original_name or "encrypted.bin",
        mime_type="application/octet-stream",
        file_size=len(ciphertext),
        storage_backend=stored.backend_type,
        storage_key=stored.storage_key,
        checksum_sha256=checksum_sha256,
        description=description,
        is_private=True,
        is_global=False,
        is_encrypted=True,
        encryption_algorithm=encryption_algorithm,
        encryption_nonce=encryption_nonce,
        cek_version=1,
    )

    await create_system_object(
        session,
        MediaKeyGrant,
        media_object_id=obj.id,
        cek_version=1,
        grantee=local_grantee(owner_user_id),
        grantee_domain=None,
        grantee_identity_key_id=grantee_identity_key_id,
        wrapped_cek=self_wrapped_cek,
        wrap_algorithm="crypto_box_seal",
        created_by=int(owner_user_id),
    )

    return obj


# ---------------------------------------------------------------------------
# Grant management
# ---------------------------------------------------------------------------


def _normalize_grant(g: Dict[str, Any]) -> Dict[str, Any]:
    grantee = (g.get("grantee") or "").strip()
    wrapped = g.get("wrapped_cek") or ""
    if not grantee:
        raise MediaStoreError(ErrorCode.MediaInvalidInput, "Missing grantee")
    if not wrapped:
        raise MediaStoreError(
            ErrorCode.MediaInvalidInput, f"Missing wrapped CEK for {grantee}"
        )
    return {
        "grantee": grantee,
        "grantee_domain": (g.get("grantee_domain") or None),
        "grantee_identity_key_id": (g.get("grantee_identity_key_id") or None),
        "wrapped_cek": wrapped,
        "wrap_algorithm": g.get("wrap_algorithm") or "crypto_box_seal",
    }


async def _count_grants(
    session: AsyncSession, media_object_id: int, cek_version: int
) -> int:
    result = await session.exec(
        select(MediaKeyGrant).where(
            MediaKeyGrant.media_object_id == media_object_id,
            MediaKeyGrant.cek_version == cek_version,
        )
    )
    return len(result.all())


async def add_grants(
    session: AsyncSession,
    *,
    media_object_id: int,
    owner_user_id: int,
    grants: Sequence[Dict[str, Any]],
) -> List[MediaKeyGrant]:
    """Attach one or more wrapped-CEK grants at the object's current version.

    Owner-only. Raises ``MediaGrantExists`` if a grant already exists for a
    grantee at the current version (the owner must revoke+rotate to re-issue),
    and ``MediaSizeLimitExceeded``-style ``MediaInvalidInput`` if the grant
    count would exceed the per-object cap.
    """
    obj = await get_object(session, media_object_id)
    _require_owner(obj, owner_user_id)

    normalized = [_normalize_grant(g) for g in grants]
    if not normalized:
        return []

    cap = await max_grants_per_object(session)
    existing = await _count_grants(session, obj.id, obj.cek_version)
    if existing + len(normalized) > cap:
        raise MediaStoreError(
            ErrorCode.MediaInvalidInput,
            f"Grant count would exceed the per-object limit of {cap}",
        )

    for g in normalized:
        dup = await _grant_for(session, obj.id, obj.cek_version, g["grantee"])
        if dup is not None:
            raise MediaStoreError(
                ErrorCode.MediaGrantExists,
                f"A grant already exists for {g['grantee']} at this version",
            )

    created: List[MediaKeyGrant] = []
    for g in normalized:
        row = await create_system_object(
            session,
            MediaKeyGrant,
            media_object_id=obj.id,
            cek_version=obj.cek_version,
            grantee=g["grantee"],
            grantee_domain=g["grantee_domain"],
            grantee_identity_key_id=g["grantee_identity_key_id"],
            wrapped_cek=g["wrapped_cek"],
            wrap_algorithm=g["wrap_algorithm"],
            created_by=int(owner_user_id),
        )
        created.append(row)
    return created


async def list_grants(
    session: AsyncSession, *, media_object_id: int, owner_user_id: int
) -> List[MediaKeyGrant]:
    """List grants at the object's current CEK version (owner-only)."""
    obj = await get_object(session, media_object_id)
    _require_owner(obj, owner_user_id)
    result = await session.exec(
        select(MediaKeyGrant)
        .where(
            MediaKeyGrant.media_object_id == obj.id,
            MediaKeyGrant.cek_version == obj.cek_version,
        )
        .order_by(MediaKeyGrant.grantee)
    )
    return list(result.all())


async def revoke_grant(
    session: AsyncSession,
    *,
    media_object_id: int,
    owner_user_id: int,
    grantee: str,
) -> int:
    """Delete a grantee's grants (all versions). Owner-only.

    The owner should follow a revoke with :func:`rotate_cek` so the revoked
    viewer's previously-downloaded wrap can no longer open freshly rotated
    ciphertext. Returns the number of grants removed.
    """
    obj = await get_object(session, media_object_id)
    _require_owner(obj, owner_user_id)
    if grantee == local_grantee(owner_user_id):
        raise MediaStoreError(
            ErrorCode.MediaInvalidInput, "Owner cannot revoke their own grant"
        )
    result = await session.exec(
        select(MediaKeyGrant).where(
            MediaKeyGrant.media_object_id == obj.id,
            MediaKeyGrant.grantee == grantee,
        )
    )
    rows = list(result.all())
    if not rows:
        raise MediaStoreError(ErrorCode.MediaGrantNotFound, f"No grant for {grantee}")
    for row in rows:
        await session.delete(row)
    await session.commit()
    return len(rows)


# ---------------------------------------------------------------------------
# Rotation
# ---------------------------------------------------------------------------


async def rotate_cek(
    session: AsyncSession,
    *,
    media_object_id: int,
    owner_user_id: int,
    storage,
    ciphertext: bytes,
    checksum_sha256: str,
    encryption_algorithm: str,
    encryption_nonce: str,
    grants: Sequence[Dict[str, Any]],
) -> UserFile:
    """Replace the ciphertext under a fresh CEK and re-issue grants.

    ``grants`` must include the owner's own self-grant (grantee
    ``user:<owner_id>``). All prior grants and the old ciphertext blob are
    removed. Owner-only.
    """
    obj = await get_object(session, media_object_id)
    _require_owner(obj, owner_user_id)

    if not ciphertext:
        raise MediaStoreError(ErrorCode.MediaInvalidInput, "Empty ciphertext")
    limit = await encrypted_media_max_bytes(session)
    if len(ciphertext) > limit:
        raise MediaStoreError(
            ErrorCode.MediaSizeLimitExceeded,
            f"Encrypted media exceeds the {limit} byte limit",
        )

    normalized = [_normalize_grant(g) for g in grants]
    owner_key = local_grantee(owner_user_id)
    if not any(g["grantee"] == owner_key for g in normalized):
        raise MediaStoreError(
            ErrorCode.MediaInvalidInput,
            "Rotation grants must include the owner's self-grant",
        )
    cap = await max_grants_per_object(session)
    if len(normalized) > cap:
        raise MediaStoreError(
            ErrorCode.MediaInvalidInput,
            f"Grant count would exceed the per-object limit of {cap}",
        )
    # Reject duplicate grantees in the same rotation payload.
    seen = set()
    for g in normalized:
        if g["grantee"] in seen:
            raise MediaStoreError(
                ErrorCode.MediaInvalidInput,
                f"Duplicate grantee {g['grantee']} in rotation",
            )
        seen.add(g["grantee"])

    old_storage_key = obj.storage_key
    stored = await storage.store(
        ciphertext,
        obj.original_name or "encrypted.bin",
        "application/octet-stream",
        int(owner_user_id),
    )

    new_version = obj.cek_version + 1

    # Remove every prior grant (all versions).
    result = await session.exec(
        select(MediaKeyGrant).where(MediaKeyGrant.media_object_id == obj.id)
    )
    for row in result.all():
        await session.delete(row)

    obj.storage_key = stored.storage_key
    obj.storage_backend = stored.backend_type
    obj.file_size = len(ciphertext)
    obj.checksum_sha256 = checksum_sha256
    obj.encryption_algorithm = encryption_algorithm
    obj.encryption_nonce = encryption_nonce
    obj.cek_version = new_version
    session.add(obj)
    await session.flush()

    for g in normalized:
        await create_system_object(
            session,
            MediaKeyGrant,
            media_object_id=obj.id,
            cek_version=new_version,
            grantee=g["grantee"],
            grantee_domain=g["grantee_domain"],
            grantee_identity_key_id=g["grantee_identity_key_id"],
            wrapped_cek=g["wrapped_cek"],
            wrap_algorithm=g["wrap_algorithm"],
            created_by=int(owner_user_id),
        )

    # Best-effort removal of the superseded ciphertext blob.
    if old_storage_key and old_storage_key != stored.storage_key:
        try:
            await storage.delete(old_storage_key)
        except Exception:  # pragma: no cover - storage backend specific
            logger.warning("media_store: failed to delete old blob %s", old_storage_key)

    return obj


# ---------------------------------------------------------------------------
# Ciphertext access / deletion
# ---------------------------------------------------------------------------


async def read_ciphertext(
    session: AsyncSession, storage, media_object: UserFile
) -> bytes:
    """Return the raw ciphertext bytes for an encrypted media object."""
    return await storage.retrieve(media_object.storage_key)


async def open_ciphertext(storage, media_object: UserFile):
    """Open an encrypted media object's ciphertext for streaming, ranged reads
    (``StorageBackend.open_reader``)."""
    return await storage.open_reader(media_object.storage_key)


async def delete_object(
    session: AsyncSession,
    *,
    storage,
    media_object_id: int,
    owner_user_id: int,
) -> None:
    """Owner-only hard delete: remove all grants, the blob, and the record."""
    obj = await get_object(session, media_object_id)
    _require_owner(obj, owner_user_id)

    result = await session.exec(
        select(MediaKeyGrant).where(MediaKeyGrant.media_object_id == obj.id)
    )
    for row in result.all():
        await session.delete(row)

    storage_key = obj.storage_key
    obj.deleted = True
    session.add(obj)
    await session.commit()

    if storage_key:
        try:
            await storage.delete(storage_key)
        except Exception:  # pragma: no cover - storage backend specific
            logger.warning("media_store: failed to delete blob %s", storage_key)
