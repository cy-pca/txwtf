"""``GET /settings/tree?prefix=``: a subtree of the settings tree, for admins.

docs/roadmap/LIBCVC_INTEGRATION.md section 3 (LC2). It lists every node at or
under ``prefix`` (the whole tree without one) as the settings service holds it
in memory: path, type, value as stored text, rev, owner, and when and by whom
it last changed. A secret's value is never listed; ``set`` says whether it has
one. Needs ``SettingRead`` and ``SettingList``, and lists only what state_acl
lets the caller read: not another user's ``users.<id>``, nor the service's own
keys.
"""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine
from typing_extensions import Annotated

from txwtf.core import settings, settings_schema
from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session


class SettingNode(BaseModel):
    path: str
    type: str
    value: Optional[str] = None
    secret: bool = False
    set: Optional[bool] = None  # a secret's: whether it has a value
    rev: int
    owner_id: Optional[int] = None
    modified_time: Optional[str] = None
    modified_by: Optional[int] = None


class SettingsTree(BaseModel):
    prefix: str
    nodes: List[SettingNode]


def node_out(n: settings.Node) -> Dict[str, Any]:
    return {
        "path": n.path,
        "type": n.type,
        "value": None if n.secret else n.value,
        "secret": n.secret,
        "set": n.secret_set if n.secret else None,
        "rev": n.rev,
        "owner_id": n.owner_id,
        "modified_time": n.modified_time.isoformat() if n.modified_time else None,
        "modified_by": n.modified_by,
    }


def get_settings_tree_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    from txwtf.api import JWTBearer, map_txwtf_errors

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)
    router = APIRouter(tags=["settings"])

    @router.get(
        "/settings/tree",
        response_model=SettingsTree,
        summary="List a subtree of the settings tree",
    )
    async def settings_tree(
        token_payload: Annotated[dict, Depends(jwt)],
        prefix: str = Query("", description="A dotted path; empty for the whole tree"),
    ) -> SettingsTree:
        if prefix:
            try:
                settings_schema.split(prefix)
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid settings path")
        async with map_txwtf_errors():
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.SettingRead, PermissionCode.SettingList],
            ) as session:
                s = await settings.loaded(session)
                who = await settings.principal(session)
                nodes = [
                    node_out(n)
                    for n in s.subtree(prefix)
                    if settings.acl_allows(s, who, n.path, "read")
                ]
        return SettingsTree(prefix=prefix, nodes=nodes)

    return router
