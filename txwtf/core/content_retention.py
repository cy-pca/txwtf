"""Content retention — age-based expiry of posts, media and federated flows.

This complements :mod:`txwtf.core.retention` (which prunes operational logs and
statistics) with *content* retention:

* **Local public posts / media** — a site-wide policy set by admins. Age-based
  expiry of public timeline content and the public media grid. ``0`` days
  disables expiry (the default, so nothing is deleted until an admin opts in).
* **Private content** — each user manages their own retention horizon for their
  *non-public* posts and media. ``0`` disables (default).
* **Per-peer federated flows** — the network can carry large Usenet-style flows
  of remote messages, media and objects cached from peer domains. Admins set a
  retention horizon *per origin domain* (and per content category) after which
  the cached remote copy is dropped. Local/authoritative content is never
  touched by peer policy.

All policy values live in the ``retention`` settings group under dedicated
``content`` / ``peer`` sub-trees (kept separate from the log-retention keys used
by :mod:`txwtf.core.retention`). Reads and writes run inside
a module-level root elevation helper so the sweeper and the policy accessors
operate on global (unowned) settings without per-user permission checks; the API
layer is responsible for authorizing callers before invoking the setters.

This module never imports FastAPI. HTTP concerns live in
``txwtf.api.content_retention``.
"""

import json
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core import get_setting, get_setting_record, set_setting
from txwtf.core.codes import ErrorCode
from txwtf.core.defaults import (
    RETENTION_LOCAL_PUBLIC_MEDIA_DAYS,
    RETENTION_LOCAL_PUBLIC_POST_DAYS,
    RETENTION_PEER_MEDIA_DAYS,
    RETENTION_PEER_MESSAGE_DAYS,
    RETENTION_PEER_OBJECT_DAYS,
    RETENTION_SETTINGS_GROUP,
)
from txwtf.core.errors import SettingsError
from txwtf.core.model import (
    FederatedObject,
    GlobalSettings,
    ObjectMetadata,
    Post,
    PostVisibility,
    UserFile,
)

logger = logging.getLogger(__name__)


@contextmanager
def _as_root(session: AsyncSession):
    """Temporarily elevate ``session`` to the root user (``__user_id = 0``).

    Uses ``setattr``/``getattr`` with the literal attribute name so the write
    targets the same ``__user_id`` attribute that the module-level permission
    helpers read (a class-based context manager would name-mangle the attribute
    and silently fail to elevate).
    """
    had = hasattr(session, "__user_id")
    saved = getattr(session, "__user_id", None)
    setattr(session, "__user_id", 0)
    try:
        yield session
    finally:
        if had:
            setattr(session, "__user_id", saved)
        else:
            try:
                delattr(session, "__user_id")
            except AttributeError:
                pass


GROUP = RETENTION_SETTINGS_GROUP

# Setting sub-tree roots (kept distinct from txwtf.core.retention's log keys).
_CONTENT = "content"
_PRIVATE = "private"
# Per-peer policies live as a single JSON blob keyed by domain (domains can't be
# setting-identifier path components).
_PEER_BLOB = "peer_policies"

# Local (admin) policy leaf keys.
LOCAL_PUBLIC_POST_DAYS = "local_public_post_days"
LOCAL_PUBLIC_MEDIA_DAYS = "local_public_media_days"

# Private (per-user) policy leaf keys.
PRIVATE_POST_DAYS = "post_days"
PRIVATE_MEDIA_DAYS = "media_days"

# Per-peer policy leaf keys, one per federated content category.
PEER_MESSAGE_DAYS = "message_days"
PEER_MEDIA_DAYS = "media_days"
PEER_OBJECT_DAYS = "object_days"

# Federated object type -> retention category. Anything unmapped is an
# "object" (the catch-all covering value transfers, reactions, etc.).
_MEDIA_OBJ_TYPES = frozenset(
    {"media", "image", "video", "audio", "attachment", "file", "document"}
)
_MESSAGE_OBJ_TYPES = frozenset(
    {"post", "reply", "note", "message", "dm", "comment", "reaction"}
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def peer_category(obj_type: Optional[str]) -> str:
    """Classify a federated object type into a retention category."""
    t = (obj_type or "").strip().lower()
    if t in _MEDIA_OBJ_TYPES:
        return "media"
    if t in _MESSAGE_OBJ_TYPES:
        return "message"
    return "object"


def _clamp_days(value: Any) -> int:
    """Coerce a policy value to a non-negative int (``0`` disables expiry)."""
    try:
        days = int(value)
    except (TypeError, ValueError):
        return 0
    return days if days > 0 else 0


# ---------------------------------------------------------------------------
# Setting accessors (privileged: run as root over global settings)
# ---------------------------------------------------------------------------


async def _get(session: AsyncSession, *path: str, default: int) -> int:
    with _as_root(session):
        value = await get_setting(session, GROUP, *path, default=str(default))
    return _clamp_days(value)


async def _set(session: AsyncSession, *path_and_value) -> None:
    with _as_root(session):
        await set_setting(session, GROUP, *path_and_value)


# -- Local (admin) policy ---------------------------------------------------


async def get_local_policy(session: AsyncSession) -> Dict[str, int]:
    """Return the site-wide local public retention policy (days; 0 = off)."""
    return {
        "public_post_days": await _get(
            session,
            _CONTENT,
            LOCAL_PUBLIC_POST_DAYS,
            default=RETENTION_LOCAL_PUBLIC_POST_DAYS,
        ),
        "public_media_days": await _get(
            session,
            _CONTENT,
            LOCAL_PUBLIC_MEDIA_DAYS,
            default=RETENTION_LOCAL_PUBLIC_MEDIA_DAYS,
        ),
    }


async def set_local_policy(
    session: AsyncSession,
    *,
    public_post_days: Optional[int] = None,
    public_media_days: Optional[int] = None,
) -> Dict[str, int]:
    """Update the site-wide local public retention policy."""
    if public_post_days is not None:
        await _set(
            session,
            _CONTENT,
            LOCAL_PUBLIC_POST_DAYS,
            str(_clamp_days(public_post_days)),
        )
    if public_media_days is not None:
        await _set(
            session,
            _CONTENT,
            LOCAL_PUBLIC_MEDIA_DAYS,
            str(_clamp_days(public_media_days)),
        )
    return await get_local_policy(session)


# -- Private (per-user) policy ----------------------------------------------


def _uid_key(user_id: int) -> str:
    """Encode a numeric user id into a valid setting identifier (``u<id>``)."""
    return f"u{int(user_id)}"


def _uid_from_key(key: str) -> Optional[int]:
    if not key or not key.startswith("u"):
        return None
    try:
        return int(key[1:])
    except (TypeError, ValueError):
        return None


async def get_private_policy(session: AsyncSession, user_id: int) -> Dict[str, int]:
    """Return a user's private (non-public) content retention policy."""
    uid = _uid_key(user_id)
    return {
        "post_days": await _get(
            session, _CONTENT, _PRIVATE, uid, PRIVATE_POST_DAYS, default=0
        ),
        "media_days": await _get(
            session, _CONTENT, _PRIVATE, uid, PRIVATE_MEDIA_DAYS, default=0
        ),
    }


async def set_private_policy(
    session: AsyncSession,
    user_id: int,
    *,
    post_days: Optional[int] = None,
    media_days: Optional[int] = None,
) -> Dict[str, int]:
    """Update a user's private content retention policy."""
    uid = _uid_key(user_id)
    if post_days is not None:
        await _set(
            session,
            _CONTENT,
            _PRIVATE,
            uid,
            PRIVATE_POST_DAYS,
            str(_clamp_days(post_days)),
        )
    if media_days is not None:
        await _set(
            session,
            _CONTENT,
            _PRIVATE,
            uid,
            PRIVATE_MEDIA_DAYS,
            str(_clamp_days(media_days)),
        )
    return await get_private_policy(session, user_id)


# -- Per-peer policy --------------------------------------------------------
#
# Peer domains contain dots and can exceed the setting-identifier length/charset
# limits, so per-domain policies can't be stored as nested setting keys. They
# live instead as a single JSON blob under ``retention/peer_policies`` mapping
# ``{domain: {message_days, media_days, object_days}}``.


def _normalize_domain(domain: str) -> str:
    d = (domain or "").strip().lower().rstrip(".")
    if not d:
        raise SettingsError(ErrorCode.InvalidInput, "Peer domain must not be empty")
    return d


async def _load_peer_blob(session: AsyncSession) -> Dict[str, Dict[str, int]]:
    with _as_root(session):
        raw = await get_setting(session, GROUP, _PEER_BLOB, default="{}")
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        return {}
    return data


async def _store_peer_blob(
    session: AsyncSession, data: Dict[str, Dict[str, int]]
) -> None:
    with _as_root(session):
        await set_setting(session, GROUP, _PEER_BLOB, json.dumps(data, sort_keys=True))


def _peer_entry(entry: Optional[Dict[str, Any]]) -> Dict[str, int]:
    entry = entry or {}
    return {
        "message_days": _clamp_days(
            entry.get("message_days", RETENTION_PEER_MESSAGE_DAYS)
        ),
        "media_days": _clamp_days(entry.get("media_days", RETENTION_PEER_MEDIA_DAYS)),
        "object_days": _clamp_days(
            entry.get("object_days", RETENTION_PEER_OBJECT_DAYS)
        ),
    }


async def get_peer_policy(session: AsyncSession, domain: str) -> Dict[str, int]:
    """Return the retention policy for content cached from ``domain``."""
    d = _normalize_domain(domain)
    blob = await _load_peer_blob(session)
    return _peer_entry(blob.get(d))


async def set_peer_policy(
    session: AsyncSession,
    domain: str,
    *,
    message_days: Optional[int] = None,
    media_days: Optional[int] = None,
    object_days: Optional[int] = None,
) -> Dict[str, int]:
    """Update the retention policy for content cached from ``domain``."""
    d = _normalize_domain(domain)
    blob = await _load_peer_blob(session)
    current = _peer_entry(blob.get(d))
    if message_days is not None:
        current["message_days"] = _clamp_days(message_days)
    if media_days is not None:
        current["media_days"] = _clamp_days(media_days)
    if object_days is not None:
        current["object_days"] = _clamp_days(object_days)
    blob[d] = current
    await _store_peer_blob(session, blob)
    return current


async def _child_nodes(session: AsyncSession, *path: str) -> List[GlobalSettings]:
    """Return the direct child setting rows under ``GROUP/<path>`` (or [])."""
    with _as_root(session):
        try:
            node = await get_setting_record(
                session, GROUP, *path, create=False, check_ownership=False
            )
        except SettingsError:
            return []
        rows = (
            await session.exec(
                select(GlobalSettings).where(GlobalSettings.parent_id == node.id)
            )
        ).all()
    return list(rows)


async def list_peer_policies(session: AsyncSession) -> Dict[str, Dict[str, int]]:
    """Return every explicitly-configured per-peer policy keyed by domain."""
    blob = await _load_peer_blob(session)
    return {domain: _peer_entry(entry) for domain, entry in blob.items()}


# ---------------------------------------------------------------------------
# Sweeper
# ---------------------------------------------------------------------------


async def sweep_local_public_posts(
    session: AsyncSession, *, now: Optional[datetime] = None, limit: int = 500
) -> int:
    """Hard-delete public posts older than the local public-post horizon.

    Returns the number of root posts expired (each also removes its thread).
    """
    policy = await get_local_policy(session)
    days = policy["public_post_days"]
    if days <= 0:
        return 0
    from txwtf.core.social import expire_post

    now = now or _now()
    cutoff = now - timedelta(days=days)
    rows = (
        await session.exec(
            select(Post.id)
            .where(
                Post.visibility == PostVisibility.PUBLIC,
                Post.deleted == False,  # noqa: E712
                Post.created_at != None,  # noqa: E711
                Post.created_at < cutoff,
            )
            .order_by(Post.created_at)
            .limit(limit)
        )
    ).all()
    expired = 0
    for pid in rows:
        try:
            if await expire_post(session, pid):
                expired += 1
        except Exception:  # pragma: no cover - defensive
            logger.warning("content_retention: failed to expire post %s", pid)
    if expired:
        logger.info("content_retention: expired %d local public posts", expired)
    return expired


async def _sweep_media(
    session: AsyncSession,
    *,
    storage,
    cutoff: datetime,
    is_private: bool,
    user_id: Optional[int] = None,
    limit: int = 500,
) -> int:
    """Soft-delete + purge blobs for UserFiles older than ``cutoff``.

    ``is_private`` selects private vs public (non-global, non-encrypted) media.
    Encrypted media-store objects are never swept here (they are private by
    construction and owner-managed).
    """
    conds = [
        UserFile.deleted == False,  # noqa: E712
        UserFile.is_encrypted == False,  # noqa: E712
        UserFile.is_global == False,  # noqa: E712
        UserFile.is_private == is_private,
        ObjectMetadata.created_time != None,  # noqa: E711
        ObjectMetadata.created_time < cutoff,
    ]
    if user_id is not None:
        conds.append(UserFile.user_id == int(user_id))
    rows = (
        await session.exec(
            select(UserFile)
            .join(ObjectMetadata, UserFile.metadata_id == ObjectMetadata.id)
            .where(*conds)
            .order_by(ObjectMetadata.created_time)
            .limit(limit)
        )
    ).all()
    removed = 0
    for uf in rows:
        storage_key = uf.storage_key
        uf.deleted = True
        session.add(uf)
        removed += 1
        if storage is not None and storage_key:
            try:
                await storage.delete(storage_key)
            except Exception:  # pragma: no cover - storage backend specific
                logger.warning(
                    "content_retention: failed to delete blob %s", storage_key
                )
    if removed:
        await session.commit()
    return removed


async def sweep_local_public_media(
    session: AsyncSession,
    *,
    storage=None,
    now: Optional[datetime] = None,
    limit: int = 500,
) -> int:
    """Soft-delete public media older than the local public-media horizon."""
    policy = await get_local_policy(session)
    days = policy["public_media_days"]
    if days <= 0:
        return 0
    now = now or _now()
    cutoff = now - timedelta(days=days)
    removed = await _sweep_media(
        session, storage=storage, cutoff=cutoff, is_private=False, limit=limit
    )
    if removed:
        logger.info("content_retention: removed %d local public media", removed)
    return removed


async def sweep_private_content(
    session: AsyncSession,
    *,
    storage=None,
    now: Optional[datetime] = None,
    limit: int = 500,
) -> Dict[str, int]:
    """Apply each user's private retention policy to their non-public content."""
    now = now or _now()
    from txwtf.core.social import expire_post

    posts_expired = 0
    media_removed = 0
    for user_node in await _child_nodes(session, _CONTENT, _PRIVATE):
        uid = _uid_from_key(user_node.var)
        if uid is None:
            continue
        policy = await get_private_policy(session, uid)

        post_days = policy["post_days"]
        if post_days > 0:
            cutoff = now - timedelta(days=post_days)
            rows = (
                await session.exec(
                    select(Post.id)
                    .where(
                        Post.user_id == uid,
                        Post.visibility != PostVisibility.PUBLIC,
                        Post.deleted == False,  # noqa: E712
                        Post.created_at != None,  # noqa: E711
                        Post.created_at < cutoff,
                    )
                    .order_by(Post.created_at)
                    .limit(limit)
                )
            ).all()
            for pid in rows:
                try:
                    if await expire_post(session, pid):
                        posts_expired += 1
                except Exception:  # pragma: no cover - defensive
                    logger.warning(
                        "content_retention: failed to expire private post %s", pid
                    )

        media_days = policy["media_days"]
        if media_days > 0:
            cutoff = now - timedelta(days=media_days)
            media_removed += await _sweep_media(
                session,
                storage=storage,
                cutoff=cutoff,
                is_private=True,
                user_id=uid,
                limit=limit,
            )
    if posts_expired or media_removed:
        logger.info(
            "content_retention: private sweep expired %d posts, %d media",
            posts_expired,
            media_removed,
        )
    return {"posts_expired": posts_expired, "media_removed": media_removed}


async def sweep_peer_objects(
    session: AsyncSession, *, now: Optional[datetime] = None, limit: int = 1000
) -> int:
    """Drop cached remote federated objects past their per-peer horizon.

    Objects are aged from ``received_at`` and bucketed by origin domain +
    category (message/media/object). ``0`` days for a category disables expiry
    for that category. Local/authoritative rows are never removed.
    """
    now = now or _now()
    rows = (
        await session.exec(
            select(FederatedObject)
            .where(
                FederatedObject.is_local == False,  # noqa: E712
                FederatedObject.is_deleted == False,  # noqa: E712
            )
            .limit(limit)
        )
    ).all()

    # Cache resolved policies per domain to avoid repeated setting lookups.
    policy_cache: Dict[str, Dict[str, int]] = {}
    removed = 0
    for obj in rows:
        domain = (obj.origin_domain or "").strip().lower()
        if not domain:
            continue
        if domain not in policy_cache:
            try:
                policy_cache[domain] = await get_peer_policy(session, domain)
            except SettingsError:
                policy_cache[domain] = {}
        policy = policy_cache[domain]
        category = peer_category(obj.obj_type)
        days = policy.get(f"{category}_days", 0)
        if days <= 0:
            continue
        received = _aware(obj.received_at)
        if received is None:
            continue
        if received < now - timedelta(days=days):
            await session.delete(obj)
            removed += 1
    if removed:
        await session.commit()
        logger.info("content_retention: evicted %d cached peer objects", removed)
    return removed


async def sweep_all(
    session: AsyncSession, *, storage=None, now: Optional[datetime] = None
) -> Dict[str, Any]:
    """Run every content-retention sweep and return per-category counts."""
    now = now or _now()
    result: Dict[str, Any] = {
        "local_posts_expired": await sweep_local_public_posts(session, now=now),
        "local_media_removed": await sweep_local_public_media(
            session, storage=storage, now=now
        ),
        "peer_objects_evicted": await sweep_peer_objects(session, now=now),
    }
    result["private"] = await sweep_private_content(session, storage=storage, now=now)

    # Also run the TTL-based lazy-cache eviction so expired refresh-on-access
    # rows are cleaned even when no per-peer age policy applies.
    try:
        from txwtf.core.fed_cache import evict_expired

        result["cache_evicted"] = await evict_expired(session, now=now)
    except Exception:  # pragma: no cover - defensive
        logger.warning("content_retention: fed_cache eviction failed", exc_info=True)
        result["cache_evicted"] = 0
    return result
