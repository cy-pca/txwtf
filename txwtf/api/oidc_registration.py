"""Dynamic client registration (RFC 7591).

Registration is a privileged act even though it looks like a self-service one:
a registered client can put this provider's name on a consent screen and ask
users to approve it. Open registration therefore hands a phishing primitive to
anyone who can reach the endpoint.

So the endpoint is **off unless an initial access token is configured**
(``TXWTF_OIDC_REGISTRATION_TOKEN``), and when off it is not advertised in the
discovery document either -- a ``registration_endpoint`` that always returns
403 is worse than none, because relying parties will try it. RFC 7591 §1.2
provides for exactly this: the "protected" profile, where registration
requires an initial access token issued out of band.

The response follows RFC 7591 §3.2.1, including ``client_id_issued_at`` and
``client_secret_expires_at`` (always ``0`` -- secrets here do not expire, they
are rotated).
"""

import logging
import secrets
import time
from typing import Any, Dict, List, Optional

from decouple import config
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core import oidc_flow
from txwtf.core.db import get_session, SYSTEM_USER_ID

logger = logging.getLogger(__name__)

# The grants a registration may ask for. The device code grant is
# implemented too but deliberately absent: it is the grant phishing rides on,
# so only an administrator can turn it on for a client (admin API or CLI).
SUPPORTED_GRANT_TYPES = {"authorization_code", "refresh_token"}
SUPPORTED_RESPONSE_TYPES = {"code"}
SUPPORTED_AUTH_METHODS = {"client_secret_basic", "client_secret_post", "none"}


def registration_token() -> Optional[str]:
    """The configured initial access token, or ``None`` when disabled.

    An empty or unset value disables dynamic registration entirely.
    """
    token = config("TXWTF_OIDC_REGISTRATION_TOKEN", default="")
    return token or None


def registration_enabled() -> bool:
    return registration_token() is not None


class ClientRegistrationRequest(BaseModel):
    """RFC 7591 §2 client metadata. Unknown members are ignored, per §2."""

    # Lengths mirror the columns behind them (OIDCClient.client_name is
    # String(256), allowed_scopes String(512)). Without the bound an oversized
    # registration is a database error -- a 500 -- where RFC 7591 requires a
    # 400 invalid_client_metadata.
    redirect_uris: List[str] = Field(default_factory=list, max_length=32)
    client_name: Optional[str] = Field(default=None, max_length=200)
    token_endpoint_auth_method: Optional[str] = Field(default=None, max_length=64)
    grant_types: Optional[List[str]] = Field(default=None, max_length=16)
    response_types: Optional[List[str]] = Field(default=None, max_length=16)
    scope: Optional[str] = Field(default=None, max_length=500)
    # RFC 7591 defines logo_uri; it was previously in the "unknown members are
    # ignored" bucket, silently dropped. Rendered on the sign-in/consent pages,
    # so core validation (https-only) applies before it is stored.
    logo_uri: Optional[str] = Field(default=None, max_length=512)
    # tx.wtf extension metadata: per-client sign-in theming. Same core
    # validation applies (https URLs, strict colour tokens).
    background_uri: Optional[str] = Field(default=None, max_length=512)
    background_video_uri: Optional[str] = Field(default=None, max_length=512)
    bg_color: Optional[str] = Field(default=None, max_length=32)
    accent_color: Optional[str] = Field(default=None, max_length=32)


def _error(code: str, description: str, status: int = 400) -> JSONResponse:
    """RFC 7591 §3.2.2 error response."""
    return JSONResponse(
        status_code=status,
        content={"error": code, "error_description": description},
        headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
    )


def _bearer(request: Request) -> Optional[str]:
    header = request.headers.get("authorization") or ""
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return None
    return value.strip() or None


def get_oidc_registration_router(engine: AsyncEngine) -> APIRouter:
    """Dynamic registration router. Mount at the application root."""
    from txwtf.api import map_txwtf_errors

    router = APIRouter(
        tags=["oidc"],
        responses={
            400: {"description": "Invalid client metadata"},
            401: {"description": "Invalid initial access token"},
            403: {"description": "Dynamic registration is disabled"},
        },
    )

    @router.post("/oauth/register")
    async def register_client(request: Request):
        """Register a relying party (RFC 7591)."""
        expected = registration_token()
        if expected is None:
            return _error(
                "access_denied",
                "Dynamic client registration is not enabled on this provider.",
                status=403,
            )

        presented = _bearer(request)
        # compare_digest on bytes: the token is operator-supplied and may not
        # be ASCII, and compare_digest rejects non-ASCII str inputs.
        if presented is None or not secrets.compare_digest(
            presented.encode("utf-8"), expected.encode("utf-8")
        ):
            return _error(
                "invalid_token",
                "A valid initial access token is required to register.",
                status=401,
            )

        try:
            payload = await request.json()
        except Exception:
            return _error("invalid_client_metadata", "Body must be JSON.")
        if not isinstance(payload, dict):
            return _error("invalid_client_metadata", "Body must be a JSON object.")

        try:
            body = ClientRegistrationRequest(**payload)
        except Exception as exc:
            return _error("invalid_client_metadata", str(exc))

        problem = oidc_flow.validate_redirect_uris(body.redirect_uris)
        if problem:
            # RFC 7591 gives redirect URIs their own error code because they
            # are the one piece of metadata with a security consequence.
            return _error("invalid_redirect_uri", problem)

        auth_method = body.token_endpoint_auth_method or "client_secret_basic"
        if auth_method not in SUPPORTED_AUTH_METHODS:
            return _error(
                "invalid_client_metadata",
                f"Unsupported token_endpoint_auth_method {auth_method!r}; "
                f"supported: {', '.join(sorted(SUPPORTED_AUTH_METHODS))}.",
            )

        if body.grant_types is not None:
            unsupported = set(body.grant_types) - SUPPORTED_GRANT_TYPES
            if unsupported:
                return _error(
                    "invalid_client_metadata",
                    f"Unsupported grant_types: {', '.join(sorted(unsupported))}; "
                    f"supported: {', '.join(sorted(SUPPORTED_GRANT_TYPES))}.",
                )

        if body.response_types is not None:
            unsupported = set(body.response_types) - SUPPORTED_RESPONSE_TYPES
            if unsupported:
                return _error(
                    "invalid_client_metadata",
                    f"Unsupported response_types: {', '.join(sorted(unsupported))}; "
                    "only the authorization code flow is implemented.",
                )

        is_confidential = auth_method != "none"
        client_name = (body.client_name or "").strip()
        if not client_name:
            # The name is what a user sees on the consent screen; an unnamed
            # application asking for their data is not something to render.
            return _error("invalid_client_metadata", "client_name is required.")

        scopes = (body.scope or "").strip() or oidc_flow.DEFAULT_SCOPES
        # A dynamically registered client is never first-party, so it can
        # never hold txwtf.api. Refused outright rather than silently dropped:
        # a client that asked for it and did not get it would only fail later,
        # at the consent screen, with no hint why.
        problem = oidc_flow.scope_policy_problem(
            oidc_flow.parse_scope(scopes), is_first_party=False
        )
        if problem:
            return _error("invalid_client_metadata", problem)

        logo_uri = (body.logo_uri or "").strip() or None
        background_uri = (body.background_uri or "").strip() or None
        background_video_uri = (body.background_video_uri or "").strip() or None
        bg_color = (body.bg_color or "").strip() or None
        accent_color = (body.accent_color or "").strip() or None
        for val, validator in (
            (logo_uri, oidc_flow.validate_logo_uri),
            (
                background_uri,
                lambda v: oidc_flow.validate_https_asset_uri(v, "background_uri"),
            ),
            (
                background_video_uri,
                lambda v: oidc_flow.validate_https_asset_uri(v, "background_video_uri"),
            ),
            (bg_color, lambda v: oidc_flow.validate_css_color(v, "bg_color")),
            (accent_color, lambda v: oidc_flow.validate_css_color(v, "accent_color")),
        ):
            if val:
                problem = validator(val)
                if problem:
                    return _error("invalid_client_metadata", problem)

        async with map_txwtf_errors():
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                client_id, client_secret = await oidc_flow.register_oidc_client(
                    session,
                    client_name,
                    body.redirect_uris,
                    scopes=scopes,
                    is_confidential=is_confidential,
                    logo_uri=logo_uri,
                    background_uri=background_uri,
                    background_video_uri=background_video_uri,
                    bg_color=bg_color,
                    accent_color=accent_color,
                )

        logger.info(
            "OIDC client registered dynamically: %s (%s)",
            client_name,
            client_id,
        )

        out: Dict[str, Any] = {
            "client_id": client_id,
            "client_id_issued_at": int(time.time()),
            "client_name": client_name,
            "redirect_uris": list(body.redirect_uris),
            "grant_types": sorted(SUPPORTED_GRANT_TYPES),
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
            "scope": scopes,
        }
        if logo_uri:
            out["logo_uri"] = logo_uri
        for k, v in (
            ("background_uri", background_uri),
            ("background_video_uri", background_video_uri),
            ("bg_color", bg_color),
            ("accent_color", accent_color),
        ):
            if v:
                out[k] = v
        if client_secret is not None:
            out["client_secret"] = client_secret
            # RFC 7591 §3.2.1: 0 means the secret does not expire. It is
            # rotated through the admin API rather than aged out.
            out["client_secret_expires_at"] = 0

        return JSONResponse(
            status_code=201,
            content=out,
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    return router
