"""
Notification API endpoints for TX.WTF.

Provides REST API endpoints for managing user notifications.
"""

from datetime import datetime
from typing import List, Optional
from typing_extensions import Annotated
import json

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core.db import get_session
from txwtf.core.model import NotificationType
from txwtf.core.notification import (
    get_notifications,
    get_unviewed_count,
    mark_notification_viewed,
    mark_all_viewed,
    delete_notification,
)
from txwtf.core.social import resolve_gone_notifications
from txwtf.core.errors import PermissionError
from txwtf.api.model import (
    ResponseSchema,
    NotificationResponse,
    NotificationListResponse,
    NotificationMarkViewedRequest,
    NotificationCountResponse,
)


def get_notification_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """
    Create the notification API router.

    Provides endpoints for managing user notifications:
    - List notifications with filtering
    - Get unviewed count
    - Mark notifications as viewed
    - Delete notifications
    """
    # Import here to avoid circular imports
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(
        prefix="/notifications",
        tags=["notifications"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
            404: {"description": "Not found"},
        },
    )

    def _notification_to_response(
        notification, gone_reason: Optional[str] = None
    ) -> NotificationResponse:
        """Convert a Notification model to NotificationResponse.

        ``gone_reason`` is set when the notification's target post/conversation
        has been deleted or expired (resolved from tombstone records).
        """
        extra_data = None
        if notification.extra_data:
            try:
                extra_data = json.loads(notification.extra_data)
            except json.JSONDecodeError:
                extra_data = None

        return NotificationResponse(
            id=notification.id,
            user_id=notification.user_id,
            notification_type=notification.notification_type.value,
            message=notification.message,
            viewed=notification.viewed,
            related_id=notification.related_id,
            related_type=notification.related_type,
            extra_data=extra_data,
            created_at=notification.created_at,
            viewed_at=notification.viewed_at,
            stale=gone_reason is not None,
            gone_reason=gone_reason,
        )

    @router.get(
        "/",
        response_model=NotificationListResponse,
    )
    async def api_list_notifications(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        viewed: Optional[bool] = Query(
            default=None, description="Filter by viewed status"
        ),
        notification_type: Optional[str] = Query(
            default=None, description="Filter by notification type"
        ),
        limit: int = Query(
            default=50, ge=1, le=200, description="Max results to return"
        ),
        offset: int = Query(default=0, ge=0, description="Results to skip"),
        user_id: Optional[int] = Query(
            default=None, description="User ID (admin only)"
        ),
    ) -> NotificationListResponse:
        """
        List notifications for the current user.

        Notifications are returned in descending order by creation time (newest first).
        Admins can specify a user_id to view another user's notifications.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                # Parse notification type if provided
                notif_type = None
                if notification_type:
                    try:
                        notif_type = NotificationType(notification_type)
                    except ValueError:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Invalid notification type: {notification_type}",
                        )

                # Get notifications
                target_user_id = user_id if user_id else token_payload["user_id"]
                notifications = await get_notifications(
                    session=session,
                    user_id=target_user_id,
                    viewed=viewed,
                    notification_type=notif_type,
                    limit=limit,
                    offset=offset,
                )

                # Get total count and unviewed count
                all_notifications = await get_notifications(
                    session=session,
                    user_id=target_user_id,
                    viewed=viewed,
                    notification_type=notif_type,
                    limit=10000,
                    offset=0,
                )
                total_count = len(all_notifications)

                unviewed_count = await get_unviewed_count(
                    session=session,
                    user_id=target_user_id,
                )

                # Resolve which notifications point at a now-gone post or
                # conversation (deleted/expired) from tombstone records so the
                # inbox can flag them stale instead of dead-linking.
                gone_map = await resolve_gone_notifications(session, notifications)

                return NotificationListResponse(
                    notifications=[
                        _notification_to_response(n, gone_map.get(n.id))
                        for n in notifications
                    ],
                    total_count=total_count,
                    unviewed_count=unviewed_count,
                    limit=limit,
                    offset=offset,
                )

    @router.get(
        "/count",
        response_model=NotificationCountResponse,
    )
    async def api_get_unviewed_count(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
        user_id: Optional[int] = Query(
            default=None, description="User ID (admin only)"
        ),
    ) -> NotificationCountResponse:
        """
        Get the count of unviewed notifications.

        This is a lightweight endpoint for updating the notification badge.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                target_user_id = user_id if user_id else token_payload["user_id"]
                count = await get_unviewed_count(
                    session=session,
                    user_id=target_user_id,
                )
                return NotificationCountResponse(unviewed_count=count)

    @router.post(
        "/viewed",
        response_model=ResponseSchema,
    )
    async def api_mark_notifications_viewed(
        request: NotificationMarkViewedRequest,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """
        Mark notifications as viewed.

        If notification_ids is empty or null, marks ALL unviewed notifications as viewed.
        """
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                if request.notification_ids:
                    # Mark specific notifications as viewed
                    count = 0
                    for notif_id in request.notification_ids:
                        result = await mark_notification_viewed(session, notif_id)
                        if result:
                            count += 1
                    return ResponseSchema(
                        message=f"Marked {count} notification(s) as viewed"
                    )
                else:
                    # Mark all as viewed
                    count = await mark_all_viewed(
                        session=session,
                        user_id=token_payload["user_id"],
                    )
                    return ResponseSchema(
                        message=f"Marked {count} notification(s) as viewed"
                    )

    @router.post(
        "/{notification_id}/viewed",
        response_model=NotificationResponse,
    )
    async def api_mark_notification_viewed(
        notification_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> NotificationResponse:
        """Mark a single notification as viewed."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                notification = await mark_notification_viewed(session, notification_id)
                if not notification:
                    raise HTTPException(
                        status_code=404, detail="Notification not found"
                    )
                return _notification_to_response(notification)

    @router.delete(
        "/{notification_id}",
        response_model=ResponseSchema,
    )
    async def api_delete_notification(
        notification_id: int,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> ResponseSchema:
        """Delete a notification."""
        async with map_txwtf_errors():
            async with get_session(engine, user_id=token_payload["user_id"]) as session:
                success = await delete_notification(session, notification_id)
                if not success:
                    raise HTTPException(
                        status_code=404, detail="Notification not found"
                    )
                return ResponseSchema(message="Notification deleted")

    return router
