"""Federated-authentication administration API (mounted at ``/admin/federation/auth``).

Operator surface for identity brokering (docs/roadmap/FEDERATED_AUTH.md):

* turn federated authentication on and choose the provisioning policy,
* list, bootstrap, configure, enable/disable and remove upstream providers,
* set the per-provider group policy — the answer to "whose groups grant what
  here", which a shared single-issuer shim gets wrong by construction,
* inspect and disable individual brokered identities, and link one to an
  existing local account.

Every endpoint requires the ``FederationAdmin`` permission.
"""

import json
import logging
from typing import Annotated, Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select

from txwtf.core import fed_auth
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.db import get_session
from txwtf.core.model import (
    FederatedAuthGroupPolicy,
    FederatedIdentity,
    User,
)
from txwtf.core.oidc_subject import (
    SUBJECT_FORMATS,
    get_subject_format,
    set_subject_format,
)

logger = logging.getLogger(__name__)


_FED_AUTH_CODE_MAP = {
    ErrorCode.AccessDenied: 403,
    ErrorCode.FederationDisabled: 409,
    ErrorCode.FederationAuthDisabled: 409,
    ErrorCode.FederationAuthProviderNotFound: 404,
    ErrorCode.FederationAuthProviderExists: 409,
    ErrorCode.FederationAuthProvisioningDenied: 403,
    ErrorCode.FederationAuthUpstreamError: 502,
    ErrorCode.FederationAuthIssuerMismatch: 502,
    ErrorCode.FederationAuthorityViolation: 403,
    ErrorCode.FederationPeerNotFound: 404,
    ErrorCode.FederationPeerBlocked: 403,
    ErrorCode.FederationPeerSuspended: 403,
    ErrorCode.FederationUntrustedPeer: 403,
}


class FederatedAuthSettings(BaseModel):
    enabled: bool
    provisioning: str
    allow_discovery: bool
    min_trust: str
    email_trust_floor: str
    default_groups: List[str]
    subject_format: str


class FederatedAuthSettingsUpdate(BaseModel):
    enabled: Optional[bool] = None
    provisioning: Optional[str] = None
    allow_discovery: Optional[bool] = None
    default_groups: Optional[List[str]] = None
    subject_format: Optional[str] = None


class ProviderResponse(BaseModel):
    domain: str
    display_name: Optional[str]
    issuer: str
    client_id: str
    has_secret: bool
    scopes: str
    enabled: bool
    auto_registered: bool
    group_policy: str
    group_policy_config: Dict[str, Any]
    last_login_at: Optional[str]


class ProviderCreate(BaseModel):
    """Register an upstream provider.

    Omit ``issuer``/``client_id`` to bootstrap over the signed peer channel
    instead of configuring credentials by hand; that path requires the domain to
    be an active peer above the federated-auth trust floor.
    """

    domain: str
    display_name: Optional[str] = None
    issuer: Optional[str] = None
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    scopes: Optional[str] = None


class ProviderUpdate(BaseModel):
    display_name: Optional[str] = None
    enabled: Optional[bool] = None
    group_policy: Optional[str] = None
    group_policy_config: Optional[Dict[str, Any]] = None


class IdentityResponse(BaseModel):
    origin_domain: str
    remote_subject: str
    user_id: int
    username: Optional[str]
    remote_username: Optional[str]
    remote_email: Optional[str]
    remote_email_verified: bool
    remote_groups: List[str]
    link_method: str
    enabled: bool
    last_login_at: Optional[str]


class IdentityLink(BaseModel):
    origin_domain: str
    remote_subject: str
    user_id: int


def _provider_out(provider) -> ProviderResponse:
    try:
        cfg = json.loads(provider.group_policy_json or "{}")
    except (TypeError, ValueError):
        cfg = {}
    policy = provider.group_policy
    return ProviderResponse(
        domain=provider.domain,
        display_name=provider.display_name,
        issuer=provider.issuer,
        client_id=provider.client_id,
        # Never returned, only whether one is held: the broker's upstream secret
        # is a live credential, and an admin read is not a reason to expose it.
        has_secret=bool(provider.client_secret),
        scopes=provider.scopes,
        enabled=provider.enabled,
        auto_registered=provider.auto_registered,
        group_policy=policy.value if hasattr(policy, "value") else str(policy),
        group_policy_config=cfg if isinstance(cfg, dict) else {},
        last_login_at=(
            provider.last_login_at.isoformat() if provider.last_login_at else None
        ),
    )


def get_admin_fed_auth_router(
    engine: AsyncEngine,
    jwt_secret: str = None,
    jwt_algorithm: str = None,
) -> APIRouter:
    """Federated-auth administration router. Mount at ``/admin/federation/auth``."""
    from txwtf.api import JWTBearer, map_txwtf_errors

    router = APIRouter(
        tags=["admin-federation-auth"],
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
            required_perms=[PermissionCode.FederationAdmin],
        )

    # ------------------------------------------------------------------
    # Settings
    # ------------------------------------------------------------------

    @router.get("/settings", response_model=FederatedAuthSettings)
    async def get_settings(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> FederatedAuthSettings:
        async with map_txwtf_errors(code_map=_FED_AUTH_CODE_MAP):
            async with _session(token_payload) as session:
                return FederatedAuthSettings(
                    enabled=await fed_auth.is_auth_enabled(session),
                    provisioning=await fed_auth.get_provisioning(session),
                    allow_discovery=await fed_auth.allow_discovery(session),
                    min_trust=str(await fed_auth.get_min_trust(session)),
                    email_trust_floor=str(
                        await fed_auth.get_email_trust_floor(session)
                    ),
                    default_groups=await fed_auth.get_default_groups(session),
                    subject_format=await get_subject_format(session),
                )

    @router.put("/settings", response_model=FederatedAuthSettings)
    async def update_settings(
        body: FederatedAuthSettingsUpdate,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> FederatedAuthSettings:
        async with map_txwtf_errors(code_map=_FED_AUTH_CODE_MAP):
            async with _session(token_payload) as session:
                if body.enabled is not None:
                    await fed_auth.set_auth_enabled(
                        session, body.enabled, do_commit=False
                    )
                if body.provisioning is not None:
                    await fed_auth.set_provisioning(
                        session, body.provisioning, do_commit=False
                    )
                if body.allow_discovery is not None:
                    await fed_auth._fed_set(
                        session,
                        fed_auth._VAR_AUTH_ALLOW_DISCOVERY,
                        "1" if body.allow_discovery else "0",
                        do_commit=False,
                    )
                if body.default_groups is not None:
                    await fed_auth._fed_set(
                        session,
                        fed_auth._VAR_AUTH_DEFAULT_GROUPS,
                        ",".join(body.default_groups),
                        do_commit=False,
                    )
                if body.subject_format is not None:
                    # Changing this changes the `sub` every relying party
                    # without an explicit override sees, unlinking their
                    # accounts. Validated here so a typo cannot do it silently.
                    if body.subject_format not in SUBJECT_FORMATS:
                        raise ValueError(
                            f"subject_format must be one of {SUBJECT_FORMATS}"
                        )
                    await set_subject_format(
                        session, body.subject_format, do_commit=False
                    )
                await session.commit()
                return FederatedAuthSettings(
                    enabled=await fed_auth.is_auth_enabled(session),
                    provisioning=await fed_auth.get_provisioning(session),
                    allow_discovery=await fed_auth.allow_discovery(session),
                    min_trust=str(await fed_auth.get_min_trust(session)),
                    email_trust_floor=str(
                        await fed_auth.get_email_trust_floor(session)
                    ),
                    default_groups=await fed_auth.get_default_groups(session),
                    subject_format=await get_subject_format(session),
                )

    # ------------------------------------------------------------------
    # Providers
    # ------------------------------------------------------------------

    @router.get("/providers", response_model=List[ProviderResponse])
    async def list_providers(
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> List[ProviderResponse]:
        async with map_txwtf_errors(code_map=_FED_AUTH_CODE_MAP):
            async with _session(token_payload) as session:
                return [
                    _provider_out(p) for p in await fed_auth.list_providers(session)
                ]

    @router.post("/providers", response_model=ProviderResponse)
    async def create_provider(
        body: ProviderCreate,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> ProviderResponse:
        async with map_txwtf_errors(code_map=_FED_AUTH_CODE_MAP):
            async with _session(token_payload) as session:
                domain = body.domain.strip().lower()
                if body.issuer and body.client_id:
                    provider = await fed_auth.upsert_provider(
                        session,
                        domain,
                        issuer=body.issuer,
                        client_id=body.client_id,
                        client_secret=body.client_secret,
                        display_name=body.display_name,
                        scopes=body.scopes or fed_auth.DEFAULT_UPSTREAM_SCOPES,
                    )
                else:
                    # Bootstrap over the signed peer channel.
                    provider = await fed_auth.register_with_peer(
                        session, domain, display_name=body.display_name
                    )
                return _provider_out(provider)

    @router.patch("/providers/{domain}", response_model=ProviderResponse)
    async def update_provider(
        domain: str,
        body: ProviderUpdate,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> ProviderResponse:
        async with map_txwtf_errors(code_map=_FED_AUTH_CODE_MAP):
            async with _session(token_payload) as session:
                provider = await fed_auth.get_provider(session, domain)
                if provider is None:
                    from txwtf.core.errors import FederationError

                    raise FederationError(
                        ErrorCode.FederationAuthProviderNotFound,
                        f"No such provider: {domain}",
                    )
                if body.display_name is not None:
                    provider.display_name = body.display_name
                if body.enabled is not None:
                    provider.enabled = body.enabled
                if body.group_policy is not None:
                    provider.group_policy = FederatedAuthGroupPolicy(body.group_policy)
                if body.group_policy_config is not None:
                    provider.group_policy_json = json.dumps(body.group_policy_config)
                session.add(provider)
                await session.commit()
                await session.refresh(provider)
                return _provider_out(provider)

    @router.delete("/providers/{domain}")
    async def delete_provider(
        domain: str,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        async with map_txwtf_errors(code_map=_FED_AUTH_CODE_MAP):
            async with _session(token_payload) as session:
                # Removing a provider must not leave its users signed in: the
                # instance we were trusting to vouch for them is gone.
                ended = await fed_auth.suspend_provider_identities(session, domain)
                removed = await fed_auth.delete_provider(session, domain)
                return {"deleted": removed, "sessions_ended": ended}

    # ------------------------------------------------------------------
    # Identities
    # ------------------------------------------------------------------

    @router.get("/identities", response_model=List[IdentityResponse])
    async def list_identities(
        request: Request,
        domain: Optional[str] = None,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> List[IdentityResponse]:
        async with map_txwtf_errors(code_map=_FED_AUTH_CODE_MAP):
            async with _session(token_payload) as session:
                stmt = select(FederatedIdentity)
                if domain:
                    stmt = stmt.where(
                        FederatedIdentity.origin_domain == domain.strip().lower()
                    )
                rows = (await session.exec(stmt)).all()
                out = []
                for row in rows:
                    user = await session.get(User, row.user_id)
                    try:
                        groups = json.loads(row.remote_groups_json or "[]")
                    except (TypeError, ValueError):
                        groups = []
                    out.append(
                        IdentityResponse(
                            origin_domain=row.origin_domain,
                            remote_subject=row.remote_subject,
                            user_id=row.user_id,
                            username=user.username if user else None,
                            remote_username=row.remote_username,
                            remote_email=row.remote_email,
                            remote_email_verified=row.remote_email_verified,
                            remote_groups=groups if isinstance(groups, list) else [],
                            link_method=row.link_method,
                            enabled=row.enabled,
                            last_login_at=(
                                row.last_login_at.isoformat()
                                if row.last_login_at
                                else None
                            ),
                        )
                    )
                return out

    @router.post("/identities/link")
    async def link_identity(
        body: IdentityLink,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        """Bind a remote identity to an EXISTING local account.

        Without this, someone who already has an account here and also has one
        on a peer ends up with two: their own, and a shadow one.
        """
        async with map_txwtf_errors(code_map=_FED_AUTH_CODE_MAP):
            async with _session(token_payload) as session:
                identity = await fed_auth.link_identity(
                    session,
                    body.origin_domain.strip().lower(),
                    body.remote_subject,
                    body.user_id,
                    link_method="linked",
                )
                return {
                    "origin_domain": identity.origin_domain,
                    "remote_subject": identity.remote_subject,
                    "user_id": identity.user_id,
                }

    @router.post("/identities/disable")
    async def disable_identity(
        body: IdentityLink,
        request: Request,
        token_payload: Annotated[JWTBearer, Depends(jwt)] = None,
    ) -> Dict[str, Any]:
        """Stop honouring one remote identity and end its live sessions."""
        async with map_txwtf_errors(code_map=_FED_AUTH_CODE_MAP):
            async with _session(token_payload) as session:
                origin = body.origin_domain.strip().lower()
                identity = await fed_auth.get_identity(
                    session, origin, body.remote_subject
                )
                if identity is None:
                    from txwtf.core.errors import FederationError

                    raise FederationError(
                        ErrorCode.FederationAuthProviderNotFound,
                        f"No such identity: {body.remote_subject}@{origin}",
                    )
                identity.enabled = False
                session.add(identity)
                await session.commit()
                ended = await fed_auth.terminate_user_sessions(
                    session, identity.user_id
                )
                return {"disabled": True, "sessions_ended": ended}

    return router
