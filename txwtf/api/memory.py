"""Per-account bot memory API (see txwtf.core.memory).

``remember`` / ``recall`` / ``forget`` scoped to the authenticated account —
a bot manages only its OWN memory, so no admin permission is required and the
owner filter is the isolation boundary. This is the durable, queryable,
per-account "registry" memory backend atxcf-catx's RegistryDurableStore drops
in behind its MemoryStore seam (docs/roadmap/durable-bot-memory.md).

NOTE: this module must NOT use ``from __future__ import annotations`` —
FastAPI needs live ``Annotated[..., Depends(...)]`` metadata to wire the JWT
dependency (same constraint as content_retention.py).
"""

import logging
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import memory as memory_core
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_session

logger = logging.getLogger(__name__)

_ERROR_STATUS = {
    ErrorCode.InvalidInput: 400,
    ErrorCode.AccessDenied: 403,
}


class RememberRequest(BaseModel):
    subject_type: str  # user | thread | global
    subject_id: str
    slot: str  # upsert key: "summary" | "fact:<hash>" | ...
    kind: str  # fact | summary | preference | event
    content: str
    audience: str  # public | user:<id> | group:<convo>
    salience: float = 0.5
    source_ref: Optional[str] = None
    ttl: Optional[int] = None  # seconds; None = no expiry
    embedding: Optional[List[float]] = None


class RecallRequest(BaseModel):
    subject_type: str
    subject_id: str
    audiences: List[str]  # scopes allowed in the caller's current context
    kinds: Optional[List[str]] = None
    limit: int = 6
    query_embedding: Optional[List[float]] = None


class ForgetRequest(BaseModel):
    subject_type: str
    subject_id: str


def get_memory_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Create the per-account bot-memory router."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)
    router = APIRouter(
        prefix="/memory",
        tags=["memory"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Forbidden"},
        },
    )

    @router.post("/remember", summary="Store/upsert a memory for your account")
    async def remember(
        body: RememberRequest,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                row = await memory_core.remember(
                    session, user_id=user_id, **body.model_dump()
                )
                return {
                    "id": row.id,
                    "subject_type": row.subject_type,
                    "subject_id": row.subject_id,
                    "slot": row.slot,
                    "audience": row.audience,
                }

    @router.post("/recall", summary="Recall your memories about a subject")
    async def recall(
        body: RecallRequest,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                memories = await memory_core.recall(
                    session, user_id=user_id, **body.model_dump()
                )
                return {"memories": memories}

    @router.post("/forget", summary="Delete your memories about a subject")
    async def forget(
        body: ForgetRequest,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        user_id = token_payload["user_id"]
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(engine, user_id=user_id) as session:
                deleted = await memory_core.forget(
                    session, user_id=user_id, **body.model_dump()
                )
                return {"deleted": deleted}

    return router
