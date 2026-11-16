"""Admin API for managing OIDC relying-party clients.

Registration used to be CLI-only, which meant it required shell access to the
machine holding the database. That is a poor fit for a hosted deployment: it
makes onboarding a relying party an operations task rather than an
administrative one, and there is no way to see what is registered without
opening a database session.

Every route requires ``PermissionCode.OIDCClientAdmin``.

On secrets: a client secret is generated once, hashed with werkzeug, and only
the hash is stored. It is returned exactly once -- at registration or at
rotation -- and is unrecoverable afterwards. The list endpoint therefore cannot
show it, by construction rather than by policy.
"""

import logging
from typing import Annotated, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import oidc_flow
from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session

logger = logging.getLogger(__name__)


class OIDCClientOut(BaseModel):
    """A registered client as shown to an administrator. Never carries a secret."""

    client_id: str
    client_name: str
    redirect_uris: List[str]
    allowed_scopes: List[str]
    is_confidential: bool
    post_logout_redirect_uris: List[str] = Field(default_factory=list)
    backchannel_logout_uri: Optional[str] = None
    # NULL means "follow the deployment setting". See docs/FEDERATED_AUTH.md.
    subject_format: Optional[str] = None
    logo_uri: Optional[str] = None
    background_uri: Optional[str] = None
    background_video_uri: Optional[str] = None
    bg_color: Optional[str] = None
    accent_color: Optional[str] = None
    # May hold txwtf.api, i.e. exchange access tokens for API sessions.
    is_first_party: bool = False
    # Opted into the Device Authorization Grant (RFC 8628).
    allow_device_grant: bool = False
    created_time: Optional[str] = None


class OIDCClientCreate(BaseModel):
    client_name: str = Field(..., min_length=1, max_length=200)
    redirect_uris: List[str] = Field(..., min_length=1)
    scopes: Optional[str] = None
    is_confidential: bool = True
    backchannel_logout_uri: Optional[str] = None
    logo_uri: Optional[str] = Field(default=None, max_length=512)
    background_uri: Optional[str] = Field(default=None, max_length=512)
    background_video_uri: Optional[str] = Field(default=None, max_length=512)
    bg_color: Optional[str] = Field(default=None, max_length=32)
    accent_color: Optional[str] = Field(default=None, max_length=32)
    # Required before scopes may include txwtf.api. Admin-only by design:
    # dynamic registration cannot set it.
    is_first_party: bool = False
    allow_device_grant: bool = False


class OIDCClientUpdate(BaseModel):
    """A partial edit. Every field is optional; omitted means "leave alone".

    Note the difference between omitting ``backchannel_logout_uri`` and passing
    it as an empty string: the former leaves it untouched, the latter clears it
    so the client stops being notified on logout.
    """

    client_name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    redirect_uris: Optional[List[str]] = Field(
        default=None, min_length=1, max_length=32
    )
    scopes: Optional[str] = Field(default=None, max_length=500)
    backchannel_logout_uri: Optional[str] = Field(default=None, max_length=512)
    post_logout_redirect_uris: Optional[List[str]] = Field(default=None, max_length=32)
    # "legacy" | "uuid" | "federated", or "" to clear the override and follow
    # the deployment setting. Changing it changes this client's `sub`.
    subject_format: Optional[str] = Field(default=None, max_length=16)
    logo_uri: Optional[str] = Field(default=None, max_length=512)
    background_uri: Optional[str] = Field(default=None, max_length=512)
    background_video_uri: Optional[str] = Field(default=None, max_length=512)
    bg_color: Optional[str] = Field(default=None, max_length=32)
    accent_color: Optional[str] = Field(default=None, max_length=32)
    # Turning first-party OFF signs out every API session the client minted.
    is_first_party: Optional[bool] = None
    allow_device_grant: Optional[bool] = None


class OIDCClientCreated(BaseModel):
    """Registration result. ``client_secret`` is shown once and never again."""

    client_id: str
    client_secret: Optional[str] = None
    client_name: str
    is_confidential: bool


class OIDCSecretRotated(BaseModel):
    """Rotation result. The secret is shown once; ``revoked_tokens`` is how
    many live tokens the rotation invalidated along with the old secret."""

    client_id: str
    client_secret: str
    revoked_tokens: int = 0


class OIDCClientDeleted(BaseModel):
    client_id: str
    deleted: bool


def _to_out(client) -> OIDCClientOut:
    return OIDCClientOut(
        client_id=client.client_id,
        client_name=client.client_name,
        redirect_uris=oidc_flow.client_redirect_uris(client),
        allowed_scopes=oidc_flow.client_allowed_scopes(client),
        is_confidential=bool(client.is_confidential),
        post_logout_redirect_uris=oidc_flow.client_post_logout_uris(client),
        backchannel_logout_uri=client.backchannel_logout_uri,
        subject_format=client.subject_format,
        logo_uri=getattr(client, "logo_uri", None),
        background_uri=getattr(client, "background_uri", None),
        background_video_uri=getattr(client, "background_video_uri", None),
        bg_color=getattr(client, "bg_color", None),
        accent_color=getattr(client, "accent_color", None),
        is_first_party=bool(getattr(client, "is_first_party", False)),
        allow_device_grant=bool(getattr(client, "allow_device_grant", False)),
        created_time=(
            client.created_time.isoformat()
            if getattr(client, "created_time", None)
            else None
        ),
    )


def get_admin_oidc_router(
    engine: AsyncEngine,
    jwt_secret: str = None,
    jwt_algorithm: str = None,
) -> APIRouter:
    """OIDC client administration router. Mount at ``/admin/oidc``."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(
        tags=["admin-oidc"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Access denied"},
            404: {"description": "Not found"},
        },
    )

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)

    def _session(token_payload):
        return get_session(
            engine,
            user_id=token_payload["user_id"],
            required_perms=[PermissionCode.OIDCClientAdmin],
        )

    @router.get("/clients", response_model=List[OIDCClientOut])
    async def list_clients(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> List[OIDCClientOut]:
        """List every registered relying party."""
        async with map_txwtf_errors():
            async with _session(token_payload) as session:
                clients = await oidc_flow.list_oidc_clients(session)
                return [_to_out(c) for c in clients]

    @router.post("/clients", response_model=OIDCClientCreated)
    async def create_client(
        body: OIDCClientCreate,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> OIDCClientCreated:
        """Register a relying party.

        The returned ``client_secret`` is shown once. Public clients
        (``is_confidential=false``) get none -- they authenticate as method
        ``none`` and rely on mandatory PKCE.
        """
        # Checked here as well as in dynamic registration: a URI that cannot
        # be matched exactly, or that would carry a code over plaintext, is
        # just as broken when an administrator types it.
        problem = oidc_flow.validate_redirect_uris(body.redirect_uris)
        if problem:
            raise HTTPException(status_code=400, detail=problem)

        # The back-channel URI is fetched by the SERVER, not the browser, so
        # an unvalidated value here is server-side request forgery rather than
        # a bad redirect. Checked explicitly so it is a 400 and not core's
        # ValueError surfacing as a 500.
        if body.backchannel_logout_uri and body.backchannel_logout_uri.strip():
            problem = oidc_flow.validate_backchannel_logout_uri(
                body.backchannel_logout_uri.strip()
            )
            if problem:
                raise HTTPException(status_code=400, detail=problem)

        async with map_txwtf_errors():
            async with _session(token_payload) as session:
                kwargs = {}
                if body.scopes:
                    kwargs["scopes"] = body.scopes
                try:
                    client_id, client_secret = await oidc_flow.register_oidc_client(
                        session,
                        client_name=body.client_name,
                        redirect_uris=body.redirect_uris,
                        is_confidential=body.is_confidential,
                        backchannel_logout_uri=body.backchannel_logout_uri,
                        logo_uri=body.logo_uri,
                        background_uri=body.background_uri,
                        background_video_uri=body.background_video_uri,
                        bg_color=body.bg_color,
                        accent_color=body.accent_color,
                        is_first_party=body.is_first_party,
                        allow_device_grant=body.allow_device_grant,
                        **kwargs,
                    )
                except ValueError as exc:
                    # A core refusal (txwtf.api for a third-party client, a bad
                    # asset URL) is the caller's mistake, not a server fault.
                    raise HTTPException(status_code=400, detail=str(exc))
                logger.info(
                    "OIDC client registered via admin API "
                    "(client_id=%s confidential=%s by user_id=%s)",
                    client_id,
                    body.is_confidential,
                    token_payload["user_id"],
                )
                return OIDCClientCreated(
                    client_id=client_id,
                    client_secret=client_secret,
                    client_name=body.client_name,
                    is_confidential=body.is_confidential,
                )

    @router.patch("/clients/{client_id}", response_model=OIDCClientOut)
    async def update_client(
        client_id: str,
        body: OIDCClientUpdate,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> OIDCClientOut:
        """Edit a client's metadata in place.

        Without this the only way to correct a typo in a redirect URI was to
        delete the client and register a new one, which revokes every token,
        withdraws every consent, and hands the relying party a new client_id.
        That is a catastrophic way to fix a typo.

        Metadata edits revoke nothing. Narrowing redirect_uris stops future
        authorizations going anywhere new, but tokens already issued stay
        valid -- they were obtained under a redirect URI that was legitimate
        when it was used. Revoke explicitly if the edit is a response to a
        compromise.
        """
        async with map_txwtf_errors():
            async with _session(token_payload) as session:
                try:
                    client = await oidc_flow.update_oidc_client(
                        session,
                        client_id,
                        client_name=body.client_name,
                        redirect_uris=body.redirect_uris,
                        scopes=body.scopes,
                        backchannel_logout_uri=body.backchannel_logout_uri,
                        post_logout_redirect_uris=body.post_logout_redirect_uris,
                        subject_format=body.subject_format,
                        logo_uri=body.logo_uri,
                        background_uri=body.background_uri,
                        background_video_uri=body.background_video_uri,
                        bg_color=body.bg_color,
                        accent_color=body.accent_color,
                        is_first_party=body.is_first_party,
                        allow_device_grant=body.allow_device_grant,
                    )
                except ValueError as exc:
                    # Validation refusals (bad redirect URI, blank name) are the
                    # caller's problem, not a server fault.
                    raise HTTPException(status_code=400, detail=str(exc))
                if client is None:
                    raise HTTPException(
                        status_code=404, detail="No client with that client_id"
                    )
                logger.info(
                    "OIDC client updated (client_id=%s by user_id=%s)",
                    client_id,
                    token_payload["user_id"],
                )
                return _to_out(client)

    @router.post("/clients/{client_id}/rotate-secret", response_model=OIDCSecretRotated)
    async def rotate_secret(
        client_id: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> OIDCSecretRotated:
        """Issue a fresh secret, returned once.

        The previous secret stops working immediately AND every token the
        client holds is revoked, so the relying party is broken until it is
        redeployed and its users have to authorize again. That is the intended
        behaviour after a leak -- a rotation that left existing access alive
        would not actually contain one -- but it is not a zero-downtime
        operation.
        """
        from fastapi import HTTPException

        async with map_txwtf_errors():
            async with _session(token_payload) as session:
                result = await oidc_flow.rotate_client_secret(session, client_id)
                if result is None:
                    # Unknown client, or a public one that has no secret to
                    # rotate. Deliberately one status for both: an admin-only
                    # endpoint need not distinguish them, and not doing so
                    # keeps the response from confirming which client_ids exist.
                    raise HTTPException(
                        status_code=404,
                        detail="No confidential client with that client_id",
                    )
                secret, revoked = result
                logger.info(
                    "OIDC client secret rotated (client_id=%s by user_id=%s); "
                    "%d token(s) revoked",
                    client_id,
                    token_payload["user_id"],
                    revoked,
                )
                return OIDCSecretRotated(
                    client_id=client_id,
                    client_secret=secret,
                    revoked_tokens=revoked,
                )

    @router.delete("/clients/{client_id}", response_model=OIDCClientDeleted)
    async def delete_client(
        client_id: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> OIDCClientDeleted:
        """Delete a relying party and revoke every token it holds.

        Deleting the registration alone would not stop existing access tokens
        working until they expired, which is the opposite of what an operator
        wants when removing a compromised application.
        """
        async with map_txwtf_errors():
            async with _session(token_payload) as session:
                deleted = await oidc_flow.delete_oidc_client(session, client_id)
                if deleted:
                    logger.info(
                        "OIDC client deleted (client_id=%s by user_id=%s)",
                        client_id,
                        token_payload["user_id"],
                    )
                return OIDCClientDeleted(client_id=client_id, deleted=deleted)

    return router
