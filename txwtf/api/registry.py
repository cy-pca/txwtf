"""
Registry API endpoints for TX.WTF.

Provides REST API endpoints for CRUD operations on the hierarchical registry.
The registry is addressed using URL path segments, like:
    /registry/app/config/theme
"""

import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine
from typing_extensions import Annotated

logger = logging.getLogger(__name__)


# =============================================================================
# Authorization / DoS-hardening constants
# =============================================================================

# Registry is addressed as a hierarchical tree. Every non-admin caller is
# confined to their own subtree rooted at ``users/<user_id>/`` so one user can
# never read, write, or delete another user's (or a shared/root) key. Admins
# (``User.is_admin`` or the system user id 0) may address the whole tree,
# including shared/root paths.
USER_NAMESPACE_ROOT = "users"

# ``_find`` walks the tree with a caller-supplied regex; both the traversal
# depth and the pattern are attacker-controlled and hit Redis, so they are
# capped to bound the work an authenticated caller can trigger.
MAX_FIND_DEPTH = 16
MAX_PATTERN_LENGTH = 256


# =============================================================================
# Request/Response Models
# =============================================================================


class RegistryValueRequest(BaseModel):
    """Request model for setting a registry value."""

    value: Any
    expire: int = 0  # TTL in seconds, 0 = no expiry


class RegistryValueResponse(BaseModel):
    """Response model for registry value operations."""

    path: str
    value: Any
    exists: bool = True


class RegistryChildrenResponse(BaseModel):
    """Response model for listing registry children."""

    path: str
    children: List[str]


class RegistryFindRequest(BaseModel):
    """Request model for searching the registry."""

    pattern: str = Field(default=".*", max_length=MAX_PATTERN_LENGTH)
    depth: int = Field(default=MAX_FIND_DEPTH, ge=0, le=MAX_FIND_DEPTH)


class RegistryFindResponse(BaseModel):
    """Response model for registry search results."""

    path: str
    matches: List[List[str]]


class RegistryDeleteResponse(BaseModel):
    """Response model for delete operations."""

    path: str
    deleted: bool


class RegistryIncrementRequest(BaseModel):
    """Request model for incrementing a value."""

    amount: Union[int, float] = 1


class RegistryIncrementResponse(BaseModel):
    """Response model for increment operations."""

    path: str
    new_value: Any


# =============================================================================
# Authorization helpers
# =============================================================================


async def _registry_is_admin(engine: AsyncEngine, user_id: int) -> bool:
    """Return ``True`` if ``user_id`` may address the whole registry tree.

    The system user (id 0) and any ``User.is_admin`` account qualify. Unlike
    :func:`txwtf.core.user_has_permission`, this deliberately does *not* grant
    access when no permission groups exist yet -- registry writes must never
    silently open up to every caller during initial setup.
    """
    if user_id == 0:
        return True
    from sqlalchemy import select as sa_select

    from txwtf.core.db import get_session, SYSTEM_USER_ID
    from txwtf.core.model import User

    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        result = await session.execute(sa_select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        return bool(user is not None and user.is_admin)


async def _authorize_registry(
    engine: AsyncEngine,
    token_payload: Optional[dict],
    keys: Tuple[str, ...],
) -> bool:
    """Authorize a registry operation on ``keys`` for the caller.

    Authentication is mandatory. Admins may address any path (returns True).
    Every other caller is confined to their own ``users/<user_id>/`` subtree;
    anything else -- including root/shared paths -- raises 403. Returns whether
    the caller is an admin so callers can widen behavior if needed.
    """
    if not token_payload or token_payload.get("user_id") is None:
        raise HTTPException(status_code=401, detail="Authentication required")

    user_id = token_payload["user_id"]
    if await _registry_is_admin(engine, user_id):
        return True

    namespace = (USER_NAMESPACE_ROOT, str(user_id))
    if tuple(keys[: len(namespace)]) != namespace:
        raise HTTPException(
            status_code=403,
            detail=(
                "Access denied: callers may only address their own registry "
                "namespace (users/<user_id>/...)"
            ),
        )
    return False


def _validate_find(request: "RegistryFindRequest") -> Tuple[str, int]:
    """Clamp/validate ``_find`` params to bound Redis traversal + regex cost.

    Returns a ``(pattern, depth)`` pair with ``depth`` clamped to
    ``[0, MAX_FIND_DEPTH]`` and the pattern length-limited and confirmed to be a
    compilable regex (a malformed or oversized pattern is a 400).
    """
    depth = request.depth if request.depth is not None else MAX_FIND_DEPTH
    depth = max(0, min(int(depth), MAX_FIND_DEPTH))

    pattern = request.pattern if request.pattern is not None else ".*"
    if len(pattern) > MAX_PATTERN_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"pattern too long (max {MAX_PATTERN_LENGTH} characters)",
        )
    try:
        re.compile(pattern)
    except re.error as exc:
        raise HTTPException(status_code=400, detail=f"invalid pattern: {exc}")
    return pattern, depth


# =============================================================================
# Router Factory
# =============================================================================


def get_registry_router(
    engine: AsyncEngine = None,
    jwt_secret: str = None,
    jwt_algorithm: str = None,
    redis_url: str = "redis://localhost:6379/0",
    require_auth: bool = True,
) -> APIRouter:
    """
    Create the registry API router.

    Provides endpoints for hierarchical registry CRUD:
    - GET /registry/{path:path} - Get value at path
    - PUT /registry/{path:path} - Set value at path
    - DELETE /registry/{path:path} - Delete value at path
    - GET /registry/{path:path}/_children - List children
    - POST /registry/{path:path}/_find - Find matching keys
    - POST /registry/{path:path}/_inc - Increment numeric value

    Args:
        engine: Database engine (for auth)
        jwt_secret: JWT secret for auth
        jwt_algorithm: JWT algorithm
        redis_url: Redis URL for registry backend
    """
    # Import here to avoid circular imports
    from txwtf.api import JWTBearer, map_txwtf_errors
    from txwtf.core.registry import (
        get_registry,
        set_registry,
        has_registry,
        remove_registry,
        list_registry,
        find_registry,
        inc_registry,
        init_registry,
        RegistryClient,
    )

    router = APIRouter(
        prefix="/registry",
        tags=["registry"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
            404: {"description": "Not found"},
        },
    )

    # Registry client singleton for this router
    _client: Optional[RegistryClient] = None

    async def get_registry_client() -> RegistryClient:
        """Get or create the registry client."""
        nonlocal _client
        if _client is None:
            _client = await RegistryClient.create(redis_url)
        return _client

    def path_to_keys(path: str) -> tuple:
        """Convert URL path to registry key tuple."""
        if not path or path == "/":
            return ()
        # Remove leading/trailing slashes and split
        parts = path.strip("/").split("/")
        # Filter out empty parts and special endpoints
        return tuple(p for p in parts if p and not p.startswith("_"))

    # =========================================================================
    # Special Endpoints (MUST be defined BEFORE catch-all path routes!)
    # =========================================================================

    @router.get(
        "/_children",
        response_model=RegistryChildrenResponse,
        summary="List root children",
        description="List immediate children at the root level.",
    )
    async def api_list_root_children(
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RegistryChildrenResponse:
        """List children at the root (admin only)."""
        async with map_txwtf_errors():
            # Root listing exposes every top-level namespace, so it is
            # admin-only; regular callers operate inside their own subtree.
            await _authorize_registry(engine, token_payload, ())
            client = await get_registry_client()
            children = await list_registry(client=client)

            return RegistryChildrenResponse(
                path="/",
                children=sorted([str(c) for c in children]),
            )

    @router.post(
        "/_find",
        response_model=RegistryFindResponse,
        summary="Find in registry",
        description="Search for keys matching a pattern starting from root.",
    )
    async def api_find_root(
        request: RegistryFindRequest = Body(...),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RegistryFindResponse:
        """Find keys matching pattern from root (admin only)."""
        async with map_txwtf_errors():
            # Searching from the root can enumerate the whole tree, so it is
            # admin-only; regular callers use ``/registry/users/<id>/_find``.
            await _authorize_registry(engine, token_payload, ())
            pattern, depth = _validate_find(request)
            client = await get_registry_client()
            matches = await find_registry(
                pattern=pattern,
                depth=depth,
                client=client,
            )

            return RegistryFindResponse(
                path="/",
                matches=matches,
            )

    @router.post(
        "/_inc",
        response_model=RegistryIncrementResponse,
        summary="Increment root value",
        description="Increment a numeric value at root (not typically used).",
    )
    async def api_increment_root(
        request: RegistryIncrementRequest = Body(...),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RegistryIncrementResponse:
        """Increment a value at root."""
        async with map_txwtf_errors():
            raise HTTPException(status_code=400, detail="Cannot increment at root path")

    # =========================================================================
    # CRUD Endpoints (catch-all routes MUST come after specific routes!)
    # =========================================================================

    @router.get(
        "/{path:path}",
        response_model=RegistryValueResponse,
        summary="Get registry value",
        description="Get the value at the specified path. Returns the subtree if path points to a container.",
    )
    async def api_get_registry(
        path: str = Path(..., description="Registry path (e.g., 'app/config/theme')"),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RegistryValueResponse:
        """Get a value from the registry."""
        async with map_txwtf_errors():
            client = await get_registry_client()
            keys = path_to_keys(path)

            # Check if this is a special endpoint that slipped through
            if (
                path.endswith("/_children")
                or path.endswith("/_find")
                or path.endswith("/_inc")
            ):
                raise HTTPException(
                    status_code=400, detail="Invalid path - contains reserved suffix"
                )

            await _authorize_registry(engine, token_payload, keys)

            exists = await has_registry(*keys, client=client) if keys else True
            value = await get_registry(*keys, client=client) if exists else None

            return RegistryValueResponse(
                path="/" + "/".join(str(k) for k in keys),
                value=value,
                exists=exists,
            )

    @router.put(
        "/{path:path}",
        response_model=RegistryValueResponse,
        summary="Set registry value",
        description="Set the value at the specified path. Creates intermediate keys as needed.",
    )
    async def api_set_registry(
        path: str = Path(..., description="Registry path (e.g., 'app/config/theme')"),
        request: RegistryValueRequest = Body(...),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RegistryValueResponse:
        """Set a value in the registry."""
        async with map_txwtf_errors():
            client = await get_registry_client()
            keys = path_to_keys(path)

            if not keys:
                raise HTTPException(
                    status_code=400, detail="Cannot set value at root path"
                )

            await _authorize_registry(engine, token_payload, keys)

            await set_registry(
                *keys, request.value, expire=request.expire, client=client
            )

            return RegistryValueResponse(
                path="/" + "/".join(str(k) for k in keys),
                value=request.value,
                exists=True,
            )

    @router.delete(
        "/{path:path}",
        response_model=RegistryDeleteResponse,
        summary="Delete registry value",
        description="Delete the value and subtree at the specified path.",
    )
    async def api_delete_registry(
        path: str = Path(..., description="Registry path (e.g., 'app/config/theme')"),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RegistryDeleteResponse:
        """Delete a value from the registry."""
        async with map_txwtf_errors():
            client = await get_registry_client()
            keys = path_to_keys(path)

            if not keys:
                raise HTTPException(status_code=400, detail="Cannot delete root path")

            await _authorize_registry(engine, token_payload, keys)

            existed = await has_registry(*keys, client=client)
            if existed:
                await remove_registry(*keys, client=client)

            return RegistryDeleteResponse(
                path="/" + "/".join(str(k) for k in keys),
                deleted=existed,
            )

    return router


def get_registry_subrouter(
    engine: AsyncEngine,
    jwt_secret: str = None,
    jwt_algorithm: str = None,
    redis_url: str = "redis://localhost:6379/0",
) -> APIRouter:
    """
    Create a subrouter for path-specific operations.

    These endpoints handle special operations on paths:
    - /{path}/_children - List children
    - /{path}/_find - Find matching keys
    - /{path}/_inc - Increment value
    """
    from txwtf.api import JWTBearer, map_txwtf_errors
    from txwtf.core.registry import (
        list_registry,
        find_registry,
        inc_registry,
        RegistryClient,
    )

    router = APIRouter(
        prefix="/registry",
        tags=["registry"],
    )

    _client: Optional[RegistryClient] = None

    async def get_registry_client() -> RegistryClient:
        nonlocal _client
        if _client is None:
            _client = await RegistryClient.create(redis_url)
        return _client

    def path_to_keys(path: str) -> tuple:
        if not path or path == "/":
            return ()
        parts = path.strip("/").split("/")
        return tuple(p for p in parts if p and not p.startswith("_"))

    @router.get(
        "/{path:path}/_children",
        response_model=RegistryChildrenResponse,
        summary="List children at path",
        description="List immediate children at the specified path.",
    )
    async def api_list_children(
        path: str = Path(..., description="Registry path"),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RegistryChildrenResponse:
        """List children at path."""
        async with map_txwtf_errors():
            client = await get_registry_client()
            # Remove /_children suffix from path
            clean_path = path.replace("/_children", "").rstrip("/")
            keys = path_to_keys(clean_path)

            await _authorize_registry(engine, token_payload, keys)

            children = await list_registry(*keys, client=client)

            return RegistryChildrenResponse(
                path="/" + "/".join(str(k) for k in keys) if keys else "/",
                children=sorted([str(c) for c in children]),
            )

    @router.post(
        "/{path:path}/_find",
        response_model=RegistryFindResponse,
        summary="Find in subtree",
        description="Search for keys matching a pattern starting from the specified path.",
    )
    async def api_find_in_path(
        path: str = Path(..., description="Registry path"),
        request: RegistryFindRequest = Body(...),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RegistryFindResponse:
        """Find keys matching a pattern at path."""
        async with map_txwtf_errors():
            client = await get_registry_client()
            clean_path = path.replace("/_find", "").rstrip("/")
            keys = path_to_keys(clean_path)

            await _authorize_registry(engine, token_payload, keys)
            pattern, depth = _validate_find(request)

            matches = await find_registry(
                *keys,
                pattern=pattern,
                depth=depth,
                client=client,
            )

            str_matches = (
                [[str(k) for k in match] for match in matches] if matches else []
            )

            return RegistryFindResponse(
                path="/" + "/".join(str(k) for k in keys) if keys else "/",
                matches=str_matches,
            )

    @router.post(
        "/{path:path}/_inc",
        response_model=RegistryIncrementResponse,
        summary="Increment value",
        description="Increment a numeric value at the specified path.",
    )
    async def api_increment(
        path: str = Path(..., description="Registry path"),
        request: RegistryIncrementRequest = Body(...),
        token_payload: Annotated[
            dict, Depends(JWTBearer(engine, jwt_secret, jwt_algorithm))
        ] = None,
    ) -> RegistryIncrementResponse:
        """Increment a numeric value."""
        async with map_txwtf_errors():
            client = await get_registry_client()
            clean_path = path.replace("/_inc", "").rstrip("/")
            keys = path_to_keys(clean_path)

            if not keys:
                raise HTTPException(
                    status_code=400, detail="Cannot increment root path"
                )

            await _authorize_registry(engine, token_payload, keys)

            new_value = await inc_registry(*keys, request.amount, client=client)

            return RegistryIncrementResponse(
                path="/" + "/".join(str(k) for k in keys),
                new_value=new_value,
            )

    return router
