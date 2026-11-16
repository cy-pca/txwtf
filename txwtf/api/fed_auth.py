"""Federated authentication endpoints (docs/roadmap/FEDERATED_AUTH.md).

Three surfaces, with three different callers and three different trust models:

**Server-to-server** (a peer instance, authenticated by its detached Ed25519
request signature):

- ``GET  /federation/auth/metadata`` — public; advertises whether this
  deployment brokers logins and what its issuer is.
- ``POST /federation/auth/client`` — mint client credentials for the calling
  peer so it can broker logins *for* our users, without an operator
  hand-registering a client on every instance.

**Upstream provider** (an instance we delegate *to*, calling back):

- ``POST /federation/auth/logout`` — back-channel logout: the user's home
  instance reports that their session ended, so we end it here and propagate
  onward to our own relying parties.

**Our own SPA** (a browser):

- ``GET  /auth/federated/providers`` — the instance chooser.
- ``POST /auth/federated/start`` — begin a delegated login into this app.

The browser endpoints that participate in the downstream OIDC flow
(``/oauth/authorize/federated`` and ``/federation/auth/callback``) live in
``txwtf.api.oidc`` beside the login/consent pages they resume.
"""

import json
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import fed_auth
from txwtf.core import federation as fed
from txwtf.core.codes import ErrorCode
from txwtf.core import oidc as core_oidc
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.errors import FederationError
from txwtf.api.federation import _http_exc, verify_peer_request

logger = logging.getLogger(__name__)


class FederatedStartRequest(BaseModel):
    """Begin a delegated login into this deployment's own UI."""

    # Either a bare instance domain ("beta.example") or a federated address
    # ("bob@beta.example"), whichever the chooser collected.
    address: str
    return_to: Optional[str] = None


def get_fed_auth_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Create the federated-authentication router (S2S + SPA surfaces)."""

    router = APIRouter(
        tags=["federation-auth"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Forbidden"},
            404: {"description": "Not found"},
        },
    )

    @router.get("/federation/auth/metadata")
    async def fed_auth_metadata():
        """Advertise this deployment's federated-authentication posture.

        Public and unauthenticated, like the rest of discovery: a peer has to be
        able to find out whether asking for credentials is worthwhile before it
        has any relationship with us. It exposes posture only -- never which
        peers we trust or which identities we hold.
        """
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            enabled = await fed_auth.is_auth_enabled(session)
            body = {
                "domain": await fed.get_local_domain(session),
                "federated_auth_enabled": enabled,
                "issuer": await core_oidc.oidc_issuer(session),
                "client_registration_endpoint": (
                    f"https://{await fed.get_local_domain(session)}"
                    f"{fed_auth.CLIENT_REGISTRATION_PATH}"
                ),
                "scopes_supported": fed_auth.DEFAULT_UPSTREAM_SCOPES.split(),
            }
        return JSONResponse(content=body)

    @router.post("/federation/auth/client")
    async def fed_auth_client(request: Request):
        """Issue OIDC client credentials to the calling peer.

        This is the bootstrap that makes brokering practical: instead of an
        operator registering N clients on N instances by hand, a peer asks over
        the signed S2S channel and the trust graph vouches for it. The peer must
        be ``active`` and above the federated-auth trust floor, and every
        redirect URI it asks for must live on its own domain.
        """
        raw = await request.body()
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            raise HTTPException(status_code=400, detail="Body must be JSON")
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="Body must be a JSON object")

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                peer = await verify_peer_request(
                    session,
                    request,
                    "POST",
                    fed_auth.CLIENT_REGISTRATION_PATH,
                    raw,
                )
                result = await fed_auth.issue_peer_client(
                    session,
                    peer.domain,
                    redirect_uris=body.get("redirect_uris"),
                    client_name=body.get("client_name"),
                    backchannel_logout_uri=body.get("backchannel_logout_uri"),
                )
            except FederationError as err:
                raise _http_exc(err)
        logger.info("Issued federated-auth client credentials to peer %s", peer.domain)
        return JSONResponse(content=result)

    @router.post("/federation/auth/logout")
    async def fed_auth_logout(request: Request):
        """Back-channel logout from a user's home instance.

        Verified exactly like an ID token -- signature against the upstream
        JWKS, issuer, audience -- because it is one in every respect that
        matters. An unverified logout token would let anyone who can reach this
        endpoint sign an arbitrary user out.
        """
        form = await request.form()
        logout_token = (form.get("logout_token") or "").strip()
        if not logout_token:
            raise HTTPException(status_code=400, detail="logout_token is required")

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                claims, provider = await _verify_logout_token(session, logout_token)
            except FederationError as err:
                raise _http_exc(err)
            subject = str(claims.get("sub") or "")
            if not subject:
                raise HTTPException(
                    status_code=400, detail="logout_token carries no subject"
                )
            identity = await fed_auth.get_identity(session, provider.domain, subject)
            ended = await fed_auth.terminate_identity_sessions(
                session, provider.domain, subject
            )
            domain = provider.domain

        # Our own relying parties hold grants for the shadow user, so the
        # logout has to reach them too or it stops at our door. Runs outside
        # the session block: propagate_backchannel_logout opens its own.
        if identity is not None:
            from txwtf.core import oidc_flow

            await oidc_flow.propagate_backchannel_logout(engine, identity.user_id)
        logger.info(
            "Federated back-channel logout from %s ended %s session(s)",
            domain,
            ended,
        )
        return JSONResponse(content={"ok": True, "sessions_ended": ended})

    async def _verify_logout_token(session, logout_token: str):
        """Resolve a logout token to (claims, provider).

        The issuer is read unverified only to pick which provider's keys to
        verify against -- every claim is then checked against that provider.
        """
        import jwt as pyjwt

        try:
            unverified = pyjwt.decode(logout_token, options={"verify_signature": False})
        except Exception as exc:  # noqa: BLE001
            raise FederationError(
                ErrorCode.FederationAuthTokenInvalid,
                f"Malformed logout token: {exc}",
            )
        issuer = str(unverified.get("iss") or "")
        provider = None
        for candidate in await fed_auth.list_providers(session, enabled_only=True):
            if candidate.issuer.rstrip("/") == issuer.rstrip("/"):
                provider = candidate
                break
        if provider is None:
            raise FederationError(
                ErrorCode.FederationAuthProviderNotFound,
                f"No enabled provider for issuer {issuer!r}",
            )
        # nonce="" because a logout token MUST NOT carry one; passing the empty
        # string skips the nonce comparison rather than requiring a match.
        claims = await fed_auth.verify_upstream_id_token(
            session, provider, logout_token, ""
        )
        events = claims.get("events")
        if not isinstance(events, dict) or (
            "http://schemas.openid.net/event/backchannel-logout" not in events
        ):
            raise FederationError(
                ErrorCode.FederationAuthTokenInvalid,
                "Token is not a back-channel logout token",
            )
        if claims.get("nonce"):
            # OIDC Back-Channel Logout 1.0 §2.4: a nonce means this is an ID
            # token being replayed as a logout, which must be refused.
            raise FederationError(
                ErrorCode.FederationAuthTokenInvalid,
                "Logout token must not carry a nonce",
            )
        return claims, provider

    @router.get("/auth/federated/providers")
    async def federated_providers():
        """List the instances a user may sign in from (the instance chooser)."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            if not await fed_auth.is_auth_enabled(session):
                return JSONResponse(content={"enabled": False, "providers": []})
            providers = await fed_auth.list_providers(session, enabled_only=True)
            return JSONResponse(
                content={
                    "enabled": True,
                    "allow_discovery": await fed_auth.allow_discovery(session),
                    "providers": [
                        {
                            "domain": p.domain,
                            "display_name": p.display_name or p.domain,
                        }
                        for p in providers
                    ],
                }
            )

    @router.post("/auth/federated/start")
    async def federated_start(payload: FederatedStartRequest):
        """Begin a delegated login into this deployment's own UI.

        Returns the upstream authorization URL for the caller to navigate to.
        The browser completes at ``/federation/auth/callback``, which sets the
        session cookie and sends it on to ``return_to``.
        """
        address = (payload.address or "").strip()
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                if "@" in address:
                    login_hint, domain = fed_auth.parse_address(address)
                else:
                    login_hint, domain = None, address.lower()
                url, _row = await fed_auth.begin_auth(
                    session,
                    domain,
                    mode="app",
                    return_to=payload.return_to,
                    login_hint=login_hint,
                )
            except FederationError as err:
                raise _http_exc(err)
        return JSONResponse(content={"authorization_url": url})

    return router
