"""``GET/PUT /calls/policy``: the signed-in user's call and DM rules.

docs/roadmap/CALLS_AND_GUESTS.md section 4 (``txwtf.core.call_policy``). Any
signed-in user, a guest included, reads and sets only their own.
"""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine
from typing_extensions import Annotated

from txwtf.core import call_policy
from txwtf.core.db import SYSTEM_USER_ID, get_session


class DMRules(BaseModel):
    guests: Optional[str] = Field(default=None, description="allow or block")


class CallPolicyUpdate(BaseModel):
    """Any subset of the fields; those left out keep their values."""

    model_config = {"populate_by_name": True}

    from_: Optional[str] = Field(
        default=None, alias="from", description="everyone, accounts or contacts"
    )
    anonymous: Optional[str] = Field(default=None, description="allow or block")
    countries_mode: Optional[str] = Field(
        default=None, description="off, deny or allow"
    )
    countries: Optional[List[str]] = Field(
        default=None, max_length=call_policy.MAX_COUNTRIES
    )
    in_call: Optional[str] = Field(default=None, description="mutuals or busy")
    dms: Optional[DMRules] = None


def get_call_policy_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    from txwtf.api import JWTBearer

    router = APIRouter(tags=["calls"])

    @router.get("/policy", summary="My call and DM rules")
    async def get_policy(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ],
    ) -> Dict[str, Any]:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            policy = await call_policy.get_call_policy(
                session, token_payload["user_id"]
            )
            return call_policy.policy_view(policy)

    @router.put("/policy", summary="Set my call and DM rules")
    async def put_policy(
        body: CallPolicyUpdate,
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ],
    ) -> Dict[str, Any]:
        changes = body.model_dump(exclude_unset=True, by_alias=True)
        if body.dms is not None:
            changes["dms"] = body.dms.model_dump(exclude_unset=True)
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            before = call_policy.policy_view(
                await call_policy.get_call_policy(session, token_payload["user_id"])
            )
            try:
                policy = await call_policy.set_call_policy(
                    session, token_payload["user_id"], changes
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            view = call_policy.policy_view(policy)
            if view["in_call"] != before["in_call"]:
                # Mid-call, who sees "in a call" (or busy) changes now.
                from txwtf.core.call_presence import schedule_in_call_changed

                schedule_in_call_changed(session, token_payload["user_id"])
            return view

    return router
