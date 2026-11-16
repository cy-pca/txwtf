"""End-user view of the applications they have authorized.

Consent is persisted so that a returning user is not re-prompted on every
authorization (see :class:`txwtf.core.model.OIDCConsent`). That is what makes
``prompt=none`` possible, but it also means a grant made once keeps working
indefinitely -- so there has to be somewhere the user can see what they have
granted and take it back.

These routes are deliberately *not* admin-gated: they operate only on the
authenticated user's own consents. The scoping is enforced here, by passing
the token's user id to the core helpers, rather than trusted from the request.
"""

import logging
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import oidc_flow
from txwtf.core.db import get_session

logger = logging.getLogger(__name__)


class AuthorizedApp(BaseModel):
    """A standing grant, as shown to the user who made it."""

    client_id: str
    client_name: str
    logo_uri: Optional[str] = None
    scopes: List[str]
    granted_time: Optional[str] = None


class ConsentRevoked(BaseModel):
    client_id: str
    revoked_tokens: int


def get_user_oidc_router(
    engine: AsyncEngine,
    jwt_secret: str = None,
    jwt_algorithm: str = None,
) -> APIRouter:
    """Router for a user's own OIDC grants. Mount at ``/user/oidc``."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(
        tags=["user-oidc"],
        responses={
            401: {"description": "Unauthorized"},
            404: {"description": "Not found"},
        },
    )

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)

    @router.get("/consents", response_model=List[AuthorizedApp])
    async def list_authorized_apps(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> List[AuthorizedApp]:
        """Every application this user currently has a standing grant to."""
        user_id = token_payload["user_id"]
        async with map_txwtf_errors():
            async with get_session(engine, user_id=user_id) as session:
                consents = await oidc_flow.list_consents(session, user_id)
                if not consents:
                    return []

                # One lookup for the names rather than one per row.
                clients = {
                    c.client_id: c for c in await oidc_flow.list_oidc_clients(session)
                }

                out = []
                for consent in consents:
                    client = clients.get(consent.client_id)
                    if client is None:
                        # The registration is gone. Deleting a client now
                        # revokes its consents, so this only shows up for rows
                        # predating that; either way there is nothing the user
                        # could act on, so it is not listed.
                        continue
                    out.append(
                        AuthorizedApp(
                            client_id=consent.client_id,
                            client_name=client.client_name,
                            logo_uri=getattr(client, "logo_uri", None),
                            scopes=oidc_flow.parse_scope(consent.scope),
                            granted_time=(
                                consent.granted_time.isoformat()
                                if consent.granted_time
                                else None
                            ),
                        )
                    )
                return out

    @router.delete("/consents/{client_id}", response_model=ConsentRevoked)
    async def revoke_authorized_app(
        client_id: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> ConsentRevoked:
        """Withdraw this user's grant to an application.

        The user id comes from the token, never from the request, so this can
        only ever revoke the caller's own consent. Revoking also kills the
        application's live tokens for this user -- otherwise withdrawal would
        be cosmetic until they expired.
        """
        user_id = token_payload["user_id"]
        async with map_txwtf_errors():
            async with get_session(engine, user_id=user_id) as session:
                revoked = await oidc_flow.revoke_consent(session, user_id, client_id)
                return ConsentRevoked(client_id=client_id, revoked_tokens=revoked)

    return router
