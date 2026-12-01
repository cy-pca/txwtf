"""HTTP side of app passwords (:mod:`txwtf.core.app_passwords`).

Two routers:

- :func:`get_user_app_passwords_router`, mounted at ``/user/app-passwords``:
  the signed-in user creates, lists, renames and revokes their own app
  passwords. The user id always comes from the token, never the request, so
  these routes can only ever touch the caller's own passwords.
- :func:`get_app_password_check_router`: ``POST /oauth/app-passwords/check``,
  for a hub that runs outside this process. It authenticates as the hub's own
  confidential OIDC client, the way ``/oauth/introspect`` does, and answers in
  the same style: ``{"active": false}`` for every failure alike, so it is no
  more of a username oracle than the login form. A hub embedded in this
  process calls :func:`txwtf.core.app_passwords.check_app_password` instead.
"""

import logging
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import app_passwords as ap
from txwtf.core import oidc_flow
from txwtf.core import ratelimit as rl
from txwtf.core.db import SYSTEM_USER_ID, get_session

logger = logging.getLogger(__name__)

_NO_STORE_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}


class AppPasswordOut(BaseModel):
    """An app password as its owner sees it: never the secret."""

    id: int
    name: str
    scope: str
    created_time: Optional[str] = None
    last_used_time: Optional[str] = None


class AppPasswordCreated(AppPasswordOut):
    """The answer to a create: the only time the secret is returned."""

    password: str


class AppPasswordCreate(BaseModel):
    name: str
    scope: str = "nmdc"


class AppPasswordRename(BaseModel):
    name: str


def _iso(value) -> Optional[str]:
    return value.isoformat() if value else None


def _out(row) -> AppPasswordOut:
    return AppPasswordOut(
        id=row.id,
        name=row.name,
        scope=row.scope,
        created_time=_iso(row.created_time),
        last_used_time=_iso(row.last_used_time),
    )


def get_user_app_passwords_router(
    engine: AsyncEngine,
    jwt_secret: str = None,
    jwt_algorithm: str = None,
) -> APIRouter:
    """Router for a user's own app passwords. Mount at ``/user/app-passwords``."""
    from txwtf.api import JWTBearer

    router = APIRouter(
        tags=["user-app-passwords"],
        responses={401: {"description": "Unauthorized"}},
    )
    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)

    @router.post("", response_model=AppPasswordCreated, status_code=201)
    async def create_app_password(
        body: AppPasswordCreate,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> JSONResponse:
        """Make an app password. The secret is in this answer and nowhere else."""
        user_id = token_payload["user_id"]
        async with get_session(engine, user_id=user_id) as session:
            try:
                row, secret = await ap.create_app_password(
                    session, user_id, body.name, body.scope
                )
            except ap.AppPasswordError as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc))
            created = AppPasswordCreated(**_out(row).model_dump(), password=secret)
        return JSONResponse(
            status_code=201, content=created.model_dump(), headers=_NO_STORE_HEADERS
        )

    @router.get("", response_model=List[AppPasswordOut])
    async def list_app_passwords(
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> List[AppPasswordOut]:
        """The caller's live app passwords, newest first, without secrets."""
        user_id = token_payload["user_id"]
        async with get_session(engine, user_id=user_id) as session:
            rows = await ap.list_app_passwords(session, user_id)
            return [_out(r) for r in rows]

    @router.put("/{app_password_id}", response_model=AppPasswordOut)
    async def rename_app_password(
        app_password_id: int,
        body: AppPasswordRename,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> AppPasswordOut:
        user_id = token_payload["user_id"]
        async with get_session(engine, user_id=user_id) as session:
            try:
                row = await ap.rename_app_password(
                    session, user_id, app_password_id, body.name
                )
            except ap.AppPasswordError as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc))
            return _out(row)

    @router.delete("/{app_password_id}", response_model=AppPasswordOut)
    async def revoke_app_password(
        app_password_id: int,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> AppPasswordOut:
        """Revoke an app password. An embedded hub closes the logins that used it."""
        user_id = token_payload["user_id"]
        async with get_session(engine, user_id=user_id) as session:
            try:
                row = await ap.revoke_app_password(session, user_id, app_password_id)
            except ap.AppPasswordError as exc:
                raise HTTPException(status_code=exc.status_code, detail=str(exc))
            return _out(row)

    return router


def get_app_password_check_router(engine: AsyncEngine) -> APIRouter:
    """``POST /oauth/app-passwords/check`` for an external hub."""
    from txwtf.api.oidc import _oauth_error, _parse_client_auth

    router = APIRouter(tags=["oidc"])

    @router.post("/oauth/app-passwords/check")
    async def check_app_password(request: Request):
        """Check an app password for the hub that asks (a confidential client).

        Form fields: ``username``, ``password``, ``scope`` (default ``nmdc``),
        plus the client's credentials (``client_secret_basic`` or
        ``client_secret_post``). Answers ``{"active": true, "user_id",
        "username", "groups", "scope", "app_password_id"}`` or
        ``{"active": false}``, the same for an unknown user, a wrong or revoked
        password and a disabled account.
        """
        form = await request.form()
        client_id, client_secret = _parse_client_auth(request, form)

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                client = await oidc_flow.authenticate_token_client(
                    session, client_id, client_secret
                )
            except oidc_flow.OIDCFlowError as exc:
                return _oauth_error(
                    exc.error,
                    exc.description,
                    status_code=exc.status_code,
                    headers={
                        **_NO_STORE_HEADERS,
                        "WWW-Authenticate": 'Basic realm="oidc"',
                    },
                )
            # authenticate_token_client lets a public client through on its
            # client_id alone; checking passwords takes a secret.
            if not client.is_confidential:
                return _oauth_error(
                    "unauthorized_client",
                    "Only a confidential client can check app passwords",
                    status_code=401,
                    headers=_NO_STORE_HEADERS,
                )

            # Per-client budget, on top of the middleware's per-address and
            # per-username ones (txwtf.api.ratelimit).
            decision = await rl.check_rate_limit(
                f"app-password-client:{client.client_id}",
                rl.get_policy("app_password_check"),
            )
            if not decision.allowed:
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": "Too many app password checks",
                        "retry_after": decision.retry_after,
                    },
                    headers={**decision.headers, **_NO_STORE_HEADERS},
                )

            account = await ap.check_app_password_in_session(
                session,
                username=str(form.get("username") or ""),
                password=str(form.get("password") or ""),
                scope=str(form.get("scope") or "nmdc"),
            )

        if account is None:
            # The middleware charges the username's budget on a 4xx answer,
            # so a failed check is answered 401 with the same body each time.
            return JSONResponse(
                status_code=401, content={"active": False}, headers=_NO_STORE_HEADERS
            )
        return JSONResponse(
            content={
                "active": True,
                "user_id": account.user_id,
                "username": account.username,
                "groups": list(account.groups),
                "scope": account.scope,
                "app_password_id": account.app_password_id,
            },
            headers=_NO_STORE_HEADERS,
        )

    return router
