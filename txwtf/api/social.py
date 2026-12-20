"""
TX.WTF Social Media API

FastAPI router for social media functionality:
- Posts (create, read, update, delete)
- Reactions (likes)
- Follows
- Timelines
- Hashtags
- Direct messages
- File uploads

All endpoints emit real-time events via WebSocket for live updates.
"""

import json
import logging
import os
import re
import tempfile
import uuid as _uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated, Any, Dict, List, Optional, Union

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    UploadFile,
    File,
    Form,
    Header,
    Request,
)
from fastapi.responses import HTMLResponse, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.api.blob_response import blob_response
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.model import PostVisibility
from txwtf.core.model import PostGoneReason
from txwtf.core import social
from txwtf.core import dm_bridge
from txwtf.core import links
from txwtf.core import emoji_images
from txwtf.core.storage import get_storage_backend, StoredFile
from txwtf.core.codes import PermissionCode

logger = logging.getLogger(__name__)


# User-facing messages for a post that is no longer available (POST_TYPES
# feature 5). Keyed by ``PostGoneReason`` value.
_POST_GONE_MESSAGES = {
    PostGoneReason.DELETED_BY_AUTHOR.value: "The author removed this post.",
    PostGoneReason.DELETED_BY_ADMIN.value: "This post was removed by a moderator.",
    PostGoneReason.EXPIRED.value: "This was a disappearing post and has expired.",
    PostGoneReason.NOT_FOUND.value: "This post doesn't exist or the link may be incorrect.",
}


# =============================================================================
# Request/Response Models
# =============================================================================


def _tip_total_for(post, viewer_id: Optional[int]) -> Optional[str]:
    """Return the post's tip total as a string when it should be visible to the
    viewer (author opted in, or the viewer is the author), else ``None``."""
    if getattr(post, "show_tip_total", True) or post.user_id == viewer_id:
        return str(getattr(post, "tip_total_scrip", 0))
    return None


def _revenue_total_for(post, viewer_id: Optional[int]) -> Optional[str]:
    """Return the post's unlock revenue total as a string when it should be
    visible to the viewer (author opted in, or the viewer is the author),
    else ``None``."""
    if getattr(post, "show_revenue_total", False) or post.user_id == viewer_id:
        return str(getattr(post, "revenue_scrip", 0))
    return None


def _expiration_fields(post):
    """Return ``(expires_at_iso, time_remaining_seconds)`` for a disappearing
    post, or ``(None, None)`` for a permanent one. The countdown is clamped at
    zero so the client never shows a negative timer."""
    expires_at = getattr(post, "expires_at", None)
    if expires_at is None:
        return None, None
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    remaining = int((expires_at - datetime.now(timezone.utc)).total_seconds())
    if remaining < 0:
        remaining = 0
    return expires_at.isoformat(), remaining


def _promotion_fields(post):
    """Return ``(is_promoted, promoted_until_iso, promotion_tier)`` for a post.
    ``is_promoted`` is only True while the boost is still active."""
    promoted_until = getattr(post, "promoted_until", None)
    is_promoted = bool(getattr(post, "is_promoted", False))
    if promoted_until is not None:
        if promoted_until.tzinfo is None:
            promoted_until = promoted_until.replace(tzinfo=timezone.utc)
        if promoted_until <= datetime.now(timezone.utc):
            is_promoted = False
    return (
        is_promoted,
        promoted_until.isoformat() if promoted_until is not None else None,
        getattr(post, "promotion_tier", None),
    )


def _dislike_fields(post, viewer_id: Optional[int]):
    """Return ``(dislike_count, score)`` for a post — but only to its author.

    Dislike totals are kept private (visible to the author/admin) to avoid
    pile-on dynamics; for everyone else both values are ``None`` (POST_TYPES
    feature 7)."""
    is_author = viewer_id is not None and viewer_id == post.user_id
    if not is_author:
        return (None, None)
    like_count = getattr(post, "like_count", 0) or 0
    dislike_count = getattr(post, "dislike_count", 0) or 0
    return (dislike_count, like_count - dislike_count)


async def _lock_view(session, post, viewer_id: Optional[int]):
    """Resolve paid-content gating for a post relative to a viewer.

    Returns ``(content, content_html, attachments_allowed, is_locked)``. For a
    locked post the content is replaced with a placeholder, the rendered HTML
    is dropped, and attachments must be hidden by the caller.
    """
    if not getattr(post, "is_paid_content", False):
        return post.content, post.content_html, True, False
    # Author always sees their own paid content.
    if viewer_id is not None and viewer_id == post.user_id:
        return post.content, post.content_html, True, False
    if viewer_id is not None and await social.user_has_unlocked(
        session, viewer_id, post.id
    ):
        return post.content, post.content_html, True, False
    placeholder = (
        f"\U0001f512 This post is locked. Pay {post.price_scrip} scrip to unlock."
    )
    return placeholder, None, False, True


class PostCreate(BaseModel):
    """Request to create a post."""

    content: Optional[str] = Field(
        default="",
        max_length=4096,
        description="Post content (can be empty if attachments present)",
    )
    visibility: str = Field(
        default="public",
        description="Visibility: public, followers, group, private, unlisted",
    )
    reply_to_id: Optional[int] = Field(
        default=None, description="ID of post being replied to"
    )
    repost_id: Optional[int] = Field(
        default=None, description="ID of post being reposted"
    )
    visible_to_group_id: Optional[int] = Field(
        default=None, description="Group ID for group visibility"
    )
    attachment_ids: Optional[List[int]] = Field(
        default=None, description="List of file attachment IDs"
    )
    is_paid_content: bool = Field(
        default=False, description="Whether viewers must pay scrip to unlock this post"
    )
    price_scrip: Optional[str] = Field(
        default=None,
        description="Unlock price in scrip (decimal string); required when is_paid_content",
    )
    expires_in: Optional[int] = Field(
        default=None,
        description="Seconds until this post auto-deletes (disappearing post). Omit for permanent.",
    )


class PostUpdate(BaseModel):
    """Request to update a post."""

    content: Optional[str] = Field(
        default=None, min_length=1, max_length=4096, description="Updated content"
    )
    show_tip_total: Optional[bool] = Field(
        default=None,
        description="Toggle public visibility of the tip total on this post",
    )
    show_revenue_total: Optional[bool] = Field(
        default=None,
        description="Toggle public visibility of the unlock revenue total",
    )


class PostResponse(BaseModel):
    """Post data in response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    content: str
    content_html: Optional[str]
    visibility: str
    reply_to_id: Optional[int]
    repost_id: Optional[int]
    thread_root_id: Optional[int]
    reply_count: int
    repost_count: int
    reaction_count: int
    view_count: int
    created_at: datetime
    updated_at: Optional[datetime]

    # Tipping (POST_TYPES feature). tip_total_scrip is only populated when the
    # author has enabled visibility or the viewer is the author.
    tip_count: int = 0
    tip_total_scrip: Optional[str] = None
    show_tip_total: bool = True

    # Paid/locked content (POST_TYPES feature). is_locked indicates the viewer
    # must pay to see the content; revenue_scrip is gated like tip_total_scrip.
    is_paid_content: bool = False
    price_scrip: Optional[str] = None
    is_locked: bool = False
    unlock_count: int = 0
    revenue_scrip: Optional[str] = None

    # Disappearing posts (POST_TYPES feature). expires_at is ISO-8601;
    # time_remaining_seconds is the countdown for the client.
    expires_at: Optional[str] = None
    time_remaining_seconds: Optional[int] = None
    is_ephemeral: bool = False

    # Paid promotions (POST_TYPES feature). is_promoted/promoted_until reflect
    # whether the post is currently boosted in the ranked feed.
    is_promoted: bool = False
    promoted_until: Optional[str] = None
    promotion_tier: Optional[str] = None

    # Dislike / scoring (POST_TYPES feature 7). dislike_count and score are only
    # populated for the post's author (kept private to avoid pile-ons);
    # user_has_disliked reflects the current viewer's own dislike state.
    dislike_count: Optional[int] = None
    score: Optional[int] = None
    user_has_disliked: Optional[bool] = None

    # Extended info (populated by API)
    author: Optional[Dict[str, Any]] = None
    user_has_reacted: Optional[bool] = None
    user_has_reposted: Optional[bool] = None
    user_repost_id: Optional[int] = None  # ID of user's repost for un-reposting
    reactions_summary: Optional[List[Dict[str, Any]]] = None
    attachments: Optional[List[Dict[str, Any]]] = None
    reposted_post: Optional[Dict[str, Any]] = (
        None  # The original post if this is a repost
    )
    link_previews: Optional[List[Dict[str, Any]]] = (
        None  # OpenGraph previews for links in post
    )


class ReactionCreate(BaseModel):
    """Request to add a reaction."""

    emoji: str = Field(default="heart", description="Emoji name for reaction")


class TipCreate(BaseModel):
    """Request to tip a post."""

    amount: str = Field(
        ...,
        description="Tip amount in scrip (decimal string, e.g. '50' or '12.5')",
    )


class PromoteCreate(BaseModel):
    """Request to purchase a paid promotion for a post."""

    tier: str = Field(
        ...,
        description="Promotion tier: 'basic', 'standard', or 'premium'",
    )


class ReadLevelUpdate(BaseModel):
    """Request to update the viewer's content-filter read level.

    Posts whose net score (likes minus dislikes) falls below this threshold
    are hidden from the viewer's timelines (POST_TYPES feature 7)."""

    read_level: int = Field(
        ...,
        description="Minimum net score a post needs to be shown to the viewer.",
    )


class FollowCreate(BaseModel):
    """Request to follow a user."""

    user_id: int = Field(..., description="ID of user to follow")


class DMCreate(BaseModel):
    """Request to send a direct message."""

    content: str = Field(..., min_length=1, max_length=4096)
    attachment_ids: Optional[List[int]] = None
    price_scrip: Optional[str] = Field(
        default=None,
        description="Unlock price in scrip (decimal string) to send this as a paid/locked message",
    )
    expires_in: Optional[int] = Field(
        default=None,
        gt=0,
        description="Seconds until this message auto-deletes (disappearing message). Overrides the conversation default TTL.",
    )


class GroupConversationCreate(BaseModel):
    """Request to create a group conversation."""

    participant_ids: List[int] = Field(..., min_length=1)
    name: Optional[str] = None


class ConversationResponse(BaseModel):
    """Conversation data in response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: Optional[str]
    is_group: bool
    participant_1_id: Optional[int]
    participant_2_id: Optional[int]
    creator_id: int
    last_message_at: Optional[datetime]
    created_at: datetime
    # Disappearing-messages default TTL in seconds (POST_TYPES feature 12).
    default_message_ttl: Optional[int] = None
    # Opt-in end-to-end encryption: once true, the conversation carries only
    # opaque ciphertext (see docs/ENCRYPTED_MESSAGING.md).
    is_encrypted: bool = False
    # The caller's own read state, in GET /social/dm/conversations only (None
    # elsewhere): messages from others since it last read the conversation,
    # and when that was (POST .../read clears the one and sets the other).
    # Never another participant's.
    unread_count: Optional[int] = None
    last_read_at: Optional[datetime] = None
    # Whether it reaches a Direct Connect hub (txwtf.core.dm_bridge): marked by
    # a participant, or with an active hub guest. A bridged conversation can't
    # be end-to-end encrypted.
    bridged: bool = False
    # Whether it can be encrypted now: not yet encrypted, not bridged, and no
    # active guest (guests have no /e2ee routes). A client shows its lock
    # button by this, and its own words for ``bridged``.
    can_encrypt: bool = False


class GroupParticipantResponse(BaseModel):
    """A group conversation participant with role (POST_TYPES feature 14)."""

    user_id: int
    username: Optional[str] = None
    name: Optional[str] = None
    avatar_url: Optional[str] = None
    role: str = "member"
    invited_by_id: Optional[int] = None


class GroupParticipantsAdd(BaseModel):
    """Request to add participants to a group (POST_TYPES feature 14)."""

    user_ids: List[int] = Field(..., min_length=1)


class GroupRoleUpdate(BaseModel):
    """Request to change a participant's role (POST_TYPES feature 14)."""

    role: str = Field(..., pattern="^(admin|member)$")


class GroupUpdate(BaseModel):
    """Request to rename a group conversation (POST_TYPES feature 14)."""

    name: Optional[str] = Field(default=None, min_length=1, max_length=256)


class DMResponse(BaseModel):
    """Direct message in response."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    conversation_id: int
    sender_id: int
    content: str
    content_html: Optional[str]
    created_at: datetime
    attachments: Optional[List["FileUploadResponse"]] = None
    # Paid/locked message fields (POST_TYPES feature 11). is_locked indicates
    # the viewer has NOT unlocked a paid message (content/html are masked).
    is_paid_content: bool = False
    price_scrip: Optional[str] = None
    is_locked: bool = False
    unlock_count: int = 0
    # Disappearing-message fields (POST_TYPES feature 12).
    expires_at: Optional[datetime] = None
    is_ephemeral: bool = False
    time_remaining_seconds: Optional[int] = None
    # Reaction fields (POST_TYPES feature 13). reactions is a grouped summary:
    # [{"emoji": "heart", "unicode": "❤️", "count": 3, "me": true}].
    reaction_count: int = 0
    reactions: Optional[List[Dict[str, Any]]] = None
    # Group system messages (POST_TYPES feature 14): centered, muted events
    # (joins/leaves/role changes) authored by the system user (sender_id 0).
    is_system: bool = False


class ConversationSettingsUpdate(BaseModel):
    """Request to update conversation-level settings."""

    default_message_ttl: Optional[int] = Field(
        default=None,
        gt=0,
        description="Default seconds until new messages auto-delete (null disables disappearing mode)",
    )


class DMReactionCreate(BaseModel):
    """Request to add a reaction to a direct message."""

    emoji: str = Field(
        default="heart",
        min_length=1,
        max_length=64,
        description="Emoji shortcode/name (defaults to 'heart' for the like button)",
    )


class FollowStatsResponse(BaseModel):
    """Follow statistics response."""

    followers_count: int
    following_count: int


class RepliesResponse(BaseModel):
    """Response model for post replies."""

    replies: List[PostResponse]
    has_more: bool = False


class TagResponse(BaseModel):
    """Response model for a hashtag/tag."""

    id: int
    name: str
    slug: str
    description: Optional[str]
    owner_user_id: Optional[int]
    owner_username: Optional[str] = None
    owner_group_id: Optional[int]
    owner_group_name: Optional[str] = None
    pinned_post_id: Optional[int]
    post_count: int
    created_at: Optional[datetime]

    @field_validator("description")
    @classmethod
    def _sanitize_description(cls, v: Optional[str]) -> Optional[str]:
        # Hashtag descriptions are Quill HTML the SPA renders with innerHTML.
        # They are sanitized on write (core.social.update_tag / admin_update_tag);
        # doing it here as well covers rows stored before that fix.
        return social.sanitize_html_field(v)


class TagListResponse(BaseModel):
    """Paginated list of tags."""

    tags: List[TagResponse]
    total: int
    limit: int
    offset: int


class TagUpdateRequest(BaseModel):
    """Request model for updating a tag."""

    description: Optional[str] = None
    pinned_post_id: Optional[int] = None

    def pinned_post_id_or_unset(self) -> Any:
        """Return the pin to apply, or ``...`` when the field was omitted.

        ``pinned_post_id`` defaults to ``None``, which is also the value a
        client sends to unpin, so the value alone cannot tell "leave the pin
        alone" apart from "clear the pin". Pydantic records which fields the
        request body actually supplied: an explicit ``null`` reaches the core
        layer as ``None`` (clear), while an omitted field becomes the ``...``
        "no change" sentinel that ``update_tag`` and ``admin_update_tag``
        expect. Treating ``None`` itself as "no change" is what stopped
        owners from ever unpinning: the unpin request returned 200 and
        silently kept the pin.
        """
        if "pinned_post_id" in self.model_fields_set:
            return self.pinned_post_id
        return ...


class TimelineResponse(BaseModel):
    """Paginated timeline response."""

    posts: List[PostResponse]
    has_more: bool
    next_before_id: Optional[int]
    total: Optional[int] = None
    feed_mode: Optional[str] = None
    tag: Optional[TagResponse] = None
    pinned_post: Optional[PostResponse] = None


class FederatedPostResponse(BaseModel):
    """A public post received from a peer domain (federated timeline).

    Remote posts are not local ``Post`` rows: they have no local id and take
    no local reactions or replies. ``content_html`` is rendered here from the
    plain ``content``; the peer's own HTML is never served.
    """

    object_id: str
    origin_domain: str
    actor: Optional[str] = None
    author_username: Optional[str] = None
    content: str
    content_html: str
    created_at: Optional[datetime] = None
    received_at: Optional[datetime] = None
    edited_at: Optional[str] = None
    is_reply: bool = False
    remote_post_id: Optional[int] = None
    remote_reply_to_id: Optional[int] = None
    url: Optional[str] = None


class FederatedTimelineResponse(BaseModel):
    """Paginated federated timeline. Pass ``next_cursor`` as ``cursor``."""

    posts: List[FederatedPostResponse]
    has_more: bool
    next_cursor: Optional[str] = None


class PostViewBatchRequest(BaseModel):
    """Batch request to record views for posts rendered in any feed."""

    post_ids: List[int]


class FileUploadResponse(BaseModel):
    """Response from file upload."""

    id: int
    original_name: str
    mime_type: str
    file_size: int
    url: str
    downsampled: bool = False
    original_size: Optional[int] = None
    # Phase E5 — media in transit. When True the stored bytes are an opaque
    # client-produced ciphertext; algorithm/nonce are non-secret opaque
    # metadata (the key is delivered client-to-client over E2EE).
    is_encrypted: bool = False
    encryption_algorithm: Optional[str] = None
    encryption_nonce: Optional[str] = None
    # Durable blob backend metadata (organizable/discoverable bot-memory blobs).
    # A stable, id-based content URL for the raw bytes: GET this to fetch the
    # blob directly by id regardless of the underlying storage key.
    content_url: Optional[str] = None
    owner_id: Optional[int] = None
    is_private: bool = False
    purpose: Optional[str] = None
    tags: List[str] = Field(default_factory=list)
    metadata: Dict[str, Any] = Field(default_factory=dict)
    created_at: Optional[str] = None
    updated_at: Optional[str] = None


# Resumable (chunked) upload support
# ----------------------------------
# Chunk size advertised to clients for resumable uploads (8 MiB).
RESUMABLE_CHUNK_SIZE = 8 * 1024 * 1024

_RESUMABLE_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


class ResumableInitRequest(BaseModel):
    """Request body to begin a resumable upload."""

    filename: str
    total_size: int
    mime_type: str
    description: Optional[str] = None
    alt_text: Optional[str] = None
    is_global: bool = False
    shared_with_group_id: Optional[int] = None
    downsample: bool = False
    # Phase E5 — media in transit (opaque client-encrypted blob).
    is_encrypted: bool = False
    encryption_algorithm: Optional[str] = None
    encryption_nonce: Optional[str] = None
    # Durable blob backend metadata (see upload_file for semantics).
    is_private: bool = False
    purpose: Optional[str] = None
    tags: Optional[List[str]] = None
    metadata: Optional[Dict[str, Any]] = None


class BlobMetadataUpdate(BaseModel):
    """Partial update of a blob's organizable metadata.

    Only fields present in the request are applied (pydantic ``model_fields_set``
    distinguishes "omitted" from an explicit value), so an omitted field is left
    unchanged. ``tags`` and ``metadata`` are full replacements, not merges.
    """

    purpose: Optional[str] = None
    tags: Optional[List[str]] = None
    metadata: Optional[Dict[str, Any]] = None
    description: Optional[str] = None
    alt_text: Optional[str] = None


class ResumableInitResponse(BaseModel):
    """Response when a resumable upload session is created."""

    upload_id: str
    offset: int
    chunk_size: int
    total_size: int


class ResumableStatusResponse(BaseModel):
    """Current state of a resumable upload (used for resume + chunk acks)."""

    upload_id: str
    offset: int
    total_size: int


def _resumable_base_dir() -> Path:
    """Directory where in-progress resumable uploads are staged on local disk.

    Staging is always local (independent of the configured storage backend);
    the assembled file is handed to the storage backend on completion.
    """
    base = os.environ.get("TXWTF_RESUMABLE_TMP") or os.path.join(
        tempfile.gettempdir(), "txwtf-resumable"
    )
    path = Path(base)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _resumable_paths(upload_id: str):
    """Return (data_path, meta_path) for an upload id, validating the id shape
    to prevent path traversal."""
    if not _RESUMABLE_UUID_RE.match(upload_id or ""):
        raise HTTPException(400, "Invalid upload id")
    base = _resumable_base_dir()
    return base / f"{upload_id}.data", base / f"{upload_id}.json"


def _read_resumable_meta(meta_path: Path, user_id: int) -> Dict[str, Any]:
    """Load and ownership-check an upload session's metadata sidecar."""
    if not meta_path.exists():
        raise HTTPException(404, "Upload session not found")
    try:
        with open(meta_path, "r") as f:
            meta = json.load(f)
    except (OSError, ValueError):
        raise HTTPException(404, "Upload session not found")
    if meta.get("user_id") != user_id:
        # Do not leak existence of other users' sessions.
        raise HTTPException(404, "Upload session not found")
    return meta


def _etag_matches(if_none_match: Optional[str], etag: str) -> bool:
    """Whether an ``If-None-Match`` header names ``etag`` (RFC 9110 13.1.2).

    Comparison is weak: a ``W/`` prefix is ignored, and ``*`` matches any.
    """
    if not if_none_match:
        return False
    for candidate in if_none_match.split(","):
        candidate = candidate.strip()
        if candidate == "*":
            return True
        if candidate.startswith("W/"):
            candidate = candidate[2:]
        if candidate == etag:
            return True
    return False


async def _emoji_image_or_502(loading):
    """Await an emoji image load, turning a failed copy into a 502.

    ``no-store`` keeps the failure out of caches, and ``Retry-After`` says
    when a new attempt will be made.
    """
    try:
        return await loading
    except emoji_images.EmojiImageError as exc:
        headers = {"Cache-Control": "no-store"}
        if exc.retry_after:
            headers["Retry-After"] = str(exc.retry_after)
        raise HTTPException(
            status_code=502,
            detail=f"Emoji image unavailable: {exc}",
            headers=headers,
        )


def _content_url_for(file_id: int) -> str:
    """Stable, id-addressed URL for a blob's raw bytes (backend-independent)."""
    return f"/social/files/{file_id}/content"


def _client_url(user_file: "UserFile", url: Optional[str]) -> Optional[str]:
    """``url`` for a client: signed when the file is private (see
    txwtf.core.upload_access)."""
    from txwtf.core.upload_access import upload_url_for

    return upload_url_for(
        url, user_file.storage_key, user_file.is_private, file_id=user_file.id
    )


def _build_file_response(
    user_file: "UserFile",
    url: str,
    tags: Optional[List[str]] = None,
    *,
    downsampled: bool = False,
    original_size: Optional[int] = None,
) -> "FileUploadResponse":
    """Build a :class:`FileUploadResponse` from a ``UserFile`` row + its tags."""
    from txwtf.core.blob_store import parse_metadata

    return FileUploadResponse(
        id=user_file.id,
        original_name=user_file.original_name,
        mime_type=user_file.mime_type,
        file_size=user_file.file_size,
        url=_client_url(user_file, url),
        downsampled=downsampled,
        original_size=original_size,
        is_encrypted=user_file.is_encrypted,
        encryption_algorithm=user_file.encryption_algorithm,
        encryption_nonce=user_file.encryption_nonce,
        content_url=_content_url_for(user_file.id),
        owner_id=user_file.user_id,
        is_private=user_file.is_private,
        purpose=user_file.purpose,
        tags=list(tags or []),
        metadata=parse_metadata(user_file.blob_metadata),
        created_at=(user_file.created_at.isoformat() if user_file.created_at else None),
        updated_at=(user_file.updated_at.isoformat() if user_file.updated_at else None),
    )


async def _viewer_can_read_file(session, user_file, current_user_id: int) -> bool:
    """Whether ``current_user_id`` may read a blob's raw bytes.

    The owner always can. A non-private blob is readable when it is global or
    shared with a group the caller belongs to. Private blobs are owner-only.
    An admin holding ``SocialFileRead`` may read any blob.
    """
    if user_file.user_id == current_user_id:
        return True

    if not user_file.is_private:
        if user_file.is_global:
            return True
        if user_file.shared_with_group_id is not None:
            from txwtf.core.model import GroupAssociation
            from sqlmodel import select

            res = await session.exec(
                select(GroupAssociation.group_id).where(
                    GroupAssociation.user_id == current_user_id,
                    GroupAssociation.group_id == user_file.shared_with_group_id,
                )
            )
            if res.first() is not None:
                return True

    from txwtf.core import user_has_permission

    return await user_has_permission(
        session, current_user_id, PermissionCode.SocialFileRead
    )


async def _may_moderate_posts(
    session, user_id: int, permission_code: PermissionCode
) -> bool:
    """Whether a caller may act on other users' posts with an ADMIN post
    permission (SocialPostDelete, SocialPostUpdate). A super-admin
    (User.is_admin) always may. The core functions still authorize the code
    themselves; this only says which branch they take for a non-author."""
    from txwtf.core import user_has_permission

    return await user_has_permission(session, user_id, permission_code)


def _blob_item_dict(
    user_file: "UserFile", url: str, tags: Optional[List[str]] = None
) -> Dict[str, Any]:
    """Common JSON dict for a blob in list/search responses (with metadata)."""
    from txwtf.core.blob_store import parse_metadata

    return {
        "id": user_file.id,
        "original_name": user_file.original_name,
        "mime_type": user_file.mime_type,
        "file_size": user_file.file_size,
        "url": _client_url(user_file, url),
        "content_url": _content_url_for(user_file.id),
        "created_at": (
            user_file.created_at.isoformat() if user_file.created_at else None
        ),
        "updated_at": (
            user_file.updated_at.isoformat() if user_file.updated_at else None
        ),
        "description": user_file.description,
        "alt_text": user_file.alt_text,
        "is_global": user_file.is_global,
        "is_private": user_file.is_private,
        "shared_with_group_id": user_file.shared_with_group_id,
        "owner_id": user_file.user_id,
        "purpose": user_file.purpose,
        "tags": list(tags or []),
        "metadata": parse_metadata(user_file.blob_metadata),
        "is_encrypted": user_file.is_encrypted,
        "encryption_algorithm": user_file.encryption_algorithm,
        "encryption_nonce": user_file.encryption_nonce,
    }


async def _finalize_stored_upload(
    session,
    storage,
    content: bytes,
    filename: str,
    mime_type: str,
    user_id: int,
    description: Optional[str],
    alt_text: Optional[str],
    is_global: bool,
    shared_with_group_id: Optional[int],
    downsample: bool,
    is_encrypted: bool = False,
    encryption_algorithm: Optional[str] = None,
    encryption_nonce: Optional[str] = None,
    is_private: bool = False,
    purpose: Optional[str] = None,
    tags: Optional[Any] = None,
    metadata: Optional[Any] = None,
) -> "FileUploadResponse":
    """Validate, store, and record an uploaded file's bytes.

    Shared by the simple (single-request) and resumable upload paths so both
    enforce identical size, quota and MIME rules and produce the same record.

    When ``is_encrypted`` is set the bytes are an opaque client-produced
    ciphertext (Phase E5 — media in transit): the server never holds the key,
    so it must not downsample/preview/inspect the content and it skips the
    MIME allow-list (the true content-type is hidden inside the E2EE payload).

    When ``is_private`` is set the blob is durable owner-only storage (e.g. a
    bot memory snapshot): it is hidden from public media grids and, like the
    encrypted path, is exempt from the MIME allow-list so arbitrary blob types
    (application/json, application/octet-stream, …) can be stored. The
    allow-list still gates web-renderable media that is shared/global.
    ``purpose``/``tags``/``metadata`` are the organizable metadata layer.
    """
    from txwtf.core.model import UserFile, User
    from txwtf.core import blob_store
    from sqlmodel import select, func

    # Validate/normalize the organizable metadata up front so a bad request
    # fails before any bytes are written.
    norm_purpose = blob_store.normalize_purpose(purpose)
    norm_tags = blob_store.normalize_tags(tags)
    serialized_metadata = blob_store.serialize_metadata(metadata)

    # Arbitrary (non-allow-listed) blob types are permitted for the owner's own
    # private storage and for opaque encrypted blobs; shared/global web media
    # still goes through the MIME allow-list.
    arbitrary_ok = is_private or is_encrypted

    # Optionally downsample static raster images (opt-in, e.g. for avatars).
    # Animated images and videos are left untouched. Encrypted blobs are never
    # touched — the server can't read them.
    original_size: Optional[int] = None
    was_downsampled = False
    upload_filename = filename or "upload"
    upload_mime = mime_type or "application/octet-stream"
    # MIME allow-list is checked against the originally declared type.
    declared_mime = upload_mime
    if downsample and not is_encrypted:
        from txwtf.core.storage import downsample_image

        new_content, new_mime, was_downsampled = downsample_image(content, upload_mime)
        if was_downsampled:
            original_size = len(content)
            content = new_content
            upload_mime = new_mime
            # JPEG output — normalize the extension.
            base = os.path.splitext(upload_filename)[0]
            upload_filename = f"{base}.jpg"

    # Validate file size
    max_size = storage.config.max_file_size
    if len(content) > max_size:
        raise HTTPException(413, f"File too large. Max size: {max_size} bytes")

    # Check user storage limit
    user_stmt = select(User).where(User.id == user_id)
    user_result = await session.exec(user_stmt)
    user = user_result.first()
    if user:
        storage_limit = user.storage_limit or (2 * 1024 * 1024 * 1024)  # 2GB default
        usage_stmt = select(func.coalesce(func.sum(UserFile.file_size), 0)).where(
            UserFile.user_id == user_id,
            UserFile.deleted == False,
        )
        usage_result = await session.exec(usage_stmt)
        current_usage = int(usage_result.one() or 0)
        if current_usage + len(content) > storage_limit:
            remaining = storage_limit - current_usage
            raise HTTPException(
                413,
                f"Storage limit exceeded. You have {remaining:,} bytes "
                f"remaining of {storage_limit:,} total.",
            )

    # Validate MIME type. Encrypted blobs are opaque octet-streams whose real
    # type is hidden inside the E2EE payload; private own-storage blobs may be
    # arbitrary types — so the allow-list applies only to shared web media.
    if storage.config.allowed_mime_types and not arbitrary_ok:
        if declared_mime not in storage.config.allowed_mime_types:
            raise HTTPException(415, f"File type not allowed: {declared_mime}")

    # Cross-check the *real* bytes against the declared type. The client
    # content_type is not trusted: a file uploaded as image/png whose bytes are
    # actually HTML/SVG/JS could later be served and executed by a browser
    # (stored XSS). ``upload_mime`` is the type actually being stored (post
    # downsample). Encrypted blobs are opaque and skipped.
    #
    # This is a NARROW belt-and-suspenders check. The primary, robust XSS
    # defense is serve-time: SecureUploadStaticFiles forces
    # Content-Disposition: attachment + X-Content-Type-Options: nosniff + a CSP
    # sandbox, which neutralizes inline HTML/SVG execution regardless of the
    # stored bytes. So here we only REJECT content that positively looks like
    # executable markup under a non-text declared type. We do NOT require a
    # positive image/PDF magic-byte match: legitimate but atypical (or
    # synthetic) media that carries no recognizable signature is still safe to
    # store because it can never be served inline, and requiring a signature
    # only produces false-positive 415s on such uploads.
    if not is_encrypted:
        from txwtf.core.storage import content_looks_like_markup

        is_text_type = upload_mime in ("text/plain", "text/markdown")
        # Never store active markup under a non-text (media/binary) type.
        if not is_text_type and content_looks_like_markup(content):
            raise HTTPException(
                415, "File content looks like markup and cannot be stored as this type"
            )

    # Store file
    stored = await storage.store(
        file_data=content,
        filename=upload_filename,
        mime_type=upload_mime,
        user_id=user_id,
    )

    # Create database record
    user_file = UserFile(
        user_id=user_id,
        original_name=upload_filename,
        mime_type=upload_mime,
        file_size=len(content),
        storage_backend=stored.backend_type,
        storage_key=stored.storage_key,
        preview_storage_key=stored.preview_storage_key,
        checksum_sha256=stored.checksum,
        cached_url=stored.public_url,
        description=description,
        alt_text=alt_text,
        is_global=is_global,
        shared_with_group_id=shared_with_group_id,
        is_private=is_private,
        purpose=norm_purpose,
        blob_metadata=serialized_metadata,
        is_encrypted=is_encrypted,
        encryption_algorithm=encryption_algorithm if is_encrypted else None,
        encryption_nonce=encryption_nonce if is_encrypted else None,
    )
    session.add(user_file)
    await session.commit()
    await session.refresh(user_file)

    if norm_tags:
        await blob_store.set_file_tags(
            session,
            user_file_id=user_file.id,
            owner_user_id=user_id,
            tags=norm_tags,
        )

    response = _build_file_response(
        user_file,
        stored.public_url or "",
        norm_tags,
        downsampled=was_downsampled,
        original_size=original_size,
    )
    return response


# =============================================================================
# Helper Functions
# =============================================================================


async def build_link_previews(session, post_id: int) -> Optional[List[Dict[str, Any]]]:
    """
    Build link preview data for a post.

    Args:
        session: Database session
        post_id: ID of the post

    Returns:
        List of link preview dictionaries, or None if no links
    """
    post_links = await links.get_post_links(session, post_id)
    if not post_links:
        return None

    link_previews = []
    for link in post_links:
        if link.og_title or link.og_description or link.og_image_url:
            link_previews.append(
                {
                    "url": link.original_url,
                    "original_url": link.original_url,  # For frontend compatibility
                    "short_url": f"/l/{link.short_code}",
                    "short_code": link.short_code,
                    "title": link.og_title,
                    "description": link.og_description,
                    "image_url": link.og_image_url,
                    "og_title": link.og_title,  # For frontend compatibility
                    "og_description": link.og_description,
                    "og_image_url": link.og_image_url,
                    "og_image": link.og_image_url,
                    "site_name": link.og_site_name,
                    "og_site_name": link.og_site_name,
                    "domain": link.domain,
                }
            )

    return link_previews if link_previews else None


async def _link_previews_for(
    session, post, viewer_id: Optional[int]
) -> Optional[List[Dict[str, Any]]]:
    """Link previews for ``post`` as ``viewer_id`` sees it.

    Previews carry the URLs and OG metadata of links in the post text, so they
    follow the paid-content lock like attachments do: ``None`` while the post
    is locked for this viewer.
    """
    if not (await _lock_view(session, post, viewer_id))[2]:
        return None
    return await build_link_previews(session, post.id)


async def build_reposted_post(
    session, original_post, viewer_id: Optional[int] = None
) -> Optional[Dict[str, Any]]:
    """
    Build reposted post data including link previews.

    Args:
        session: Database session
        original_post: The original post being reposted
        viewer_id: The id of the user viewing the repost (or ``None`` for an
            anonymous viewer), used to gate paid/locked content (feature 2).

    Returns:
        Dictionary with original post data, or None if post is None
    """
    if not original_post:
        return None

    original_author = await social._get_user_brief(session, original_post.user_id)
    original_link_previews = await build_link_previews(session, original_post.id)

    # Apply paid-content gating to the embedded original (feature 2): a locked
    # original post shows a placeholder, drops its rendered HTML, hides
    # attachments and link previews, until the viewer has unlocked it.
    content, content_html, attachments_allowed, is_locked = await _lock_view(
        session, original_post, viewer_id
    )
    if attachments_allowed:
        original_attachments = await social.get_post_attachments(
            session, original_post.id
        )
    else:
        original_attachments = []
        original_link_previews = None

    return {
        "id": original_post.id,
        "user_id": original_post.user_id,
        "content": content,
        "content_html": content_html,
        "created_at": (
            original_post.created_at.isoformat() if original_post.created_at else None
        ),
        "author": original_author,
        "attachments": original_attachments,
        "reaction_count": original_post.reaction_count,
        "reply_count": original_post.reply_count,
        "repost_count": original_post.repost_count,
        "link_previews": original_link_previews,
        "is_paid_content": bool(getattr(original_post, "is_paid_content", False)),
        "is_locked": is_locked,
        "price_scrip": (
            str(original_post.price_scrip)
            if getattr(original_post, "price_scrip", None) is not None
            else None
        ),
    }


# =============================================================================
# Router Factory
# =============================================================================


def create_social_router(
    engine: AsyncEngine,
    jwt_secret: str,
    jwt_algorithm: str = "HS256",
) -> APIRouter:
    """
    Create the social media API router.

    Args:
        engine: SQLAlchemy async engine
        jwt_secret: JWT secret for authentication
        jwt_algorithm: JWT algorithm

    Returns:
        FastAPI router with all social endpoints
    """
    # Import here to avoid circular imports
    from txwtf.api import JWTBearer, JWTBearerOptional, map_txwtf_errors
    from txwtf.core import (
        get_site_title,
        get_site_description,
        get_site_logo,
        get_site_logo_small,
    )
    from txwtf.core import get_site_logo_file_id, get_site_logo_small_file_id
    from txwtf.core import get_login_hero_file_id, get_login_hero_url
    from txwtf.core import get_site_default_theme
    from txwtf.version import version as app_version

    router = APIRouter(prefix="/social", tags=["social"])

    # ==========================================================================
    # Public Endpoints (No authentication required)
    # ==========================================================================

    class SiteInfoResponse(BaseModel):
        """Public site information."""

        title: str
        description: str
        version: str
        logo: Optional[str] = None
        logo_small: Optional[str] = None
        logo_file_id: Optional[int] = None
        logo_small_file_id: Optional[int] = None
        logo_file_url: Optional[str] = None
        logo_small_file_url: Optional[str] = None
        login_hero_file_id: Optional[int] = None
        login_hero_file_url: Optional[str] = None
        login_hero_url: Optional[str] = None
        default_theme: Optional[str] = None
        # As GET /calls/config: {enabled, allow_anonymous, relay_url,
        # max_members} (CALLS_AND_GUESTS.md).
        calls: Optional[Dict[str, Any]] = None

    async def _calls_config(session) -> Dict[str, Any]:
        from txwtf.core.calls import call_settings

        settings = await call_settings(session)
        return {
            k: settings[k]
            for k in ("enabled", "allow_anonymous", "relay_url", "max_members")
        }

    @router.get(
        "/site-info",
        response_model=SiteInfoResponse,
        summary="Get public site information",
        description="Get site title, description, version, and logos without authentication.",
    )
    async def get_site_info() -> SiteInfoResponse:
        """Get public site information."""
        from sqlmodel import select

        from txwtf.core.model import UserFile
        from txwtf.core.storage import get_storage_backend

        async def _file_url(session, file_id: Optional[int], setting: str):
            """The URL of a site image setting's UserFile, or None."""
            if file_id is None:
                return None
            stmt = select(UserFile).where(
                UserFile.id == file_id,
                UserFile.deleted == False,
            )
            user_file = (await session.exec(stmt)).first()
            if user_file is None:
                return None
            # A storage backend that can't give a URL leaves the field null
            # rather than failing the public endpoint, but says why.
            try:
                return await get_storage_backend().get_url(user_file.storage_key)
            except Exception as e:
                logger.warning(
                    f"site-info: no URL for {setting} {file_id} "
                    f"({type(e).__name__}: {e})"
                )
                return None

        async with map_txwtf_errors():
            # Use the root/system session to guarantee settings read permissions even before
            # any real users are created during test isolation/reset flows.
            async with get_session(engine, user_id=0) as session:
                title = await get_site_title(session)
                description = await get_site_description(session)
                logo = await get_site_logo(session)
                logo_small = await get_site_logo_small(session)
                logo_file_id = await get_site_logo_file_id(session)
                logo_small_file_id = await get_site_logo_small_file_id(session)
                login_hero_file_id = await get_login_hero_file_id(session)
                login_hero_url = await get_login_hero_url(session)
                default_theme = await get_site_default_theme(session)

                # Resolve file URLs for logo attachments
                logo_file_url = await _file_url(
                    session, logo_file_id, "site_logo_file_id"
                )
                logo_small_file_url = await _file_url(
                    session, logo_small_file_id, "site_logo_small_file_id"
                )
                login_hero_file_url = await _file_url(
                    session, login_hero_file_id, "login_hero_file_id"
                )

                return SiteInfoResponse(
                    title=title,
                    description=description,
                    version=app_version,
                    logo=logo,
                    logo_small=logo_small,
                    logo_file_id=logo_file_id,
                    logo_small_file_id=logo_small_file_id,
                    logo_file_url=logo_file_url,
                    logo_small_file_url=logo_small_file_url,
                    login_hero_file_id=login_hero_file_id,
                    login_hero_file_url=login_hero_file_url,
                    login_hero_url=login_hero_url,
                    default_theme=default_theme,
                    calls=await _calls_config(session),
                )

    @router.get(
        "/timeline/public/feed",
        response_model=TimelineResponse,
        summary="Get public timeline (no auth required)",
        description="Get public posts without authentication. Returns only public posts.",
    )
    async def get_public_feed(
        limit: int = Query(default=50, le=100),
        before_id: Optional[int] = None,
        mode: str = Query(default="ranked"),
    ) -> TimelineResponse:
        """Get public timeline without authentication."""
        feed_mode = social.normalize_feed_mode(mode)
        async with map_txwtf_errors():
            # No caller: open as the system principal and query as an
            # anonymous viewer, so only public posts come back.
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                posts = await social.get_public_timeline(
                    session=session,
                    limit=limit + 1,
                    before_id=before_id,
                    mode=feed_mode,
                )

                has_more = len(posts) > limit
                if has_more:
                    posts = posts[:limit]

                response_posts = []
                for post in posts:
                    author = await social._get_user_brief(session, post.user_id)
                    attachments = await social.get_post_attachments(session, post.id)
                    link_previews = await _link_previews_for(session, post, None)

                    response_posts.append(
                        PostResponse(
                            id=post.id,
                            user_id=post.user_id,
                            content=(_lv := await _lock_view(session, post, None))[0],
                            content_html=_lv[1],
                            visibility=post.visibility.value,
                            reply_to_id=post.reply_to_id,
                            repost_id=post.repost_id,
                            thread_root_id=post.thread_root_id,
                            reply_count=post.reply_count,
                            repost_count=post.repost_count,
                            reaction_count=post.reaction_count,
                            view_count=post.view_count,
                            created_at=post.created_at,
                            updated_at=post.updated_at,
                            tip_count=post.tip_count,
                            tip_total_scrip=_tip_total_for(post, None),
                            show_tip_total=post.show_tip_total,
                            is_paid_content=post.is_paid_content,
                            price_scrip=(
                                str(post.price_scrip)
                                if post.price_scrip is not None
                                else None
                            ),
                            is_locked=_lv[3],
                            unlock_count=post.unlock_count,
                            revenue_scrip=_revenue_total_for(post, None),
                            expires_at=(_exp := _expiration_fields(post))[0],
                            time_remaining_seconds=_exp[1],
                            is_ephemeral=post.is_ephemeral,
                            is_promoted=(_promo := _promotion_fields(post))[0],
                            promoted_until=_promo[1],
                            promotion_tier=_promo[2],
                            author=author,
                            attachments=(attachments if _lv[2] else None),
                            link_previews=link_previews,
                        )
                    )

                return TimelineResponse(
                    posts=response_posts,
                    has_more=has_more,
                    next_before_id=min((p.id for p in posts), default=None),
                    feed_mode=feed_mode,
                )

    @router.get(
        "/hashtags/{hashtag}/feed",
        response_model=TimelineResponse,
        summary="Get hashtag timeline (no auth required)",
        description="Get posts with a specific hashtag without authentication. Returns only public posts.",
    )
    async def get_hashtag_feed(
        hashtag: str,
        limit: int = Query(default=50, le=100),
        offset: int = Query(default=0),
    ) -> TimelineResponse:
        """Get posts by hashtag without authentication."""
        async with map_txwtf_errors():
            # No caller: open as the system principal and query as an
            # anonymous viewer, so only public posts come back.
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                posts, total = await social.get_hashtag_timeline(
                    session=session,
                    tag_name=hashtag,
                    viewer_user_id=None,  # No authenticated user
                    limit=limit,
                    offset=offset,
                    public_only=True,
                )

                # Get tag info
                tag = await social.get_tag(session, hashtag)

                has_more = offset + len(posts) < total

                response_posts = []
                for post in posts:
                    author = await social._get_user_brief(session, post.user_id)
                    attachments = await social.get_post_attachments(session, post.id)
                    link_previews = await _link_previews_for(session, post, None)

                    response_posts.append(
                        PostResponse(
                            id=post.id,
                            user_id=post.user_id,
                            content=(_lv := await _lock_view(session, post, None))[0],
                            content_html=_lv[1],
                            visibility=post.visibility.value,
                            reply_to_id=post.reply_to_id,
                            repost_id=post.repost_id,
                            thread_root_id=post.thread_root_id,
                            reply_count=post.reply_count,
                            repost_count=post.repost_count,
                            reaction_count=post.reaction_count,
                            view_count=post.view_count,
                            created_at=post.created_at,
                            updated_at=post.updated_at,
                            is_paid_content=post.is_paid_content,
                            price_scrip=(
                                str(post.price_scrip)
                                if post.price_scrip is not None
                                else None
                            ),
                            is_locked=_lv[3],
                            author=author,
                            attachments=(attachments if _lv[2] else None),
                            link_previews=link_previews,
                        )
                    )

                tag_response = None
                if tag:
                    # Get owner username if tag has an owner
                    owner_username = None
                    if tag.owner_user_id:
                        owner = await social._get_user_brief(session, tag.owner_user_id)
                        if owner:
                            owner_username = owner.get("username")

                    # Get owner group name if tag is group-owned
                    owner_group_name = None
                    if tag.owner_group_id:
                        from txwtf.core import get_group

                        group = await get_group(session, group_id=tag.owner_group_id)
                        if group:
                            owner_group_name = group.name

                    tag_response = TagResponse(
                        id=tag.id,
                        name=tag.name,
                        slug=tag.slug,
                        description=tag.description,
                        owner_user_id=tag.owner_user_id,
                        owner_username=owner_username,
                        owner_group_id=tag.owner_group_id,
                        owner_group_name=owner_group_name,
                        pinned_post_id=tag.pinned_post_id,
                        post_count=tag.post_count,
                        created_at=tag.created_at,
                    )

                return TimelineResponse(
                    posts=response_posts,
                    has_more=has_more,
                    next_before_id=posts[-1].id if posts else None,
                    tag=tag_response,
                )

    @router.get(
        "/posts/{post_id}/public",
        response_model=PostResponse,
        summary="Get a public post (no auth required)",
        description="Get a single public post without authentication.",
    )
    async def get_public_post(
        post_id: int,
    ) -> PostResponse:
        """Get a public post without authentication."""
        async with map_txwtf_errors():
            # No caller: open as the system principal and query as an
            # anonymous viewer, so only public posts come back.
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                post = await social.get_post(
                    session=session,
                    post_id=post_id,
                )

                if post is None:
                    raise HTTPException(status_code=404, detail="Post not found")

                # Only allow public posts
                if post.visibility != PostVisibility.PUBLIC:
                    raise HTTPException(
                        status_code=403, detail="This post is not public"
                    )

                author = await social._get_user_brief(session, post.user_id)
                attachments = await social.get_post_attachments(session, post.id)
                link_previews = await _link_previews_for(session, post, None)

                # If this post is a repost, get the original post data
                reposted_post = None
                if post.repost_id:
                    original = await social.get_post(session, post.repost_id)
                    reposted_post = await build_reposted_post(session, original, None)

                return PostResponse(
                    id=post.id,
                    user_id=post.user_id,
                    content=(_lv := await _lock_view(session, post, None))[0],
                    content_html=_lv[1],
                    visibility=post.visibility.value,
                    reply_to_id=post.reply_to_id,
                    repost_id=post.repost_id,
                    thread_root_id=post.thread_root_id,
                    reply_count=post.reply_count,
                    repost_count=post.repost_count,
                    reaction_count=post.reaction_count,
                    view_count=post.view_count,
                    created_at=post.created_at,
                    updated_at=post.updated_at,
                    tip_count=post.tip_count,
                    tip_total_scrip=_tip_total_for(post, None),
                    show_tip_total=post.show_tip_total,
                    is_paid_content=post.is_paid_content,
                    price_scrip=(
                        str(post.price_scrip) if post.price_scrip is not None else None
                    ),
                    is_locked=_lv[3],
                    unlock_count=post.unlock_count,
                    revenue_scrip=_revenue_total_for(post, None),
                    expires_at=(_exp := _expiration_fields(post))[0],
                    time_remaining_seconds=_exp[1],
                    is_ephemeral=post.is_ephemeral,
                    is_promoted=(_promo := _promotion_fields(post))[0],
                    promoted_until=_promo[1],
                    promotion_tier=_promo[2],
                    author=author,
                    attachments=(attachments if _lv[2] else None),
                    reposted_post=reposted_post,
                    link_previews=link_previews,
                )

    @router.get(
        "/posts/{post_id}/replies/public",
        response_model=RepliesResponse,
        summary="Get public post replies (no auth required)",
        description="Get replies to a public post without authentication.",
    )
    async def get_public_post_replies(
        post_id: int,
        limit: int = Query(default=50, le=100),
        offset: int = Query(default=0),
    ) -> RepliesResponse:
        """Get replies to a public post without authentication."""
        async with map_txwtf_errors():
            # No caller: open as the system principal and query as an
            # anonymous viewer, so only public posts come back.
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                # First check if the parent post is public
                parent_post = await social.get_post(session, post_id)
                if parent_post is None:
                    raise HTTPException(status_code=404, detail="Post not found")
                if parent_post.visibility != PostVisibility.PUBLIC:
                    raise HTTPException(
                        status_code=403,
                        detail="Cannot view replies for non-public post",
                    )

                replies = await social.get_direct_replies(
                    session=session,
                    post_id=post_id,
                    viewer_user_id=None,  # Anonymous viewer
                    limit=limit,
                    offset=offset,
                )

                response = []
                for post in replies:
                    # Only include public replies
                    if post.visibility != PostVisibility.PUBLIC:
                        continue

                    author = await social._get_user_brief(session, post.user_id)
                    attachments = await social.get_post_attachments(session, post.id)
                    link_previews = await _link_previews_for(session, post, None)

                    response.append(
                        PostResponse(
                            id=post.id,
                            user_id=post.user_id,
                            content=(_lv := await _lock_view(session, post, None))[0],
                            content_html=_lv[1],
                            visibility=post.visibility.value,
                            reply_to_id=post.reply_to_id,
                            repost_id=post.repost_id,
                            thread_root_id=post.thread_root_id,
                            reply_count=post.reply_count,
                            repost_count=post.repost_count,
                            reaction_count=post.reaction_count,
                            view_count=post.view_count,
                            created_at=post.created_at,
                            updated_at=post.updated_at,
                            tip_count=post.tip_count,
                            tip_total_scrip=_tip_total_for(post, None),
                            show_tip_total=post.show_tip_total,
                            is_paid_content=post.is_paid_content,
                            price_scrip=(
                                str(post.price_scrip)
                                if post.price_scrip is not None
                                else None
                            ),
                            is_locked=_lv[3],
                            unlock_count=post.unlock_count,
                            revenue_scrip=_revenue_total_for(post, None),
                            author=author,
                            attachments=(attachments if _lv[2] else None),
                            link_previews=link_previews,
                        )
                    )

                return RepliesResponse(
                    replies=response,
                    has_more=len(response) == limit,
                )

    # ==========================================================================
    # Post Endpoints
    # ==========================================================================

    @router.post(
        "/posts",
        response_model=PostResponse,
        summary="Create a new post",
        description="Create a new post with optional attachments, replies, and reposts.",
    )
    async def create_post(
        post_data: PostCreate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> PostResponse:
        """Create a new post."""
        from txwtf.core import links as link_service
        from txwtf.core.model import UserFile, PostAttachment
        from txwtf.core.storage import get_storage_backend
        import hashlib

        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                visibility = PostVisibility(post_data.visibility)

                post = await social.create_post(
                    session=session,
                    user_id=token_payload["user_id"],
                    content=post_data.content,
                    visibility=visibility,
                    reply_to_id=post_data.reply_to_id,
                    repost_id=post_data.repost_id,
                    visible_to_group_id=post_data.visible_to_group_id,
                    attachment_ids=post_data.attachment_ids,
                    is_paid_content=post_data.is_paid_content,
                    price_scrip=post_data.price_scrip,
                    expires_in=post_data.expires_in,
                )

                # Process links in the post content
                link_previews = []
                url_mapping = {}
                og_image_attachment_ids = []

                if post_data.content:
                    shortened_urls = await links.process_post_links(
                        session=session,
                        post_id=post.id,
                        content=post_data.content,
                        user_id=token_payload["user_id"],
                    )

                    for url in shortened_urls:
                        # Build URL mapping for content_html update
                        short_url = f"/l/{url.short_code}"
                        url_mapping[url.original_url] = short_url

                        if url.og_title or url.og_description or url.og_image_url:
                            link_previews.append(
                                {
                                    "url": url.original_url,
                                    "short_url": short_url,
                                    "title": url.og_title,
                                    "description": url.og_description,
                                    "image_url": url.og_image_url,
                                    "site_name": url.og_site_name,
                                    "domain": url.domain,
                                }
                            )

                            # Download OG image and create attachment
                            if url.og_image_url:
                                try:
                                    image_result = await link_service.download_og_image(
                                        url.og_image_url
                                    )
                                    if image_result:
                                        content_bytes, mime_type, filename = (
                                            image_result
                                        )

                                        # Store the file
                                        try:
                                            storage = get_storage_backend()
                                            stored = await storage.store(
                                                file_data=content_bytes,
                                                filename=filename,
                                                mime_type=mime_type,
                                                user_id=token_payload["user_id"],
                                            )

                                            # Create UserFile record
                                            checksum = hashlib.sha256(
                                                content_bytes
                                            ).hexdigest()
                                            user_file = UserFile(
                                                user_id=token_payload["user_id"],
                                                original_name=filename,
                                                mime_type=mime_type,
                                                file_size=len(content_bytes),
                                                storage_backend=stored.backend_type,
                                                storage_key=stored.storage_key,
                                                checksum_sha256=checksum,
                                                cached_url=stored.public_url,
                                                description=f"Preview image from {url.domain or 'link'}",
                                                alt_text=url.og_title
                                                or "Link preview image",
                                            )
                                            session.add(user_file)
                                            await session.flush()

                                            # Create PostAttachment
                                            # Get current max display_order
                                            existing_attachments = (
                                                await social.get_post_attachments(
                                                    session, post.id
                                                )
                                            )
                                            next_order = len(existing_attachments)

                                            attachment = PostAttachment(
                                                post_id=post.id,
                                                user_file_id=user_file.id,
                                                display_order=next_order,
                                            )
                                            session.add(attachment)
                                            og_image_attachment_ids.append(user_file.id)

                                        except RuntimeError:
                                            # Storage backend not initialized, skip attachment
                                            pass
                                except Exception as e:
                                    logger.warning(
                                        f"Failed to create OG image attachment: {e}"
                                    )

                    # Update content_html with shortlinks. This second render
                    # must carry the emoji mapping too, otherwise a post that
                    # contains both a URL and a custom emoji stores the
                    # literal :shortcode: instead of the rendered emoji.
                    if url_mapping:
                        emoji_mapping = await social.build_emoji_mapping(
                            session, post_data.content
                        )
                        new_content_html = social.render_content_html(
                            post_data.content, url_mapping, emoji_mapping
                        )
                        post.content_html = new_content_html
                        session.add(post)
                        await session.commit()
                        await session.refresh(post)

                # Get author info
                author = await social._get_user_brief(session, post.user_id)

                # Get attachments (including any new OG image attachments)
                attachments = await social.get_post_attachments(session, post.id)

                return PostResponse(
                    id=post.id,
                    user_id=post.user_id,
                    content=post.content,
                    content_html=post.content_html,
                    visibility=post.visibility.value,
                    reply_to_id=post.reply_to_id,
                    repost_id=post.repost_id,
                    thread_root_id=post.thread_root_id,
                    reply_count=post.reply_count,
                    repost_count=post.repost_count,
                    reaction_count=post.reaction_count,
                    view_count=post.view_count,
                    created_at=post.created_at,
                    updated_at=post.updated_at,
                    author=author,
                    attachments=attachments,
                    link_previews=link_previews if link_previews else None,
                    is_paid_content=post.is_paid_content,
                    price_scrip=(
                        str(post.price_scrip) if post.price_scrip is not None else None
                    ),
                    is_locked=False,
                    unlock_count=post.unlock_count,
                    revenue_scrip=_revenue_total_for(post, post.user_id),
                    expires_at=(_exp := _expiration_fields(post))[0],
                    time_remaining_seconds=_exp[1],
                    is_ephemeral=post.is_ephemeral,
                    is_promoted=(_promo := _promotion_fields(post))[0],
                    promoted_until=_promo[1],
                    promotion_tier=_promo[2],
                )

    @router.get(
        "/posts/{post_id}",
        response_model=PostResponse,
        summary="Get a post by ID",
    )
    async def get_post(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        record_view: bool = Query(default=True, description="Record this as a view"),
    ) -> PostResponse:
        """Get a post by ID."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                post = await social.get_post(
                    session=session,
                    post_id=post_id,
                    viewer_user_id=token_payload["user_id"],
                    record_view=record_view,
                )

                if post is None:
                    gone = await social.get_post_gone_info(session, post_id)
                    if gone["reason"] != PostGoneReason.NOT_FOUND.value:
                        raise HTTPException(
                            status_code=410,
                            detail={
                                "error": "post_gone",
                                "reason": gone["reason"],
                                "message": _POST_GONE_MESSAGES.get(
                                    gone["reason"],
                                    "This post is no longer available.",
                                ),
                                "deleted_at": gone["deleted_at"],
                                "author_username": gone["author_username"],
                            },
                        )
                    raise HTTPException(status_code=404, detail="Post not found")

                author = await social._get_user_brief(session, post.user_id)
                user_reacted = await social.has_user_reacted(
                    session, token_payload["user_id"], post_id
                )
                user_disliked = await social.has_user_disliked(
                    session, token_payload["user_id"], post_id
                )
                user_reposted = await social.has_user_reposted(
                    session, token_payload["user_id"], post_id
                )
                user_repost_id = (
                    await social.get_user_repost_id(
                        session, token_payload["user_id"], post_id
                    )
                    if user_reposted
                    else None
                )
                reactions = await social.get_post_reactions(session, post_id)
                attachments = await social.get_post_attachments(session, post_id)

                # Get link previews for the post
                post_links = await links.get_post_links(session, post_id)
                link_previews = []
                for link in post_links:
                    if link.og_title or link.og_description or link.og_image_url:
                        link_previews.append(
                            {
                                "url": link.original_url,
                                "short_url": f"/l/{link.short_code}",
                                "title": link.og_title,
                                "description": link.og_description,
                                "image_url": link.og_image_url,
                                "site_name": link.og_site_name,
                                "domain": link.domain,
                            }
                        )

                # If this post is a repost, get the original post data
                reposted_post = None
                if post.repost_id:
                    original = await social.get_post(session, post.repost_id)
                    reposted_post = await build_reposted_post(
                        session, original, token_payload["user_id"]
                    )

                return PostResponse(
                    id=post.id,
                    user_id=post.user_id,
                    content=(
                        _lv := await _lock_view(session, post, token_payload["user_id"])
                    )[0],
                    content_html=_lv[1],
                    visibility=post.visibility.value,
                    reply_to_id=post.reply_to_id,
                    repost_id=post.repost_id,
                    thread_root_id=post.thread_root_id,
                    reply_count=post.reply_count,
                    repost_count=post.repost_count,
                    reaction_count=post.reaction_count,
                    view_count=post.view_count,
                    created_at=post.created_at,
                    updated_at=post.updated_at,
                    tip_count=post.tip_count,
                    tip_total_scrip=_tip_total_for(post, token_payload["user_id"]),
                    show_tip_total=post.show_tip_total,
                    is_paid_content=post.is_paid_content,
                    price_scrip=(
                        str(post.price_scrip) if post.price_scrip is not None else None
                    ),
                    is_locked=_lv[3],
                    unlock_count=post.unlock_count,
                    revenue_scrip=_revenue_total_for(post, token_payload["user_id"]),
                    expires_at=(_exp := _expiration_fields(post))[0],
                    time_remaining_seconds=_exp[1],
                    is_ephemeral=post.is_ephemeral,
                    is_promoted=(_promo := _promotion_fields(post))[0],
                    promoted_until=_promo[1],
                    promotion_tier=_promo[2],
                    author=author,
                    user_has_reacted=user_reacted,
                    user_has_disliked=user_disliked,
                    dislike_count=(
                        _dis := _dislike_fields(post, token_payload["user_id"])
                    )[0],
                    score=_dis[1],
                    user_has_reposted=user_reposted,
                    user_repost_id=user_repost_id,
                    reactions_summary=reactions,
                    attachments=(attachments if _lv[2] else None),
                    reposted_post=reposted_post,
                    link_previews=(link_previews or None) if _lv[2] else None,
                )

    @router.post(
        "/posts/views",
        status_code=204,
        summary="Record views for a batch of rendered posts",
    )
    async def record_post_views_batch(
        body: PostViewBatchRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> None:
        """
        Record a view for each post id in ``post_ids``. Intended to be
        called by the SPA whenever posts are rendered in any view (feed,
        hashtag, profile, post-detail, etc.) so the view count reflects
        actual reach rather than only post-detail visits (#291).

        Authenticated views are deduped per (viewer, post) inside
        ``record_post_view``, so re-rendering the same post is a no-op
        for the count but still safe to call. Anonymous (no-auth)
        callers are rejected at the JWT layer.
        """
        if not body.post_ids:
            return None
        # Cap to defend against accidental floods.
        ids = list({pid for pid in body.post_ids if isinstance(pid, int)})[:100]
        if not ids:
            return None
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                for pid in ids:
                    try:
                        await social.record_post_view(
                            session, pid, token_payload["user_id"]
                        )
                    except Exception:
                        # Best-effort: a missing/unreadable post shouldn't
                        # poison the whole batch.
                        continue
        return None

    @router.put(
        "/posts/{post_id}",
        response_model=PostResponse,
        summary="Update a post",
    )
    async def update_post(
        post_id: int,
        post_data: PostUpdate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> PostResponse:
        """Update a post's content."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                # Authorize BEFORE any link/OG-metadata processing so a caller
                # cannot trigger an outbound fetch keyed on a victim's post id
                # (pre-authz OG-fetch / SSRF). social.update_post re-checks the
                # same owner-or-admin gate; this endpoint never grants admin
                # edits, so only the author may proceed past here.
                existing = await social.get_post_internal(session, post_id)
                if existing is None:
                    raise social.PostNotFoundError(post_id)
                if existing.user_id != token_payload["user_id"]:
                    raise social.PostAccessDeniedError(post_id)

                # Process links in the updated content
                url_mapping = {}

                if post_data.content:
                    # Clear old PostLink associations for this post
                    from txwtf.core.model import PostLink
                    from sqlmodel import select, delete

                    # Get existing post to clear its links
                    existing_post = await social.get_post_internal(session, post_id)
                    if existing_post:
                        # Delete old PostLink entries
                        old_links_stmt = delete(PostLink).where(
                            PostLink.post_id == post_id
                        )
                        await session.exec(old_links_stmt)

                    # Process new links
                    shortened_urls = await links.process_post_links(
                        session=session,
                        post_id=post_id,
                        content=post_data.content,
                        user_id=token_payload["user_id"],
                    )

                    for url in shortened_urls:
                        short_url = f"/l/{url.short_code}"
                        url_mapping[url.original_url] = short_url

                post = await social.update_post(
                    session=session,
                    post_id=post_id,
                    user_id=token_payload["user_id"],
                    content=post_data.content,
                    url_mapping=url_mapping if url_mapping else None,
                    show_tip_total=post_data.show_tip_total,
                    show_revenue_total=post_data.show_revenue_total,
                )

                author = await social._get_user_brief(session, post.user_id)
                link_previews = await build_link_previews(session, post.id)

                tip_total = _tip_total_for(post, token_payload["user_id"])
                revenue_total = _revenue_total_for(post, token_payload["user_id"])
                return PostResponse(
                    id=post.id,
                    user_id=post.user_id,
                    content=post.content,
                    content_html=post.content_html,
                    visibility=post.visibility.value,
                    reply_to_id=post.reply_to_id,
                    repost_id=post.repost_id,
                    thread_root_id=post.thread_root_id,
                    reply_count=post.reply_count,
                    repost_count=post.repost_count,
                    reaction_count=post.reaction_count,
                    view_count=post.view_count,
                    created_at=post.created_at,
                    updated_at=post.updated_at,
                    author=author,
                    link_previews=link_previews,
                    tip_count=post.tip_count,
                    tip_total_scrip=tip_total,
                    show_tip_total=post.show_tip_total,
                    is_paid_content=post.is_paid_content,
                    price_scrip=(
                        str(post.price_scrip) if post.price_scrip is not None else None
                    ),
                    unlock_count=post.unlock_count,
                    revenue_scrip=revenue_total,
                )

    @router.delete(
        "/posts/{post_id}",
        summary="Delete a post",
    )
    async def delete_post(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Delete a post (soft delete). The author may delete their own post;
        anyone holding SocialPostDelete (a super-admin, or a group granted it)
        may delete anyone's, which records the post as deleted by an admin."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                is_admin = await _may_moderate_posts(
                    session, token_payload["user_id"], PermissionCode.SocialPostDelete
                )

                await social.delete_post(
                    session=session,
                    post_id=post_id,
                    user_id=token_payload["user_id"],
                    is_admin=is_admin,
                )

                return {"message": "Post deleted", "post_id": post_id}

    @router.delete(
        "/posts/{post_id}/expiration",
        summary="Remove a post's expiration timer",
    )
    async def remove_post_expiration(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Remove the expiration timer from a disappearing post (make it
        permanent). Only the author or an admin may do this, and only before
        the post has expired."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                is_admin = await _may_moderate_posts(
                    session, token_payload["user_id"], PermissionCode.SocialPostUpdate
                )
                post = await social.remove_post_expiration(
                    session=session,
                    post_id=post_id,
                    user_id=token_payload["user_id"],
                    is_admin=is_admin,
                )
                return {
                    "message": "Expiration removed",
                    "post_id": post.id,
                    "expires_at": None,
                }

    @router.get(
        "/posts/{post_id}/thread",
        response_model=List[PostResponse],
        summary="Get post thread",
    )
    async def get_thread(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=100, le=500),
    ) -> List[PostResponse]:
        """Get full thread of replies for a post."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                posts = await social.get_thread(
                    session=session,
                    post_id=post_id,
                    viewer_user_id=token_payload["user_id"],
                    limit=limit,
                )

                response = []
                for post in posts:
                    author = await social._get_user_brief(session, post.user_id)
                    link_previews = await _link_previews_for(
                        session, post, token_payload["user_id"]
                    )
                    response.append(
                        PostResponse(
                            id=post.id,
                            user_id=post.user_id,
                            content=(
                                _lv := await _lock_view(
                                    session, post, token_payload["user_id"]
                                )
                            )[0],
                            content_html=_lv[1],
                            visibility=post.visibility.value,
                            reply_to_id=post.reply_to_id,
                            repost_id=post.repost_id,
                            thread_root_id=post.thread_root_id,
                            reply_count=post.reply_count,
                            repost_count=post.repost_count,
                            reaction_count=post.reaction_count,
                            view_count=post.view_count,
                            created_at=post.created_at,
                            updated_at=post.updated_at,
                            is_paid_content=post.is_paid_content,
                            price_scrip=(
                                str(post.price_scrip)
                                if post.price_scrip is not None
                                else None
                            ),
                            is_locked=_lv[3],
                            author=author,
                            link_previews=link_previews,
                        )
                    )

                return response

    @router.get(
        "/posts/{post_id}/replies",
        response_model=RepliesResponse,
        summary="Get post replies",
    )
    async def get_post_replies(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, le=100),
        offset: int = Query(default=0),
    ) -> RepliesResponse:
        """Get direct replies to a post."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                replies = await social.get_direct_replies(
                    session=session,
                    post_id=post_id,
                    viewer_user_id=token_payload["user_id"],
                    limit=limit,
                    offset=offset,
                )

                response = []
                for post in replies:
                    author = await social._get_user_brief(session, post.user_id)
                    user_reacted = await social.has_user_reacted(
                        session, token_payload["user_id"], post.id
                    )
                    user_disliked = await social.has_user_disliked(
                        session, token_payload["user_id"], post.id
                    )
                    attachments = await social.get_post_attachments(session, post.id)
                    link_previews = await _link_previews_for(
                        session, post, token_payload["user_id"]
                    )

                    response.append(
                        PostResponse(
                            id=post.id,
                            user_id=post.user_id,
                            content=(
                                _lv := await _lock_view(
                                    session, post, token_payload["user_id"]
                                )
                            )[0],
                            content_html=_lv[1],
                            visibility=post.visibility.value,
                            reply_to_id=post.reply_to_id,
                            repost_id=post.repost_id,
                            thread_root_id=post.thread_root_id,
                            reply_count=post.reply_count,
                            repost_count=post.repost_count,
                            reaction_count=post.reaction_count,
                            view_count=post.view_count,
                            created_at=post.created_at,
                            updated_at=post.updated_at,
                            tip_count=post.tip_count,
                            tip_total_scrip=_tip_total_for(
                                post, token_payload["user_id"]
                            ),
                            show_tip_total=post.show_tip_total,
                            is_paid_content=post.is_paid_content,
                            price_scrip=(
                                str(post.price_scrip)
                                if post.price_scrip is not None
                                else None
                            ),
                            is_locked=_lv[3],
                            unlock_count=post.unlock_count,
                            revenue_scrip=_revenue_total_for(
                                post, token_payload["user_id"]
                            ),
                            author=author,
                            user_has_reacted=user_reacted,
                            user_has_disliked=user_disliked,
                            dislike_count=(
                                _dis := _dislike_fields(post, token_payload["user_id"])
                            )[0],
                            score=_dis[1],
                            attachments=(attachments if _lv[2] else None),
                            link_previews=link_previews,
                        )
                    )

                return RepliesResponse(
                    replies=response,
                    has_more=len(response) == limit,
                )

    # ==========================================================================
    # Reaction Endpoints
    # ==========================================================================

    @router.post(
        "/posts/{post_id}/reactions",
        summary="Add reaction to post",
    )
    async def add_reaction(
        post_id: int,
        reaction_data: ReactionCreate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Add a reaction (like) to a post."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                reaction = await social.add_reaction(
                    session=session,
                    user_id=token_payload["user_id"],
                    post_id=post_id,
                    emoji_name=reaction_data.emoji,
                )

                return {
                    "message": "Reaction added",
                    "post_id": post_id,
                    "emoji": reaction_data.emoji,
                }

    @router.delete(
        "/posts/{post_id}/reactions",
        summary="Remove reaction from post",
    )
    async def remove_reaction(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        emoji: str = Query(default="heart"),
    ) -> Dict[str, Any]:
        """Remove a reaction from a post."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                removed = await social.remove_reaction(
                    session=session,
                    user_id=token_payload["user_id"],
                    post_id=post_id,
                    emoji_name=emoji,
                )

                return {
                    "message": "Reaction removed" if removed else "Reaction not found",
                    "removed": removed,
                }

    @router.get(
        "/posts/{post_id}/reactions",
        summary="Get reactions on a post",
    )
    async def get_reactions(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[Dict[str, Any]]:
        """Get all reactions on a post grouped by emoji."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await social.get_post_reactions(session, post_id)

    @router.post(
        "/posts/{post_id}/dislike",
        summary="Dislike a post (thumbs-down)",
    )
    async def dislike_post(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Register a thumbs-down on a post. Dislikes are private and clear the
        viewer's like on the same post (they are mutually exclusive)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                created = await social.dislike_post(
                    session=session,
                    user_id=token_payload["user_id"],
                    post_id=post_id,
                )
                return {
                    "message": "Post disliked" if created else "Already disliked",
                    "post_id": post_id,
                    "disliked": True,
                }

    @router.delete(
        "/posts/{post_id}/dislike",
        summary="Remove a dislike from a post",
    )
    async def undislike_post(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Remove the current user's dislike from a post."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                removed = await social.undislike_post(
                    session=session,
                    user_id=token_payload["user_id"],
                    post_id=post_id,
                )
                return {
                    "message": "Dislike removed" if removed else "No dislike to remove",
                    "post_id": post_id,
                    "disliked": False,
                }

    @router.get(
        "/settings/read-level",
        summary="Get the current user's content-filter read level",
    )
    async def get_read_level(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Return the viewer's read level (content-filter threshold)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                level = await social.get_user_read_level(
                    session, token_payload["user_id"]
                )
                return {
                    "read_level": level,
                    "min": social.MIN_READ_LEVEL,
                    "max": social.MAX_READ_LEVEL,
                    "default": social.DEFAULT_READ_LEVEL,
                }

    @router.put(
        "/settings/read-level",
        summary="Update the current user's content-filter read level",
    )
    async def update_read_level(
        body: ReadLevelUpdate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Update the viewer's read level. Higher values hide more
        low-scoring content."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                level = await social.set_user_read_level(
                    session, token_payload["user_id"], body.read_level
                )
                return {"read_level": level}

    @router.post(
        "/posts/{post_id}/tip",
        summary="Tip a post's author",
    )
    async def tip_post(
        post_id: int,
        tip_data: TipCreate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Send a scrip tip to the author of a post."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                tip = await social.tip_post(
                    session=session,
                    user_id=token_payload["user_id"],
                    post_id=post_id,
                    amount=tip_data.amount,
                )

                return {
                    "message": "Tip sent",
                    "post_id": post_id,
                    "amount": str(tip.amount),
                    "fee_amount": str(tip.fee_amount),
                    "net_amount": str(tip.net_amount),
                }

    @router.get(
        "/posts/{post_id}/tips",
        summary="List tips on a post",
    )
    async def get_tips(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=100, le=200),
    ) -> List[Dict[str, Any]]:
        """List tips on a post (tipper brief + gross amount), newest first."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await social.get_post_tips(session, post_id, limit=limit)

    @router.post(
        "/posts/{post_id}/unlock",
        summary="Unlock a paid post",
    )
    async def unlock_post(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Pay the post's scrip price to permanently unlock it for the user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                unlock = await social.unlock_post(
                    session=session,
                    user_id=token_payload["user_id"],
                    post_id=post_id,
                )

                return {
                    "message": "Post unlocked",
                    "post_id": post_id,
                    "amount": str(unlock.amount_paid),
                    "fee_amount": str(unlock.fee_amount),
                    "net_amount": str(unlock.net_amount),
                }

    @router.get(
        "/posts/{post_id}/unlock/status",
        summary="Check whether the current user has unlocked a post",
    )
    async def get_unlock_status(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Return whether the current user can view the post's paid content."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                post = await social.get_post(session, post_id, token_payload["user_id"])
                if post is None:
                    raise HTTPException(status_code=404, detail="Post not found")

                is_paid = bool(post.is_paid_content)
                is_owner = post.user_id == token_payload["user_id"]
                unlocked = (
                    True
                    if not is_paid or is_owner
                    else await social.user_has_unlocked(
                        session, token_payload["user_id"], post_id
                    )
                )

                return {
                    "post_id": post_id,
                    "is_paid_content": is_paid,
                    "unlocked": unlocked,
                    "price_scrip": (
                        str(post.price_scrip) if post.price_scrip is not None else None
                    ),
                }

    @router.get(
        "/promotion/tiers",
        summary="List available paid-promotion tiers",
    )
    async def get_promotion_tiers(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[Dict[str, Any]]:
        """Return the available promotion tiers with current prices, durations,
        and feed-boost multipliers."""
        from txwtf.core.scrip import get_promotion_tiers as _get_tiers

        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                tiers = await _get_tiers(session)
                return [
                    {
                        "tier": t["tier"],
                        "price": str(t["price"]),
                        "duration_hours": t["duration_hours"],
                        "boost": str(t["boost"]),
                    }
                    for t in tiers
                ]

    @router.post(
        "/posts/{post_id}/promote",
        summary="Promote a post (paid boost)",
    )
    async def promote_post(
        post_id: int,
        promote_data: PromoteCreate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Pay scrip to boost the post in the ranked feed for the tier's
        duration. Only the post's author may promote it."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                promotion = await social.promote_post(
                    session=session,
                    user_id=token_payload["user_id"],
                    post_id=post_id,
                    tier=promote_data.tier,
                )

                return {
                    "message": "Post promoted",
                    "post_id": post_id,
                    "tier": promotion.promotion_tier,
                    "amount_paid": str(promotion.amount_paid),
                    "expires_at": (
                        promotion.expires_at.isoformat()
                        if promotion.expires_at
                        else None
                    ),
                }

    @router.get(
        "/posts/{post_id}/promote/stats",
        summary="Get promotion stats for a post (author only)",
    )
    async def get_promotion_stats(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Return impressions, clicks, tier, and timing for the post's most
        recent promotion. Author-only."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                stats = await social.get_promotion_stats(
                    session=session,
                    user_id=token_payload["user_id"],
                    post_id=post_id,
                )
                if stats.get("started_at") is not None:
                    stats["started_at"] = stats["started_at"].isoformat()
                if stats.get("expires_at") is not None:
                    stats["expires_at"] = stats["expires_at"].isoformat()
                return stats

    @router.post(
        "/posts/{post_id}/promote/click",
        summary="Record a click-through on a promoted post",
    )
    async def record_promotion_click(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Record a click-through on a promoted post. Any authenticated viewer
        may trigger this; it increments the active promotion's click counter so
        authors can measure promotion engagement."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                recorded = await social.record_promotion_click(
                    session=session,
                    post_id=post_id,
                )
                return {"post_id": post_id, "recorded": recorded}

    @router.delete(
        "/posts/{post_id}/promote",
        summary="Cancel a post's promotion early (no refund)",
    )
    async def cancel_promotion(
        post_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Cancel an active promotion. No refund is issued."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                cancelled = await social.cancel_promotion(
                    session=session,
                    user_id=token_payload["user_id"],
                    post_id=post_id,
                )
                return {
                    "message": (
                        "Promotion cancelled" if cancelled else "No active promotion"
                    ),
                    "post_id": post_id,
                    "cancelled": cancelled,
                }

    # ==========================================================================
    # Analytics Endpoints (POST_TYPES feature 10)
    # ==========================================================================

    @router.get(
        "/posts/{post_id}/analytics",
        summary="Get detailed analytics for a post (author/admin only)",
    )
    async def get_post_analytics(
        post_id: int,
        hours: int = Query(default=720, ge=1),
        bucket: str = Query(default="day"),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Engagement, revenue, time series, and traffic sources for a single
        post. Restricted to the post's author or an admin."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await social.get_post_analytics(
                    session=session,
                    post_id=post_id,
                    requesting_user_id=token_payload["user_id"],
                    time_range_hours=hours,
                    bucket_size=bucket,
                )

    @router.get(
        "/user/{user_id}/analytics",
        summary="Get an author's aggregate analytics dashboard (self/admin only)",
    )
    async def get_author_analytics(
        user_id: int,
        hours: int = Query(default=720, ge=1),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Aggregate analytics across all of an author's posts. Restricted to
        the author themselves or an admin."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await social.get_author_analytics(
                    session=session,
                    user_id=user_id,
                    requesting_user_id=token_payload["user_id"],
                    time_range_hours=hours,
                )

    @router.get(
        "/user/{user_id}/analytics/revenue",
        summary="Get an author's quick revenue summary (self/admin only)",
    )
    async def get_author_revenue_summary(
        user_id: int,
        hours: int = Query(default=720, ge=1),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Total tips, total unlocks, net revenue, and top-earning post.
        Restricted to the author themselves or an admin."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                return await social.get_author_revenue_summary(
                    session=session,
                    user_id=user_id,
                    requesting_user_id=token_payload["user_id"],
                    time_range_hours=hours,
                )

    # ==========================================================================
    # Timeline Endpoints
    # ==========================================================================

    @router.get(
        "/timeline/home",
        response_model=TimelineResponse,
        summary="Get home timeline",
    )
    async def get_home_timeline(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, le=100),
        before_id: Optional[int] = None,
        after_id: Optional[int] = None,
        mode: str = Query(default="ranked"),
    ) -> TimelineResponse:
        """
        Get the home ("Following") timeline.

        Following-only (issue #10): top-level posts authored by accounts the
        caller follows, plus the caller's own posts. Followed authors'
        public and followers-only posts are always included; their private
        posts only when the follow is mutual. Unlisted posts are never
        surfaced. A caller who follows nobody gets an empty ``posts`` list.
        Promoted posts are injected on the first ranked/trending page only
        when their author is a followed account (or the caller).

        Supports ``mode=ranked|latest|trending`` and cursor pagination via
        ``before_id`` / ``after_id``.
        """
        feed_mode = social.normalize_feed_mode(mode)
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                posts = await social.get_home_timeline(
                    session=session,
                    user_id=token_payload["user_id"],
                    limit=limit + 1,  # Get one extra to check if there's more
                    before_id=before_id,
                    after_id=after_id,
                    mode=feed_mode,
                )

                has_more = len(posts) > limit
                if has_more:
                    posts = posts[:limit]

                response_posts = []
                for post in posts:
                    author = await social._get_user_brief(session, post.user_id)
                    user_reacted = await social.has_user_reacted(
                        session, token_payload["user_id"], post.id
                    )
                    user_disliked = await social.has_user_disliked(
                        session, token_payload["user_id"], post.id
                    )
                    user_reposted = await social.has_user_reposted(
                        session, token_payload["user_id"], post.id
                    )
                    user_repost_id = (
                        await social.get_user_repost_id(
                            session, token_payload["user_id"], post.id
                        )
                        if user_reposted
                        else None
                    )
                    attachments = await social.get_post_attachments(session, post.id)
                    link_previews = await _link_previews_for(
                        session, post, token_payload["user_id"]
                    )

                    # If this post is a repost, get the original post data
                    reposted_post = None
                    if post.repost_id:
                        original = await social.get_post(session, post.repost_id)
                        reposted_post = await build_reposted_post(
                            session, original, token_payload["user_id"]
                        )

                    response_posts.append(
                        PostResponse(
                            id=post.id,
                            user_id=post.user_id,
                            content=(
                                _lv := await _lock_view(
                                    session, post, token_payload["user_id"]
                                )
                            )[0],
                            content_html=_lv[1],
                            visibility=post.visibility.value,
                            reply_to_id=post.reply_to_id,
                            repost_id=post.repost_id,
                            thread_root_id=post.thread_root_id,
                            reply_count=post.reply_count,
                            repost_count=post.repost_count,
                            reaction_count=post.reaction_count,
                            view_count=post.view_count,
                            created_at=post.created_at,
                            updated_at=post.updated_at,
                            tip_count=post.tip_count,
                            tip_total_scrip=_tip_total_for(
                                post, token_payload["user_id"]
                            ),
                            show_tip_total=post.show_tip_total,
                            is_paid_content=post.is_paid_content,
                            price_scrip=(
                                str(post.price_scrip)
                                if post.price_scrip is not None
                                else None
                            ),
                            is_locked=_lv[3],
                            unlock_count=post.unlock_count,
                            revenue_scrip=_revenue_total_for(
                                post, token_payload["user_id"]
                            ),
                            expires_at=(_exp := _expiration_fields(post))[0],
                            time_remaining_seconds=_exp[1],
                            is_ephemeral=post.is_ephemeral,
                            is_promoted=(_promo := _promotion_fields(post))[0],
                            promoted_until=_promo[1],
                            promotion_tier=_promo[2],
                            author=author,
                            user_has_reacted=user_reacted,
                            user_has_disliked=user_disliked,
                            dislike_count=(
                                _dis := _dislike_fields(post, token_payload["user_id"])
                            )[0],
                            score=_dis[1],
                            user_has_reposted=user_reposted,
                            user_repost_id=user_repost_id,
                            attachments=(attachments if _lv[2] else None),
                            reposted_post=reposted_post,
                            link_previews=link_previews,
                        )
                    )

                return TimelineResponse(
                    posts=response_posts,
                    has_more=has_more,
                    next_before_id=min((p.id for p in posts), default=None),
                    feed_mode=feed_mode,
                )

    async def _federated_timeline(
        limit: int, cursor: Optional[str], include_replies: bool, origin: Optional[str]
    ) -> FederatedTimelineResponse:
        from txwtf.core import fed_feed

        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                rows = await fed_feed.list_federated_posts(
                    session,
                    limit=limit + 1,
                    cursor=cursor,
                    include_replies=include_replies,
                    origin=origin,
                )
        has_more = len(rows) > limit
        rows = rows[:limit]
        return FederatedTimelineResponse(
            posts=[
                FederatedPostResponse(**fed_feed.federated_post_view(r)) for r in rows
            ],
            has_more=has_more,
            next_cursor=(fed_feed.encode_cursor(rows[-1]) if has_more else None),
        )

    @router.get(
        "/timeline/federated",
        response_model=FederatedTimelineResponse,
        summary="Get the federated timeline",
    )
    async def get_federated_timeline(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, ge=1, le=100),
        cursor: Optional[str] = None,
        include_replies: bool = False,
        origin: Optional[str] = Query(default=None, description="Only this peer"),
    ) -> FederatedTimelineResponse:
        """Public posts received from active peer domains, newest first.

        Posts from peers that are not active (pending, suspended, blocked or
        removed) are hidden, as are deleted ones; edits show the latest body.
        """
        return await _federated_timeline(limit, cursor, include_replies, origin)

    @router.get(
        "/timeline/federated/feed",
        response_model=FederatedTimelineResponse,
        summary="Get the federated timeline (no auth required)",
    )
    async def get_federated_feed(
        limit: int = Query(default=50, ge=1, le=100),
        cursor: Optional[str] = None,
        include_replies: bool = False,
        origin: Optional[str] = Query(default=None, description="Only this peer"),
    ) -> FederatedTimelineResponse:
        """The federated timeline without authentication, like
        ``/timeline/public/feed`` for local posts."""
        return await _federated_timeline(limit, cursor, include_replies, origin)

    @router.get(
        "/timeline/public",
        response_model=TimelineResponse,
        summary="Get public timeline",
    )
    async def get_public_timeline(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, le=100),
        before_id: Optional[int] = None,
        mode: str = Query(default="ranked"),
    ) -> TimelineResponse:
        """Get public timeline (all public posts)."""
        feed_mode = social.normalize_feed_mode(mode)
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                posts = await social.get_public_timeline(
                    session=session,
                    limit=limit + 1,
                    before_id=before_id,
                    viewer_user_id=token_payload["user_id"] if token_payload else None,
                    mode=feed_mode,
                )

                has_more = len(posts) > limit
                if has_more:
                    posts = posts[:limit]

                response_posts = []
                for post in posts:
                    author = await social._get_user_brief(session, post.user_id)
                    attachments = await social.get_post_attachments(session, post.id)
                    link_previews = await _link_previews_for(
                        session,
                        post,
                        token_payload["user_id"] if token_payload else None,
                    )

                    # Check user repost status if logged in
                    user_reposted = False
                    user_repost_id = None
                    if token_payload:
                        user_reposted = await social.has_user_reposted(
                            session, token_payload["user_id"], post.id
                        )
                        if user_reposted:
                            user_repost_id = await social.get_user_repost_id(
                                session, token_payload["user_id"], post.id
                            )

                    # If this post is a repost, get the original post data
                    reposted_post = None
                    if post.repost_id:
                        original = await social.get_post(session, post.repost_id)
                        reposted_post = await build_reposted_post(
                            session,
                            original,
                            token_payload["user_id"] if token_payload else None,
                        )

                    response_posts.append(
                        PostResponse(
                            id=post.id,
                            user_id=post.user_id,
                            content=(
                                _lv := await _lock_view(
                                    session,
                                    post,
                                    token_payload["user_id"] if token_payload else None,
                                )
                            )[0],
                            content_html=_lv[1],
                            visibility=post.visibility.value,
                            reply_to_id=post.reply_to_id,
                            repost_id=post.repost_id,
                            thread_root_id=post.thread_root_id,
                            reply_count=post.reply_count,
                            repost_count=post.repost_count,
                            reaction_count=post.reaction_count,
                            view_count=post.view_count,
                            created_at=post.created_at,
                            updated_at=post.updated_at,
                            tip_count=post.tip_count,
                            tip_total_scrip=_tip_total_for(
                                post,
                                token_payload["user_id"] if token_payload else None,
                            ),
                            show_tip_total=post.show_tip_total,
                            is_paid_content=post.is_paid_content,
                            price_scrip=(
                                str(post.price_scrip)
                                if post.price_scrip is not None
                                else None
                            ),
                            is_locked=_lv[3],
                            unlock_count=post.unlock_count,
                            revenue_scrip=_revenue_total_for(
                                post,
                                token_payload["user_id"] if token_payload else None,
                            ),
                            expires_at=(_exp := _expiration_fields(post))[0],
                            time_remaining_seconds=_exp[1],
                            is_ephemeral=post.is_ephemeral,
                            is_promoted=(_promo := _promotion_fields(post))[0],
                            promoted_until=_promo[1],
                            promotion_tier=_promo[2],
                            author=author,
                            user_has_reposted=user_reposted,
                            user_repost_id=user_repost_id,
                            attachments=(attachments if _lv[2] else None),
                            reposted_post=reposted_post,
                            link_previews=link_previews,
                        )
                    )

                return TimelineResponse(
                    posts=response_posts,
                    has_more=has_more,
                    next_before_id=min((p.id for p in posts), default=None),
                    feed_mode=feed_mode,
                )

    @router.get(
        "/timeline/friends",
        response_model=TimelineResponse,
        summary="Get friends timeline",
    )
    async def get_friends_timeline(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, le=100),
        before_id: Optional[int] = None,
        after_id: Optional[int] = None,
        mode: str = Query(default="ranked"),
    ) -> TimelineResponse:
        """Get friends timeline (public + private posts from mutual follows)."""
        feed_mode = social.normalize_feed_mode(mode)
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                posts = await social.get_friends_timeline(
                    session=session,
                    user_id=token_payload["user_id"],
                    limit=limit + 1,  # Get one extra to check if there's more
                    before_id=before_id,
                    after_id=after_id,
                    mode=feed_mode,
                )

                has_more = len(posts) > limit
                if has_more:
                    posts = posts[:limit]

                response_posts = []
                for post in posts:
                    author = await social._get_user_brief(session, post.user_id)
                    user_reacted = await social.has_user_reacted(
                        session, token_payload["user_id"], post.id
                    )
                    user_disliked = await social.has_user_disliked(
                        session, token_payload["user_id"], post.id
                    )
                    user_reposted = await social.has_user_reposted(
                        session, token_payload["user_id"], post.id
                    )
                    user_repost_id = (
                        await social.get_user_repost_id(
                            session, token_payload["user_id"], post.id
                        )
                        if user_reposted
                        else None
                    )
                    attachments = await social.get_post_attachments(session, post.id)
                    link_previews = await _link_previews_for(
                        session, post, token_payload["user_id"]
                    )

                    # If this post is a repost, get the original post data
                    reposted_post = None
                    if post.repost_id:
                        original = await social.get_post(session, post.repost_id)
                        reposted_post = await build_reposted_post(
                            session, original, token_payload["user_id"]
                        )

                    response_posts.append(
                        PostResponse(
                            id=post.id,
                            user_id=post.user_id,
                            content=(
                                _lv := await _lock_view(
                                    session, post, token_payload["user_id"]
                                )
                            )[0],
                            content_html=_lv[1],
                            visibility=post.visibility.value,
                            reply_to_id=post.reply_to_id,
                            repost_id=post.repost_id,
                            thread_root_id=post.thread_root_id,
                            reply_count=post.reply_count,
                            repost_count=post.repost_count,
                            reaction_count=post.reaction_count,
                            view_count=post.view_count,
                            created_at=post.created_at,
                            updated_at=post.updated_at,
                            tip_count=post.tip_count,
                            tip_total_scrip=_tip_total_for(
                                post, token_payload["user_id"]
                            ),
                            show_tip_total=post.show_tip_total,
                            is_paid_content=post.is_paid_content,
                            price_scrip=(
                                str(post.price_scrip)
                                if post.price_scrip is not None
                                else None
                            ),
                            is_locked=_lv[3],
                            unlock_count=post.unlock_count,
                            revenue_scrip=_revenue_total_for(
                                post, token_payload["user_id"]
                            ),
                            expires_at=(_exp := _expiration_fields(post))[0],
                            time_remaining_seconds=_exp[1],
                            is_ephemeral=post.is_ephemeral,
                            is_promoted=(_promo := _promotion_fields(post))[0],
                            promoted_until=_promo[1],
                            promotion_tier=_promo[2],
                            author=author,
                            user_has_reacted=user_reacted,
                            user_has_disliked=user_disliked,
                            dislike_count=(
                                _dis := _dislike_fields(post, token_payload["user_id"])
                            )[0],
                            score=_dis[1],
                            user_has_reposted=user_reposted,
                            user_repost_id=user_repost_id,
                            attachments=(attachments if _lv[2] else None),
                            reposted_post=reposted_post,
                            link_previews=link_previews,
                        )
                    )

                return TimelineResponse(
                    posts=response_posts,
                    has_more=has_more,
                    next_before_id=min((p.id for p in posts), default=None),
                    feed_mode=feed_mode,
                )

    @router.get(
        "/timeline/user/{user_id}",
        response_model=TimelineResponse,
        summary="Get user timeline",
    )
    async def get_user_timeline(
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        include_replies: bool = Query(default=False),
        limit: int = Query(default=50, le=100),
        offset: int = Query(default=0),
    ) -> TimelineResponse:
        """Get posts from a specific user's profile."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                posts, total = await social.get_user_timeline(
                    session=session,
                    profile_user_id=user_id,
                    viewer_user_id=token_payload["user_id"],
                    include_replies=include_replies,
                    limit=limit,
                    offset=offset,
                )

                response_posts = []
                for post in posts:
                    author = await social._get_user_brief(session, post.user_id)
                    attachments = await social.get_post_attachments(session, post.id)
                    link_previews = await _link_previews_for(
                        session, post, token_payload["user_id"]
                    )

                    response_posts.append(
                        PostResponse(
                            id=post.id,
                            user_id=post.user_id,
                            content=(
                                _lv := await _lock_view(
                                    session, post, token_payload["user_id"]
                                )
                            )[0],
                            content_html=_lv[1],
                            visibility=post.visibility.value,
                            reply_to_id=post.reply_to_id,
                            repost_id=post.repost_id,
                            thread_root_id=post.thread_root_id,
                            reply_count=post.reply_count,
                            repost_count=post.repost_count,
                            reaction_count=post.reaction_count,
                            view_count=post.view_count,
                            created_at=post.created_at,
                            updated_at=post.updated_at,
                            tip_count=post.tip_count,
                            tip_total_scrip=_tip_total_for(
                                post, token_payload["user_id"]
                            ),
                            show_tip_total=post.show_tip_total,
                            is_paid_content=post.is_paid_content,
                            price_scrip=(
                                str(post.price_scrip)
                                if post.price_scrip is not None
                                else None
                            ),
                            is_locked=_lv[3],
                            unlock_count=post.unlock_count,
                            revenue_scrip=_revenue_total_for(
                                post, token_payload["user_id"]
                            ),
                            expires_at=(_exp := _expiration_fields(post))[0],
                            time_remaining_seconds=_exp[1],
                            is_ephemeral=post.is_ephemeral,
                            is_promoted=(_promo := _promotion_fields(post))[0],
                            promoted_until=_promo[1],
                            promotion_tier=_promo[2],
                            author=author,
                            dislike_count=(
                                _dis := _dislike_fields(post, token_payload["user_id"])
                            )[0],
                            score=_dis[1],
                            attachments=(attachments if _lv[2] else None),
                            link_previews=link_previews,
                        )
                    )

                has_more = offset + len(posts) < total

                return TimelineResponse(
                    posts=response_posts,
                    has_more=has_more,
                    next_before_id=None,
                )

    @router.get(
        "/timeline/tag/{tag_name}",
        response_model=TimelineResponse,
        summary="Get hashtag timeline",
    )
    async def get_hashtag_timeline(
        tag_name: str,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, le=100),
        offset: int = Query(default=0),
    ) -> TimelineResponse:
        """Get posts with a specific hashtag."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                posts, total = await social.get_hashtag_timeline(
                    session=session,
                    tag_name=tag_name,
                    viewer_user_id=token_payload["user_id"],
                    limit=limit,
                    offset=offset,
                )

                # Get tag info
                tag = await social.get_tag(session, tag_name)
                tag_response = None
                pinned_post_response = None

                if tag:
                    # Get owner username if tag has an owner
                    owner_username = None
                    if tag.owner_user_id:
                        owner = await social._get_user_brief(session, tag.owner_user_id)
                        if owner:
                            owner_username = owner.get("username")

                    # Get owner group name if tag is group-owned
                    owner_group_name = None
                    if tag.owner_group_id:
                        from txwtf.core import get_group

                        group = await get_group(session, group_id=tag.owner_group_id)
                        if group:
                            owner_group_name = group.name

                    tag_response = TagResponse(
                        id=tag.id,
                        name=tag.name,
                        slug=tag.slug,
                        description=tag.description,
                        owner_user_id=tag.owner_user_id,
                        owner_username=owner_username,
                        owner_group_id=tag.owner_group_id,
                        owner_group_name=owner_group_name,
                        pinned_post_id=tag.pinned_post_id,
                        post_count=tag.post_count,
                        created_at=tag.created_at,
                    )

                    # Get pinned post if exists
                    if tag.pinned_post_id:
                        pinned = await social.get_post(
                            session, tag.pinned_post_id, token_payload["user_id"]
                        )
                        if pinned:
                            author = await social._get_user_brief(
                                session, pinned.user_id
                            )
                            pinned_link_previews = await _link_previews_for(
                                session, pinned, token_payload["user_id"]
                            )
                            # Same paid-content lock as the timeline posts.
                            pinned_lv = await _lock_view(
                                session, pinned, token_payload["user_id"]
                            )
                            pinned_attachments = (
                                await social.get_post_attachments(session, pinned.id)
                                if pinned_lv[2]
                                else None
                            )
                            pinned_post_response = PostResponse(
                                id=pinned.id,
                                user_id=pinned.user_id,
                                content=pinned_lv[0],
                                content_html=pinned_lv[1],
                                visibility=pinned.visibility.value,
                                reply_to_id=pinned.reply_to_id,
                                repost_id=pinned.repost_id,
                                thread_root_id=pinned.thread_root_id,
                                reply_count=pinned.reply_count,
                                repost_count=pinned.repost_count,
                                reaction_count=pinned.reaction_count,
                                view_count=pinned.view_count,
                                created_at=pinned.created_at,
                                updated_at=pinned.updated_at,
                                is_paid_content=pinned.is_paid_content,
                                price_scrip=(
                                    str(pinned.price_scrip)
                                    if pinned.price_scrip is not None
                                    else None
                                ),
                                is_locked=pinned_lv[3],
                                author=author,
                                attachments=pinned_attachments,
                                link_previews=pinned_link_previews,
                            )

                response_posts = []
                for post in posts:
                    author = await social._get_user_brief(session, post.user_id)
                    attachments = await social.get_post_attachments(session, post.id)
                    link_previews = await _link_previews_for(
                        session, post, token_payload["user_id"]
                    )

                    response_posts.append(
                        PostResponse(
                            id=post.id,
                            user_id=post.user_id,
                            content=(
                                _lv := await _lock_view(
                                    session, post, token_payload["user_id"]
                                )
                            )[0],
                            content_html=_lv[1],
                            visibility=post.visibility.value,
                            reply_to_id=post.reply_to_id,
                            repost_id=post.repost_id,
                            thread_root_id=post.thread_root_id,
                            reply_count=post.reply_count,
                            repost_count=post.repost_count,
                            reaction_count=post.reaction_count,
                            view_count=post.view_count,
                            created_at=post.created_at,
                            updated_at=post.updated_at,
                            tip_count=post.tip_count,
                            tip_total_scrip=_tip_total_for(
                                post, token_payload["user_id"]
                            ),
                            show_tip_total=post.show_tip_total,
                            is_paid_content=post.is_paid_content,
                            price_scrip=(
                                str(post.price_scrip)
                                if post.price_scrip is not None
                                else None
                            ),
                            is_locked=_lv[3],
                            unlock_count=post.unlock_count,
                            revenue_scrip=_revenue_total_for(
                                post, token_payload["user_id"]
                            ),
                            expires_at=(_exp := _expiration_fields(post))[0],
                            time_remaining_seconds=_exp[1],
                            is_ephemeral=post.is_ephemeral,
                            is_promoted=(_promo := _promotion_fields(post))[0],
                            promoted_until=_promo[1],
                            promotion_tier=_promo[2],
                            author=author,
                            dislike_count=(
                                _dis := _dislike_fields(post, token_payload["user_id"])
                            )[0],
                            score=_dis[1],
                            attachments=(attachments if _lv[2] else None),
                            link_previews=link_previews,
                        )
                    )

                has_more = offset + len(posts) < total

                return TimelineResponse(
                    posts=response_posts,
                    has_more=has_more,
                    next_before_id=None,
                    total=total,
                    tag=tag_response,
                    pinned_post=pinned_post_response,
                )

    # ==========================================================================
    # Tag Management Endpoints
    # ==========================================================================

    @router.get(
        "/tags",
        response_model=TagListResponse,
        summary="List all tags with post counts",
    )
    async def list_tags(
        limit: int = 100,
        offset: int = 0,
        order_by: str = "count",  # count, name, created
        order_desc: bool = True,
    ) -> TagListResponse:
        """
        List all hashtags with their post counts.

        Args:
            limit: Maximum number of tags to return (default 100)
            offset: Number of tags to skip
            order_by: Sort by "count" (post count), "name" (alphabetical), or "created" (time)
            order_desc: Sort descending if True
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                tags, total = await social.list_tags(
                    session=session,
                    limit=limit,
                    offset=offset,
                    order_by=order_by,
                    order_desc=order_desc,
                )

                tag_responses = []
                for tag in tags:
                    tag_responses.append(
                        TagResponse(
                            id=tag["id"],
                            name=tag["name"],
                            slug=tag["slug"],
                            description=tag["description"],
                            owner_user_id=tag["owner_user_id"],
                            owner_username=tag.get("owner_username"),
                            owner_group_id=tag["owner_group_id"],
                            owner_group_name=tag.get("owner_group_name"),
                            pinned_post_id=tag["pinned_post_id"],
                            post_count=tag["post_count"],
                            created_at=tag["created_at"],
                        )
                    )

                return TagListResponse(
                    tags=tag_responses,
                    total=total,
                    limit=limit,
                    offset=offset,
                )

    @router.put(
        "/tags/{tag_id}",
        response_model=TagResponse,
        summary="Update a tag",
    )
    async def update_tag(
        tag_id: int,
        request: TagUpdateRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> TagResponse:
        """Update a tag's description or pinned post. Only the owner can update."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                tag = await social.update_tag(
                    session=session,
                    tag_id=tag_id,
                    user_id=token_payload["user_id"],
                    description=request.description,
                    pinned_post_id=request.pinned_post_id_or_unset(),
                )

                if tag is None:
                    raise HTTPException(status_code=403, detail="Access denied")

                # Get owner group name if tag is group-owned
                owner_group_name = None
                if tag.owner_group_id:
                    from txwtf.core import get_group

                    group = await get_group(session, group_id=tag.owner_group_id)
                    if group:
                        owner_group_name = group.name

                return TagResponse(
                    id=tag.id,
                    name=tag.name,
                    slug=tag.slug,
                    description=tag.description,
                    owner_user_id=tag.owner_user_id,
                    owner_group_id=tag.owner_group_id,
                    owner_group_name=owner_group_name,
                    pinned_post_id=tag.pinned_post_id,
                    post_count=tag.post_count,
                    created_at=tag.created_at,
                )

    @router.post(
        "/tags/{tag_id}/transfer",
        response_model=TagResponse,
        summary="Transfer tag ownership",
    )
    async def transfer_tag_ownership(
        tag_id: int,
        new_owner_user_id: Optional[int] = None,
        new_owner_group_id: Optional[int] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> TagResponse:
        """Transfer ownership of a tag to another user or group."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                tag = await social.transfer_tag_ownership(
                    session=session,
                    tag_id=tag_id,
                    current_user_id=token_payload["user_id"],
                    new_owner_user_id=new_owner_user_id,
                    new_owner_group_id=new_owner_group_id,
                )

                if tag is None:
                    raise HTTPException(status_code=403, detail="Access denied")

                # Get owner group name if tag is group-owned
                owner_group_name = None
                if tag.owner_group_id:
                    from txwtf.core import get_group

                    group = await get_group(session, group_id=tag.owner_group_id)
                    if group:
                        owner_group_name = group.name

                return TagResponse(
                    id=tag.id,
                    name=tag.name,
                    slug=tag.slug,
                    description=tag.description,
                    owner_user_id=tag.owner_user_id,
                    owner_group_id=tag.owner_group_id,
                    owner_group_name=owner_group_name,
                    pinned_post_id=tag.pinned_post_id,
                    post_count=tag.post_count,
                    created_at=tag.created_at,
                )

    # ==========================================================================
    # Follow Endpoints
    # ==========================================================================

    @router.post(
        "/follow",
        summary="Follow a user",
    )
    async def follow_user(
        follow_data: FollowCreate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Follow another user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                follow = await social.follow_user(
                    session=session,
                    follower_id=token_payload["user_id"],
                    following_id=follow_data.user_id,
                )

                return {
                    "message": "Now following user",
                    "following_id": follow_data.user_id,
                }

    @router.delete(
        "/follow/{user_id}",
        summary="Unfollow a user",
    )
    async def unfollow_user(
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Unfollow a user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                unfollowed = await social.unfollow_user(
                    session=session,
                    follower_id=token_payload["user_id"],
                    following_id=user_id,
                )

                return {
                    "message": "Unfollowed user" if unfollowed else "Was not following",
                    "unfollowed": unfollowed,
                }

    @router.get(
        "/follow/check/{user_id}",
        summary="Check if following a user",
    )
    async def check_following(
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Check if current user is following another user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                is_following = await social.is_following(
                    session=session,
                    follower_id=token_payload["user_id"],
                    following_id=user_id,
                )

                return {
                    "is_following": is_following,
                    "user_id": user_id,
                }

    @router.get(
        "/followers/{user_id}",
        summary="Get user's followers",
    )
    async def get_followers(
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, le=100),
        offset: int = Query(default=0),
    ) -> Dict[str, Any]:
        """Get list of users following a user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                follower_ids, total = await social.get_followers(
                    session=session,
                    user_id=user_id,
                    limit=limit,
                    offset=offset,
                )

                return {
                    "followers": follower_ids,
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                }

    @router.get(
        "/following/{user_id}",
        summary="Get users a user is following",
    )
    async def get_following(
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, le=100),
        offset: int = Query(default=0),
    ) -> Dict[str, Any]:
        """Get list of users a user is following."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                following_ids, total = await social.get_following(
                    session=session,
                    user_id=user_id,
                    limit=limit,
                    offset=offset,
                )

                return {
                    "following": following_ids,
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                }

    @router.get(
        "/friends/{user_id}",
        summary="Get a user's friends (mutual follows)",
    )
    async def get_friends(
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, le=100),
        offset: int = Query(default=0),
    ) -> Dict[str, Any]:
        """Get list of a user's friends (accounts that mutually follow)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                friend_ids, total = await social.get_friends(
                    session=session,
                    user_id=user_id,
                    limit=limit,
                    offset=offset,
                )

                return {
                    "friends": friend_ids,
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                }

    @router.get(
        "/follow/stats/{user_id}",
        response_model=FollowStatsResponse,
        summary="Get follow statistics",
    )
    async def get_follow_stats(
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> FollowStatsResponse:
        """Get follower/following counts for a user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                _, followers_count = await social.get_followers(
                    session, user_id, limit=0
                )
                _, following_count = await social.get_following(
                    session, user_id, limit=0
                )

                return FollowStatsResponse(
                    followers_count=followers_count,
                    following_count=following_count,
                )

    # ==========================================================================
    # User Block Endpoints
    # ==========================================================================

    @router.post(
        "/block/{user_id}",
        summary="Block a user",
    )
    async def block_user(
        user_id: int,
        reason: Optional[str] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """
        Block a user. Their posts won't appear in your feeds.
        Posts from blocked users in reply threads show a "blocked" placeholder.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                result = await social.block_user(
                    session,
                    blocked_id=user_id,
                    reason=reason,
                )
                return result

    @router.delete(
        "/block/{user_id}",
        summary="Unblock a user",
    )
    async def unblock_user(
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Unblock a previously blocked user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                result = await social.unblock_user(
                    session,
                    blocked_id=user_id,
                )
                return result

    @router.get(
        "/block/check/{user_id}",
        summary="Check if user is blocked",
    )
    async def is_user_blocked(
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Check if the authenticated user has blocked another user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                blocked = await social.is_blocked(
                    session,
                    blocker_id=token_payload["user_id"],
                    blocked_id=user_id,
                )
                return {"is_blocked": blocked}

    @router.get(
        "/blocks",
        summary="Get list of blocked users",
    )
    async def get_blocked_users(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, le=100),
        offset: int = Query(default=0),
    ) -> Dict[str, Any]:
        """Get list of users blocked by the authenticated user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                blocked = await social.get_blocked_users(
                    session,
                    limit=limit,
                    offset=offset,
                )
                return {
                    "blocked_users": blocked,
                    "limit": limit,
                    "offset": offset,
                }

    # ==========================================================================
    # Direct Message Endpoints
    # ==========================================================================

    @router.get(
        "/dm/conversations",
        response_model=List[ConversationResponse],
        summary="Get conversations",
    )
    async def get_conversations(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, le=100),
        offset: int = Query(default=0),
    ) -> List[ConversationResponse]:
        """Get user's conversations sorted by last activity."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                conversations, _ = await social.get_conversations(
                    session=session,
                    user_id=token_payload["user_id"],
                    limit=limit,
                    offset=offset,
                )
                read = await social.get_own_read_states(
                    session=session,
                    user_id=token_payload["user_id"],
                    conversation_ids=[c.id for c in conversations],
                )
                flags = await dm_bridge.encryption_flags(session, conversations)

                return [
                    ConversationResponse(
                        id=c.id,
                        name=c.name,
                        is_group=c.is_group,
                        participant_1_id=c.participant_1_id,
                        participant_2_id=c.participant_2_id,
                        creator_id=c.creator_id,
                        last_message_at=c.last_message_at,
                        created_at=c.created_at,
                        default_message_ttl=c.default_message_ttl,
                        is_encrypted=bool(c.is_encrypted),
                        unread_count=read.get(c.id, (None, None))[0],
                        last_read_at=read.get(c.id, (None, None))[1],
                        **flags[c.id],
                    )
                    for c in conversations
                ]

    @router.post(
        "/dm/conversations",
        response_model=ConversationResponse,
        summary="Start conversation",
    )
    async def start_conversation(
        other_user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ConversationResponse:
        """Start or get existing 1:1 conversation with another user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                conv = await social.get_or_create_conversation(
                    session=session,
                    user_id=token_payload["user_id"],
                    other_user_id=other_user_id,
                )

                return ConversationResponse(
                    id=conv.id,
                    name=conv.name,
                    is_group=conv.is_group,
                    participant_1_id=conv.participant_1_id,
                    participant_2_id=conv.participant_2_id,
                    creator_id=conv.creator_id,
                    last_message_at=conv.last_message_at,
                    created_at=conv.created_at,
                    default_message_ttl=conv.default_message_ttl,
                    is_encrypted=bool(conv.is_encrypted),
                    **(await dm_bridge.encryption_flags(session, [conv]))[conv.id],
                )

    @router.post(
        "/dm/conversations/group",
        response_model=ConversationResponse,
        summary="Create group conversation",
    )
    async def create_group_conversation(
        group_data: GroupConversationCreate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ConversationResponse:
        """Create a new group conversation."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                conv = await social.create_group_conversation(
                    session=session,
                    creator_id=token_payload["user_id"],
                    participant_ids=group_data.participant_ids,
                    name=group_data.name,
                )

                return ConversationResponse(
                    id=conv.id,
                    name=conv.name,
                    is_group=conv.is_group,
                    participant_1_id=conv.participant_1_id,
                    participant_2_id=conv.participant_2_id,
                    creator_id=conv.creator_id,
                    last_message_at=conv.last_message_at,
                    created_at=conv.created_at,
                    default_message_ttl=conv.default_message_ttl,
                    is_encrypted=bool(conv.is_encrypted),
                    **(await dm_bridge.encryption_flags(session, [conv]))[conv.id],
                )

    @router.get(
        "/dm/conversations/{conversation_id}/messages",
        response_model=List[DMResponse],
        summary="Get conversation messages",
    )
    async def get_messages(
        conversation_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        limit: int = Query(default=50, le=100),
        before_id: Optional[int] = None,
    ) -> List[DMResponse]:
        """Get messages in a conversation."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                messages = await social.get_conversation_messages(
                    session=session,
                    conversation_id=conversation_id,
                    user_id=token_payload["user_id"],
                    limit=limit,
                    before_id=before_id,
                )

                viewer_id = token_payload["user_id"]
                paid_ids = [m.id for m in messages if m.is_paid_content]
                unlocked_ids = await social.get_unlocked_dm_ids(
                    session, viewer_id, paid_ids
                )

                result = []
                for m in messages:
                    locked = social.dm_is_locked_for(m, viewer_id, m.id in unlocked_ids)

                    # Hide attachments on locked messages.
                    if locked:
                        attachment_responses = None
                    else:
                        attachments = await social.get_dm_attachments(session, m.id)
                        attachment_responses = (
                            [
                                FileUploadResponse(
                                    id=a["id"],
                                    original_name=a["original_name"],
                                    mime_type=a["mime_type"],
                                    file_size=a["file_size"],
                                    # None for a deleted or withheld file.
                                    url=a["url"] or "",
                                )
                                for a in attachments
                            ]
                            if attachments
                            else None
                        )

                    if locked:
                        masked = (
                            f"\U0001f512 Locked message. Pay {m.price_scrip} "
                            "scrip to reveal."
                        )
                        content = masked
                        content_html = None
                    else:
                        content = m.content
                        content_html = m.content_html

                    reactions_summary = (
                        await social.get_dm_reactions(session, m.id, viewer_id)
                        if (m.reaction_count or 0) > 0
                        else None
                    )

                    result.append(
                        DMResponse(
                            id=m.id,
                            conversation_id=m.conversation_id,
                            sender_id=m.sender_id,
                            content=content,
                            content_html=content_html,
                            created_at=m.created_at,
                            attachments=attachment_responses,
                            is_paid_content=m.is_paid_content,
                            price_scrip=(
                                str(m.price_scrip)
                                if m.price_scrip is not None
                                else None
                            ),
                            is_locked=locked,
                            unlock_count=m.unlock_count or 0,
                            reaction_count=m.reaction_count or 0,
                            reactions=reactions_summary,
                            is_system=(m.sender_id == 0),
                            **social._dm_expiration_fields(m),
                        )
                    )

                return result

    @router.post(
        "/dm/conversations/{conversation_id}/messages",
        response_model=DMResponse,
        summary="Send direct message",
    )
    async def send_message(
        conversation_id: int,
        dm_data: DMCreate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> DMResponse:
        """Send a message in a conversation."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                message = await social.send_direct_message(
                    session=session,
                    conversation_id=conversation_id,
                    sender_id=token_payload["user_id"],
                    content=dm_data.content,
                    attachment_ids=dm_data.attachment_ids,
                    price_scrip=dm_data.price_scrip,
                    expires_in=dm_data.expires_in,
                )

                # Get attachments for the response
                attachments = await social.get_dm_attachments(session, message.id)
                attachment_responses = (
                    [
                        FileUploadResponse(
                            id=a["id"],
                            original_name=a["original_name"],
                            mime_type=a["mime_type"],
                            file_size=a["file_size"],
                            # None for a deleted or withheld file.
                            url=a["url"] or "",
                        )
                        for a in attachments
                    ]
                    if attachments
                    else None
                )

                # The sender always sees their own message in full.
                return DMResponse(
                    id=message.id,
                    conversation_id=message.conversation_id,
                    sender_id=message.sender_id,
                    content=message.content,
                    content_html=message.content_html,
                    created_at=message.created_at,
                    attachments=attachment_responses,
                    is_paid_content=message.is_paid_content,
                    price_scrip=(
                        str(message.price_scrip)
                        if message.price_scrip is not None
                        else None
                    ),
                    is_locked=False,
                    unlock_count=message.unlock_count or 0,
                    **social._dm_expiration_fields(message),
                )

    @router.post(
        "/dm/messages/{message_id}/unlock",
        response_model=DMResponse,
        summary="Pay to unlock a paid/locked direct message",
    )
    async def unlock_dm_message(
        message_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> DMResponse:
        """Pay the message's price to unlock it, revealing the full content."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await social.unlock_dm(
                    session=session,
                    user_id=token_payload["user_id"],
                    message_id=message_id,
                )
                message = await social.get_dm_internal(session, message_id)

                attachments = await social.get_dm_attachments(session, message.id)
                attachment_responses = (
                    [
                        FileUploadResponse(
                            id=a["id"],
                            original_name=a["original_name"],
                            mime_type=a["mime_type"],
                            file_size=a["file_size"],
                            # None for a deleted or withheld file.
                            url=a["url"] or "",
                        )
                        for a in attachments
                    ]
                    if attachments
                    else None
                )

                return DMResponse(
                    id=message.id,
                    conversation_id=message.conversation_id,
                    sender_id=message.sender_id,
                    content=message.content,
                    content_html=message.content_html,
                    created_at=message.created_at,
                    attachments=attachment_responses,
                    is_paid_content=message.is_paid_content,
                    price_scrip=(
                        str(message.price_scrip)
                        if message.price_scrip is not None
                        else None
                    ),
                    is_locked=False,
                    unlock_count=message.unlock_count or 0,
                    **social._dm_expiration_fields(message),
                )

    @router.get(
        "/dm/messages/{message_id}/unlock/status",
        summary="Check unlock status of a direct message",
    )
    async def dm_unlock_status(
        message_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Return whether the current user has unlocked the given message."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                message = await social.get_dm_internal(session, message_id)
                if message is None:
                    raise social.DMMessageNotFoundError(message_id)
                viewer_id = token_payload["user_id"]
                # Only conversation participants may probe a message's unlock
                # status; otherwise this leaks message metadata by id (IDOR).
                await social._verify_dm_participant(
                    session, message.conversation_id, viewer_id
                )
                unlocked = await social.user_has_unlocked_dm(
                    session, viewer_id, message_id
                )
                locked = social.dm_is_locked_for(message, viewer_id, unlocked)
                return {
                    "message_id": message_id,
                    "is_paid_content": message.is_paid_content,
                    "is_unlocked": unlocked or message.sender_id == viewer_id,
                    "is_locked": locked,
                    "price_scrip": (
                        str(message.price_scrip)
                        if message.price_scrip is not None
                        else None
                    ),
                }

    @router.put(
        "/dm/conversations/{conversation_id}/settings",
        response_model=ConversationResponse,
        summary="Update conversation settings (disappearing-message TTL)",
    )
    async def update_conversation_settings(
        conversation_id: int,
        settings: ConversationSettingsUpdate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ConversationResponse:
        """Set the conversation's default disappearing-message TTL (seconds).

        Passing ``default_message_ttl=null`` disables disappearing mode for
        future messages. Any participant may change this setting.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                conv = await social.update_conversation_settings(
                    session=session,
                    conversation_id=conversation_id,
                    user_id=token_payload["user_id"],
                    default_message_ttl=settings.default_message_ttl,
                )
                return ConversationResponse(
                    id=conv.id,
                    name=conv.name,
                    is_group=conv.is_group,
                    participant_1_id=conv.participant_1_id,
                    participant_2_id=conv.participant_2_id,
                    creator_id=conv.creator_id,
                    last_message_at=conv.last_message_at,
                    created_at=conv.created_at,
                    default_message_ttl=conv.default_message_ttl,
                    is_encrypted=bool(conv.is_encrypted),
                    **(await dm_bridge.encryption_flags(session, [conv]))[conv.id],
                )

    @router.post(
        "/dm/messages/{message_id}/reactions",
        summary="Add a reaction to a direct message",
    )
    async def add_dm_reaction(
        message_id: int,
        reaction: DMReactionCreate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Add an emoji reaction (defaults to a ❤️ like) to a direct message."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await social.add_dm_reaction(
                    session=session,
                    user_id=token_payload["user_id"],
                    message_id=message_id,
                    emoji_name=reaction.emoji,
                )
                reactions = await social.get_dm_reactions(
                    session, message_id, token_payload["user_id"]
                )
                return {"message_id": message_id, "reactions": reactions}

    @router.delete(
        "/dm/messages/{message_id}/reactions/{emoji}",
        summary="Remove a reaction from a direct message",
    )
    async def remove_dm_reaction(
        message_id: int,
        emoji: str,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Remove the current user's reaction with the given emoji."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                removed = await social.remove_dm_reaction(
                    session=session,
                    user_id=token_payload["user_id"],
                    message_id=message_id,
                    emoji_name=emoji,
                )
                reactions = await social.get_dm_reactions(
                    session, message_id, token_payload["user_id"]
                )
                return {
                    "message_id": message_id,
                    "removed": removed,
                    "reactions": reactions,
                }

    @router.get(
        "/dm/messages/{message_id}/reactions",
        summary="List reactions on a direct message",
    )
    async def list_dm_reactions(
        message_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """List reactions on a direct message, grouped by emoji."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                reactions = await social.get_dm_reactions(
                    session, message_id, token_payload["user_id"]
                )
                return {"message_id": message_id, "reactions": reactions}

    # ------------------------------------------------------------------
    # Group chat management (POST_TYPES feature 14)
    # ------------------------------------------------------------------

    @router.get(
        "/dm/conversations/{conversation_id}/participants",
        response_model=List[GroupParticipantResponse],
        summary="List conversation participants with roles",
    )
    async def list_participants(
        conversation_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[GroupParticipantResponse]:
        """List active participants of a conversation with their roles."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                rows = await social.get_conversation_participants(
                    session, conversation_id, token_payload["user_id"]
                )
                return [GroupParticipantResponse(**r) for r in rows]

    @router.post(
        "/dm/conversations/{conversation_id}/participants",
        summary="Add participants to a group conversation",
    )
    async def add_participants(
        conversation_id: int,
        body: GroupParticipantsAdd,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Invite one or more users to a group (owner/admin only)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                added = await social.add_group_participants(
                    session,
                    conversation_id,
                    token_payload["user_id"],
                    body.user_ids,
                )
                return {"conversation_id": conversation_id, "added": added}

    @router.delete(
        "/dm/conversations/{conversation_id}/participants/{user_id}",
        summary="Remove a participant from a group conversation",
    )
    async def remove_participant(
        conversation_id: int,
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Remove/kick a participant (owner/admin only)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await social.remove_group_participant(
                    session,
                    conversation_id,
                    token_payload["user_id"],
                    user_id,
                )
                return {"conversation_id": conversation_id, "removed": user_id}

    @router.put(
        "/dm/conversations/{conversation_id}/participants/{user_id}/role",
        summary="Change a participant's role",
    )
    async def update_participant_role(
        conversation_id: int,
        user_id: int,
        body: GroupRoleUpdate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Promote/demote a participant between admin and member (owner only)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                participant = await social.change_participant_role(
                    session,
                    conversation_id,
                    token_payload["user_id"],
                    user_id,
                    body.role,
                )
                return {
                    "conversation_id": conversation_id,
                    "user_id": user_id,
                    "role": participant.role,
                }

    @router.post(
        "/dm/conversations/{conversation_id}/participants/{user_id}/transfer-ownership",
        summary="Transfer group ownership to another participant",
    )
    async def transfer_conversation_ownership(
        conversation_id: int,
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Transfer group ownership to another active participant (owner only).

        The target becomes ``owner`` and the former owner is demoted to ``admin``.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                participant = await social.transfer_group_ownership(
                    session,
                    conversation_id,
                    token_payload["user_id"],
                    user_id,
                )
                return {
                    "conversation_id": conversation_id,
                    "user_id": user_id,
                    "role": participant.role,
                }

    @router.post(
        "/dm/conversations/{conversation_id}/leave",
        summary="Leave a group conversation",
    )
    async def leave_conversation(
        conversation_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Leave a group conversation."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await social.leave_group(
                    session, conversation_id, token_payload["user_id"]
                )
                return {"conversation_id": conversation_id, "left": True}

    @router.put(
        "/dm/conversations/{conversation_id}",
        response_model=ConversationResponse,
        summary="Rename / update a group conversation",
    )
    async def update_group_conversation(
        conversation_id: int,
        body: GroupUpdate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ConversationResponse:
        """Rename a group conversation (owner/admin only)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                conv = await social.update_group(
                    session,
                    conversation_id,
                    token_payload["user_id"],
                    name=body.name,
                )
                return ConversationResponse(
                    id=conv.id,
                    name=conv.name,
                    is_group=conv.is_group,
                    participant_1_id=conv.participant_1_id,
                    participant_2_id=conv.participant_2_id,
                    creator_id=conv.creator_id,
                    last_message_at=conv.last_message_at,
                    created_at=conv.created_at,
                    default_message_ttl=conv.default_message_ttl,
                    is_encrypted=bool(conv.is_encrypted),
                    **(await dm_bridge.encryption_flags(session, [conv]))[conv.id],
                )

    @router.delete(
        "/dm/conversations/{conversation_id}",
        summary="Delete a group conversation (owner only)",
    )
    async def delete_group_conversation(
        conversation_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Delete a group conversation and all of its messages (owner only)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await social.delete_group(
                    session, conversation_id, token_payload["user_id"]
                )
                return {"conversation_id": conversation_id, "deleted": True}

    @router.post(
        "/dm/conversations/{conversation_id}/read",
        summary="Mark conversation as read",
    )
    async def mark_read(
        conversation_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Mark a conversation as read."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                await social.mark_conversation_read(
                    session=session,
                    conversation_id=conversation_id,
                    user_id=token_payload["user_id"],
                )

                return {"message": "Conversation marked as read"}

    @router.post(
        "/dm/conversations/{conversation_id}/bridged",
        summary="Mark a conversation as reaching a Direct Connect hub",
    )
    async def mark_bridged(
        conversation_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Mark a conversation as one a Direct Connect hub carries to its users,
        who read it in plaintext, so it can't be end-to-end encrypted
        (txwtf.core.dm_bridge). Any active participant may; set once, never
        cleared, idempotent."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                conv = await dm_bridge.mark_conversation_bridged(
                    session,
                    conversation_id=conversation_id,
                    user_id=token_payload["user_id"],
                )
                return {
                    "conversation_id": conv.id,
                    "bridged": True,
                    "bridged_at": conv.bridged_at,
                }

    # ==========================================================================
    # File Upload Endpoints
    # ==========================================================================

    @router.post(
        "/files",
        response_model=FileUploadResponse,
        summary="Upload a file",
    )
    async def upload_file(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        file: UploadFile = File(...),
        description: Optional[str] = Form(default=None),
        alt_text: Optional[str] = Form(default=None),
        is_global: bool = Form(default=False),
        shared_with_group_id: Optional[int] = Form(default=None),
        downsample: bool = Form(default=False),
        is_encrypted: bool = Form(default=False),
        encryption_algorithm: Optional[str] = Form(default=None),
        encryption_nonce: Optional[str] = Form(default=None),
        is_private: bool = Form(default=False),
        purpose: Optional[str] = Form(default=None),
        tags: Optional[str] = Form(default=None),
        metadata: Optional[str] = Form(default=None),
    ) -> FileUploadResponse:
        """
        Upload a file for use as an attachment.

        Returns the file ID which can be used when creating posts or messages.

        Args:
            file: The file to upload
            description: Optional description
            alt_text: Optional accessibility text
            is_global: If True, file is available to all users (requires SocialFileSetGlobal permission)
            shared_with_group_id: If set, file is shared with all members of this group
                                  (requires being admin of the group)
            downsample: If True, static raster images are re-encoded/shrunk to a
                        smaller size (good for avatars). Animated images and
                        videos are never altered.
            is_private: If True, this is durable owner-only blob storage (bot
                        memory / general use): the blob is hidden from public
                        media grids and exempt from the MIME allow-list so
                        arbitrary blob types can be stored.
            purpose: Optional coarse organizational category for the blob.
            tags: Optional free-form tags (comma-separated or a JSON array) for
                  discoverability via the search endpoint.
            metadata: Optional open key/value bag as a JSON object string.
        """
        from txwtf.core.model import UserFile, Group, GroupAssociation

        async with map_txwtf_errors():
            # Determine required permissions
            required_perms = [PermissionCode.SocialFileUploadAsUser]

            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=required_perms,
            ) as session:
                # Validate global sharing permission
                if is_global:
                    # Check if user has permission to set global
                    from txwtf.core import user_has_permission

                    has_perm = await user_has_permission(
                        session,
                        token_payload["user_id"],
                        PermissionCode.SocialFileSetGlobal,
                    )
                    if not has_perm:
                        raise HTTPException(
                            403, "You don't have permission to create global files"
                        )

                # Validate group sharing permission
                if shared_with_group_id:
                    # Check if user is admin of the group
                    from txwtf.core import is_user_group_admin, user_has_permission

                    is_admin = await is_user_group_admin(
                        session, token_payload["user_id"], shared_with_group_id
                    )
                    if not is_admin:
                        # Check if user has explicit permission
                        has_perm = await user_has_permission(
                            session,
                            token_payload["user_id"],
                            PermissionCode.SocialFileSetGroupSharing,
                        )
                        if not has_perm:
                            raise HTTPException(
                                403,
                                "You must be a group admin to share files with a group",
                            )

                # Get storage backend
                try:
                    storage = get_storage_backend()
                except RuntimeError:
                    raise HTTPException(500, "Storage backend not initialized")

                # Read file content
                content = await file.read()

                # Validate, store, and record the file (shared with the
                # resumable upload path).
                return await _finalize_stored_upload(
                    session=session,
                    storage=storage,
                    content=content,
                    filename=file.filename or "upload",
                    mime_type=file.content_type or "application/octet-stream",
                    user_id=token_payload["user_id"],
                    description=description,
                    alt_text=alt_text,
                    is_global=is_global,
                    shared_with_group_id=shared_with_group_id,
                    downsample=downsample,
                    is_encrypted=is_encrypted,
                    encryption_algorithm=encryption_algorithm,
                    encryption_nonce=encryption_nonce,
                    is_private=is_private,
                    purpose=purpose,
                    tags=tags,
                    metadata=metadata,
                )

    # ==========================================================================
    # Resumable (chunked) Upload Endpoints
    # ==========================================================================

    @router.post(
        "/files/resumable",
        response_model=ResumableInitResponse,
        summary="Begin a resumable upload",
    )
    async def begin_resumable_upload(
        body: ResumableInitRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResumableInitResponse:
        """
        Begin a resumable (chunked) upload for large files.

        Validates the declared size, permissions and quota up front, then
        creates an upload session staged on local disk. Chunks are appended
        via PATCH and assembled on completion. Use GET to resume after a
        dropped connection.
        """
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            required_perms = [PermissionCode.SocialFileUploadAsUser]

            async with get_session(
                engine,
                user_id=user_id,
                required_perms=required_perms,
            ) as session:
                if body.total_size <= 0:
                    raise HTTPException(400, "total_size must be positive")

                # Validate global sharing permission
                if body.is_global:
                    from txwtf.core import user_has_permission

                    has_perm = await user_has_permission(
                        session, user_id, PermissionCode.SocialFileSetGlobal
                    )
                    if not has_perm:
                        raise HTTPException(
                            403, "You don't have permission to create global files"
                        )

                # Validate group sharing permission
                if body.shared_with_group_id:
                    from txwtf.core import is_user_group_admin, user_has_permission

                    is_admin = await is_user_group_admin(
                        session, user_id, body.shared_with_group_id
                    )
                    if not is_admin:
                        has_perm = await user_has_permission(
                            session, user_id, PermissionCode.SocialFileSetGroupSharing
                        )
                        if not has_perm:
                            raise HTTPException(
                                403,
                                "You must be a group admin to share files with a group",
                            )

                try:
                    storage = get_storage_backend()
                except RuntimeError:
                    raise HTTPException(500, "Storage backend not initialized")

                max_size = storage.config.max_file_size
                if body.total_size > max_size:
                    raise HTTPException(
                        413, f"File too large. Max size: {max_size} bytes"
                    )

                # Best-effort quota check up front (authoritative check runs
                # again at completion against the assembled bytes).
                from txwtf.core.model import UserFile, User
                from sqlmodel import select, func

                user = (
                    await session.exec(select(User).where(User.id == user_id))
                ).first()
                if user:
                    storage_limit = user.storage_limit or (2 * 1024 * 1024 * 1024)
                    usage = int(
                        (
                            await session.exec(
                                select(
                                    func.coalesce(func.sum(UserFile.file_size), 0)
                                ).where(
                                    UserFile.user_id == user_id,
                                    UserFile.deleted == False,
                                )
                            )
                        ).one()
                        or 0
                    )
                    if usage + body.total_size > storage_limit:
                        remaining = storage_limit - usage
                        raise HTTPException(
                            413,
                            f"Storage limit exceeded. You have {remaining:,} bytes "
                            f"remaining of {storage_limit:,} total.",
                        )

            upload_id = str(_uuid.uuid4())
            data_path, meta_path = _resumable_paths(upload_id)
            meta = {
                "upload_id": upload_id,
                "user_id": user_id,
                "filename": body.filename,
                "mime_type": body.mime_type,
                "total_size": body.total_size,
                "description": body.description,
                "alt_text": body.alt_text,
                "is_global": body.is_global,
                "shared_with_group_id": body.shared_with_group_id,
                "downsample": body.downsample,
                "is_encrypted": body.is_encrypted,
                "encryption_algorithm": body.encryption_algorithm,
                "encryption_nonce": body.encryption_nonce,
                "is_private": body.is_private,
                "purpose": body.purpose,
                "tags": body.tags,
                "metadata": body.metadata,
            }
            with open(meta_path, "w") as f:
                json.dump(meta, f)
            # Create the (empty) staging data file.
            open(data_path, "wb").close()

            return ResumableInitResponse(
                upload_id=upload_id,
                offset=0,
                chunk_size=RESUMABLE_CHUNK_SIZE,
                total_size=body.total_size,
            )

    @router.get(
        "/files/resumable/{upload_id}",
        response_model=ResumableStatusResponse,
        summary="Get resumable upload offset (for resume)",
    )
    async def resumable_upload_status(
        upload_id: str,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResumableStatusResponse:
        """Return how many bytes have been received so a client can resume."""
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            data_path, meta_path = _resumable_paths(upload_id)
            meta = _read_resumable_meta(meta_path, user_id)
            offset = data_path.stat().st_size if data_path.exists() else 0
            return ResumableStatusResponse(
                upload_id=upload_id, offset=offset, total_size=meta["total_size"]
            )

    @router.patch(
        "/files/resumable/{upload_id}",
        response_model=ResumableStatusResponse,
        summary="Append a chunk to a resumable upload",
    )
    async def resumable_upload_chunk(
        upload_id: str,
        request: Request,
        upload_offset: int = Header(..., alias="Upload-Offset"),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResumableStatusResponse:
        """
        Append a chunk of raw bytes at ``Upload-Offset``. The offset must equal
        the number of bytes already stored; on mismatch a 409 is returned with
        the authoritative offset in the ``Upload-Offset`` header so the client
        can resync.
        """
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            data_path, meta_path = _resumable_paths(upload_id)
            meta = _read_resumable_meta(meta_path, user_id)
            total_size = meta["total_size"]

            current = data_path.stat().st_size if data_path.exists() else 0
            if upload_offset != current:
                raise HTTPException(
                    409,
                    f"Offset mismatch. Expected {current}, got {upload_offset}",
                    headers={"Upload-Offset": str(current)},
                )

            chunk = await request.body()
            if not chunk:
                raise HTTPException(400, "Empty chunk")
            if current + len(chunk) > total_size:
                raise HTTPException(413, "Chunk exceeds declared total_size")

            with open(data_path, "ab") as f:
                f.write(chunk)
            new_offset = current + len(chunk)
            return ResumableStatusResponse(
                upload_id=upload_id, offset=new_offset, total_size=total_size
            )

    @router.post(
        "/files/resumable/{upload_id}/complete",
        response_model=FileUploadResponse,
        summary="Finalize a resumable upload",
    )
    async def complete_resumable_upload(
        upload_id: str,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> FileUploadResponse:
        """Assemble, validate, store and record a completed resumable upload."""
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            data_path, meta_path = _resumable_paths(upload_id)
            meta = _read_resumable_meta(meta_path, user_id)
            total_size = meta["total_size"]

            current = data_path.stat().st_size if data_path.exists() else 0
            if current != total_size:
                raise HTTPException(
                    409,
                    f"Upload incomplete: {current}/{total_size} bytes received",
                    headers={"Upload-Offset": str(current)},
                )

            try:
                storage = get_storage_backend()
            except RuntimeError:
                raise HTTPException(500, "Storage backend not initialized")

            with open(data_path, "rb") as f:
                content = f.read()

            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.SocialFileUploadAsUser],
            ) as session:
                response = await _finalize_stored_upload(
                    session=session,
                    storage=storage,
                    content=content,
                    filename=meta["filename"],
                    mime_type=meta["mime_type"],
                    user_id=user_id,
                    description=meta.get("description"),
                    alt_text=meta.get("alt_text"),
                    is_global=meta.get("is_global", False),
                    shared_with_group_id=meta.get("shared_with_group_id"),
                    downsample=meta.get("downsample", False),
                    is_encrypted=meta.get("is_encrypted", False),
                    encryption_algorithm=meta.get("encryption_algorithm"),
                    encryption_nonce=meta.get("encryption_nonce"),
                    is_private=meta.get("is_private", False),
                    purpose=meta.get("purpose"),
                    tags=meta.get("tags"),
                    metadata=meta.get("metadata"),
                )

            # Success — remove the staging files.
            try:
                data_path.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
            except OSError:
                pass

            return response

    @router.delete(
        "/files/resumable/{upload_id}",
        summary="Abort a resumable upload",
    )
    async def abort_resumable_upload(
        upload_id: str,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, str]:
        """Cancel an in-progress resumable upload and delete its staged data."""
        async with map_txwtf_errors():
            user_id = token_payload["user_id"]
            data_path, meta_path = _resumable_paths(upload_id)
            if meta_path.exists():
                # Ownership check before deleting anything.
                _read_resumable_meta(meta_path, user_id)
            try:
                data_path.unlink(missing_ok=True)
                meta_path.unlink(missing_ok=True)
            except OSError:
                pass
            return {"message": "Upload aborted"}

    @router.get(
        "/files/storage",
        summary="Get storage usage for a user",
    )
    async def get_storage_usage(
        user_id: Optional[int] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """
        Get storage usage for a user.

        Returns:
            - used_bytes: Total bytes used by user's files
            - limit_bytes: User's storage limit
            - file_count: Number of files
            - max_single_file_bytes: Maximum single file upload size
        """
        from txwtf.core.model import UserFile, User
        from sqlmodel import select, func

        async with map_txwtf_errors():
            target_user_id = (
                user_id if user_id is not None else token_payload["user_id"]
            )
            current_user_id = token_payload["user_id"]

            # Check permissions if viewing another user's storage
            required_perms = (
                []
                if target_user_id == current_user_id
                else [PermissionCode.SocialFileRead]
            )

            async with get_session(
                engine,
                user_id=current_user_id,
                required_perms=required_perms,
            ) as session:
                # Get user's storage limit
                user_stmt = select(User).where(User.id == target_user_id)
                user_result = await session.exec(user_stmt)
                user = user_result.first()
                if not user:
                    raise HTTPException(404, "User not found")

                storage_limit = user.storage_limit or (
                    2 * 1024 * 1024 * 1024
                )  # 2GB default

                # Sum up file sizes.  PostgreSQL returns NUMERIC for SUM
                # over BIGINT (file_size was widened to BIGINT in
                # migration q6r7s8t9u0), which the driver hands back as
                # Decimal/str.  Coerce to int so JSON response matches
                # the Integer schema and arithmetic below is safe.
                usage_stmt = select(
                    func.coalesce(func.sum(UserFile.file_size), 0)
                ).where(
                    UserFile.user_id == target_user_id,
                    UserFile.deleted == False,
                )
                usage_result = await session.exec(usage_stmt)
                used_bytes = int(usage_result.one() or 0)

                # Count files
                count_stmt = select(func.count(UserFile.id)).where(
                    UserFile.user_id == target_user_id,
                    UserFile.deleted == False,
                )
                count_result = await session.exec(count_stmt)
                file_count = count_result.one()

                # Get max file size from storage config
                try:
                    storage = get_storage_backend()
                    max_file_size = storage.config.max_file_size
                except RuntimeError:
                    max_file_size = 1024 * 1024 * 1024  # 1GB default

                return {
                    "user_id": target_user_id,
                    "used_bytes": used_bytes,
                    "limit_bytes": storage_limit,
                    "remaining_bytes": max(0, storage_limit - used_bytes),
                    "usage_percent": (
                        round((used_bytes / storage_limit) * 100, 2)
                        if storage_limit > 0
                        else 0
                    ),
                    "file_count": file_count,
                    "max_single_file_bytes": max_file_size,
                }

    @router.get(
        "/files/search",
        summary="Search a user's own blobs by tags/purpose",
    )
    async def search_files(
        tags: Optional[str] = None,
        tag_match: str = "all",
        purpose: Optional[str] = None,
        mime_type_prefix: Optional[str] = None,
        search: Optional[str] = None,
        user_id: Optional[int] = None,
        limit: int = 50,
        offset: int = 0,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """
        Search the caller's own durable blobs by tags, purpose, type or name.

        Strictly per-account: results are scoped to the owner and never surface
        another user's blobs (even global/group-shared ones — use the broader
        ``GET /social/files`` listing for those). Viewing another user's blobs
        requires admin ``SocialFileRead``.

        Args:
            tags: Comma-separated tags (or a JSON array) to filter by.
            tag_match: "all" (default, AND) or "any" (OR) when multiple tags.
            purpose: Filter by the exact organizational purpose category.
            mime_type_prefix: Filter by MIME type prefix (e.g. "application/").
            search: Case-insensitive filename filter.
            user_id: Owner to search (defaults to the caller; admin-only for
                     another user).
            limit: Max results (1-200).
            offset: Pagination offset.

        Returns:
            Dict with ``files`` (each including tags/purpose/metadata),
            ``total_count``, ``limit``, ``offset``.
        """
        from txwtf.core import blob_store
        from txwtf.core.model import UserFile  # noqa: F401 (annotations)

        async with map_txwtf_errors():
            current_user_id = token_payload["user_id"]
            target_user_id = user_id if user_id is not None else current_user_id

            # Per-account scoping: only an admin may search another user's blobs.
            required_perms = (
                []
                if target_user_id == current_user_id
                else [PermissionCode.SocialFileRead]
            )

            async with get_session(
                engine,
                user_id=current_user_id,
                required_perms=required_perms,
            ) as session:
                files, total = await blob_store.search_user_files(
                    session,
                    owner_user_id=target_user_id,
                    tags=tags,
                    match_all=(str(tag_match).lower() != "any"),
                    purpose=purpose,
                    mime_type_prefix=mime_type_prefix,
                    search=search,
                    limit=limit,
                    offset=offset,
                )

                try:
                    storage = get_storage_backend()
                except RuntimeError:
                    storage = None

                tags_by_file = await blob_store.get_tags_for_files(
                    session, [f.id for f in files]
                )

                items = []
                for f in files:
                    if storage:
                        try:
                            url = await storage.get_url(f.storage_key)
                        except Exception:
                            url = f.cached_url or ""
                    else:
                        url = f.cached_url or ""
                    item = _blob_item_dict(f, url, tags_by_file.get(f.id, []))
                    item["is_own_file"] = f.user_id == current_user_id
                    items.append(item)

                return {
                    "files": items,
                    "total_count": total,
                    "limit": max(1, min(int(limit), 200)),
                    "offset": max(0, int(offset)),
                }

    @router.get(
        "/files/{file_id}",
        summary="Get file info",
    )
    async def get_file_info(
        file_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> FileUploadResponse:
        """Get information about an uploaded file."""
        from txwtf.core.model import UserFile
        from txwtf.core import blob_store
        from sqlmodel import select

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.SocialFileReadAsUser],
            ) as session:
                stmt = select(UserFile).where(
                    UserFile.id == file_id,
                    UserFile.deleted == False,
                )
                result = await session.exec(stmt)
                user_file = result.first()

                if user_file is None:
                    raise HTTPException(404, "File not found")

                # Authorization (mirror list_user_files): the caller may see a
                # file only if they own it, it is globally shared, it is shared
                # with a group they belong to, or its owner attached it to a
                # post the caller can view. Otherwise behave as if it does not
                # exist to avoid leaking metadata/storage URLs by id (IDOR).
                current_user_id = token_payload["user_id"]
                allowed = user_file.user_id == current_user_id or bool(
                    user_file.is_global
                )
                if not allowed and user_file.shared_with_group_id is not None:
                    from txwtf.core.model import GroupAssociation

                    grp_stmt = select(GroupAssociation.group_id).where(
                        GroupAssociation.user_id == current_user_id,
                        GroupAssociation.group_id == user_file.shared_with_group_id,
                    )
                    grp_result = await session.exec(grp_stmt)
                    if grp_result.first() is not None:
                        allowed = True
                if not allowed:
                    from txwtf.core.model import Post, PostAttachment

                    # Only posts by the file's owner count: an attachment
                    # someone else made does not share the owner's file.
                    att_stmt = (
                        select(PostAttachment.post_id)
                        .join(Post, Post.id == PostAttachment.post_id)
                        .where(
                            PostAttachment.user_file_id == user_file.id,
                            Post.user_id == user_file.user_id,
                        )
                    )
                    att_result = await session.exec(att_stmt)
                    for pid in att_result.all():
                        post_obj = await social.get_post_internal(session, pid)
                        if post_obj is not None and await social._can_view_post(
                            session, post_obj, current_user_id
                        ):
                            allowed = True
                            break
                if not allowed:
                    raise HTTPException(404, "File not found")

                # Get URL from storage backend
                try:
                    storage = get_storage_backend()
                    url = await storage.get_url(user_file.storage_key)
                except Exception:
                    url = user_file.cached_url or ""

                # Organizable metadata (purpose/tags/bag) is the owner's own
                # bookkeeping — only surface it to the owner (or an admin
                # reader), never to arbitrary viewers of a shared file.
                is_owner = user_file.user_id == token_payload["user_id"]
                if is_owner:
                    tags = await blob_store.get_file_tags(session, user_file.id)
                    return _build_file_response(user_file, url, tags)

                # Non-owner: basic info only, no private metadata leakage.
                return FileUploadResponse(
                    id=user_file.id,
                    original_name=user_file.original_name,
                    mime_type=user_file.mime_type,
                    file_size=user_file.file_size,
                    url=_client_url(user_file, url),
                    content_url=_content_url_for(user_file.id),
                    owner_id=user_file.user_id,
                    is_encrypted=user_file.is_encrypted,
                    encryption_algorithm=user_file.encryption_algorithm,
                    encryption_nonce=user_file.encryption_nonce,
                    created_at=(
                        user_file.created_at.isoformat()
                        if user_file.created_at
                        else None
                    ),
                    updated_at=(
                        user_file.updated_at.isoformat()
                        if user_file.updated_at
                        else None
                    ),
                )

    @router.head("/files/{file_id}/content", include_in_schema=False)
    @router.get(
        "/files/{file_id}/content",
        summary="Download a blob's raw bytes by id",
    )
    async def get_file_content(
        file_id: int,
        request: Request,
        download: bool = False,
        exp: Optional[str] = None,
        sig: Optional[str] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearerOptional(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Response:
        """
        Return the raw bytes of a blob by id (a stable, backend-independent URL).

        Auth is OPTIONAL. With a token, access mirrors read access to the file:
        the owner always may; a non-private blob is readable if global or shared
        with the caller's group; private blobs are owner-only; an admin with
        ``SocialFileRead`` may read any. Without a token, ONLY non-private
        ``is_global`` blobs are served -- these are public site assets
        (background videos/images, branding), and a ``<video>``/``<img>``/CSS
        ``url()`` request cannot carry a Bearer token, so they must be fetchable
        anonymously to render (e.g. on the logged-out login screen). For
        encrypted blobs this returns the opaque ciphertext.

        A valid ``exp``/``sig`` pair (txwtf.core.upload_access) also grants
        access, with or without a token. The API puts one on a private file's
        URL when the storage backend's own URL would be public (an S3 or SFTP
        public prefix). Such responses get the ``/uploads`` mount's headers, so
        the bytes never render as a page on the app origin.

        The bytes stream from the storage backend, never read whole. HEAD
        answers the headers; one byte range gets 206 (an unsatisfiable one
        416); ``If-None-Match`` on the ETag (the blob's sha256) gets 304, and
        ``If-Range`` guards a range with it (txwtf.api.blob_response). The
        authorization above is checked first, for every method.

        Args:
            file_id: The blob id.
            download: If True, serve with a Content-Disposition attachment so
                browsers download rather than render inline.
            exp: Signature expiry (unix time), from a signed URL.
            sig: Signature, from a signed URL.
        """
        from txwtf.core import upload_access
        from txwtf.core.model import UserFile
        from sqlmodel import select

        async with map_txwtf_errors():
            if token_payload:
                current_user_id = token_payload["user_id"]
                session_cm = get_session(
                    engine,
                    user_id=current_user_id,
                    required_perms=[PermissionCode.SocialFileReadAsUser],
                )
            else:
                # Anonymous read-only path for public global assets. It needs
                # no permission, so it opens with no principal: anything that
                # checks one is refused.
                current_user_id = None
                session_cm = get_session(engine, user_id=None)
            async with session_cm as session:
                user_file = (
                    await session.exec(
                        select(UserFile).where(
                            UserFile.id == file_id,
                            UserFile.deleted == False,
                        )
                    )
                ).first()
                if user_file is None:
                    raise HTTPException(404, "File not found")

                signed = upload_access.signature_valid(user_file.storage_key, exp, sig)
                if signed:
                    pass  # the signature is the authorization
                elif current_user_id is None:
                    # Anonymous may read only public (non-private, global) assets.
                    if user_file.is_private or not user_file.is_global:
                        raise HTTPException(401, "Authentication required")
                elif not await _viewer_can_read_file(
                    session, user_file, current_user_id
                ):
                    raise HTTPException(403, "You don't have access to this file")

                try:
                    storage = get_storage_backend()
                except RuntimeError:
                    raise HTTPException(500, "Storage backend not initialized")

                safe_name = (user_file.original_name or "download").replace('"', "")
                disposition = "attachment" if download else "inline"
                # Public global assets (backgrounds/branding) are re-fetched on
                # every page load, so let the browser cache them; private/owned
                # blobs must always revalidate.
                if not user_file.is_private and user_file.is_global:
                    cache_control = "public, max-age=86400"
                else:
                    cache_control = "private, max-age=0, must-revalidate"
                headers = {
                    "Content-Disposition": f'{disposition}; filename="{safe_name}"',
                    "Cache-Control": cache_control,
                }
                if signed:
                    # A signed URL works as a plain link, so treat it like the
                    # /uploads mount does (SecureUploadStaticFiles).
                    headers["Content-Disposition"] = (
                        f'attachment; filename="{safe_name}"'
                    )
                    headers["X-Content-Type-Options"] = "nosniff"
                    headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
                storage_key = user_file.storage_key
                return await blob_response(
                    request,
                    lambda: storage.open_reader(storage_key),
                    media_type=user_file.mime_type or "application/octet-stream",
                    headers=headers,
                    etag=user_file.checksum_sha256 or None,
                )

    @router.put(
        "/files/{file_id}/content",
        response_model=FileUploadResponse,
        summary="Replace a blob's bytes in place (stable id/url)",
    )
    async def update_file_content(
        file_id: int,
        file: UploadFile = File(...),
        mime_type: Optional[str] = Form(default=None),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> FileUploadResponse:
        """
        Replace a blob's bytes without delete+reupload, keeping its id stable.

        The blob keeps its id (and therefore its id-addressed ``content_url``);
        writable backends also overwrite the same storage key so the public
        ``url`` stays stable too. Owner-only. Size, quota and — for shared web
        media — the MIME allow-list are re-enforced. Encrypted media objects are
        rejected here (rotate them through the encrypted media-store API).

        Args:
            file: The new bytes.
            mime_type: Optional MIME override (defaults to the uploaded part's
                content type, else the blob's current type).
        """
        from txwtf.core.model import UserFile, User
        from txwtf.core import blob_store
        from sqlmodel import select, func

        async with map_txwtf_errors():
            current_user_id = token_payload["user_id"]
            async with get_session(
                engine,
                user_id=current_user_id,
                required_perms=[PermissionCode.SocialFileUploadAsUser],
            ) as session:
                user_file = (
                    await session.exec(
                        select(UserFile).where(
                            UserFile.id == file_id,
                            UserFile.deleted == False,
                        )
                    )
                ).first()
                if user_file is None:
                    raise HTTPException(404, "File not found")
                if user_file.user_id != current_user_id:
                    raise HTTPException(403, "You can only update your own files")
                if user_file.is_encrypted:
                    raise HTTPException(
                        409,
                        "Encrypted media objects cannot be updated here; rotate "
                        "them through the encrypted media-store API",
                    )

                try:
                    storage = get_storage_backend()
                except RuntimeError:
                    raise HTTPException(500, "Storage backend not initialized")

                content = await file.read()
                new_mime = (
                    mime_type
                    or file.content_type
                    or user_file.mime_type
                    or "application/octet-stream"
                )

                # Size check.
                max_size = storage.config.max_file_size
                if len(content) > max_size:
                    raise HTTPException(
                        413, f"File too large. Max size: {max_size} bytes"
                    )

                # Quota check accounts for replacing the old bytes.
                user = (
                    await session.exec(select(User).where(User.id == current_user_id))
                ).first()
                if user:
                    storage_limit = user.storage_limit or (2 * 1024 * 1024 * 1024)
                    current_usage = int(
                        (
                            await session.exec(
                                select(
                                    func.coalesce(func.sum(UserFile.file_size), 0)
                                ).where(
                                    UserFile.user_id == current_user_id,
                                    UserFile.deleted == False,
                                )
                            )
                        ).one()
                        or 0
                    )
                    projected = current_usage - user_file.file_size + len(content)
                    if projected > storage_limit:
                        remaining = storage_limit - (
                            current_usage - user_file.file_size
                        )
                        raise HTTPException(
                            413,
                            f"Storage limit exceeded. You have {remaining:,} bytes "
                            f"remaining of {storage_limit:,} total.",
                        )

                # MIME allow-list only applies to shared web media (a private
                # own-storage blob may carry an arbitrary type).
                arbitrary_ok = user_file.is_private
                if storage.config.allowed_mime_types and not arbitrary_ok:
                    if new_mime not in storage.config.allowed_mime_types:
                        raise HTTPException(415, f"File type not allowed: {new_mime}")

                stored = await storage.update(
                    user_file.storage_key,
                    content,
                    user_file.original_name or "blob",
                    new_mime,
                    current_user_id,
                )

                user_file.storage_key = stored.storage_key
                user_file.storage_backend = stored.backend_type
                user_file.preview_storage_key = stored.preview_storage_key
                user_file.file_size = len(content)
                user_file.checksum_sha256 = stored.checksum
                user_file.mime_type = new_mime
                user_file.cached_url = stored.public_url
                user_file.updated_at = datetime.now(timezone.utc)
                session.add(user_file)
                await session.commit()
                await session.refresh(user_file)

                tags = await blob_store.get_file_tags(session, user_file.id)
                return _build_file_response(user_file, stored.public_url or "", tags)

    @router.patch(
        "/files/{file_id}/metadata",
        response_model=FileUploadResponse,
        summary="Update a blob's organizable metadata (purpose/tags/bag)",
    )
    async def update_file_metadata(
        file_id: int,
        body: BlobMetadataUpdate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> FileUploadResponse:
        """
        Update a blob's purpose, tags, open metadata bag, description or alt text.

        Owner-only. Only the fields present in the request body are changed
        (omit a field to leave it as-is). To clear a field, send it explicitly:
        ``tags: []`` clears all tags, ``metadata: {}`` clears the bag, and an
        empty string clears ``purpose``/``description``/``alt_text``. ``tags``
        and ``metadata`` are full replacements, not merges.
        """
        from txwtf.core.model import UserFile
        from txwtf.core import blob_store
        from sqlmodel import select

        async with map_txwtf_errors():
            current_user_id = token_payload["user_id"]
            provided = body.model_fields_set

            async with get_session(engine, user_id=current_user_id) as session:
                user_file = (
                    await session.exec(
                        select(UserFile).where(
                            UserFile.id == file_id,
                            UserFile.deleted == False,
                        )
                    )
                ).first()
                if user_file is None:
                    raise HTTPException(404, "File not found")
                if user_file.user_id != current_user_id:
                    raise HTTPException(
                        403, "You can only modify metadata for your own files"
                    )

                if "purpose" in provided:
                    user_file.purpose = blob_store.normalize_purpose(body.purpose)
                if "metadata" in provided:
                    user_file.blob_metadata = blob_store.serialize_metadata(
                        body.metadata
                    )
                if "description" in provided:
                    user_file.description = body.description or None
                if "alt_text" in provided:
                    user_file.alt_text = body.alt_text or None

                if provided:
                    user_file.updated_at = datetime.now(timezone.utc)

                session.add(user_file)
                await session.commit()
                await session.refresh(user_file)

                if "tags" in provided:
                    tags = await blob_store.set_file_tags(
                        session,
                        user_file_id=user_file.id,
                        owner_user_id=current_user_id,
                        tags=body.tags,
                    )
                else:
                    tags = await blob_store.get_file_tags(session, user_file.id)

                try:
                    storage = get_storage_backend()
                    url = await storage.get_url(user_file.storage_key)
                except Exception:
                    url = user_file.cached_url or ""

                return _build_file_response(user_file, url, tags)

    @router.get(
        "/files",
        summary="List user's files",
    )
    async def list_user_files(
        user_id: Optional[int] = None,
        mime_type_prefix: Optional[str] = None,
        search: Optional[str] = None,
        purpose: Optional[str] = None,
        tags: Optional[str] = None,
        tag_match: str = "all",
        include_global: bool = True,
        include_group_shared: bool = True,
        only_shared: bool = False,
        limit: int = 50,
        offset: int = 0,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """
        List files uploaded by a user, including global and group-shared files.

        If user_id is not provided, lists files for the current user.
        To view another user's files, you need SocialFileRead permission.

        Args:
            user_id: User ID to list files for (optional, defaults to current user)
            mime_type_prefix: Filter by MIME type prefix (e.g., 'image/', 'video/')
            search: Search term to filter by filename (case-insensitive)
            purpose: Filter by the exact organizational purpose category
            tags: Comma-separated tags (or a JSON array) to filter by
            tag_match: "all" (default, AND) or "any" (OR) when multiple tags
            include_global: Include globally shared files (default True)
            include_group_shared: Include files shared with user's groups (default True)
            only_shared: If True, only return shared files (not user's own files)
            limit: Maximum number of files to return
            offset: Offset for pagination

        Returns:
            Dict with files list (each including purpose/tags/metadata),
            total_count, limit, offset
        """
        from txwtf.core.model import UserFile, PostAttachment, GroupAssociation
        from txwtf.core import blob_store
        from sqlmodel import select, func, or_

        async with map_txwtf_errors():
            target_user_id = (
                user_id if user_id is not None else token_payload["user_id"]
            )
            current_user_id = token_payload["user_id"]

            # Check permissions if viewing another user's files
            if target_user_id != current_user_id:
                async with get_session(
                    engine,
                    user_id=current_user_id,
                    required_perms=[PermissionCode.SocialFileRead],
                ) as session:
                    pass  # Just checking permission

            async with get_session(
                engine,
                user_id=current_user_id,
            ) as session:
                # Get user's group IDs for group-shared file access
                user_group_ids = []
                if include_group_shared:
                    group_stmt = select(GroupAssociation.group_id).where(
                        GroupAssociation.user_id == current_user_id
                    )
                    group_result = await session.exec(group_stmt)
                    user_group_ids = list(group_result.all())

                # Build query conditions
                conditions = []

                # User's own files (unless only_shared is True)
                if not only_shared:
                    conditions.append(UserFile.user_id == target_user_id)

                # Global files
                if include_global:
                    conditions.append(UserFile.is_global == True)

                # Group-shared files
                if include_group_shared and user_group_ids:
                    conditions.append(UserFile.shared_with_group_id.in_(user_group_ids))

                # Must have at least one condition
                if not conditions:
                    return {
                        "files": [],
                        "total_count": 0,
                        "limit": limit,
                        "offset": offset,
                    }

                # Combine conditions with OR
                combined_condition = or_(*conditions)

                # Build base query
                base_where = [combined_condition, UserFile.deleted == False]

                if mime_type_prefix:
                    base_where.append(UserFile.mime_type.startswith(mime_type_prefix))

                # Search by filename (case-insensitive)
                if search:
                    search_term = f"%{search}%"
                    base_where.append(UserFile.original_name.ilike(search_term))

                # Organizable-metadata filters (durable blob backend).
                norm_purpose = blob_store.normalize_purpose(purpose)
                if norm_purpose:
                    base_where.append(UserFile.purpose == norm_purpose)

                norm_tags = blob_store.normalize_tags(tags)
                if norm_tags:
                    base_where.append(
                        UserFile.id.in_(
                            blob_store.tag_filter_subquery(
                                norm_tags,
                                match_all=(str(tag_match).lower() != "any"),
                            )
                        )
                    )

                # Count total
                count_stmt = select(func.count(UserFile.id)).where(*base_where)
                count_result = await session.exec(count_stmt)
                total_count = count_result.one()

                # Get files with pagination
                stmt = select(UserFile).where(*base_where)
                stmt = (
                    stmt.order_by(UserFile.created_at.desc())
                    .offset(offset)
                    .limit(limit)
                )
                result = await session.exec(stmt)
                files = list(result.all())

                # Get storage backend for URLs
                try:
                    storage = get_storage_backend()
                except RuntimeError:
                    storage = None

                # Batch-fetch tags for all listed files (avoids N+1). Tags are
                # the owner's organizational metadata; only surface them for the
                # caller's own files, not shared files owned by someone else.
                own_ids = [f.id for f in files if f.user_id == current_user_id]
                tags_by_file = await blob_store.get_tags_for_files(session, own_ids)

                # Build response with post info if attached
                file_list = []
                for f in files:
                    # Get URL
                    if storage:
                        try:
                            url = await storage.get_url(f.storage_key)
                        except Exception:
                            url = f.cached_url or ""
                    else:
                        url = f.cached_url or ""

                    # Check if attached to a post
                    post_stmt = select(PostAttachment.post_id).where(
                        PostAttachment.user_file_id == f.id
                    )
                    post_result = await session.exec(post_stmt)
                    post_id = post_result.first()

                    is_own_file = f.user_id == current_user_id
                    item = _blob_item_dict(f, url, tags_by_file.get(f.id, []))
                    if not is_own_file:
                        # Don't leak another owner's organizable metadata.
                        item["purpose"] = None
                        item["tags"] = []
                        item["metadata"] = {}
                    item["post_id"] = post_id  # None if unbound
                    item["is_own_file"] = is_own_file
                    file_list.append(item)

                return {
                    "files": file_list,
                    "total_count": total_count,
                    "limit": limit,
                    "offset": offset,
                }

    @router.get(
        "/media",
        summary="List public media attachments",
    )
    async def list_public_media(
        search: Optional[str] = None,
        order_by: str = "newest",
        limit: int = 50,
        offset: int = 0,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """
        List media (images and videos) attached to public posts.

        Returns a grid of public attachments. By default the most recent
        attachments are returned first; the ordering can be changed via the
        ``order_by`` parameter and results can be filtered with ``search``.

        Args:
            search: Case-insensitive term matched against the file name,
                description and alt text.
            order_by: One of 'newest' (default), 'oldest', 'name', 'popular'.
            limit: Maximum number of items to return (1-100).
            offset: Offset for pagination.

        Returns:
            Dict with media list, total_count, limit, offset.
        """
        from txwtf.core.model import (
            UserFile,
            PostAttachment,
            Post,
            PostVisibility,
            User,
        )
        from sqlmodel import select, func, or_

        async with map_txwtf_errors():
            current_user_id = token_payload["user_id"]

            # Clamp pagination to sane bounds
            limit = max(1, min(limit, 100))
            offset = max(0, offset)

            async with get_session(engine, user_id=current_user_id) as session:
                # File IDs attached to public, non-deleted posts
                public_file_ids = (
                    select(PostAttachment.user_file_id)
                    .join(Post, Post.id == PostAttachment.post_id)
                    .where(
                        Post.visibility == PostVisibility.PUBLIC,
                        Post.deleted == False,
                    )
                )

                base_where = [
                    UserFile.deleted == False,
                    UserFile.is_private == False,
                    UserFile.id.in_(public_file_ids),
                    or_(
                        UserFile.mime_type.startswith("image/"),
                        UserFile.mime_type.startswith("video/"),
                    ),
                ]

                if search:
                    term = f"%{search}%"
                    base_where.append(
                        or_(
                            UserFile.original_name.ilike(term),
                            UserFile.description.ilike(term),
                            UserFile.alt_text.ilike(term),
                        )
                    )

                # Count total
                count_stmt = select(func.count(UserFile.id)).where(*base_where)
                total_count = (await session.exec(count_stmt)).one()

                # Ordering
                if order_by == "oldest":
                    order_clause = UserFile.created_at.asc()
                elif order_by == "name":
                    order_clause = UserFile.original_name.asc()
                elif order_by == "popular":
                    order_clause = UserFile.view_count.desc()
                else:  # newest (default)
                    order_clause = UserFile.created_at.desc()

                stmt = (
                    select(UserFile)
                    .where(*base_where)
                    .order_by(order_clause, UserFile.id.desc())
                    .offset(offset)
                    .limit(limit)
                )
                files = list((await session.exec(stmt)).all())

                # Resolve owner usernames in a single query
                owner_ids = {f.user_id for f in files}
                owners = {}
                if owner_ids:
                    owner_stmt = select(User.id, User.username).where(
                        User.id.in_(owner_ids)
                    )
                    for oid, uname in (await session.exec(owner_stmt)).all():
                        owners[oid] = uname

                # Resolve a representative public post for each file
                file_ids = [f.id for f in files]
                post_for_file = {}
                if file_ids:
                    pa_stmt = (
                        select(PostAttachment.user_file_id, PostAttachment.post_id)
                        .join(Post, Post.id == PostAttachment.post_id)
                        .where(
                            PostAttachment.user_file_id.in_(file_ids),
                            Post.visibility == PostVisibility.PUBLIC,
                            Post.deleted == False,
                        )
                        .order_by(PostAttachment.post_id.desc())
                    )
                    for ufid, pid in (await session.exec(pa_stmt)).all():
                        if ufid not in post_for_file:
                            post_for_file[ufid] = pid

                # Storage backend for URL resolution
                try:
                    storage = get_storage_backend()
                except RuntimeError:
                    storage = None

                media_list = []
                for f in files:
                    if storage:
                        try:
                            url = await storage.get_url(f.storage_key)
                        except Exception:
                            url = f.cached_url or ""
                    else:
                        url = f.cached_url or ""

                    media_list.append(
                        {
                            "id": f.id,
                            "original_name": f.original_name,
                            "mime_type": f.mime_type,
                            "file_size": f.file_size,
                            "url": url,
                            "created_at": (
                                f.created_at.isoformat() if f.created_at else None
                            ),
                            "description": f.description,
                            "alt_text": f.alt_text,
                            "view_count": f.view_count,
                            "post_id": post_for_file.get(f.id),
                            "owner_id": f.user_id,
                            "owner_username": owners.get(f.user_id),
                        }
                    )

                return {
                    "media": media_list,
                    "total_count": total_count,
                    "limit": limit,
                    "offset": offset,
                }

    @router.delete(
        "/files/{file_id}",
        summary="Delete a file",
    )
    async def delete_file(
        file_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, str]:
        """
        Delete an uploaded file.

        Users can only delete their own files unless they have admin permissions.
        """
        from txwtf.core.model import UserFile
        from sqlmodel import select

        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
            ) as session:
                stmt = select(UserFile).where(
                    UserFile.id == file_id,
                    UserFile.deleted == False,
                )
                result = await session.exec(stmt)
                user_file = result.first()

                if user_file is None:
                    raise HTTPException(404, "File not found")

                # Check ownership or admin permission
                if user_file.user_id != token_payload["user_id"]:
                    # Check if user has admin permission to delete other users' files
                    from txwtf.core import user_has_permission

                    has_perm = await user_has_permission(
                        session,
                        token_payload["user_id"],
                        PermissionCode.SocialFileDelete,
                    )
                    if not has_perm:
                        raise HTTPException(403, "You can only delete your own files")

                # Soft delete
                user_file.deleted = True
                session.add(user_file)
                await session.commit()

                return {"message": "File deleted"}

    @router.patch(
        "/files/{file_id}/sharing",
        summary="Update file sharing settings",
    )
    async def update_file_sharing(
        file_id: int,
        is_global: Optional[bool] = None,
        shared_with_group_id: Optional[int] = None,
        remove_group_sharing: bool = False,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """
        Update sharing settings for a file.

        Args:
            file_id: The file ID to update
            is_global: Set to True to make file globally available (requires SocialFileSetGlobal permission)
            shared_with_group_id: Group ID to share with (requires group admin or SocialFileSetGroupSharing)
            remove_group_sharing: Set to True to remove group sharing

        Returns:
            Updated file info
        """
        from txwtf.core.model import UserFile
        from sqlmodel import select

        async with map_txwtf_errors():
            current_user_id = token_payload["user_id"]

            async with get_session(
                engine,
                user_id=current_user_id,
            ) as session:
                stmt = select(UserFile).where(
                    UserFile.id == file_id,
                    UserFile.deleted == False,
                )
                result = await session.exec(stmt)
                user_file = result.first()

                if user_file is None:
                    raise HTTPException(404, "File not found")

                # Check ownership - only owner can change sharing settings
                if user_file.user_id != current_user_id:
                    raise HTTPException(
                        403, "You can only modify sharing settings for your own files"
                    )

                # Handle global flag
                if is_global is not None:
                    from txwtf.core import user_has_permission

                    has_global_perm = await user_has_permission(
                        session, current_user_id, PermissionCode.SocialFileSetGlobal
                    )
                    if is_global:
                        # Check permission to make global
                        if not has_global_perm:
                            raise HTTPException(
                                403,
                                "You don't have permission to make files globally available",
                            )
                        user_file.is_global = True
                    else:
                        # Removing global status - still need permission
                        if not has_global_perm:
                            raise HTTPException(
                                403,
                                "You don't have permission to modify global file settings",
                            )
                        user_file.is_global = False

                # Handle group sharing
                if remove_group_sharing:
                    user_file.shared_with_group_id = None
                elif shared_with_group_id is not None:
                    # Check if user is admin of the group
                    from txwtf.core import is_user_group_admin, user_has_permission

                    is_group_admin = await is_user_group_admin(
                        engine, current_user_id, shared_with_group_id
                    )
                    has_group_perm = await user_has_permission(
                        session,
                        current_user_id,
                        PermissionCode.SocialFileSetGroupSharing,
                    )

                    if not is_group_admin and not has_group_perm:
                        raise HTTPException(
                            403, "You must be a group admin to share files with a group"
                        )

                    user_file.shared_with_group_id = shared_with_group_id

                session.add(user_file)
                await session.commit()
                await session.refresh(user_file)

                return {
                    "id": user_file.id,
                    "is_global": user_file.is_global,
                    "shared_with_group_id": user_file.shared_with_group_id,
                    "message": "Sharing settings updated",
                }

    # ==========================================================================
    # Permalink / OEmbed Support
    # ==========================================================================

    @router.get(
        "/p/{post_id}",
        summary="Get post permalink page",
        response_class=HTMLResponse,
        include_in_schema=False,  # Don't show in API docs
    )
    async def get_post_permalink(
        request: Request,
        post_id: int,
    ):
        """
        Get a shareable permalink page for a post.

        Returns an HTML page with proper Open Graph and Twitter Card meta tags
        for rich link previews when shared on social media.

        Public posts are accessible without authentication.
        """
        from txwtf.core.model import Post, User, UserFile, PostAttachment
        from sqlmodel import select
        from fastapi.responses import HTMLResponse
        import html

        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                # Get site settings
                site_title = await get_site_title(session)
                site_description_text = await get_site_description(session)

                # Get the post
                stmt = select(Post).where(
                    Post.id == post_id,
                    Post.deleted == False,
                )
                result = await session.exec(stmt)
                post = result.first()

                if post is None:
                    raise HTTPException(404, "Post not found")

                # Check if post is public or unlisted (accessible without login)
                if post.visibility not in ["public", "unlisted"]:
                    raise HTTPException(403, "This post is not publicly accessible")

                # Get author info
                author_stmt = select(User).where(User.id == post.user_id)
                author_result = await session.exec(author_stmt)
                author = author_result.first()

                author_name = author.name or author.username if author else "Unknown"
                author_username = author.username if author else "unknown"

                # Resolve avatar URL properly (handles avatar_file_id)
                author_avatar = None
                if author:
                    from txwtf.core import resolve_user_avatar_url

                    author_avatar = await resolve_user_avatar_url(session, author)

                # A paid post is shown as anonymous viewers see it: the
                # placeholder, with no media and no link previews.
                content, content_html, _, is_locked = await _lock_view(
                    session, post, None
                )

                # Get first image/video attachment for featured image
                featured_image = None
                featured_video = None

                attachments = (
                    []
                    if is_locked
                    else await social.get_post_attachments(session, post_id)
                )
                for att in attachments:
                    mime_type = att.get("mime_type", "")
                    if mime_type.startswith("image/") and not featured_image:
                        featured_image = att.get("url")
                    elif mime_type.startswith("video/") and not featured_video:
                        featured_video = att.get("url")

                # Get link previews for URLs in the post
                link_previews = (
                    [] if is_locked else await build_link_previews(session, post_id)
                )

                # Build the permalink URL
                base_url = str(request.base_url).rstrip("/")
                permalink = f"{base_url}/social/p/{post_id}"
                app_url = f"{base_url}/app/post/{post_id}"

                # Escape site info for HTML
                safe_site_title = html.escape(site_title)
                safe_site_description = html.escape(site_description_text)

                # Prepare content for meta tags (truncate if needed).
                # Strip any HTML markup so Slack/Twitter don't render literal
                # tags or escaped entities in the preview description (#369).
                import re as _re

                content_text = content or ""
                if not content_text and content_html:
                    content_text = content_html
                content_text = _re.sub(r"<[^>]+>", " ", content_text)
                content_text = _re.sub(r"\s+", " ", content_text).strip()
                if len(content_text) > 200:
                    meta_description = content_text[:197] + "..."
                else:
                    meta_description = content_text

                # Escape HTML in content
                import html

                safe_description = html.escape(meta_description)
                safe_content = html.escape(content or "")
                safe_author_name = html.escape(author_name)

                # Escape every user-derived URL before it is interpolated into
                # the HTML below. Attachment/avatar URLs derive from
                # user-controlled upload filenames, and base_url derives from
                # the request Host header, so all are untrusted (stored/reflected
                # XSS defense). ``quote=True`` also escapes the quote chars that
                # would otherwise break out of an HTML attribute.
                safe_permalink = html.escape(permalink)
                safe_base_url = html.escape(base_url)
                safe_app_url = html.escape(app_url)
                # For the JS string context below, HTML-escaping is wrong (the
                # browser does not HTML-decode inside <script>); json.dumps
                # produces a correctly-escaped JS string literal instead.
                # json.dumps does NOT escape ``<`` or ``/``, so a forged Host
                # header containing ``</script>`` would close the inline <script>
                # and inject markup (reflected XSS). Neutralize those sequences.
                app_url_js = (
                    json.dumps(app_url)
                    .replace("<", "\\u003c")
                    .replace(">", "\\u003e")
                    .replace("/", "\\u002f")
                )
                safe_author_avatar = html.escape(
                    author_avatar or "/static/img/atxcf_logo_small.jpg"
                )
                safe_featured_image = (
                    html.escape(featured_image) if featured_image else None
                )
                safe_featured_video = (
                    html.escape(featured_video) if featured_video else None
                )

                # Determine card type
                if featured_video:
                    twitter_card = "player"
                elif featured_image:
                    twitter_card = "summary_large_image"
                else:
                    twitter_card = "summary"

                # Build HTML page
                html_content = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{safe_author_name} on {safe_site_title}</title>
    
    <!-- ES Module Shims for import maps in older browsers -->
    <script async src="https://unpkg.com/es-module-shims@1.6.3/dist/es-module-shims.js"></script>
    
    <!-- Three.js import map for WebGL backgrounds -->
    <script type="importmap">
    {{
        "imports": {{
            "three": "https://unpkg.com/three@0.151.3/build/three.module.js",
            "three/addons/": "https://unpkg.com/three@0.151.3/examples/jsm/"
        }}
    }}
    </script>
    
    <!-- Basic Meta -->
    <meta name="description" content="{safe_description}">
    <meta name="author" content="{safe_author_name}">
    
    <!-- Open Graph / Facebook -->
    <meta property="og:type" content="article">
    <meta property="og:url" content="{safe_permalink}">
    <meta property="og:title" content="{safe_author_name} on {safe_site_title}">
    <meta property="og:description" content="{safe_description}">
    <meta property="og:site_name" content="{safe_site_title}">
    {"<meta property='og:image' content='" + safe_featured_image + "'>" if safe_featured_image else ""}
    {"<meta property='og:video' content='" + safe_featured_video + "'>" if safe_featured_video else ""}

    <!-- Twitter Card -->
    <meta name="twitter:card" content="{twitter_card}">
    <meta name="twitter:title" content="{safe_author_name} on {safe_site_title}">
    <meta name="twitter:description" content="{safe_description}">
    {"<meta name='twitter:image' content='" + safe_featured_image + "'>" if safe_featured_image else ""}

    <!-- oEmbed Discovery -->
    <link rel="alternate" type="application/json+oembed" href="{safe_base_url}/social/oembed?url={safe_permalink}&format=json">
    
    <link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/bulma@1.0.0/css/bulma.min.css">
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
    <style>
        :root {{
            --primary: #00d1b2;
            --primary-dark: #00947e;
            --secondary: #3273dc;
            --bg-primary: #1a1a2e;
            --bg-secondary: #16213e;
            --surface: #2d2d44;
            --surface-light: #3d3d5c;
            --text-primary: #f0f0f5;
            --text-secondary: #c8c8d8;
            --text-muted: #9090a0;
        }}
        * {{
            box-sizing: border-box;
        }}
        html, body {{
            margin: 0;
            padding: 0;
            min-height: 100vh;
            background-color: var(--bg-primary);
            color: var(--text-primary);
        }}
        #background-container {{
            position: fixed;
            top: 0;
            left: 0;
            width: 100%;
            height: 100%;
            z-index: -1;
            overflow: hidden;
        }}
        #background-container canvas {{
            width: 100%;
            height: 100%;
        }}
        .content-wrapper {{
            position: relative;
            z-index: 1;
            min-height: 100vh;
            padding: 1rem;
        }}
        .post-card {{
            background-color: rgba(22, 33, 62, 0.95);
            backdrop-filter: blur(10px);
            border-radius: 12px;
            padding: 1.5rem;
            max-width: 600px;
            margin: 2rem auto;
            box-shadow: 0 4px 20px rgba(0, 0, 0, 0.3);
        }}
        .post-header {{
            display: flex;
            align-items: center;
            gap: 1rem;
            margin-bottom: 1rem;
        }}
        .post-avatar {{
            width: 48px;
            height: 48px;
            border-radius: 50%;
            object-fit: cover;
            border: 2px solid var(--primary);
        }}
        .post-author-name {{
            font-weight: bold;
            color: var(--text-primary);
        }}
        .post-author-username {{
            color: var(--text-muted);
        }}
        .post-content {{
            font-size: 1.1rem;
            line-height: 1.6;
            margin-bottom: 1rem;
            white-space: pre-wrap;
            color: var(--text-primary);
        }}
        .post-media {{
            margin: 1rem 0;
        }}
        .post-media img, .post-media video {{
            max-width: 100%;
            border-radius: 8px;
        }}
        .post-footer {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-top: 1rem;
            padding-top: 1rem;
            border-top: 1px solid var(--surface);
        }}
        .post-time {{
            color: var(--text-muted);
            font-size: 0.9rem;
        }}
        .open-in-app {{
            background-color: var(--primary);
            color: var(--bg-primary);
            padding: 0.5rem 1rem;
            border-radius: 6px;
            text-decoration: none;
            font-weight: bold;
            transition: background-color 0.2s;
        }}
        .open-in-app:hover {{
            background-color: var(--primary-dark);
            color: var(--bg-primary);
        }}
        .site-header {{
            text-align: center;
            padding: 2rem;
        }}
        .site-header h1 {{
            color: var(--primary);
            font-size: 2rem;
            margin: 0;
        }}
        .site-header h1 a {{
            color: inherit;
            text-decoration: none;
        }}
        .site-header h1 a:hover {{
            text-decoration: underline;
        }}
        /* Link Preview Cards */
        .post-link-previews {{
            margin: 1rem 0;
            display: flex;
            flex-direction: column;
            gap: 0.75rem;
        }}
        .link-preview-card {{
            display: flex;
            border: 1px solid var(--surface-light);
            border-radius: 12px;
            overflow: hidden;
            background-color: var(--surface);
            text-decoration: none;
            color: inherit;
            transition: background-color 0.2s ease, border-color 0.2s ease;
        }}
        .link-preview-card:hover {{
            background-color: var(--surface-light);
            border-color: var(--primary);
        }}
        .link-preview-image {{
            flex-shrink: 0;
            width: 120px;
            min-height: 80px;
            overflow: hidden;
            background-color: var(--surface);
        }}
        .link-preview-image img {{
            width: 100%;
            height: 100%;
            object-fit: cover;
        }}
        .link-preview-content {{
            flex: 1;
            padding: 0.75rem;
            min-width: 0;
            display: flex;
            flex-direction: column;
            justify-content: center;
        }}
        .link-preview-site {{
            font-size: 0.75rem;
            color: var(--text-muted);
            text-transform: lowercase;
            margin-bottom: 0.25rem;
        }}
        .link-preview-title {{
            font-size: 0.9rem;
            font-weight: 600;
            color: var(--text-primary);
            line-height: 1.3;
            margin-bottom: 0.25rem;
            display: -webkit-box;
            -webkit-line-clamp: 2;
            -webkit-box-orient: vertical;
            overflow: hidden;
            text-overflow: ellipsis;
        }}
        .link-preview-description {{
            font-size: 0.8rem;
            color: var(--text-muted);
            line-height: 1.4;
            display: -webkit-box;
            -webkit-line-clamp: 2;
            -webkit-box-orient: vertical;
            overflow: hidden;
            text-overflow: ellipsis;
        }}
        @media screen and (max-width: 480px) {{
            .link-preview-card {{
                flex-direction: column;
            }}
            .link-preview-image {{
                width: 100%;
                height: 150px;
            }}
        }}
    </style>
</head>
<body>
    <div id="background-container"></div>
    
    <div class="content-wrapper">
        <header class="site-header">
            <h1><a href="{safe_base_url}/app">{safe_site_title}</a></h1>
            <p class="site-tagline">{safe_site_description}</p>
        </header>
        
        <main>
        <article class="post-card">
            <header class="post-header">
                <img class="post-avatar" src="{safe_author_avatar}" alt="{safe_author_name}">
                <div>
                    <div class="post-author-name">{safe_author_name}</div>
                    <div class="post-author-username">@{html.escape(author_username)}</div>
                </div>
            </header>
            
            <div class="post-content">{content_html or safe_content}</div>
            """

                # Add media
                if featured_image:
                    html_content += f"""
            <div class="post-media">
                <img src="{safe_featured_image}" alt="Post attachment">
            </div>
            """
                elif featured_video:
                    html_content += f"""
            <div class="post-media">
                <video controls>
                    <source src="{safe_featured_video}" type="video/mp4">
                </video>
            </div>
            """

                # Add link previews
                if link_previews:
                    html_content += """
            <div class="post-link-previews">
            """
                    for preview in link_previews:
                        p_title = html.escape(
                            preview.get("og_title")
                            or preview.get("title")
                            or preview.get("domain")
                            or ""
                        )
                        p_desc = (
                            preview.get("og_description")
                            or preview.get("description")
                            or ""
                        )
                        if len(p_desc) > 150:
                            p_desc = p_desc[:147] + "..."
                        p_desc = html.escape(p_desc)
                        p_image = (
                            preview.get("og_image")
                            or preview.get("og_image_url")
                            or preview.get("image_url")
                            or ""
                        )
                        p_site = html.escape(
                            preview.get("og_site_name")
                            or preview.get("site_name")
                            or preview.get("domain")
                            or ""
                        )
                        p_url = html.escape(
                            preview.get("short_url")
                            or preview.get("original_url")
                            or preview.get("url")
                            or "#"
                        )

                        html_content += f"""
                <a href="{p_url}" target="_blank" rel="noopener noreferrer" class="link-preview-card">
                """
                        if p_image:
                            html_content += f"""
                    <div class="link-preview-image">
                        <img src="{html.escape(p_image)}" alt="{p_title}" onerror="this.parentElement.style.display='none';">
                    </div>
                """
                        html_content += f"""
                    <div class="link-preview-content">
                        <div class="link-preview-site">{p_site}</div>
                        <div class="link-preview-title">{p_title}</div>
                """
                        if p_desc:
                            html_content += f"""
                        <div class="link-preview-description">{p_desc}</div>
                """
                        html_content += """
                    </div>
                </a>
                """
                    html_content += """
            </div>
            """

                # Add footer
                created_str = (
                    post.created_at.strftime("%b %d, %Y at %I:%M %p")
                    if post.created_at
                    else ""
                )
                html_content += f"""
            <footer class="post-footer">
                <span class="post-time">{created_str}</span>
                <a href="{safe_app_url}" class="open-in-app">
                    <i class="fas fa-external-link-alt"></i> Open in App
                </a>
            </footer>
        </article>
        </main>
    </div>
    
    <script type="module">
        // Initialize WebGL background if supported
        async function initBackground() {{
            const container = document.getElementById('background-container');
            
            try {{
                // Check WebGL support
                const canvas = document.createElement('canvas');
                const gl = canvas.getContext('webgl') || canvas.getContext('experimental-webgl');
                
                if (gl) {{
                    // WebGL supported, load earth background
                    const {{ default: EarthBackground }} = await import('/static/js/backgrounds/earth.js');
                    const earth = new EarthBackground(container);
                    await earth.init();
                }}
            }} catch (e) {{
                console.log('WebGL background not available:', e);
                // Fall back to gradient background
                container.style.background = 'linear-gradient(135deg, #1a1a2e 0%, #16213e 50%, #0f3460 100%)';
            }}
        }}
        
        // If JavaScript is enabled and user is logged in, redirect to app
        if (localStorage.getItem('token')) {{
            window.location.href = {app_url_js};
        }} else {{
            initBackground();
        }}
    </script>
</body>
</html>"""

                return HTMLResponse(content=html_content)

    @router.get(
        "/p/{post_id}/embed",
        summary="Get embeddable post widget",
        response_class=HTMLResponse,
        include_in_schema=False,
    )
    async def get_post_embed(
        request: Request,
        post_id: int,
    ):
        """
        Get an embeddable widget for a post.

        Returns a lightweight HTML page suitable for embedding in an iframe.
        Includes post content, media, and a button to open in the app.
        Videos show a play button overlay and only show controls on click.
        """
        from txwtf.core.model import Post, User
        from sqlmodel import select
        from fastapi.responses import HTMLResponse
        import html
        from txwtf.core import get_site_title

        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                # Fetch site settings
                site_title = await get_site_title(session)
                safe_site_title = html.escape(site_title)

                # Get the post
                stmt = select(Post).where(
                    Post.id == post_id,
                    Post.deleted == False,
                )
                result = await session.exec(stmt)
                post = result.first()

                if post is None:
                    raise HTTPException(404, "Post not found")

                if post.visibility not in ["public", "unlisted"]:
                    raise HTTPException(403, "This post is not publicly accessible")

                # Get author info
                author_stmt = select(User).where(User.id == post.user_id)
                author_result = await session.exec(author_stmt)
                author = author_result.first()

                author_name = author.name or author.username if author else "Unknown"
                author_username = author.username if author else "unknown"

                # Resolve avatar
                author_avatar = None
                if author:
                    from txwtf.core import resolve_user_avatar_url

                    author_avatar = await resolve_user_avatar_url(session, author)

                # A paid post is shown as anonymous viewers see it: the
                # placeholder, with no media and no link previews.
                content, content_html, _, is_locked = await _lock_view(
                    session, post, None
                )

                # Get attachments
                attachments = (
                    []
                    if is_locked
                    else await social.get_post_attachments(session, post_id)
                )

                # Get link previews
                link_previews = (
                    [] if is_locked else await build_link_previews(session, post_id)
                )

                # Build URLs
                base_url = str(request.base_url).rstrip("/")
                app_url = f"{base_url}/app/post/{post_id}"

                safe_author_name = html.escape(author_name)
                # Escape user-derived URLs before interpolating into HTML below
                # (avatar derives from an upload filename; app_url from the Host
                # header) — XSS defense.
                safe_app_url = html.escape(app_url)
                safe_author_avatar = html.escape(
                    author_avatar or "/static/img/atxcf_logo_small.jpg"
                )

                # Build the embed HTML
                embed_html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{safe_author_name} on {safe_site_title}</title>
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
    <style>
        :root {{
            --primary: #00d1b2;
            --primary-dark: #00947e;
            --bg-primary: #1a1a2e;
            --bg-secondary: #16213e;
            --surface: #2d2d44;
            --surface-light: #3d3d5c;
            --text-primary: #f0f0f5;
            --text-secondary: #c8c8d8;
            --text-muted: #9090a0;
        }}
        * {{
            box-sizing: border-box;
            margin: 0;
            padding: 0;
        }}
        html, body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Oxygen, Ubuntu, sans-serif;
            background-color: var(--bg-primary);
            color: var(--text-primary);
            min-height: 100%;
        }}
        .embed-container {{
            padding: 1rem;
            max-width: 100%;
        }}
        .post-header {{
            display: flex;
            align-items: center;
            gap: 0.75rem;
            margin-bottom: 0.75rem;
        }}
        .post-avatar {{
            width: 40px;
            height: 40px;
            border-radius: 50%;
            object-fit: cover;
            border: 2px solid var(--primary);
        }}
        .post-author-name {{
            font-weight: bold;
            font-size: 0.95rem;
            color: var(--text-primary);
        }}
        .post-author-username {{
            font-size: 0.85rem;
            color: var(--text-muted);
        }}
        .post-content {{
            font-size: 0.95rem;
            line-height: 1.5;
            margin-bottom: 0.75rem;
            white-space: pre-wrap;
            word-wrap: break-word;
        }}
        .post-content a {{
            color: var(--primary);
            text-decoration: none;
        }}
        .post-content a:hover {{
            text-decoration: underline;
        }}
        .post-media {{
            margin: 0.75rem 0;
            border-radius: 8px;
            overflow: hidden;
        }}
        .post-media img {{
            max-width: 100%;
            display: block;
            border-radius: 8px;
        }}
        .video-container {{
            position: relative;
            cursor: pointer;
            border-radius: 8px;
            overflow: hidden;
        }}
        .video-container video {{
            max-width: 100%;
            display: block;
        }}
        .play-overlay {{
            position: absolute;
            top: 50%;
            left: 50%;
            transform: translate(-50%, -50%);
            width: 60px;
            height: 60px;
            background: rgba(0, 0, 0, 0.7);
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            pointer-events: none;
            transition: opacity 0.2s, transform 0.2s;
        }}
        .play-overlay i {{
            color: white;
            font-size: 24px;
            margin-left: 4px;
        }}
        .video-container:hover .play-overlay {{
            transform: translate(-50%, -50%) scale(1.1);
            background: rgba(0, 209, 178, 0.9);
        }}
        .video-container.playing .play-overlay {{
            opacity: 0;
        }}
        /* Link Preview Cards */
        .post-link-previews {{
            margin: 0.75rem 0;
            display: flex;
            flex-direction: column;
            gap: 0.5rem;
        }}
        .link-preview-card {{
            display: flex;
            border: 1px solid var(--surface-light);
            border-radius: 8px;
            overflow: hidden;
            background-color: var(--surface);
            text-decoration: none;
            color: inherit;
            transition: background-color 0.2s;
        }}
        .link-preview-card:hover {{
            background-color: var(--surface-light);
        }}
        .link-preview-image {{
            flex-shrink: 0;
            width: 100px;
            min-height: 70px;
            overflow: hidden;
            background-color: var(--surface);
        }}
        .link-preview-image img {{
            width: 100%;
            height: 100%;
            object-fit: cover;
        }}
        .link-preview-content {{
            flex: 1;
            padding: 0.5rem;
            min-width: 0;
            display: flex;
            flex-direction: column;
            justify-content: center;
        }}
        .link-preview-site {{
            font-size: 0.7rem;
            color: var(--text-muted);
            text-transform: lowercase;
        }}
        .link-preview-title {{
            font-size: 0.8rem;
            font-weight: 600;
            color: var(--text-primary);
            line-height: 1.2;
            display: -webkit-box;
            -webkit-line-clamp: 2;
            -webkit-box-orient: vertical;
            overflow: hidden;
        }}
        .post-footer {{
            display: flex;
            justify-content: flex-end;
            margin-top: 0.75rem;
            padding-top: 0.75rem;
            border-top: 1px solid var(--surface);
        }}
        .open-in-app {{
            background-color: var(--primary);
            color: var(--bg-primary);
            padding: 0.4rem 0.8rem;
            border-radius: 6px;
            text-decoration: none;
            font-weight: bold;
            font-size: 0.85rem;
            transition: background-color 0.2s;
            display: inline-flex;
            align-items: center;
            gap: 0.4rem;
        }}
        .open-in-app:hover {{
            background-color: var(--primary-dark);
        }}
    </style>
</head>
<body>
    <div class="embed-container">
        <header class="post-header">
            <img class="post-avatar" src="{safe_author_avatar}" alt="{safe_author_name}">
            <div>
                <div class="post-author-name">{safe_author_name}</div>
                <div class="post-author-username">@{html.escape(author_username)}</div>
            </div>
        </header>
        
        <div class="post-content">{content_html or html.escape(content or "")}</div>
"""

                # Add media attachments
                for att in attachments:
                    mime_type = att.get("mime_type", "")
                    url = att.get("url", "")

                    if mime_type.startswith("image/"):
                        embed_html += f"""
        <div class="post-media">
            <img src="{html.escape(url)}" alt="Post image">
        </div>
"""
                    elif mime_type.startswith("video/"):
                        embed_html += f"""
        <div class="post-media">
            <div class="video-container" onclick="toggleVideo(this)">
                <video src="{html.escape(url)}" preload="metadata"></video>
                <div class="play-overlay">
                    <i class="fas fa-play"></i>
                </div>
            </div>
        </div>
"""

                # Add link previews
                if link_previews:
                    embed_html += """
        <div class="post-link-previews">
"""
                    for preview in link_previews:
                        p_title = html.escape(
                            preview.get("og_title")
                            or preview.get("title")
                            or preview.get("domain")
                            or ""
                        )
                        p_image = (
                            preview.get("og_image")
                            or preview.get("og_image_url")
                            or preview.get("image_url")
                            or ""
                        )
                        p_site = html.escape(
                            preview.get("og_site_name")
                            or preview.get("site_name")
                            or preview.get("domain")
                            or ""
                        )
                        p_url = html.escape(
                            preview.get("short_url")
                            or preview.get("original_url")
                            or preview.get("url")
                            or "#"
                        )

                        embed_html += f"""
            <a href="{p_url}" target="_blank" rel="noopener noreferrer" class="link-preview-card">
"""
                        if p_image:
                            embed_html += f"""
                <div class="link-preview-image">
                    <img src="{html.escape(p_image)}" alt="{p_title}" onerror="this.parentElement.style.display='none';">
                </div>
"""
                        embed_html += f"""
                <div class="link-preview-content">
                    <div class="link-preview-site">{p_site}</div>
                    <div class="link-preview-title">{p_title}</div>
                </div>
            </a>
"""
                    embed_html += """
        </div>
"""

                # Add footer with Open in App button
                embed_html += f"""
        <footer class="post-footer">
            <a href="{safe_app_url}" target="_blank" class="open-in-app">
                <i class="fas fa-external-link-alt"></i> Open in {safe_site_title}
            </a>
        </footer>
    </div>
    
    <script>
        function toggleVideo(container) {{
            const video = container.querySelector('video');
            if (video.paused) {{
                video.setAttribute('controls', 'controls');
                video.play();
                container.classList.add('playing');
            }} else {{
                video.pause();
                container.classList.remove('playing');
            }}
        }}
        
        // Remove controls when video ends
        document.querySelectorAll('video').forEach(video => {{
            video.addEventListener('ended', () => {{
                video.removeAttribute('controls');
                video.parentElement.classList.remove('playing');
            }});
            video.addEventListener('pause', () => {{
                if (video.currentTime === video.duration || video.currentTime === 0) {{
                    video.removeAttribute('controls');
                    video.parentElement.classList.remove('playing');
                }}
            }});
        }});
    </script>
</body>
</html>"""

                return HTMLResponse(content=embed_html)

    @router.get(
        "/oembed",
        summary="oEmbed endpoint for post embeds",
    )
    async def get_oembed(
        url: str = Query(..., description="URL of the post to embed"),
        format: str = Query(default="json", description="Response format (json only)"),
        maxwidth: Optional[int] = Query(default=None, description="Maximum width"),
        maxheight: Optional[int] = Query(default=None, description="Maximum height"),
    ):
        """
        oEmbed endpoint for embedding posts on other sites.

        Follows the oEmbed specification: https://oembed.com/
        """
        import re
        import html
        from urllib.parse import urlparse
        from txwtf.core.model import Post, User
        from txwtf.core import get_site_title
        from sqlmodel import select

        # Validate that ``url`` is a well-formed internal post permalink instead
        # of reflecting the attacker-controlled value verbatim into the returned
        # iframe/html (reflected XSS). Require http(s), a hostname-only netloc,
        # and a path that is exactly /social/p/{id}; reject anything else.
        parsed = urlparse(url)
        netloc_ok = bool(re.match(r"^[A-Za-z0-9.\-:]+$", parsed.netloc or ""))
        path_match = re.match(r"^/social/p/(\d+)/?$", parsed.path or "")
        if parsed.scheme not in ("http", "https") or not netloc_ok or not path_match:
            raise HTTPException(400, "Invalid post URL")

        post_id = int(path_match.group(1))
        # Canonical permalink rebuilt from validated components — never the raw
        # user input. Still HTML-escaped at the point of embedding below.
        canonical_permalink = f"{parsed.scheme}://{parsed.netloc}/social/p/{post_id}"

        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                # Fetch site settings
                site_title = await get_site_title(session)

                stmt = select(Post).where(
                    Post.id == post_id,
                    Post.deleted == False,
                )
                result = await session.exec(stmt)
                post = result.first()

                if post is None:
                    raise HTTPException(404, "Post not found")

                if post.visibility not in ["public", "unlisted"]:
                    raise HTTPException(403, "This post is not publicly accessible")

                # Get author
                author_stmt = select(User).where(User.id == post.user_id)
                author_result = await session.exec(author_stmt)
                author = author_result.first()
                author_name = author.name or author.username if author else "Unknown"

                # Build oEmbed response
                width = min(maxwidth or 600, 600)
                height = min(maxheight or 400, 400)

                # Get featured image (none while a paid post is locked)
                _, _, _, is_locked = await _lock_view(session, post, None)
                attachments = (
                    []
                    if is_locked
                    else await social.get_post_attachments(session, post_id)
                )
                thumbnail = None
                for att in attachments:
                    if att.get("mime_type", "").startswith("image/"):
                        thumbnail = att.get("url")
                        break

                response = {
                    "version": "1.0",
                    "type": "rich",
                    "provider_name": site_title,
                    "provider_url": "https://tx.wtf",
                    "author_name": author_name,
                    "author_url": canonical_permalink.rsplit("/p/", 1)[0]
                    + f"/user/{post.user_id}",
                    "title": f"{author_name} on {site_title}",
                    "html": (
                        f'<iframe src="{html.escape(canonical_permalink + "/embed")}" '
                        f'width="{width}" height="{height}" '
                        f'frameborder="0"></iframe>'
                    ),
                    "width": width,
                    "height": height,
                }

                if thumbnail:
                    response["thumbnail_url"] = thumbnail
                    response["thumbnail_width"] = width
                    response["thumbnail_height"] = int(width * 0.75)

                return response

    # =============================================================================
    # Link Shortening / Tracking Endpoints
    # =============================================================================

    @router.get(
        "/links",
        response_model=Dict[str, Any],
        summary="Get user's shortened links",
    )
    async def get_user_links(
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ],
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
        search: Optional[str] = Query(
            default=None, description="Search links by URL, title, or description"
        ),
    ) -> Dict[str, Any]:
        """Get all shortened links created by the current user."""
        from txwtf.core import links as link_service

        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user_id = token_payload["user_id"]
                urls, total = await link_service.get_user_links(
                    session, user_id, limit, offset, search=search
                )

                return {
                    "links": [
                        {
                            "id": url.id,
                            "short_code": url.short_code,
                            "short_url": f"/l/{url.short_code}",
                            "original_url": url.original_url,
                            "domain": url.domain,
                            "og_title": url.og_title,
                            "og_description": url.og_description,
                            "og_image_url": url.og_image_url,
                            "og_site_name": url.og_site_name,
                            "click_count": url.click_count,
                            "created_at": (
                                url.created_at.isoformat() if url.created_at else None
                            ),
                            "last_clicked_at": (
                                url.last_clicked_at.isoformat()
                                if url.last_clicked_at
                                else None
                            ),
                        }
                        for url in urls
                    ],
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                }

    @router.get(
        "/links/preview",
        response_model=Dict[str, Any],
        summary="Get link preview without creating",
    )
    async def preview_link(
        url: str,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ],
    ) -> Dict[str, Any]:
        """Fetch OpenGraph metadata for a URL without creating a shortened link."""
        from bs4 import BeautifulSoup

        from txwtf.core import net_guard

        max_bytes = 2 * 1024 * 1024  # 2 MiB cap on the fetched document

        async with map_txwtf_errors():
            # SSRF guard: reject before making any request unless ``url`` is an
            # http(s) URL whose host resolves only to public addresses (blocks
            # internal / cloud-metadata endpoints). The raised SocialError is
            # mapped to a 400 by map_txwtf_errors.
            social.assert_safe_public_url(url)
            try:
                # Follow a BOUNDED number of redirects, re-validating EACH hop's
                # destination with the SSRF guard before following it. Common
                # legit previews rely on http->https, www canonicalization and
                # link-shortener redirects; ``net_guard.safe_get`` performs the
                # per-hop re-validation together with the size cap and timeout,
                # so a redirect can never reach an internal / metadata address.
                response = await net_guard.safe_get(
                    url,
                    max_bytes=max_bytes,
                    timeout=10.0,
                    max_redirects=3,
                    headers={
                        "User-Agent": "Mozilla/5.0 (compatible; LinkPreviewBot/1.0)"
                    },
                )
                response.raise_for_status()
                encoding = response.encoding or "utf-8"
                raw = response.content
                try:
                    text = raw.decode(encoding, errors="replace")
                except (LookupError, TypeError):
                    text = raw.decode("utf-8", errors="replace")

                soup = BeautifulSoup(text, "html.parser")

                og_title = None
                og_description = None
                og_image = None
                og_site_name = None

                # Extract OpenGraph tags
                for meta in soup.find_all("meta", property=True):
                    prop = meta.get("property", "").lower()
                    content = meta.get("content", "")

                    if prop == "og:title":
                        og_title = content
                    elif prop == "og:description":
                        og_description = content
                    elif prop == "og:image":
                        og_image = content
                    elif prop == "og:site_name":
                        og_site_name = content

                # Fallback to Twitter cards
                for meta in soup.find_all("meta", attrs={"name": True}):
                    name = meta.get("name", "").lower()
                    content = meta.get("content", "")

                    if name == "twitter:title" and not og_title:
                        og_title = content
                    elif name == "twitter:description" and not og_description:
                        og_description = content
                    elif name == "twitter:image" and not og_image:
                        og_image = content

                # Fallback to HTML
                if not og_title:
                    title_tag = soup.find("title")
                    if title_tag:
                        og_title = title_tag.get_text().strip()

                if not og_description:
                    desc_meta = soup.find("meta", attrs={"name": "description"})
                    if desc_meta:
                        og_description = desc_meta.get("content", "")

                return {
                    "url": url,
                    "title": og_title,
                    "description": og_description,
                    "image_url": og_image,
                    "site_name": og_site_name,
                }

            except Exception as e:
                raise HTTPException(400, f"Failed to fetch link preview: {str(e)}")

    @router.get(
        "/links/{link_id}",
        response_model=Dict[str, Any],
        summary="Get link details",
    )
    async def get_link_details(
        link_id: int,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ],
    ) -> Dict[str, Any]:
        """Get details and click statistics for a link."""
        from txwtf.core import links as link_service

        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                url = await link_service.get_shortened_url_by_id(session, link_id)

                if not url:
                    raise HTTPException(404, "Link not found")

                # Check ownership
                if url.user_id != token_payload["user_id"]:
                    raise HTTPException(403, "Not authorized to view this link")

                # Get click records
                clicks, click_total = await link_service.get_link_clicks(
                    session, link_id, limit=100
                )

                return {
                    "link": {
                        "id": url.id,
                        "short_code": url.short_code,
                        "short_url": f"/l/{url.short_code}",
                        "original_url": url.original_url,
                        "domain": url.domain,
                        "og_title": url.og_title,
                        "og_description": url.og_description,
                        "og_image_url": url.og_image_url,
                        "og_site_name": url.og_site_name,
                        "og_type": url.og_type,
                        "click_count": url.click_count,
                        "enabled": url.enabled,
                        "created_at": (
                            url.created_at.isoformat() if url.created_at else None
                        ),
                        "last_clicked_at": (
                            url.last_clicked_at.isoformat()
                            if url.last_clicked_at
                            else None
                        ),
                    },
                    "clicks": [
                        {
                            "id": click.id,
                            "user_id": click.user_id,
                            "referrer": click.referrer,
                            "country_code": click.country_code,
                            "clicked_at": (
                                click.clicked_at.isoformat()
                                if click.clicked_at
                                else None
                            ),
                        }
                        for click in clicks
                    ],
                    "click_total": click_total,
                }

    @router.delete(
        "/links/{link_id}",
        response_model=Dict[str, Any],
        summary="Delete a shortened link",
    )
    async def delete_link(
        link_id: int,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ],
    ) -> Dict[str, Any]:
        """Delete (disable) a shortened URL. Only the owner can delete their links."""
        from txwtf.core import links as link_service

        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                success = await link_service.delete_shortened_url(
                    session=session,
                    url_id=link_id,
                    user_id=token_payload["user_id"],
                )

                if not success:
                    raise HTTPException(404, "Link not found or not owned by you")

                return {"success": True, "message": "Link deleted"}

    @router.post(
        "/links",
        response_model=Dict[str, Any],
        summary="Create a shortened link",
    )
    async def create_short_link(
        request: Request,
        token_payload: Annotated[
            JWTBearer,
            Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
        ],
    ) -> Dict[str, Any]:
        """Create a shortened URL."""
        from txwtf.core import links as link_service

        body = await request.json()
        url = body.get("url", "").strip()

        if not url:
            raise HTTPException(400, "URL is required")

        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                shortened = await link_service.create_shortened_url(
                    session=session,
                    original_url=url,
                    user_id=token_payload["user_id"],
                    fetch_metadata=True,
                )
                await session.commit()

                return {
                    "id": shortened.id,
                    "short_code": shortened.short_code,
                    "short_url": f"/l/{shortened.short_code}",
                    "original_url": shortened.original_url,
                    "og_title": shortened.og_title,
                    "og_description": shortened.og_description,
                    "og_image_url": shortened.og_image_url,
                }

    # ==========================================================================
    # Custom Emoji Endpoints
    # ==========================================================================

    def _emoji_to_dict(emoji) -> Dict[str, Any]:
        return {
            "id": emoji.id,
            "name": emoji.name,
            "shortcode": emoji.shortcode,
            "url": emoji.url,
            # Where an image emoji's picture was copied from (``url`` names
            # this instance's copy once it has one).
            "source_url": emoji.source_url,
            "unicode": emoji.unicode,
            "description": emoji.description,
            "custom": emoji.custom,
            "enabled": emoji.enabled,
            "owner_user_id": emoji.owner_user_id,
            "owner_group_id": emoji.owner_group_id,
            "created_at": (emoji.created_at.isoformat() if emoji.created_at else None),
        }

    @router.get(
        "/emojis",
        response_model=Dict[str, Any],
        summary="List custom emojis",
    )
    async def list_emojis(
        limit: int = 50,
        offset: int = 0,
        search: Optional[str] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """List enabled custom emojis available for use."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                emojis, total = await social.list_emojis(
                    session=session,
                    limit=limit,
                    offset=offset,
                    search=search,
                )
                return {
                    "emojis": [_emoji_to_dict(e) for e in emojis],
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                }

    @router.get(
        "/emojis/mine",
        response_model=Dict[str, Any],
        summary="List emojis owned by the current user",
    )
    async def list_my_emojis(
        limit: int = 50,
        offset: int = 0,
        search: Optional[str] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """List custom emojis owned by the authenticated user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                emojis, total = await social.get_user_emojis(
                    session=session,
                    user_id=token_payload["user_id"],
                    limit=limit,
                    offset=offset,
                    search=search,
                )
                return {
                    "emojis": [_emoji_to_dict(e) for e in emojis],
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                }

    @router.post(
        "/emojis",
        response_model=Dict[str, Any],
        summary="Create a custom emoji",
    )
    async def create_emoji(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Create a custom emoji owned by the authenticated user."""
        body = await request.json()
        name = (body.get("name") or "").strip()
        image_url = (body.get("image_url") or body.get("url") or "").strip() or None
        unicode_char = (body.get("unicode") or "").strip() or None
        description = (body.get("description") or "").strip() or None

        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                try:
                    emoji = await social.create_custom_emoji(
                        session=session,
                        user_id=token_payload["user_id"],
                        name=name,
                        image_url=image_url,
                        unicode_char=unicode_char,
                        description=description,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))

                return _emoji_to_dict(emoji)

    @router.put(
        "/emojis/{emoji_id}",
        response_model=Dict[str, Any],
        summary="Update a custom emoji",
    )
    async def update_emoji(
        emoji_id: int,
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Update a custom emoji's image, unicode or description."""
        body = await request.json()
        image_url = body.get("image_url", body.get("url", None))
        if image_url is not None:
            image_url = image_url.strip()
        unicode_char = body.get("unicode", None)
        if unicode_char is not None:
            unicode_char = unicode_char.strip()
        description = body.get("description", None)
        if description is not None:
            description = description.strip()

        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                try:
                    emoji = await social.update_custom_emoji(
                        session=session,
                        emoji_id=emoji_id,
                        user_id=token_payload["user_id"],
                        image_url=image_url,
                        unicode_char=unicode_char,
                        description=description,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))

                if emoji is None:
                    raise HTTPException(
                        status_code=403, detail="Emoji not found or not owned by you"
                    )

                return _emoji_to_dict(emoji)

    @router.delete(
        "/emojis/{emoji_id}",
        response_model=Dict[str, Any],
        summary="Delete a custom emoji",
    )
    async def delete_emoji(
        emoji_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Delete a custom emoji. Only the owner can delete."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                success = await social.delete_emoji(
                    session=session,
                    emoji_id=emoji_id,
                    user_id=token_payload["user_id"],
                )

                if not success:
                    raise HTTPException(
                        status_code=404, detail="Emoji not found or not owned by you"
                    )

                return {"success": True, "message": "Emoji deleted"}

    @router.post(
        "/emojis/{emoji_id}/transfer",
        response_model=Dict[str, Any],
        summary="Transfer custom emoji ownership",
    )
    async def transfer_emoji(
        emoji_id: int,
        new_owner_user_id: Optional[int] = None,
        new_owner_group_id: Optional[int] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Transfer ownership of a custom emoji to another user or group."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                emoji = await social.transfer_emoji_ownership(
                    session=session,
                    emoji_id=emoji_id,
                    current_user_id=token_payload["user_id"],
                    new_owner_user_id=new_owner_user_id,
                    new_owner_group_id=new_owner_group_id,
                )

                if emoji is None:
                    raise HTTPException(
                        status_code=403, detail="Emoji not found or not owned by you"
                    )

                return _emoji_to_dict(emoji)

    # Copies an emoji's image on its first request; one per app, so concurrent
    # requests for the same emoji share a download (see EmojiImageCopies).
    emoji_copies = emoji_images.EmojiImageCopies(engine)

    @router.get(
        "/emojis/{emoji_id}/image",
        summary="Serve a custom emoji image",
    )
    async def get_emoji_image(emoji_id: int, request: Request):
        """Serve the image for an image-backed emoji.

        Public (no auth) so rendered post HTML can reference it directly. For
        unicode (standard) emojis there is no image, so a 404 is returned.

        The bytes are this instance's own copy (txwtf/core/emoji_images.py),
        so the response carries this instance's CORS headers and a browser
        client on another origin can read its pixels. An emoji whose image is
        still only off-site is copied on this request; it is never answered
        with a redirect off-site. A copy that fails is a 502 with Retry-After.
        """
        headers = {
            # The URL is stable but the owner may change the image, so
            # browsers revalidate (cheaply, by ETag) after a day.
            "Cache-Control": "public, max-age=86400, stale-while-revalidate=604800",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        }
        if_none_match = request.headers.get("if-none-match")
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                emoji = await social.get_emoji_by_id(session, emoji_id)
                if emoji is None or not emoji.enabled:
                    raise HTTPException(status_code=404, detail="Emoji image not found")
                if emoji.image_storage_key and emoji.image_sha256:
                    etag = f'"{emoji.image_sha256}"'
                    if _etag_matches(if_none_match, etag):
                        return Response(
                            status_code=304, headers={**headers, "ETag": etag}
                        )
                has_copy = bool(emoji.image_storage_key)
                if has_copy:
                    image = await _emoji_image_or_502(
                        emoji_images.load_emoji_image(session, emoji)
                    )
                elif emoji_images.remote_source(emoji) is None:
                    raise HTTPException(status_code=404, detail="Emoji image not found")
            if not has_copy:
                # Outside this request's session: the download may be slow.
                image = await _emoji_image_or_502(emoji_copies.load(emoji_id))

        if image is None:
            raise HTTPException(status_code=404, detail="Emoji image not found")
        if _etag_matches(if_none_match, image.etag):
            return Response(status_code=304, headers={**headers, "ETag": image.etag})
        return Response(
            content=image.data,
            media_type=image.mime_type,
            headers={**headers, "ETag": image.etag},
        )

    @router.post(
        "/emojis/import/slack",
        response_model=Dict[str, Any],
        summary="Import custom emojis from a Slack export",
    )
    async def import_slack_emojis(
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Import custom emojis from a Slack ``emoji.json`` export.

        Accepts either Slack's raw ``{"emoji": {name: value}}`` wrapper or a
        bare ``{name: value}`` mapping. Values are image URLs or ``alias:other``.
        """
        body = await request.json()
        if isinstance(body, dict) and isinstance(body.get("emoji"), dict):
            emoji_map = body["emoji"]
        elif isinstance(body, dict):
            emoji_map = body
        else:
            raise HTTPException(
                status_code=400, detail="Expected a Slack emoji JSON object."
            )

        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                try:
                    result = await social.import_slack_emojis(
                        session=session,
                        user_id=token_payload["user_id"],
                        emoji_map=emoji_map,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                return result

    @router.get(
        "/emojis/directory",
        response_model=Dict[str, Any],
        summary="List all emojis for the directory with owner info",
    )
    async def list_emojis_directory(
        limit: int = 50,
        offset: int = 0,
        search: Optional[str] = None,
        include_disabled: bool = False,
        include_standard: bool = False,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """List all emojis for the directory page with owner usernames."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                # Only admins can see disabled emojis
                if include_disabled:
                    from txwtf.core.model import User

                    user = await session.get(User, token_payload["user_id"])
                    if not user or not user.is_admin:
                        include_disabled = False

                emojis, total = await social.list_all_emojis(
                    session=session,
                    limit=limit,
                    offset=offset,
                    search=search,
                    include_disabled=include_disabled,
                    include_standard=include_standard,
                )

                emoji_dicts = []
                for e in emojis:
                    d = _emoji_to_dict(e)
                    # Resolve owner username
                    if e.owner_user_id:
                        owner = await social._get_user_brief(session, e.owner_user_id)
                        if owner:
                            d["owner_username"] = owner.get("username")
                    emoji_dicts.append(d)

                return {
                    "emojis": emoji_dicts,
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                }

    @router.get(
        "/emojis/{emoji_id}/detail",
        response_model=Dict[str, Any],
        summary="Get emoji detail with owner info",
    )
    async def get_emoji_detail(
        emoji_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Get full emoji details including owner username and pinned post."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                emoji = await social.get_emoji_detail(session, emoji_id)
                if emoji is None:
                    raise HTTPException(status_code=404, detail="Emoji not found")

                from txwtf.core.model import User

                user = await session.get(User, token_payload["user_id"])

                # Only admins can view deleted emojis
                if emoji.deleted:
                    if not user or not user.is_admin:
                        raise HTTPException(status_code=404, detail="Emoji not found")

                d = _emoji_to_dict(emoji)
                d["pinned_post_id"] = emoji.pinned_post_id
                d["deleted"] = emoji.deleted

                # Resolve owner info
                if emoji.owner_user_id:
                    owner = await social._get_user_brief(session, emoji.owner_user_id)
                    if owner:
                        d["owner_username"] = owner.get("username")
                        d["owner_avatar_url"] = owner.get("avatar_url")

                if emoji.owner_group_id:
                    from txwtf.core import get_group

                    group = await get_group(session, group_id=emoji.owner_group_id)
                    if group:
                        d["owner_group_name"] = group.name

                # Check if current user can edit
                is_owner = await social._is_emoji_owner(
                    session, emoji, token_payload["user_id"]
                )
                d["can_edit"] = is_owner or (user and user.is_admin)

                return d

    @router.put(
        "/emojis/{emoji_id}/admin",
        response_model=Dict[str, Any],
        summary="Admin: update any emoji",
    )
    async def admin_update_emoji(
        emoji_id: int,
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Admin: update any emoji regardless of ownership."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                from txwtf.core.model import User

                user = await session.get(User, token_payload["user_id"])
                if not user or not user.is_admin:
                    raise HTTPException(status_code=403, detail="Admin access required")

                body = await request.json()
                image_url = body.get("image_url", body.get("url", None))
                if image_url is not None:
                    image_url = image_url.strip()
                unicode_char = body.get("unicode", None)
                if unicode_char is not None:
                    unicode_char = unicode_char.strip()
                description = body.get("description", None)
                if description is not None:
                    description = description.strip()
                pinned_post_id = body.get("pinned_post_id", ...)

                try:
                    emoji = await social.admin_update_emoji(
                        session=session,
                        emoji_id=emoji_id,
                        admin_user_id=token_payload["user_id"],
                        image_url=image_url,
                        unicode_char=unicode_char,
                        description=description,
                        pinned_post_id=pinned_post_id,
                    )
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))

                if emoji is None:
                    raise HTTPException(status_code=404, detail="Emoji not found")

                return _emoji_to_dict(emoji)

    @router.delete(
        "/emojis/{emoji_id}/admin",
        response_model=Dict[str, Any],
        summary="Admin: delete any emoji",
    )
    async def admin_delete_emoji(
        emoji_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Admin: soft-delete any custom emoji."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                from txwtf.core.model import User

                user = await session.get(User, token_payload["user_id"])
                if not user or not user.is_admin:
                    raise HTTPException(status_code=403, detail="Admin access required")

                success = await social.admin_delete_emoji(
                    session=session,
                    emoji_id=emoji_id,
                    admin_user_id=token_payload["user_id"],
                )

                if not success:
                    raise HTTPException(status_code=404, detail="Emoji not found")

                return {"success": True, "message": "Emoji deleted by admin"}

    @router.post(
        "/emojis/{emoji_id}/admin/transfer",
        response_model=Dict[str, Any],
        summary="Admin: transfer any emoji",
    )
    async def admin_transfer_emoji(
        emoji_id: int,
        new_owner_user_id: Optional[int] = None,
        new_owner_group_id: Optional[int] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Admin: transfer any emoji regardless of current ownership."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                from txwtf.core.model import User

                user = await session.get(User, token_payload["user_id"])
                if not user or not user.is_admin:
                    raise HTTPException(status_code=403, detail="Admin access required")

                emoji = await social.admin_transfer_emoji(
                    session=session,
                    emoji_id=emoji_id,
                    admin_user_id=token_payload["user_id"],
                    new_owner_user_id=new_owner_user_id,
                    new_owner_group_id=new_owner_group_id,
                )

                if emoji is None:
                    raise HTTPException(status_code=404, detail="Emoji not found")

                return _emoji_to_dict(emoji)

    @router.put(
        "/emojis/{emoji_id}/pin",
        response_model=Dict[str, Any],
        summary="Pin a post to an emoji",
    )
    async def pin_emoji_post(
        emoji_id: int,
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Pin or unpin an example post to an emoji. Owner or admin only."""
        body = await request.json()
        pinned_post_id = body.get("pinned_post_id")

        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                # Try as owner first
                emoji = await social.update_emoji_pinned_post(
                    session=session,
                    emoji_id=emoji_id,
                    user_id=token_payload["user_id"],
                    pinned_post_id=pinned_post_id,
                )

                if emoji is None:
                    # Try as admin
                    from txwtf.core.model import User

                    user = await session.get(User, token_payload["user_id"])
                    if user and user.is_admin:
                        emoji = await social.admin_update_emoji(
                            session=session,
                            emoji_id=emoji_id,
                            admin_user_id=token_payload["user_id"],
                            pinned_post_id=pinned_post_id,
                        )

                if emoji is None:
                    raise HTTPException(
                        status_code=403, detail="Emoji not found or access denied"
                    )

                d = _emoji_to_dict(emoji)
                d["pinned_post_id"] = emoji.pinned_post_id
                return d

    @router.post(
        "/emojis/{emoji_id}/permalink",
        response_model=Dict[str, Any],
        summary="Get or create a shortlink permalink for an emoji",
    )
    async def get_emoji_permalink(
        emoji_id: int,
        request: Request,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Create a shortlink wrapping the emoji image endpoint for sharing.

        The shortlink redirects to the stable emoji image URL, tracking
        click analytics (referrer, user-agent, country, etc.) so emoji
        usage from foreign sites can be monitored.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                emoji = await social.get_emoji_by_id(session, emoji_id)
                if emoji is None or not emoji.enabled:
                    raise HTTPException(status_code=404, detail="Emoji not found")

                # Build the stable image URL for this emoji
                host = request.headers.get("host", "localhost")
                scheme = request.headers.get("x-forwarded-proto", "https")
                image_url = f"{scheme}://{host}/social/emojis/{emoji_id}/image"

                shortlink = await links.create_shortened_url(
                    session=session,
                    original_url=image_url,
                    user_id=token_payload["user_id"],
                    fetch_metadata=False,
                )
                await session.commit()

                return {
                    "emoji_id": emoji_id,
                    "short_code": shortlink.short_code,
                    "short_url": f"/l/{shortlink.short_code}",
                    "full_url": f"{scheme}://{host}/l/{shortlink.short_code}",
                    "click_count": shortlink.click_count,
                }

    @router.get(
        "/emojis/{emoji_id}/history",
        response_model=Dict[str, Any],
        summary="Get emoji ownership history",
    )
    async def get_emoji_history(
        emoji_id: int,
        limit: int = 50,
        offset: int = 0,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Get the ownership history ledger for an emoji."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                entries, total = await social.get_ownership_history(
                    session=session,
                    entity_type="emoji",
                    entity_id=emoji_id,
                    limit=limit,
                    offset=offset,
                )

                history = []
                for entry in entries:
                    h = {
                        "id": entry.id,
                        "action": entry.action,
                        "from_user_id": entry.from_user_id,
                        "from_group_id": entry.from_group_id,
                        "to_user_id": entry.to_user_id,
                        "to_group_id": entry.to_group_id,
                        "performed_by_user_id": entry.performed_by_user_id,
                        "note": entry.note,
                        "created_at": (
                            entry.created_at.isoformat() if entry.created_at else None
                        ),
                    }
                    # Resolve usernames
                    if entry.from_user_id:
                        u = await social._get_user_brief(session, entry.from_user_id)
                        if u:
                            h["from_username"] = u.get("username")
                    if entry.to_user_id:
                        u = await social._get_user_brief(session, entry.to_user_id)
                        if u:
                            h["to_username"] = u.get("username")
                    if entry.performed_by_user_id:
                        u = await social._get_user_brief(
                            session, entry.performed_by_user_id
                        )
                        if u:
                            h["performed_by_username"] = u.get("username")
                    history.append(h)

                return {
                    "history": history,
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                }

    @router.get(
        "/tags/{tag_id}/history",
        response_model=Dict[str, Any],
        summary="Get tag ownership history",
    )
    async def get_tag_history(
        tag_id: int,
        limit: int = 50,
        offset: int = 0,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> Dict[str, Any]:
        """Get the ownership history ledger for a tag."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                entries, total = await social.get_ownership_history(
                    session=session,
                    entity_type="tag",
                    entity_id=tag_id,
                    limit=limit,
                    offset=offset,
                )

                history = []
                for entry in entries:
                    h = {
                        "id": entry.id,
                        "action": entry.action,
                        "from_user_id": entry.from_user_id,
                        "from_group_id": entry.from_group_id,
                        "to_user_id": entry.to_user_id,
                        "to_group_id": entry.to_group_id,
                        "performed_by_user_id": entry.performed_by_user_id,
                        "note": entry.note,
                        "created_at": (
                            entry.created_at.isoformat() if entry.created_at else None
                        ),
                    }
                    if entry.from_user_id:
                        u = await social._get_user_brief(session, entry.from_user_id)
                        if u:
                            h["from_username"] = u.get("username")
                    if entry.to_user_id:
                        u = await social._get_user_brief(session, entry.to_user_id)
                        if u:
                            h["to_username"] = u.get("username")
                    if entry.performed_by_user_id:
                        u = await social._get_user_brief(
                            session, entry.performed_by_user_id
                        )
                        if u:
                            h["performed_by_username"] = u.get("username")
                    history.append(h)

                return {
                    "history": history,
                    "total": total,
                    "limit": limit,
                    "offset": offset,
                }

    @router.put(
        "/tags/{tag_id}/admin",
        response_model=TagResponse,
        summary="Admin: update any tag",
    )
    async def admin_update_tag(
        tag_id: int,
        request_data: TagUpdateRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> TagResponse:
        """Admin: update any tag regardless of ownership."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                from txwtf.core.model import User

                user = await session.get(User, token_payload["user_id"])
                if not user or not user.is_admin:
                    raise HTTPException(status_code=403, detail="Admin access required")

                tag = await social.admin_update_tag(
                    session=session,
                    tag_id=tag_id,
                    admin_user_id=token_payload["user_id"],
                    description=request_data.description,
                    pinned_post_id=request_data.pinned_post_id_or_unset(),
                )

                if tag is None:
                    raise HTTPException(status_code=404, detail="Tag not found")

                owner_group_name = None
                if tag.owner_group_id:
                    from txwtf.core import get_group

                    group = await get_group(session, group_id=tag.owner_group_id)
                    if group:
                        owner_group_name = group.name

                owner_username = None
                if tag.owner_user_id:
                    owner = await social._get_user_brief(session, tag.owner_user_id)
                    if owner:
                        owner_username = owner.get("username")

                return TagResponse(
                    id=tag.id,
                    name=tag.name,
                    slug=tag.slug,
                    description=tag.description,
                    owner_user_id=tag.owner_user_id,
                    owner_username=owner_username,
                    owner_group_id=tag.owner_group_id,
                    owner_group_name=owner_group_name,
                    pinned_post_id=tag.pinned_post_id,
                    post_count=tag.post_count,
                    created_at=tag.created_at,
                )

    @router.post(
        "/tags/{tag_id}/admin/transfer",
        response_model=TagResponse,
        summary="Admin: transfer any tag",
    )
    async def admin_transfer_tag(
        tag_id: int,
        new_owner_user_id: Optional[int] = None,
        new_owner_group_id: Optional[int] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> TagResponse:
        """Admin: transfer any tag regardless of current ownership."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                from txwtf.core.model import User

                user = await session.get(User, token_payload["user_id"])
                if not user or not user.is_admin:
                    raise HTTPException(status_code=403, detail="Admin access required")

                tag = await social.admin_transfer_tag(
                    session=session,
                    tag_id=tag_id,
                    admin_user_id=token_payload["user_id"],
                    new_owner_user_id=new_owner_user_id,
                    new_owner_group_id=new_owner_group_id,
                )

                if tag is None:
                    raise HTTPException(status_code=404, detail="Tag not found")

                owner_group_name = None
                if tag.owner_group_id:
                    from txwtf.core import get_group

                    group = await get_group(session, group_id=tag.owner_group_id)
                    if group:
                        owner_group_name = group.name

                owner_username = None
                if tag.owner_user_id:
                    owner = await social._get_user_brief(session, tag.owner_user_id)
                    if owner:
                        owner_username = owner.get("username")

                return TagResponse(
                    id=tag.id,
                    name=tag.name,
                    slug=tag.slug,
                    description=tag.description,
                    owner_user_id=tag.owner_user_id,
                    owner_username=owner_username,
                    owner_group_id=tag.owner_group_id,
                    owner_group_name=owner_group_name,
                    pinned_post_id=tag.pinned_post_id,
                    post_count=tag.post_count,
                    created_at=tag.created_at,
                )

    return router
