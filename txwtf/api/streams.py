"""
Stream API endpoints for TX.WTF.

Provides REST API endpoints for creating and managing user-owned event streams.
"""

from datetime import datetime
from typing import List, Optional
from typing_extensions import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.model import StreamVisibility, StreamInvitationStatus
from txwtf.core.streams import (
    create_stream,
    get_stream,
    update_stream,
    delete_stream,
    list_streams,
    list_public_streams,
    search_public_streams,
    DISCOVERABLE_VISIBILITIES,
    can_access_stream,
    can_manage_stream,
    subscribe_to_stream,
    unsubscribe_from_stream,
    invite_to_stream,
    list_pending_invitations,
    accept_invitation,
    decline_invitation,
    remove_subscriber,
    update_subscriber_permissions,
    list_subscribers,
    publish_to_stream,
    get_subscriber,
    StreamError,
    StreamNotFoundError,
    StreamPermissionError,
    StreamSlugExistsError,
    StreamMaxSubscribersError,
    InvitationNotFoundError,
    InvitationExpiredError,
    AlreadySubscribedError,
)
from txwtf.core.events import EventBus, get_event_bus
from txwtf.api.model import (
    ResponseSchema,
    StreamCreateRequest,
    StreamUpdateRequest,
    StreamResponse,
    StreamInviteRequest,
    StreamInvitationResponse,
    StreamSubscriberResponse,
    SubscriberPermissionsRequest,
    StreamPublishRequest,
)


def get_stream_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """
    Create the stream API router.

    Provides endpoints for user-created event streams:
    - Stream CRUD: Create, read, update, delete streams
    - Subscriptions: Subscribe/unsubscribe from streams
    - Invitations: Invite users, accept/decline invitations
    - Publishing: Publish messages to streams
    """
    # Import here to avoid circular imports
    from txwtf.api import JWTBearer, JWTBearerOptional, map_txwtf_errors

    router = APIRouter(
        prefix="/streams",
        tags=["streams"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
            404: {"description": "Not found"},
        },
    )

    async def _discovery_response(session, stream, user_id) -> StreamResponse:
        """Response for a stream found by discovery (``/public``, ``/search``),
        annotated for the (possibly anonymous) viewer."""
        subs = await list_subscribers(session, stream.id)
        is_subscribed = False
        if user_id:
            sub = await get_subscriber(session, stream.id, user_id)
            is_subscribed = sub is not None and sub.accepted

        return StreamResponse(
            id=stream.id,
            name=stream.name,
            slug=stream.slug,
            description=stream.description,
            owner_id=stream.owner_id,
            owner_group_id=stream.owner_group_id,
            visibility=stream.visibility.value,
            max_subscribers=stream.max_subscribers,
            message_retention_hours=stream.message_retention_hours,
            allow_anonymous_read=stream.allow_anonymous_read,
            enabled=stream.enabled,
            created_at=stream.created_at,
            updated_at=stream.updated_at,
            subscriber_count=len(subs),
            is_owner=(stream.owner_id == user_id) if user_id else False,
            is_subscribed=is_subscribed,
        )

    # =========================================================================
    # Stream CRUD Endpoints
    # =========================================================================

    @router.post(
        "/",
        response_model=StreamResponse,
    )
    async def api_create_stream(
        request: StreamCreateRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> StreamResponse:
        """Create a new user-owned stream."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                try:
                    visibility = StreamVisibility(request.visibility)
                except ValueError:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid visibility: {request.visibility}",
                    )

                event_bus = get_event_bus()

                try:
                    stream = await create_stream(
                        session=session,
                        owner_id=token_payload["user_id"],
                        name=request.name,
                        slug=request.slug,
                        description=request.description,
                        visibility=visibility,
                        owner_group_id=request.owner_group_id,
                        max_subscribers=request.max_subscribers,
                        message_retention_hours=request.message_retention_hours,
                        allow_anonymous_read=request.allow_anonymous_read,
                        event_bus=event_bus,
                    )
                except StreamSlugExistsError as e:
                    raise HTTPException(status_code=400, detail=str(e))

                return StreamResponse(
                    id=stream.id,
                    name=stream.name,
                    slug=stream.slug,
                    description=stream.description,
                    owner_id=stream.owner_id,
                    owner_group_id=stream.owner_group_id,
                    visibility=stream.visibility.value,
                    max_subscribers=stream.max_subscribers,
                    message_retention_hours=stream.message_retention_hours,
                    allow_anonymous_read=stream.allow_anonymous_read,
                    enabled=stream.enabled,
                    created_at=stream.created_at,
                    updated_at=stream.updated_at,
                    subscriber_count=1,  # Owner is auto-subscribed
                    is_owner=True,
                    is_subscribed=True,
                )

    # -------------------------------------------------------------------------
    # Literal sub-paths (``/public``, ``/search``, ``/invitations``) must be
    # registered before ``GET /{stream_id}``: Starlette matches routes in
    # registration order, so the parameterized route would otherwise capture
    # them and the ``int`` path parameter would reject the request with 422.
    # -------------------------------------------------------------------------

    @router.get(
        "/public",
        response_model=List[StreamResponse],
    )
    async def api_list_public_streams(
        token_payload: Annotated[
            dict, Depends(JWTBearerOptional(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[StreamResponse]:
        """List all public streams."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user_id = token_payload.get("user_id") if token_payload else None

                streams = await list_public_streams(session)
                return [
                    await _discovery_response(session, stream, user_id)
                    for stream in streams
                ]

    @router.get(
        "/search",
        response_model=List[StreamResponse],
    )
    async def api_search_streams(
        query: Optional[str] = Query(default=None, max_length=100),
        visibility: Optional[str] = None,
        token_payload: Annotated[
            dict, Depends(JWTBearerOptional(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[StreamResponse]:
        """Search discoverable (public / anonymous) streams by name, slug or
        description. The Python and JS clients both call
        ``GET /streams/search?query=&visibility=``."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user_id = token_payload.get("user_id") if token_payload else None

                vis_filter = None
                if visibility:
                    try:
                        vis_filter = StreamVisibility(visibility)
                    except ValueError:
                        raise HTTPException(
                            status_code=400, detail=f"Invalid visibility: {visibility}"
                        )
                    if vis_filter not in DISCOVERABLE_VISIBILITIES:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Visibility {visibility} is not searchable",
                        )

                streams = await search_public_streams(
                    session, query=query, visibility=vis_filter
                )
                return [
                    await _discovery_response(session, stream, user_id)
                    for stream in streams
                ]

    @router.get(
        "/invitations",
        response_model=List[StreamInvitationResponse],
    )
    async def api_list_invitations(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[StreamInvitationResponse]:
        """List pending stream invitations for current user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                invitations = await list_pending_invitations(
                    session, token_payload["user_id"]
                )

                results = []
                for inv in invitations:
                    stream = await get_stream(session, stream_id=inv.stream_id)
                    if stream:
                        results.append(
                            StreamInvitationResponse(
                                id=inv.id,
                                stream_id=inv.stream_id,
                                stream_name=stream.name,
                                stream_slug=stream.slug,
                                inviter_id=inv.inviter_id,
                                invitee_id=inv.invitee_id,
                                grant_read=inv.grant_read,
                                grant_write=inv.grant_write,
                                grant_invite=inv.grant_invite,
                                message=inv.message,
                                status=inv.status.value,
                                expires_at=inv.expires_at,
                                created_at=inv.created_at,
                                responded_at=inv.responded_at,
                            )
                        )

                return results

    @router.get(
        "/{stream_id}",
        response_model=StreamResponse,
    )
    async def api_get_stream(
        stream_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearerOptional(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> StreamResponse:
        """Get stream details."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user_id = token_payload.get("user_id") if token_payload else None

                stream = await get_stream(session, stream_id=stream_id)
                if not stream:
                    raise HTTPException(status_code=404, detail="Stream not found")

                if not await can_access_stream(session, stream_id, user_id):
                    raise HTTPException(status_code=403, detail="Access denied")

                subs = await list_subscribers(session, stream_id)
                is_subscribed = False
                if user_id:
                    sub = await get_subscriber(session, stream_id, user_id)
                    is_subscribed = sub is not None and sub.accepted

                return StreamResponse(
                    id=stream.id,
                    name=stream.name,
                    slug=stream.slug,
                    description=stream.description,
                    owner_id=stream.owner_id,
                    owner_group_id=stream.owner_group_id,
                    visibility=stream.visibility.value,
                    max_subscribers=stream.max_subscribers,
                    message_retention_hours=stream.message_retention_hours,
                    allow_anonymous_read=stream.allow_anonymous_read,
                    enabled=stream.enabled,
                    created_at=stream.created_at,
                    updated_at=stream.updated_at,
                    subscriber_count=len(subs),
                    is_owner=(stream.owner_id == user_id) if user_id else False,
                    is_subscribed=is_subscribed,
                )

    @router.put(
        "/{stream_id}",
        response_model=StreamResponse,
    )
    async def api_update_stream(
        stream_id: int,
        request: StreamUpdateRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> StreamResponse:
        """Update stream settings."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                visibility = None
                if request.visibility:
                    try:
                        visibility = StreamVisibility(request.visibility)
                    except ValueError:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Invalid visibility: {request.visibility}",
                        )

                event_bus = get_event_bus()

                try:
                    stream = await update_stream(
                        session=session,
                        stream_id=stream_id,
                        user_id=token_payload["user_id"],
                        name=request.name,
                        description=request.description,
                        visibility=visibility,
                        max_subscribers=request.max_subscribers,
                        message_retention_hours=request.message_retention_hours,
                        allow_anonymous_read=request.allow_anonymous_read,
                        enabled=request.enabled,
                        event_bus=event_bus,
                    )
                except StreamNotFoundError:
                    raise HTTPException(status_code=404, detail="Stream not found")
                except StreamPermissionError as e:
                    raise HTTPException(status_code=403, detail=str(e))

                subs = await list_subscribers(session, stream_id)

                return StreamResponse(
                    id=stream.id,
                    name=stream.name,
                    slug=stream.slug,
                    description=stream.description,
                    owner_id=stream.owner_id,
                    owner_group_id=stream.owner_group_id,
                    visibility=stream.visibility.value,
                    max_subscribers=stream.max_subscribers,
                    message_retention_hours=stream.message_retention_hours,
                    allow_anonymous_read=stream.allow_anonymous_read,
                    enabled=stream.enabled,
                    created_at=stream.created_at,
                    updated_at=stream.updated_at,
                    subscriber_count=len(subs),
                    is_owner=True,
                    is_subscribed=True,
                )

    @router.delete(
        "/{stream_id}",
        response_model=ResponseSchema,
    )
    async def api_delete_stream(
        stream_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Delete a stream."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                event_bus = get_event_bus()

                try:
                    await delete_stream(
                        session=session,
                        stream_id=stream_id,
                        user_id=token_payload["user_id"],
                        event_bus=event_bus,
                    )
                except StreamNotFoundError:
                    raise HTTPException(status_code=404, detail="Stream not found")
                except StreamPermissionError as e:
                    raise HTTPException(status_code=403, detail=str(e))

                return ResponseSchema(message="Stream deleted")

    # =========================================================================
    # Stream Discovery Endpoints
    # =========================================================================

    @router.get(
        "/",
        response_model=List[StreamResponse],
    )
    async def api_list_streams(
        visibility: Optional[str] = None,
        owned_only: bool = False,
        subscribed_only: bool = False,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[StreamResponse]:
        """List streams accessible to the current user."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                vis_filter = None
                if visibility:
                    try:
                        vis_filter = StreamVisibility(visibility)
                    except ValueError:
                        raise HTTPException(
                            status_code=400, detail=f"Invalid visibility: {visibility}"
                        )

                streams = await list_streams(
                    session=session,
                    user_id=token_payload["user_id"],
                    visibility=vis_filter,
                    owned_only=owned_only,
                    subscribed_only=subscribed_only,
                )

                viewer_id = token_payload["user_id"]
                results = []
                for stream in streams:
                    # ``list_streams`` does not enforce visibility, so a plain
                    # listing would leak PRIVATE/GROUP streams the caller cannot
                    # see. Filter each stream through the same per-item access
                    # check used by ``GET /streams/{id}`` (public, owned, or
                    # group-member / subscribed) before exposing it.
                    if not await can_access_stream(session, stream.id, viewer_id):
                        continue

                    subs = await list_subscribers(session, stream.id)
                    sub = await get_subscriber(
                        session, stream.id, token_payload["user_id"]
                    )

                    results.append(
                        StreamResponse(
                            id=stream.id,
                            name=stream.name,
                            slug=stream.slug,
                            description=stream.description,
                            owner_id=stream.owner_id,
                            owner_group_id=stream.owner_group_id,
                            visibility=stream.visibility.value,
                            max_subscribers=stream.max_subscribers,
                            message_retention_hours=stream.message_retention_hours,
                            allow_anonymous_read=stream.allow_anonymous_read,
                            enabled=stream.enabled,
                            created_at=stream.created_at,
                            updated_at=stream.updated_at,
                            subscriber_count=len(subs),
                            is_owner=stream.owner_id == token_payload["user_id"],
                            is_subscribed=sub is not None and sub.accepted,
                        )
                    )

                return results

    # =========================================================================
    # Subscription Endpoints
    # =========================================================================

    @router.post(
        "/{stream_id}/subscribe",
        response_model=ResponseSchema,
    )
    async def api_subscribe_to_stream(
        stream_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Subscribe to a stream (for public streams)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                event_bus = get_event_bus()

                try:
                    await subscribe_to_stream(
                        session=session,
                        stream_id=stream_id,
                        user_id=token_payload["user_id"],
                        event_bus=event_bus,
                    )
                except StreamNotFoundError:
                    raise HTTPException(status_code=404, detail="Stream not found")
                except StreamPermissionError as e:
                    raise HTTPException(status_code=403, detail=str(e))
                except AlreadySubscribedError:
                    raise HTTPException(status_code=400, detail="Already subscribed")
                except StreamMaxSubscribersError:
                    raise HTTPException(status_code=400, detail="Stream at capacity")

                return ResponseSchema(message="Subscribed to stream")

    @router.delete(
        "/{stream_id}/subscribe",
        response_model=ResponseSchema,
    )
    async def api_unsubscribe_from_stream(
        stream_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Unsubscribe from a stream."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                event_bus = get_event_bus()

                try:
                    await unsubscribe_from_stream(
                        session=session,
                        stream_id=stream_id,
                        user_id=token_payload["user_id"],
                        event_bus=event_bus,
                    )
                except StreamNotFoundError:
                    raise HTTPException(status_code=404, detail="Stream not found")
                except StreamPermissionError as e:
                    raise HTTPException(status_code=403, detail=str(e))

                return ResponseSchema(message="Unsubscribed from stream")

    @router.get(
        "/{stream_id}/subscribers",
        response_model=List[StreamSubscriberResponse],
    )
    async def api_list_subscribers(
        stream_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> List[StreamSubscriberResponse]:
        """List stream subscribers (owner/manager only)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                stream = await get_stream(session, stream_id=stream_id)
                if not stream:
                    raise HTTPException(status_code=404, detail="Stream not found")

                if not await can_manage_stream(
                    session, stream_id, token_payload["user_id"]
                ):
                    raise HTTPException(status_code=403, detail="Access denied")

                subs = await list_subscribers(session, stream_id, accepted_only=False)

                return [
                    StreamSubscriberResponse(
                        id=sub.id,
                        stream_id=sub.stream_id,
                        user_id=sub.user_id,
                        can_read=sub.can_read,
                        can_write=sub.can_write,
                        can_invite=sub.can_invite,
                        can_manage=sub.can_manage,
                        invited_by_id=sub.invited_by_id,
                        invited_at=sub.invited_at,
                        accepted=sub.accepted,
                        accepted_at=sub.accepted_at,
                    )
                    for sub in subs
                ]

    # =========================================================================
    # Invitation Endpoints
    # =========================================================================

    @router.post(
        "/{stream_id}/invite",
        response_model=ResponseSchema,
    )
    async def api_invite_to_stream(
        stream_id: int,
        request: StreamInviteRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Invite a user to join a stream."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                event_bus = get_event_bus()

                try:
                    await invite_to_stream(
                        session=session,
                        stream_id=stream_id,
                        inviter_id=token_payload["user_id"],
                        invitee_id=request.user_id,
                        grant_read=request.grant_read,
                        grant_write=request.grant_write,
                        grant_invite=request.grant_invite,
                        message=request.message,
                        expires_hours=request.expires_hours,
                        event_bus=event_bus,
                    )
                except StreamNotFoundError:
                    raise HTTPException(status_code=404, detail="Stream not found")
                except StreamPermissionError as e:
                    raise HTTPException(status_code=403, detail=str(e))
                except AlreadySubscribedError:
                    raise HTTPException(
                        status_code=400, detail="User already subscribed"
                    )

                return ResponseSchema(message="Invitation sent")

    @router.post(
        "/invitations/{invitation_id}/accept",
        response_model=ResponseSchema,
    )
    async def api_accept_invitation(
        invitation_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Accept a stream invitation."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                event_bus = get_event_bus()

                try:
                    await accept_invitation(
                        session=session,
                        invitation_id=invitation_id,
                        user_id=token_payload["user_id"],
                        event_bus=event_bus,
                    )
                except InvitationNotFoundError:
                    raise HTTPException(status_code=404, detail="Invitation not found")
                except StreamPermissionError as e:
                    raise HTTPException(status_code=403, detail=str(e))
                except InvitationExpiredError as e:
                    raise HTTPException(status_code=400, detail=str(e))
                except StreamMaxSubscribersError:
                    raise HTTPException(status_code=400, detail="Stream at capacity")

                return ResponseSchema(message="Invitation accepted")

    @router.post(
        "/invitations/{invitation_id}/decline",
        response_model=ResponseSchema,
    )
    async def api_decline_invitation(
        invitation_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Decline a stream invitation."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                event_bus = get_event_bus()

                try:
                    await decline_invitation(
                        session=session,
                        invitation_id=invitation_id,
                        user_id=token_payload["user_id"],
                        event_bus=event_bus,
                    )
                except InvitationNotFoundError:
                    raise HTTPException(status_code=404, detail="Invitation not found")
                except StreamPermissionError as e:
                    raise HTTPException(status_code=403, detail=str(e))

                return ResponseSchema(message="Invitation declined")

    # =========================================================================
    # Subscriber Permission Management
    # =========================================================================

    @router.put(
        "/{stream_id}/subscribers/{user_id}/permissions",
        response_model=StreamSubscriberResponse,
    )
    async def api_update_subscriber_permissions(
        stream_id: int,
        user_id: int,
        request: SubscriberPermissionsRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> StreamSubscriberResponse:
        """Update a subscriber's permissions."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                event_bus = get_event_bus()

                try:
                    sub = await update_subscriber_permissions(
                        session=session,
                        stream_id=stream_id,
                        target_user_id=user_id,
                        updater_user_id=token_payload["user_id"],
                        can_read=request.can_read,
                        can_write=request.can_write,
                        can_invite=request.can_invite,
                        can_manage=request.can_manage,
                        event_bus=event_bus,
                    )
                except StreamNotFoundError as e:
                    raise HTTPException(status_code=404, detail=str(e))
                except StreamPermissionError as e:
                    raise HTTPException(status_code=403, detail=str(e))

                return StreamSubscriberResponse(
                    id=sub.id,
                    stream_id=sub.stream_id,
                    user_id=sub.user_id,
                    can_read=sub.can_read,
                    can_write=sub.can_write,
                    can_invite=sub.can_invite,
                    can_manage=sub.can_manage,
                    invited_by_id=sub.invited_by_id,
                    invited_at=sub.invited_at,
                    accepted=sub.accepted,
                    accepted_at=sub.accepted_at,
                )

    @router.delete(
        "/{stream_id}/subscribers/{user_id}",
        response_model=ResponseSchema,
    )
    async def api_remove_subscriber(
        stream_id: int,
        user_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Remove a subscriber from a stream (kick)."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                event_bus = get_event_bus()

                try:
                    await remove_subscriber(
                        session=session,
                        stream_id=stream_id,
                        target_user_id=user_id,
                        remover_user_id=token_payload["user_id"],
                        event_bus=event_bus,
                    )
                except StreamNotFoundError:
                    raise HTTPException(status_code=404, detail="Stream not found")
                except StreamPermissionError as e:
                    raise HTTPException(status_code=403, detail=str(e))

                return ResponseSchema(message="Subscriber removed")

    # =========================================================================
    # Publishing Endpoint
    # =========================================================================

    @router.post(
        "/{stream_id}/publish",
        response_model=ResponseSchema,
    )
    async def api_publish_to_stream(
        stream_id: int,
        request: StreamPublishRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Publish a message to a stream."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                event_bus = get_event_bus()

                if not event_bus:
                    raise HTTPException(
                        status_code=500, detail="Event bus not available"
                    )

                try:
                    await publish_to_stream(
                        session=session,
                        stream_id=stream_id,
                        user_id=token_payload["user_id"],
                        message=request.message,
                        message_type=request.message_type,
                        metadata=request.extra,
                        event_bus=event_bus,
                    )
                except StreamNotFoundError:
                    raise HTTPException(status_code=404, detail="Stream not found")
                except StreamPermissionError as e:
                    raise HTTPException(status_code=403, detail=str(e))

                return ResponseSchema(message="Message published")

    return router
