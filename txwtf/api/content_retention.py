"""Content-retention policy API (see docs/DATA_RETENTION.md).

Admin endpoints manage the site-wide *local public* retention policy and the
*per-peer* retention policy for cached federated flows. User endpoints let each
account manage their own *private* (non-public) content retention horizon.

Policy application (the actual deletion sweep) runs in the background
:class:`ContentRetentionJobManager`; the admin sweep endpoint here triggers it
on demand.

NOTE: this module must NOT use ``from __future__ import annotations`` — FastAPI
needs live ``Annotated[..., Depends(...)]`` metadata to wire the JWT dependency.
"""

import logging
from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import content_retention
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.db import get_session

logger = logging.getLogger(__name__)

_ERROR_STATUS = {
    ErrorCode.InvalidInput: 400,
    ErrorCode.AccessDenied: 403,
    ErrorCode.SettingDoesntExist: 404,
}


class LocalPolicyUpdate(BaseModel):
    public_post_days: Optional[int] = None
    public_media_days: Optional[int] = None


class PeerPolicyUpdate(BaseModel):
    message_days: Optional[int] = None
    media_days: Optional[int] = None
    object_days: Optional[int] = None


class PrivatePolicyUpdate(BaseModel):
    post_days: Optional[int] = None
    media_days: Optional[int] = None


def get_content_retention_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Create the content-retention policy router (admin + user endpoints)."""
    from txwtf.api import JWTBearer, map_txwtf_errors
    from txwtf.core.storage import get_storage_backend

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)
    router = APIRouter(
        tags=["content-retention"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Forbidden"},
            404: {"description": "Not found"},
        },
    )

    # -- Admin: local public + per-peer policy ------------------------------

    @router.get("/admin/retention/content")
    async def get_content_policy(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Return the local public policy plus every configured peer policy."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.ContentRetentionGet],
            ) as session:
                return {
                    "local": await content_retention.get_local_policy(session),
                    "peers": await content_retention.list_peer_policies(session),
                }

    @router.put("/admin/retention/content/local")
    async def set_local_policy(
        body: LocalPolicyUpdate,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Update the site-wide local public retention policy (days; 0 = off)."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.ContentRetentionSet],
            ) as session:
                return await content_retention.set_local_policy(
                    session,
                    public_post_days=body.public_post_days,
                    public_media_days=body.public_media_days,
                )

    @router.get("/admin/retention/content/peer/{domain}")
    async def get_peer_policy(
        domain: str,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Return the retention policy for content cached from ``domain``."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.ContentRetentionGet],
            ) as session:
                return await content_retention.get_peer_policy(session, domain)

    @router.put("/admin/retention/content/peer/{domain}")
    async def set_peer_policy(
        domain: str,
        body: PeerPolicyUpdate,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Update the retention policy for content cached from ``domain``."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.ContentRetentionSet],
            ) as session:
                return await content_retention.set_peer_policy(
                    session,
                    domain,
                    message_days=body.message_days,
                    media_days=body.media_days,
                    object_days=body.object_days,
                )

    @router.post("/admin/retention/content/sweep")
    async def trigger_sweep(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Run every content-retention sweep immediately (admin)."""
        user_id = token_payload["user_id"]
        try:
            storage = get_storage_backend()
        except RuntimeError:
            storage = None
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.ContentRetentionSet],
            ) as session:
                return await content_retention.sweep_all(session, storage=storage)

    # -- User: private policy ----------------------------------------------

    @router.get("/user/retention/private")
    async def get_private_policy(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Return the caller's private (non-public) retention policy."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.ContentRetentionGetSelf],
            ) as session:
                return await content_retention.get_private_policy(session, user_id)

    @router.put("/user/retention/private")
    async def set_private_policy(
        body: PrivatePolicyUpdate,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Update the caller's private (non-public) retention policy."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=user_id,
                required_perms=[PermissionCode.ContentRetentionSetSelf],
            ) as session:
                return await content_retention.set_private_policy(
                    session,
                    user_id,
                    post_days=body.post_days,
                    media_days=body.media_days,
                )

    return router
