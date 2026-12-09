"""``GET/PUT /admin/calls/settings``: the calls and guest settings.

docs/roadmap/CALLS_AND_GUESTS.md section 4 (C1d), read and written together
as the country policy is, with ``CallSettingsGet`` and ``CallSettingsSet``.

=================================  =======  ==================================
Setting                            Default
=================================  =======  ==================================
``calls.enabled``                  true     Calls at all.
``calls.allow_anonymous``          true     Guests may start calls and be rung.
``calls.max_members``              8        At most 8 (libcvc's limit).
``calls.ring_seconds``             45
``calls.relay_url``                none     The arisrv beside this instance;
                                            with none, calls are off.
``calls.history_days``             90       Older ended calls are deleted.
``guests.enabled``                 true     Guest sign-in at all.
``guests.offer_merge_on_signin``   true
``guests.idle_days``               30
=================================  =======  ==================================
"""

import logging
from typing import Any, Dict

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncEngine
from typing_extensions import Annotated

from txwtf.core import calls
from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session

logger = logging.getLogger(__name__)


def get_admin_calls_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    from txwtf.api import JWTBearer, map_txwtf_errors

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)
    router = APIRouter(tags=["calls"])

    @router.get("/admin/calls/settings", summary="Calls and guest settings")
    async def get_settings(
        token_payload: Annotated[dict, Depends(jwt)],
    ) -> Dict[str, Any]:
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.CallSettingsGet],
            ) as session:
                return await calls.admin_settings(session)

    @router.put("/admin/calls/settings", summary="Change calls and guest settings")
    async def put_settings(
        token_payload: Annotated[dict, Depends(jwt)],
        body: Dict[str, Any] = Body(
            ..., examples=[{"calls.relay_url": "wss://example.org/relay"}]
        ),
    ) -> Dict[str, Any]:
        """Any subset of the settings, by name. Takes effect at once."""
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.CallSettingsSet],
            ) as session:
                try:
                    result = await calls.set_admin_settings(session, body)
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc))
                logger.info(
                    "Calls settings set by user %s: %s",
                    token_payload["user_id"],
                    sorted(body),
                )
                return result

    return router
