"""
Stream management for TX.WTF.

This module provides functions for creating, managing, and interacting with
user-created event streams for real-time communication.
"""

from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple
import re

from sqlmodel import col, or_, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlalchemy.exc import IntegrityError

from txwtf.core.model import (
    Stream,
    StreamSubscriber,
    StreamInvitation,
    StreamVisibility,
    StreamInvitationStatus,
    User,
    Group,
    GroupAssociation,
)
from txwtf.core.events import (
    EventBus,
    TxEvent,
    EventType,
    EventCategory,
)
from txwtf.core.search import _like_escape
from txwtf.core.social import sanitize_html_field


def _normalize_datetime(dt: datetime) -> datetime:
    """
    Normalize a datetime to UTC timezone-aware.

    PostgreSQL returns timezone-aware datetimes, SQLite returns naive.
    This ensures consistent comparison across database backends.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        # Assume naive datetimes are UTC
        return dt.replace(tzinfo=timezone.utc)
    return dt


async def _emit_stream_event(
    event_bus: Optional[EventBus],
    event_type: EventType,
    channel: str,
    data: dict,
    user_id: Optional[int] = None,
    target_user_ids: Optional[List[int]] = None,
) -> None:
    """
    Helper to emit a stream event to the event bus.

    Args:
        event_bus: The event bus (if None, does nothing)
        event_type: Event type
        channel: Event channel
        data: Event data
        user_id: User who triggered the event
        target_user_ids: Users who should receive the event
    """
    if event_bus is None:
        return

    event = TxEvent(
        event_type=event_type,
        category=EventCategory.STREAM,
        channel=channel,
        data=data,
        user_id=user_id,
        target_user_ids=target_user_ids or [],
    )
    await event_bus.publish(event)


class StreamError(Exception):
    """Base exception for stream operations."""

    pass


class StreamNotFoundError(StreamError):
    """Stream does not exist."""

    pass


class StreamPermissionError(StreamError):
    """User lacks permission for stream operation."""

    pass


class StreamSlugExistsError(StreamError):
    """Stream slug already taken."""

    pass


class StreamMaxSubscribersError(StreamError):
    """Stream has reached maximum subscriber count."""

    pass


class InvitationNotFoundError(StreamError):
    """Stream invitation does not exist."""

    pass


class InvitationExpiredError(StreamError):
    """Stream invitation has expired."""

    pass


class AlreadySubscribedError(StreamError):
    """User is already subscribed to stream."""

    pass


def generate_slug(name: str) -> str:
    """
    Generate a URL-safe slug from a stream name.

    Args:
        name: The stream name

    Returns:
        URL-safe slug
    """
    # Convert to lowercase and replace spaces with hyphens
    slug = name.lower().strip()
    slug = re.sub(
        r"[^a-z0-9\s-]", "", slug
    )  # Remove non-alphanumeric except spaces/hyphens
    slug = re.sub(r"[\s_-]+", "-", slug)  # Replace spaces/underscores with hyphens
    slug = slug.strip("-")  # Remove leading/trailing hyphens
    return slug[:100]  # Truncate to max length


async def create_stream(
    session: AsyncSession,
    owner_id: int,
    name: str,
    slug: Optional[str] = None,
    description: Optional[str] = None,
    visibility: StreamVisibility = StreamVisibility.PRIVATE,
    owner_group_id: Optional[int] = None,
    max_subscribers: Optional[int] = None,
    message_retention_hours: Optional[int] = 24,
    allow_anonymous_read: bool = False,
    event_bus: Optional[EventBus] = None,
) -> Stream:
    """
    Create a new user-owned stream.

    Args:
        session: Database session
        owner_id: User ID of stream owner
        name: Stream display name
        slug: URL-safe identifier (auto-generated if not provided)
        description: Optional stream description
        visibility: Stream visibility setting
        owner_group_id: Optional group that co-owns stream
        max_subscribers: Max subscriber count (None = unlimited)
        message_retention_hours: Hours to retain messages (None = forever)
        allow_anonymous_read: Allow reading without auth (for ANONYMOUS visibility)
        event_bus: Optional EventBus for event emission

    Returns:
        Created Stream object

    Raises:
        StreamSlugExistsError: If slug is already taken
    """
    if slug is None:
        slug = generate_slug(name)

    # Stream descriptions are Quill HTML the SPA renders with innerHTML.
    description = sanitize_html_field(description)

    # Ensure unique slug
    existing = (await session.exec(select(Stream).where(Stream.slug == slug))).first()
    if existing:
        raise StreamSlugExistsError(f"Stream slug '{slug}' already exists")

    stream = Stream(
        name=name,
        slug=slug,
        description=description,
        owner_id=owner_id,
        owner_group_id=owner_group_id,
        visibility=visibility,
        max_subscribers=max_subscribers,
        message_retention_hours=message_retention_hours,
        allow_anonymous_read=allow_anonymous_read,
    )

    session.add(stream)
    await session.commit()
    await session.refresh(stream)

    # Auto-subscribe owner with full permissions
    owner_sub = StreamSubscriber(
        stream_id=stream.id,
        user_id=owner_id,
        can_read=True,
        can_write=True,
        can_invite=True,
        can_manage=True,
        accepted=True,
        accepted_at=datetime.now(timezone.utc),
    )
    session.add(owner_sub)
    await session.commit()

    # Emit event
    if event_bus:
        await _emit_stream_event(
            event_bus=event_bus,
            event_type=EventType.STREAM_CREATED,
            channel=f"streams.{stream.slug}",
            data={
                "stream_id": stream.id,
                "slug": stream.slug,
                "name": stream.name,
                "visibility": stream.visibility.value,
                "owner_id": owner_id,
            },
            user_id=owner_id,
            target_user_ids=[owner_id],
        )

    return stream


async def get_stream(
    session: AsyncSession,
    stream_id: Optional[int] = None,
    slug: Optional[str] = None,
) -> Optional[Stream]:
    """
    Get a stream by ID or slug.

    Args:
        session: Database session
        stream_id: Stream ID (optional)
        slug: Stream slug (optional)

    Returns:
        Stream object or None if not found
    """
    if stream_id is not None:
        return (
            await session.exec(select(Stream).where(Stream.id == stream_id))
        ).first()
    elif slug is not None:
        return (await session.exec(select(Stream).where(Stream.slug == slug))).first()
    return None


async def update_stream(
    session: AsyncSession,
    stream_id: int,
    user_id: int,
    name: Optional[str] = None,
    description: Optional[str] = None,
    visibility: Optional[StreamVisibility] = None,
    max_subscribers: Optional[int] = None,
    message_retention_hours: Optional[int] = None,
    allow_anonymous_read: Optional[bool] = None,
    enabled: Optional[bool] = None,
    event_bus: Optional[EventBus] = None,
) -> Stream:
    """
    Update stream settings.

    Args:
        session: Database session
        stream_id: Stream ID to update
        user_id: User ID making the update
        name: New name (optional)
        description: New description (optional)
        visibility: New visibility (optional)
        max_subscribers: New max subscribers (optional)
        message_retention_hours: New retention hours (optional)
        allow_anonymous_read: New anonymous read setting (optional)
        enabled: Enable/disable stream (optional)
        event_bus: Optional EventBus for event emission

    Returns:
        Updated Stream object

    Raises:
        StreamNotFoundError: If stream doesn't exist
        StreamPermissionError: If user lacks manage permission
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream:
        raise StreamNotFoundError(f"Stream {stream_id} not found")

    if not await can_manage_stream(session, stream_id, user_id):
        raise StreamPermissionError("User cannot manage this stream")

    changes = {}
    if name is not None and name != stream.name:
        changes["name"] = {"old": stream.name, "new": name}
        stream.name = name
    # Sanitize before the change comparison so the stored value, the event
    # payload and the API response all agree.
    description = sanitize_html_field(description)
    if description is not None and description != stream.description:
        changes["description"] = {"old": stream.description, "new": description}
        stream.description = description
    if visibility is not None and visibility != stream.visibility:
        changes["visibility"] = {
            "old": stream.visibility.value,
            "new": visibility.value,
        }
        stream.visibility = visibility
    if max_subscribers is not None and max_subscribers != stream.max_subscribers:
        changes["max_subscribers"] = {
            "old": stream.max_subscribers,
            "new": max_subscribers,
        }
        stream.max_subscribers = max_subscribers
    if (
        message_retention_hours is not None
        and message_retention_hours != stream.message_retention_hours
    ):
        changes["message_retention_hours"] = {
            "old": stream.message_retention_hours,
            "new": message_retention_hours,
        }
        stream.message_retention_hours = message_retention_hours
    if (
        allow_anonymous_read is not None
        and allow_anonymous_read != stream.allow_anonymous_read
    ):
        changes["allow_anonymous_read"] = {
            "old": stream.allow_anonymous_read,
            "new": allow_anonymous_read,
        }
        stream.allow_anonymous_read = allow_anonymous_read
    if enabled is not None and enabled != stream.enabled:
        changes["enabled"] = {"old": stream.enabled, "new": enabled}
        stream.enabled = enabled

    if changes:
        session.add(stream)
        await session.commit()
        await session.refresh(stream)

        # Emit event
        if event_bus:
            await _emit_stream_event(
                event_bus=event_bus,
                event_type=EventType.STREAM_UPDATED,
                channel=f"streams.{stream.slug}",
                data={
                    "stream_id": stream.id,
                    "slug": stream.slug,
                    "changes": changes,
                },
                user_id=user_id,
            )

    return stream


async def delete_stream(
    session: AsyncSession,
    stream_id: int,
    user_id: int,
    event_bus: Optional[EventBus] = None,
) -> bool:
    """
    Delete a stream and all subscriptions.

    Args:
        session: Database session
        stream_id: Stream ID to delete
        user_id: User ID deleting the stream
        event_bus: Optional EventBus for event emission

    Returns:
        True if deleted

    Raises:
        StreamNotFoundError: If stream doesn't exist
        StreamPermissionError: If user lacks permission
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream:
        raise StreamNotFoundError(f"Stream {stream_id} not found")

    # Check ownership (owner or admin)
    if stream.owner_id != user_id and not await can_manage_stream(
        session, stream_id, user_id
    ):
        raise StreamPermissionError("Only stream owner can delete stream")

    slug = stream.slug

    # Delete subscribers
    subs = (
        await session.exec(
            select(StreamSubscriber).where(StreamSubscriber.stream_id == stream_id)
        )
    ).all()
    for sub in subs:
        await session.delete(sub)

    # Delete invitations
    invites = (
        await session.exec(
            select(StreamInvitation).where(StreamInvitation.stream_id == stream_id)
        )
    ).all()
    for inv in invites:
        await session.delete(inv)

    # Delete stream
    await session.delete(stream)
    await session.commit()

    # Emit event
    if event_bus:
        await _emit_stream_event(
            event_bus=event_bus,
            event_type=EventType.STREAM_DELETED,
            channel=f"streams.{slug}",
            data={
                "stream_id": stream_id,
                "slug": slug,
                "deleted_by": user_id,
            },
            user_id=user_id,
        )

    return True


async def list_streams(
    session: AsyncSession,
    user_id: Optional[int] = None,
    visibility: Optional[StreamVisibility] = None,
    owned_only: bool = False,
    subscribed_only: bool = False,
    include_disabled: bool = False,
) -> List[Stream]:
    """
    List streams accessible to a user.

    Args:
        session: Database session
        user_id: User ID (for filtering owned/subscribed)
        visibility: Filter by visibility type
        owned_only: Only show streams owned by user
        subscribed_only: Only show streams user is subscribed to
        include_disabled: Include disabled streams

    Returns:
        List of Stream objects
    """
    query = select(Stream)

    if not include_disabled:
        query = query.where(Stream.enabled == True)

    if visibility:
        query = query.where(Stream.visibility == visibility)

    if owned_only and user_id:
        query = query.where(Stream.owner_id == user_id)
    elif subscribed_only and user_id:
        # Get stream IDs user is subscribed to
        sub_query = select(StreamSubscriber.stream_id).where(
            StreamSubscriber.user_id == user_id, StreamSubscriber.accepted == True
        )
        stream_ids = [s for s in (await session.exec(sub_query)).all()]
        query = query.where(Stream.id.in_(stream_ids))

    return list((await session.exec(query)).all())


# Visibilities any caller may discover (list / search) without being a
# subscriber. PRIVATE and GROUP streams are never returned by discovery.
DISCOVERABLE_VISIBILITIES = (StreamVisibility.PUBLIC, StreamVisibility.ANONYMOUS)


async def list_public_streams(session: AsyncSession) -> List[Stream]:
    """
    List all public streams.

    Args:
        session: Database session

    Returns:
        List of public Stream objects
    """
    return await search_public_streams(session)


async def search_public_streams(
    session: AsyncSession,
    query: Optional[str] = None,
    visibility: Optional[StreamVisibility] = None,
) -> List[Stream]:
    """
    Search discoverable (PUBLIC / ANONYMOUS) streams.

    Only streams any caller may discover are searched, so a search can never
    leak PRIVATE or GROUP streams regardless of who is asking. ``query`` is a
    case-insensitive substring match against name, slug and description; LIKE
    metacharacters in the term are escaped so they match literally.

    Args:
        session: Database session
        query: Optional search term
        visibility: Optional narrowing to one discoverable visibility

    Returns:
        Matching enabled Stream objects, ordered by name

    Raises:
        ValueError: If ``visibility`` is not a discoverable visibility
    """
    stmt = select(Stream).where(
        Stream.visibility.in_(list(DISCOVERABLE_VISIBILITIES)),
        Stream.enabled == True,
    )

    if visibility is not None:
        if visibility not in DISCOVERABLE_VISIBILITIES:
            raise ValueError(f"Visibility {visibility.value} is not searchable")
        stmt = stmt.where(Stream.visibility == visibility)

    term = (query or "").strip()
    if term:
        pattern = f"%{_like_escape(term)}%"
        stmt = stmt.where(
            or_(
                col(Stream.name).ilike(pattern, escape="\\"),
                col(Stream.slug).ilike(pattern, escape="\\"),
                col(Stream.description).ilike(pattern, escape="\\"),
            )
        )

    stmt = stmt.order_by(col(Stream.name))
    return list((await session.exec(stmt)).all())


async def can_access_stream(
    session: AsyncSession,
    stream_id: int,
    user_id: Optional[int] = None,
) -> bool:
    """
    Check if a user can access (read) a stream.

    Args:
        session: Database session
        stream_id: Stream ID
        user_id: User ID (None for anonymous)

    Returns:
        True if user can access stream
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream or not stream.enabled:
        return False

    # Anonymous access
    if stream.visibility == StreamVisibility.ANONYMOUS and stream.allow_anonymous_read:
        return True

    if user_id is None:
        return False

    # Owner always has access
    if stream.owner_id == user_id:
        return True

    # Public streams allow any authenticated user
    if stream.visibility == StreamVisibility.PUBLIC:
        return True

    # Group streams - check group membership
    if stream.visibility == StreamVisibility.GROUP and stream.owner_group_id:
        assoc = (
            await session.exec(
                select(GroupAssociation).where(
                    GroupAssociation.group_id == stream.owner_group_id,
                    GroupAssociation.user_id == user_id,
                )
            )
        ).first()
        if assoc:
            return True

    # Private streams - check subscription
    sub = await get_subscriber(session, stream_id, user_id)
    return sub is not None and sub.accepted and sub.can_read


async def can_write_to_stream(
    session: AsyncSession,
    stream_id: int,
    user_id: int,
) -> bool:
    """
    Check if a user can write (publish) to a stream.

    Args:
        session: Database session
        stream_id: Stream ID
        user_id: User ID

    Returns:
        True if user can write to stream
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream or not stream.enabled:
        return False

    # Owner always has write access
    if stream.owner_id == user_id:
        return True

    sub = await get_subscriber(session, stream_id, user_id)
    return sub is not None and sub.accepted and sub.can_write


async def can_invite_to_stream(
    session: AsyncSession,
    stream_id: int,
    user_id: int,
) -> bool:
    """
    Check if a user can invite others to a stream.

    Args:
        session: Database session
        stream_id: Stream ID
        user_id: User ID

    Returns:
        True if user can invite to stream
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream or not stream.enabled:
        return False

    # Owner always has invite access
    if stream.owner_id == user_id:
        return True

    sub = await get_subscriber(session, stream_id, user_id)
    return sub is not None and sub.accepted and sub.can_invite


async def can_manage_stream(
    session: AsyncSession,
    stream_id: int,
    user_id: int,
) -> bool:
    """
    Check if a user can manage a stream (update settings).

    Args:
        session: Database session
        stream_id: Stream ID
        user_id: User ID

    Returns:
        True if user can manage stream
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream:
        return False

    # Owner always has manage access
    if stream.owner_id == user_id:
        return True

    sub = await get_subscriber(session, stream_id, user_id)
    return sub is not None and sub.accepted and sub.can_manage


async def get_subscriber(
    session: AsyncSession,
    stream_id: int,
    user_id: int,
) -> Optional[StreamSubscriber]:
    """
    Get a stream subscriber record.

    Args:
        session: Database session
        stream_id: Stream ID
        user_id: User ID

    Returns:
        StreamSubscriber or None
    """
    return (
        await session.exec(
            select(StreamSubscriber).where(
                StreamSubscriber.stream_id == stream_id,
                StreamSubscriber.user_id == user_id,
            )
        )
    ).first()


async def subscribe_to_stream(
    session: AsyncSession,
    stream_id: int,
    user_id: int,
    event_bus: Optional[EventBus] = None,
) -> StreamSubscriber:
    """
    Subscribe a user to a public/anonymous stream.

    Args:
        session: Database session
        stream_id: Stream ID
        user_id: User ID
        event_bus: Optional EventBus for event emission

    Returns:
        Created StreamSubscriber

    Raises:
        StreamNotFoundError: If stream doesn't exist
        StreamPermissionError: If stream is not public
        AlreadySubscribedError: If already subscribed
        StreamMaxSubscribersError: If stream is at capacity
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream:
        raise StreamNotFoundError(f"Stream {stream_id} not found")

    if not stream.enabled:
        raise StreamPermissionError("Stream is disabled")

    if stream.visibility not in [StreamVisibility.PUBLIC, StreamVisibility.ANONYMOUS]:
        raise StreamPermissionError("Cannot self-subscribe to private streams")

    existing = await get_subscriber(session, stream_id, user_id)
    if existing:
        raise AlreadySubscribedError("Already subscribed to this stream")

    # Check subscriber limit
    if stream.max_subscribers is not None:
        count = (
            await session.exec(
                select(StreamSubscriber).where(
                    StreamSubscriber.stream_id == stream_id,
                    StreamSubscriber.accepted == True,
                )
            )
        ).all()
        if len(count) >= stream.max_subscribers:
            raise StreamMaxSubscribersError("Stream has reached maximum subscribers")

    sub = StreamSubscriber(
        stream_id=stream_id,
        user_id=user_id,
        can_read=True,
        can_write=False,
        can_invite=False,
        can_manage=False,
        accepted=True,
        accepted_at=datetime.now(timezone.utc),
    )
    session.add(sub)
    await session.commit()
    await session.refresh(sub)

    if event_bus:
        await _emit_stream_event(
            event_bus=event_bus,
            event_type=EventType.STREAM_SUBSCRIBER_ADDED,
            channel=f"streams.{stream.slug}.meta",
            data={
                "stream_id": stream_id,
                "slug": stream.slug,
                "user_id": user_id,
                "method": "self_subscribe",
            },
            user_id=user_id,
            target_user_ids=[stream.owner_id, user_id],
        )

    return sub


async def unsubscribe_from_stream(
    session: AsyncSession,
    stream_id: int,
    user_id: int,
    event_bus: Optional[EventBus] = None,
) -> bool:
    """
    Unsubscribe a user from a stream.

    Args:
        session: Database session
        stream_id: Stream ID
        user_id: User ID
        event_bus: Optional EventBus for event emission

    Returns:
        True if unsubscribed

    Raises:
        StreamNotFoundError: If stream doesn't exist
        StreamPermissionError: If user is the owner (can't unsubscribe)
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream:
        raise StreamNotFoundError(f"Stream {stream_id} not found")

    if stream.owner_id == user_id:
        raise StreamPermissionError("Stream owner cannot unsubscribe")

    sub = await get_subscriber(session, stream_id, user_id)
    if not sub:
        return False

    await session.delete(sub)
    await session.commit()

    if event_bus:
        await _emit_stream_event(
            event_bus=event_bus,
            event_type=EventType.STREAM_SUBSCRIBER_REMOVED,
            channel=f"streams.{stream.slug}.meta",
            data={
                "stream_id": stream_id,
                "slug": stream.slug,
                "user_id": user_id,
                "method": "self_unsubscribe",
            },
            user_id=user_id,
            target_user_ids=[stream.owner_id, user_id],
        )

    return True


async def invite_to_stream(
    session: AsyncSession,
    stream_id: int,
    inviter_id: int,
    invitee_id: int,
    grant_read: bool = True,
    grant_write: bool = False,
    grant_invite: bool = False,
    message: Optional[str] = None,
    expires_hours: Optional[int] = 168,  # 7 days default
    event_bus: Optional[EventBus] = None,
) -> StreamInvitation:
    """
    Invite a user to join a stream.

    Args:
        session: Database session
        stream_id: Stream ID
        inviter_id: User ID sending the invite
        invitee_id: User ID receiving the invite
        grant_read: Grant read permission on accept
        grant_write: Grant write permission on accept
        grant_invite: Grant invite permission on accept
        message: Optional invitation message
        expires_hours: Hours until invitation expires (None = never)
        event_bus: Optional EventBus for event emission

    Returns:
        Created StreamInvitation

    Raises:
        StreamNotFoundError: If stream doesn't exist
        StreamPermissionError: If inviter can't invite
        AlreadySubscribedError: If invitee is already subscribed
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream:
        raise StreamNotFoundError(f"Stream {stream_id} not found")

    if not await can_invite_to_stream(session, stream_id, inviter_id):
        raise StreamPermissionError("User cannot invite to this stream")

    # Check if already subscribed
    existing_sub = await get_subscriber(session, stream_id, invitee_id)
    if existing_sub and existing_sub.accepted:
        raise AlreadySubscribedError("User is already subscribed to this stream")

    # Check for existing pending invitation
    existing_invite = (
        await session.exec(
            select(StreamInvitation).where(
                StreamInvitation.stream_id == stream_id,
                StreamInvitation.invitee_id == invitee_id,
                StreamInvitation.status == StreamInvitationStatus.PENDING,
            )
        )
    ).first()

    if existing_invite:
        # Update existing invitation
        existing_invite.inviter_id = inviter_id
        existing_invite.grant_read = grant_read
        existing_invite.grant_write = grant_write
        existing_invite.grant_invite = grant_invite
        existing_invite.message = message
        if expires_hours:
            existing_invite.expires_at = datetime.now(timezone.utc) + timedelta(
                hours=expires_hours
            )
        session.add(existing_invite)
        await session.commit()
        await session.refresh(existing_invite)
        return existing_invite

    expires_at = None
    if expires_hours:
        expires_at = datetime.now(timezone.utc) + timedelta(hours=expires_hours)

    invitation = StreamInvitation(
        stream_id=stream_id,
        inviter_id=inviter_id,
        invitee_id=invitee_id,
        grant_read=grant_read,
        grant_write=grant_write,
        grant_invite=grant_invite,
        message=message,
        expires_at=expires_at,
    )
    session.add(invitation)
    await session.commit()
    await session.refresh(invitation)

    if event_bus:
        await _emit_stream_event(
            event_bus=event_bus,
            event_type=EventType.STREAM_INVITATION_SENT,
            channel=f"events.user.{invitee_id}",
            data={
                "stream_id": stream_id,
                "slug": stream.slug,
                "stream_name": stream.name,
                "invitation_id": invitation.id,
                "inviter_id": inviter_id,
                "invitee_id": invitee_id,
                "message": message,
            },
            user_id=inviter_id,
            target_user_ids=[invitee_id],
        )

    return invitation


async def list_pending_invitations(
    session: AsyncSession,
    user_id: int,
) -> List[StreamInvitation]:
    """
    List pending stream invitations for a user.

    Args:
        session: Database session
        user_id: User ID

    Returns:
        List of pending StreamInvitation objects
    """
    # First, expire old invitations
    now = datetime.now(timezone.utc)
    expired = (
        await session.exec(
            select(StreamInvitation).where(
                StreamInvitation.status == StreamInvitationStatus.PENDING,
                StreamInvitation.expires_at != None,
                StreamInvitation.expires_at < now,
            )
        )
    ).all()

    for inv in expired:
        inv.status = StreamInvitationStatus.EXPIRED
        session.add(inv)

    if expired:
        await session.commit()

    return list(
        (
            await session.exec(
                select(StreamInvitation).where(
                    StreamInvitation.invitee_id == user_id,
                    StreamInvitation.status == StreamInvitationStatus.PENDING,
                )
            )
        ).all()
    )


async def accept_invitation(
    session: AsyncSession,
    invitation_id: int,
    user_id: int,
    event_bus: Optional[EventBus] = None,
) -> StreamSubscriber:
    """
    Accept a stream invitation.

    Args:
        session: Database session
        invitation_id: Invitation ID
        user_id: User ID accepting (must match invitee)
        event_bus: Optional EventBus for event emission

    Returns:
        Created StreamSubscriber

    Raises:
        InvitationNotFoundError: If invitation doesn't exist
        StreamPermissionError: If user is not the invitee
        InvitationExpiredError: If invitation has expired
        StreamMaxSubscribersError: If stream is at capacity
    """
    invitation = (
        await session.exec(
            select(StreamInvitation).where(StreamInvitation.id == invitation_id)
        )
    ).first()

    if not invitation:
        raise InvitationNotFoundError(f"Invitation {invitation_id} not found")

    if invitation.invitee_id != user_id:
        raise StreamPermissionError("User is not the invitation recipient")

    if invitation.status != StreamInvitationStatus.PENDING:
        raise InvitationExpiredError(f"Invitation is {invitation.status.value}")

    if invitation.expires_at and _normalize_datetime(
        invitation.expires_at
    ) < datetime.now(timezone.utc):
        invitation.status = StreamInvitationStatus.EXPIRED
        session.add(invitation)
        await session.commit()
        raise InvitationExpiredError("Invitation has expired")

    stream = await get_stream(session, stream_id=invitation.stream_id)
    if not stream:
        raise StreamNotFoundError("Stream no longer exists")

    # Check subscriber limit
    if stream.max_subscribers is not None:
        count = (
            await session.exec(
                select(StreamSubscriber).where(
                    StreamSubscriber.stream_id == stream.id,
                    StreamSubscriber.accepted == True,
                )
            )
        ).all()
        if len(count) >= stream.max_subscribers:
            raise StreamMaxSubscribersError("Stream has reached maximum subscribers")

    # Create or update subscriber
    existing_sub = await get_subscriber(session, stream.id, user_id)
    if existing_sub:
        existing_sub.can_read = invitation.grant_read
        existing_sub.can_write = invitation.grant_write
        existing_sub.can_invite = invitation.grant_invite
        existing_sub.accepted = True
        existing_sub.accepted_at = datetime.now(timezone.utc)
        sub = existing_sub
    else:
        sub = StreamSubscriber(
            stream_id=stream.id,
            user_id=user_id,
            can_read=invitation.grant_read,
            can_write=invitation.grant_write,
            can_invite=invitation.grant_invite,
            can_manage=False,
            invited_by_id=invitation.inviter_id,
            accepted=True,
            accepted_at=datetime.now(timezone.utc),
        )
        session.add(sub)

    # Update invitation
    invitation.status = StreamInvitationStatus.ACCEPTED
    invitation.responded_at = datetime.now(timezone.utc)
    session.add(invitation)

    await session.commit()
    await session.refresh(sub)

    if event_bus:
        await _emit_stream_event(
            event_bus=event_bus,
            event_type=EventType.STREAM_INVITATION_ACCEPTED,
            channel=f"streams.{stream.slug}.meta",
            data={
                "stream_id": stream.id,
                "slug": stream.slug,
                "invitation_id": invitation_id,
                "user_id": user_id,
                "inviter_id": invitation.inviter_id,
            },
            user_id=user_id,
            target_user_ids=[stream.owner_id, invitation.inviter_id, user_id],
        )

    return sub


async def decline_invitation(
    session: AsyncSession,
    invitation_id: int,
    user_id: int,
    event_bus: Optional[EventBus] = None,
) -> bool:
    """
    Decline a stream invitation.

    Args:
        session: Database session
        invitation_id: Invitation ID
        user_id: User ID declining
        event_bus: Optional EventBus for event emission

    Returns:
        True if declined

    Raises:
        InvitationNotFoundError: If invitation doesn't exist
        StreamPermissionError: If user is not the invitee
    """
    invitation = (
        await session.exec(
            select(StreamInvitation).where(StreamInvitation.id == invitation_id)
        )
    ).first()

    if not invitation:
        raise InvitationNotFoundError(f"Invitation {invitation_id} not found")

    if invitation.invitee_id != user_id:
        raise StreamPermissionError("User is not the invitation recipient")

    if invitation.status != StreamInvitationStatus.PENDING:
        return False

    invitation.status = StreamInvitationStatus.DECLINED
    invitation.responded_at = datetime.now(timezone.utc)
    session.add(invitation)
    await session.commit()

    if event_bus:
        stream = await get_stream(session, stream_id=invitation.stream_id)
        if stream:
            await _emit_stream_event(
                event_bus=event_bus,
                event_type=EventType.STREAM_INVITATION_DECLINED,
                channel=f"streams.{stream.slug}.meta",
                data={
                    "stream_id": stream.id,
                    "slug": stream.slug,
                    "invitation_id": invitation_id,
                    "user_id": user_id,
                },
                user_id=user_id,
                target_user_ids=[stream.owner_id, invitation.inviter_id],
            )

    return True


async def remove_subscriber(
    session: AsyncSession,
    stream_id: int,
    target_user_id: int,
    remover_user_id: int,
    event_bus: Optional[EventBus] = None,
) -> bool:
    """
    Remove (kick) a subscriber from a stream.

    Args:
        session: Database session
        stream_id: Stream ID
        target_user_id: User ID to remove
        remover_user_id: User ID doing the removal
        event_bus: Optional EventBus for event emission

    Returns:
        True if removed

    Raises:
        StreamNotFoundError: If stream doesn't exist
        StreamPermissionError: If remover lacks permission
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream:
        raise StreamNotFoundError(f"Stream {stream_id} not found")

    # Only owner or managers can kick
    if not await can_manage_stream(session, stream_id, remover_user_id):
        raise StreamPermissionError("User cannot remove subscribers from this stream")

    # Can't kick the owner
    if target_user_id == stream.owner_id:
        raise StreamPermissionError("Cannot remove stream owner")

    sub = await get_subscriber(session, stream_id, target_user_id)
    if not sub:
        return False

    await session.delete(sub)
    await session.commit()

    if event_bus:
        await _emit_stream_event(
            event_bus=event_bus,
            event_type=EventType.STREAM_SUBSCRIBER_REMOVED,
            channel=f"streams.{stream.slug}.meta",
            data={
                "stream_id": stream_id,
                "slug": stream.slug,
                "user_id": target_user_id,
                "removed_by": remover_user_id,
                "method": "kicked",
            },
            user_id=remover_user_id,
            target_user_ids=[stream.owner_id, target_user_id],
        )

    return True


async def update_subscriber_permissions(
    session: AsyncSession,
    stream_id: int,
    target_user_id: int,
    updater_user_id: int,
    can_read: Optional[bool] = None,
    can_write: Optional[bool] = None,
    can_invite: Optional[bool] = None,
    can_manage: Optional[bool] = None,
    event_bus: Optional[EventBus] = None,
) -> StreamSubscriber:
    """
    Update a subscriber's permissions.

    Args:
        session: Database session
        stream_id: Stream ID
        target_user_id: User ID to update
        updater_user_id: User ID making the update
        can_read: New read permission
        can_write: New write permission
        can_invite: New invite permission
        can_manage: New manage permission
        event_bus: Optional EventBus for event emission

    Returns:
        Updated StreamSubscriber

    Raises:
        StreamNotFoundError: If stream doesn't exist
        StreamPermissionError: If updater lacks permission
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream:
        raise StreamNotFoundError(f"Stream {stream_id} not found")

    if not await can_manage_stream(session, stream_id, updater_user_id):
        raise StreamPermissionError("User cannot manage this stream")

    sub = await get_subscriber(session, stream_id, target_user_id)
    if not sub:
        raise StreamNotFoundError(f"Subscriber not found")

    changes = {}
    if can_read is not None and can_read != sub.can_read:
        changes["can_read"] = {"old": sub.can_read, "new": can_read}
        sub.can_read = can_read
    if can_write is not None and can_write != sub.can_write:
        changes["can_write"] = {"old": sub.can_write, "new": can_write}
        sub.can_write = can_write
    if can_invite is not None and can_invite != sub.can_invite:
        changes["can_invite"] = {"old": sub.can_invite, "new": can_invite}
        sub.can_invite = can_invite
    if can_manage is not None and can_manage != sub.can_manage:
        changes["can_manage"] = {"old": sub.can_manage, "new": can_manage}
        sub.can_manage = can_manage

    if changes:
        session.add(sub)
        await session.commit()
        await session.refresh(sub)

        if event_bus:
            await _emit_stream_event(
                event_bus=event_bus,
                event_type=EventType.STREAM_SUBSCRIBER_PERMISSIONS_CHANGED,
                channel=f"streams.{stream.slug}.meta",
                data={
                    "stream_id": stream_id,
                    "slug": stream.slug,
                    "user_id": target_user_id,
                    "changed_by": updater_user_id,
                    "changes": changes,
                },
                user_id=updater_user_id,
                target_user_ids=[stream.owner_id, target_user_id],
            )

    return sub


async def list_subscribers(
    session: AsyncSession,
    stream_id: int,
    accepted_only: bool = True,
) -> List[StreamSubscriber]:
    """
    List subscribers of a stream.

    Args:
        session: Database session
        stream_id: Stream ID
        accepted_only: Only include accepted subscribers

    Returns:
        List of StreamSubscriber objects
    """
    query = select(StreamSubscriber).where(StreamSubscriber.stream_id == stream_id)
    if accepted_only:
        query = query.where(StreamSubscriber.accepted == True)
    return list((await session.exec(query)).all())


async def publish_to_stream(
    session: AsyncSession,
    stream_id: int,
    user_id: int,
    message: str,
    message_type: str = "text",
    metadata: Optional[dict] = None,
    event_bus: Optional[EventBus] = None,
) -> bool:
    """
    Publish a message to a stream.

    Args:
        session: Database session
        stream_id: Stream ID
        user_id: User ID publishing
        message: Message content
        message_type: Type of message (text, json, etc.)
        metadata: Optional message metadata
        event_bus: EventBus for event emission (required)

    Returns:
        True if published

    Raises:
        StreamNotFoundError: If stream doesn't exist
        StreamPermissionError: If user can't write to stream
    """
    stream = await get_stream(session, stream_id=stream_id)
    if not stream:
        raise StreamNotFoundError(f"Stream {stream_id} not found")

    if not stream.enabled:
        raise StreamPermissionError("Stream is disabled")

    if not await can_write_to_stream(session, stream_id, user_id):
        raise StreamPermissionError("User cannot publish to this stream")

    if event_bus:
        # Get subscriber user IDs for targeting
        subs = await list_subscribers(session, stream_id)
        target_ids = [s.user_id for s in subs]

        await _emit_stream_event(
            event_bus=event_bus,
            event_type=EventType.STREAM_MESSAGE,
            channel=f"streams.{stream.slug}",
            data={
                "stream_id": stream_id,
                "slug": stream.slug,
                "user_id": user_id,
                "message": message,
                "message_type": message_type,
                "metadata": metadata or {},
            },
            user_id=user_id,
            target_user_ids=target_ids,
        )
        return True

    return False
