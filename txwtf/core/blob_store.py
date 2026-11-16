"""Durable blob store — organizable metadata & tags over ``UserFile``.

The file/blob API (``/social/files``) doubles as a durable, portable blob
backend for bot memory and general use. This module adds the *organizable* and
*discoverable* layer on top of the raw bytes: normalized free-form tags (in the
``UserFileTag`` table), a coarse ``purpose`` category, and an open JSON
key/value metadata bag — plus owner-scoped search over them.

It deliberately holds **no** FastAPI or storage-backend concerns: the HTTP
endpoints in ``txwtf.api.social`` call these helpers, and byte storage/overwrite
lives in ``txwtf.core.storage``. Validation problems raise ``ValueError`` so the
API layer's ``map_txwtf_errors`` surfaces them as HTTP 400.

Everything here is owner-scoped: tags carry a denormalized ``owner_user_id`` and
the search helper always filters by owner, so one bot/user never discovers
another's blobs through metadata.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from sqlalchemy import func
from sqlmodel import delete as sa_delete
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.model import UserFile, UserFileTag

# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------

MAX_TAGS_PER_FILE = 64
MAX_TAG_LENGTH = 128
MAX_PURPOSE_LENGTH = 128
# Serialized size cap for the open key/value metadata bag (16 KiB). Keeps the
# structured bag lightweight; large payloads belong in the blob bytes.
MAX_BLOB_METADATA_BYTES = 16 * 1024


# ---------------------------------------------------------------------------
# Normalization / validation
# ---------------------------------------------------------------------------


def parse_tag_input(value: Union[None, str, Sequence[str]]) -> List[str]:
    """Coerce a tag input into a raw list of strings, pre-normalization.

    Accepts ``None`` (→ empty), an already-split sequence, or a single string
    that is either a JSON array (``["a","b"]``) or a comma/whitespace-separated
    list (``"a, b c"``). This lets multipart form fields and JSON bodies share
    one code path.
    """
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                loaded = json.loads(s)
            except ValueError:
                loaded = None
            if isinstance(loaded, list):
                return [str(v) for v in loaded]
        # Comma-separated (falling back to whitespace) list.
        parts = [p for p in s.split(",")] if "," in s else s.split()
        return parts
    raise ValueError("tags must be a list or a comma-separated string")


def normalize_tag(tag: str) -> str:
    """Normalize a single tag: trim, strip a leading ``#``, lower-case."""
    t = (tag or "").strip()
    if t.startswith("#"):
        t = t[1:].strip()
    return t.lower()


def normalize_tags(tags: Union[None, str, Sequence[str]]) -> List[str]:
    """Normalize and de-duplicate a tag input, preserving first-seen order.

    Tags are trimmed, lower-cased and de-duplicated so filtering is predictable
    and portable across databases. Raises ``ValueError`` if any tag exceeds
    :data:`MAX_TAG_LENGTH` or the count exceeds :data:`MAX_TAGS_PER_FILE`.
    """
    seen: set = set()
    out: List[str] = []
    for raw in parse_tag_input(tags):
        t = normalize_tag(raw)
        if not t:
            continue
        if len(t) > MAX_TAG_LENGTH:
            raise ValueError(
                f"tag too long (max {MAX_TAG_LENGTH} characters): {t[:32]}..."
            )
        if t in seen:
            continue
        seen.add(t)
        out.append(t)
    if len(out) > MAX_TAGS_PER_FILE:
        raise ValueError(f"too many tags (max {MAX_TAGS_PER_FILE})")
    return out


def normalize_purpose(purpose: Optional[str]) -> Optional[str]:
    """Trim a purpose category; empty → ``None``. Length-validated."""
    if purpose is None:
        return None
    p = purpose.strip()
    if not p:
        return None
    if len(p) > MAX_PURPOSE_LENGTH:
        raise ValueError(f"purpose too long (max {MAX_PURPOSE_LENGTH} characters)")
    return p


def serialize_metadata(metadata: Union[None, str, Dict[str, Any]]) -> Optional[str]:
    """Validate and serialize the open key/value metadata bag to JSON text.

    Accepts ``None``, an already-JSON string, or a dict. The bag must be a JSON
    object (not a list/scalar) and serialize to at most
    :data:`MAX_BLOB_METADATA_BYTES`. Returns ``None`` for an empty bag.
    """
    if metadata is None:
        return None
    if isinstance(metadata, str):
        s = metadata.strip()
        if not s:
            return None
        try:
            obj = json.loads(s)
        except ValueError as e:
            raise ValueError(f"metadata must be valid JSON: {e}")
    elif isinstance(metadata, dict):
        obj = metadata
    else:
        raise ValueError("metadata must be a JSON object")
    if not isinstance(obj, dict):
        raise ValueError("metadata must be a JSON object (key/value mapping)")
    if not obj:
        return None
    encoded = json.dumps(obj, separators=(",", ":"), sort_keys=True)
    if len(encoded.encode("utf-8")) > MAX_BLOB_METADATA_BYTES:
        raise ValueError(
            f"metadata too large (max {MAX_BLOB_METADATA_BYTES} bytes serialized)"
        )
    return encoded


def parse_metadata(raw: Optional[str]) -> Dict[str, Any]:
    """Parse stored metadata JSON text back into a dict (``{}`` if empty/bad)."""
    if not raw:
        return {}
    try:
        obj = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return obj if isinstance(obj, dict) else {}


# ---------------------------------------------------------------------------
# Tag persistence
# ---------------------------------------------------------------------------


async def set_file_tags(
    session: AsyncSession,
    *,
    user_file_id: int,
    owner_user_id: int,
    tags: Union[None, str, Sequence[str]],
    commit: bool = True,
) -> List[str]:
    """Replace all tags on a file with the normalized input set.

    Deletes the file's existing tag rows and inserts the normalized set, so a
    metadata update is declarative (the passed list becomes the file's tags).
    Returns the stored tags. Does not verify ownership — callers gate that.
    """
    normalized = normalize_tags(tags)

    await session.exec(
        sa_delete(UserFileTag).where(UserFileTag.user_file_id == user_file_id)
    )
    for t in normalized:
        session.add(
            UserFileTag(
                user_file_id=user_file_id,
                owner_user_id=owner_user_id,
                tag=t,
            )
        )
    if commit:
        await session.commit()
    else:
        await session.flush()
    return normalized


async def get_file_tags(session: AsyncSession, user_file_id: int) -> List[str]:
    """Return the sorted tags for a single file."""
    result = await session.exec(
        select(UserFileTag.tag)
        .where(UserFileTag.user_file_id == user_file_id)
        .order_by(UserFileTag.tag)
    )
    return list(result.all())


async def get_tags_for_files(
    session: AsyncSession, file_ids: Sequence[int]
) -> Dict[int, List[str]]:
    """Batch-fetch tags for many files → ``{file_id: [tags...]}`` (avoids N+1)."""
    ids = list(file_ids)
    if not ids:
        return {}
    result = await session.exec(
        select(UserFileTag.user_file_id, UserFileTag.tag)
        .where(UserFileTag.user_file_id.in_(ids))
        .order_by(UserFileTag.tag)
    )
    out: Dict[int, List[str]] = {fid: [] for fid in ids}
    for fid, tag in result.all():
        out.setdefault(fid, []).append(tag)
    return out


# ---------------------------------------------------------------------------
# Search / filtering
# ---------------------------------------------------------------------------


def tag_filter_subquery(
    tags: Sequence[str],
    match_all: bool = True,
    owner_user_id: Optional[int] = None,
):
    """Build a ``select(user_file_id)`` subquery of files matching ``tags``.

    ``match_all`` requires every tag (AND); otherwise any tag matches (OR).
    When ``owner_user_id`` is given the match is restricted to that owner's tag
    rows (owner-scoped search); otherwise membership alone is used (so it can
    filter an already permission-constrained set that may include shared files).
    """
    conds = [UserFileTag.tag.in_(list(tags))]
    if owner_user_id is not None:
        conds.append(UserFileTag.owner_user_id == owner_user_id)
    stmt = select(UserFileTag.user_file_id).where(*conds)
    if match_all and len(tags) > 1:
        stmt = stmt.group_by(UserFileTag.user_file_id).having(
            func.count(func.distinct(UserFileTag.tag)) == len(tags)
        )
    else:
        stmt = stmt.distinct()
    return stmt


async def search_user_files(
    session: AsyncSession,
    *,
    owner_user_id: int,
    tags: Union[None, str, Sequence[str]] = None,
    match_all: bool = True,
    purpose: Optional[str] = None,
    mime_type_prefix: Optional[str] = None,
    search: Optional[str] = None,
    include_deleted: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> Tuple[List[UserFile], int]:
    """Owner-scoped search over a user's own blobs by tags/purpose/type/name.

    Strictly scoped to ``owner_user_id`` — this never surfaces other users'
    files, even global/group-shared ones (that broader listing is
    ``list_user_files``). Returns ``(files, total_count)``; ``total_count`` is
    the match count before pagination.
    """
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))

    where = [UserFile.user_id == owner_user_id]
    if not include_deleted:
        where.append(UserFile.deleted == False)  # noqa: E712

    norm_purpose = normalize_purpose(purpose)
    if norm_purpose:
        where.append(UserFile.purpose == norm_purpose)

    if mime_type_prefix:
        where.append(UserFile.mime_type.startswith(mime_type_prefix))

    if search:
        term = f"%{search}%"
        where.append(UserFile.original_name.ilike(term))

    norm_tags = normalize_tags(tags)
    if norm_tags:
        where.append(
            UserFile.id.in_(
                tag_filter_subquery(
                    norm_tags, match_all=match_all, owner_user_id=owner_user_id
                )
            )
        )

    total = int(
        (await session.exec(select(func.count(UserFile.id)).where(*where))).one() or 0
    )

    stmt = (
        select(UserFile)
        .where(*where)
        .order_by(UserFile.created_at.desc(), UserFile.id.desc())
        .offset(offset)
        .limit(limit)
    )
    files = list((await session.exec(stmt)).all())
    return files, total
