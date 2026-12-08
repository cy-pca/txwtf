"""HTTP wiring for the country deny/allow policy (TA6).

See :mod:`txwtf.core.country_policy` for the policy itself and
docs/roadmap/TRAFFIC_ANALYTICS.md, section 7, for the owner's decision.

The middleware sits just inside the rate limiter, so a flood is throttled
before it costs a geolocation or a session lookup here. It checks the
client's address as the rate limiter resolves it (``client_identity``, the
trusted-proxy rule), for HTTP requests and WebSocket upgrades. For a refused
address:

- the front end's shell and static files, and health probes, are still served,
  so the web app can load and say why it is refused;
- the federation protocol and the back-channel endpoints other servers call
  pass when the policy exempts them (it does by default);
- a request whose session belongs to an exempt account passes;
- a login passes to its handler, marked, and the login rule in
  :func:`txwtf.core.country_policy.check_login` decides there, after the
  password is checked;
- a WebSocket that carries a ticket or token is decided after it is
  authenticated (``_resolve_auth`` in :mod:`txwtf.api.websocket`); the
  middleware refuses its accept unless that marked it exempt;
- everything else gets a 403 with error ``CountryRefused`` and the country.

A refusal is one row in the request log, with its status. There is no
``SystemLog`` row per refused request.

NOTE: this module must NOT use ``from __future__ import annotations`` — FastAPI
needs live ``Annotated[..., Depends(...)]`` metadata to wire the JWT dependency.
"""

import logging
import re
from typing import Annotated, Dict, List, Optional
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.responses import JSONResponse

from txwtf.core import country_policy as cp
from txwtf.core import geo
from txwtf.core import ratelimit as rl
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.errors import CountryRefusedError, refusal_message

logger = logging.getLogger(__name__)

#: WebSocket close code for a country refusal (4xxx: application-defined, as
#: the other WebSocket refusals in this package).
WS_CLOSE_COUNTRY_REFUSED = 4451


def _compile(*patterns: str):
    return tuple(re.compile(p) for p in patterns)


# Served to everyone: probes, and the web app's shell and static files, which
# carry no account data. Without them a refused client sees a JSON error
# instead of the app explaining it, and an exempt admin abroad cannot reach
# the login form.
_ALWAYS = _compile(
    r"^/$",
    r"^/health$",
    r"^/healthz$",
    r"^/readyz$",
    r"^/favicon\.ico$",
    r"^/apple-touch-icon(-precomposed)?\.png$",
    r"^/app(/.*)?$",
    r"^/static/",
    r"^/assets/",
)

# The federation protocol: signed server-to-server calls, whose handlers
# verify the peer's signature and apply federation trust. /federation/auth/ is
# a person signing in through a peer, not a server, so it is not here.
_FEDERATION = _compile(
    r"^/federation/(?!auth/)",
    r"^/\.well-known/txwtf$",
    r"^/\.well-known/webfinger$",
)

# Endpoints other servers call: an OIDC relying party's back channel, and
# payment webhooks.
_BACKCHANNEL = _compile(
    r"^/oauth/token$",
    r"^/oauth/userinfo$",
    r"^/oauth/introspect$",
    r"^/oauth/revoke$",
    r"^/\.well-known/jwks\.json$",
    r"^/\.well-known/openid-configuration$",
    r"^/webhooks/",
)

# Logins, and the OIDC pages that lead to one. These reach their handlers
# marked; the login rule decides after the password is checked. The pages
# themselves create no session: the forms they render post to the logins.
_LOGIN = (
    ("POST", re.compile(r"^/user/login$")),
    ("POST", re.compile(r"^/user/login/2fa$")),
    ("POST", re.compile(r"^/user/login/oidc$")),
    ("POST", re.compile(r"^/oauth/authorize/login$")),
    ("POST", re.compile(r"^/oauth/authorize/2fa$")),
    ("GET", re.compile(r"^/oauth/authorize$")),
    ("GET", re.compile(r"^/oauth/device$")),
    ("POST", re.compile(r"^/oauth/device$")),
)


def _matches(patterns, path: str) -> bool:
    return any(p.search(path) for p in patterns)


def is_login_path(method: str, path: str) -> bool:
    return any(m == method and p.search(path) for m, p in _LOGIN)


def path_exempt(policy: cp.CountryPolicy, path: str) -> bool:
    """Whether ``path`` is outside the policy (for this policy's settings)."""
    if _matches(_ALWAYS, path):
        return True
    if policy.exempt_federation and _matches(_FEDERATION, path):
        return True
    if policy.exempt_backchannel and _matches(_BACKCHANNEL, path):
        return True
    return False


def refusal_body(country: str) -> Dict[str, str]:
    return {
        "detail": refusal_message(country),
        "error": "CountryRefused",
        "country": country,
    }


def refusal_response(country: str) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content=refusal_body(country),
        headers={"Cache-Control": "no-store"},
    )


async def country_refused_handler(request, exc: CountryRefusedError):
    """App-wide handler: a CountryRefusedError raised anywhere is the 403."""
    return refusal_response(exc.country)


def _headers(scope) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for raw_key, raw_value in scope.get("headers") or ():
        headers.setdefault(
            raw_key.decode("latin-1").lower(), raw_value.decode("latin-1")
        )
    return headers


def _cookie(headers: Dict[str, str], name: str) -> Optional[str]:
    for part in (headers.get("cookie") or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name and value:
            return value
    return None


class CountryPolicyMiddleware:
    """Refuse requests from the countries the policy refuses (see module doc)."""

    def __init__(self, app, engine: AsyncEngine, jwt_secret: str, jwt_algorithm: str):
        self.app = app
        self.engine = engine
        self.jwt_secret = jwt_secret
        self.jwt_algorithm = jwt_algorithm

    async def __call__(self, scope, receive, send):
        kind = scope["type"]
        if kind not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        policy = await cp.current_policy(self.engine)
        path = scope.get("path", "") or ""
        if not policy.active or path_exempt(policy, path):
            await self.app(scope, receive, send)
            return

        headers = _headers(scope)
        peer = (scope.get("client") or (None,))[0]
        identity = rl.client_identity(peer, headers.get("x-forwarded-for"))
        addr = None if identity == "unknown" else identity
        try:
            country = geo.country_code(addr) if addr else None
        except Exception:
            country = None
        if not policy.refuses(country):
            await self.app(scope, receive, send)
            return
        country = country or cp.UNKNOWN_COUNTRY
        method = scope.get("method", "GET") if kind == "http" else "WS"

        if kind == "websocket":
            await self._websocket(scope, receive, send, country, path, addr, headers)
            return

        user_id = await self._session_user(headers)
        if user_id is not None and await self._exempt(user_id, policy):
            await self.app(scope, receive, send)
            return

        if is_login_path(method, path):
            scope[cp.SCOPE_REFUSED] = country
            await self.app(scope, receive, send)
            return

        await refusal_response(country)(scope, receive, send)
        _log_refusal(scope, method, path, addr, country, headers, user_id, 403)

    async def _websocket(self, scope, receive, send, country, path, addr, headers):
        query = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
        if not (query.get("ticket") or query.get("token")):
            # Anonymous: nothing could make it exempt. Take the connect
            # message first, then close before accepting (a 403 handshake).
            await receive()
            await send({"type": "websocket.close", "code": WS_CLOSE_COUNTRY_REFUSED})
            _log_refusal(scope, "WS", path, addr, country, headers, None, 403)
            return

        # Authenticated after the handshake is charged; _resolve_auth applies
        # the exemption and marks the scope. Whatever the route, the socket is
        # not accepted unless that happened.
        scope[cp.SCOPE_REFUSED] = country

        async def guarded_send(message):
            if message["type"] == "websocket.accept" and not scope.get(cp.SCOPE_EXEMPT):
                message = {"type": "websocket.close", "code": WS_CLOSE_COUNTRY_REFUSED}
            await send(message)

        await self.app(scope, receive, guarded_send)

    async def _session_user(self, headers: Dict[str, str]) -> Optional[int]:
        """The account a request's live session belongs to, or None.

        The session JWT comes from the bearer header, or the OIDC provider's
        browser-session cookie. It is verified the way JWTBearer verifies it.
        """
        from txwtf.api.oidc import OIDC_SESSION_COOKIE
        from txwtf.core import authorized_session_verify, decode_jwt

        token = None
        scheme, _, credentials = (headers.get("authorization") or "").partition(" ")
        if scheme.lower() == "bearer" and credentials.strip():
            token = credentials.strip()
        else:
            token = _cookie(headers, OIDC_SESSION_COOKIE)
        if not token:
            return None
        try:
            payload = decode_jwt(self.jwt_secret, self.jwt_algorithm, token)
            async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
                await authorized_session_verify(
                    session, payload["uuid"], self.jwt_secret
                )
            return int(payload["user_id"])
        except Exception:
            return None

    async def _exempt(self, user_id: int, policy: cp.CountryPolicy) -> bool:
        try:
            async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
                return await cp.is_exempt(session, user_id, policy)
        except Exception as e:
            logger.warning("Could not check a country policy exemption: %s", e)
            return False


def _log_refusal(scope, method, path, addr, country, headers, user_id, status) -> None:
    """One request-log row for a refusal; no SystemLog row."""
    try:
        from txwtf.core.request_log import (
            client_region,
            connection_tls,
            record_request,
        )

        known = country != cp.UNKNOWN_COUNTRY

        user_agent = headers.get("user-agent")
        referrer = headers.get("referer")
        record_request(
            endpoint=(path or "")[:256] or None,
            method=method,
            status_code=status,
            response_time_ms=0.0,
            _refusal="country",
            _region=client_region(addr) if known else None,
            _tls=connection_tls(scope),
            user_id=user_id,
            remote_addr=addr[:256] if addr else None,
            geo_country_code=country if known else None,
            user_agent=user_agent[:512] if user_agent else None,
            referrer=referrer[:512] if referrer else None,
        )
    except Exception as e:  # pragma: no cover - logging must not fail the 403
        logger.debug("Could not log a country refusal: %s", e)


async def apply_to_websocket(engine: AsyncEngine, websocket, user_id) -> bool:
    """The exemption decision for an authenticated WebSocket handshake.

    True when the socket may proceed: the policy didn't refuse its address, or
    its account is exempt. Otherwise it is closed and False returned.
    """
    country = websocket.scope.get(cp.SCOPE_REFUSED)
    if country is None:
        return True
    if user_id is not None:
        policy = await cp.current_policy(engine)
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            if await cp.is_exempt(session, user_id, policy):
                websocket.scope[cp.SCOPE_EXEMPT] = True
                return True
    try:
        await websocket.close(
            code=WS_CLOSE_COUNTRY_REFUSED, reason=refusal_message(country)
        )
    except Exception:
        pass
    return False


# ---------------------------------------------------------------------------
# Admin API
# ---------------------------------------------------------------------------


class CountryPolicyBody(BaseModel):
    """The policy as the admin API reads and writes it."""

    mode: str = Field(cp.MODE_OFF, description="off, deny or allow")
    countries: List[str] = Field(
        default_factory=list, description="ISO 3166-1 alpha-2 codes"
    )
    admit_unknown: bool = Field(
        True, description="Admit addresses GeoLite2 cannot place"
    )
    exempt_federation: bool = Field(
        True, description="Don't check the signed federation protocol"
    )
    exempt_backchannel: bool = Field(
        True,
        description=(
            "Don't check the endpoints other servers call: OIDC token, "
            "userinfo, JWKS, discovery, introspection, revocation; webhooks"
        ),
    )
    exempt_users: List[str] = Field(
        default_factory=list, description="Usernames of exempt accounts"
    )


class CountryPolicyResponse(CountryPolicyBody):
    geoip_available: bool = Field(
        description="Whether a GeoLite2 database is loaded. Without one no "
        "address can be placed, so only admit_unknown decides."
    )


_ERROR_STATUS = {
    ErrorCode.InvalidInput: 400,
    ErrorCode.AccessDenied: 403,
}


def get_country_policy_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    from txwtf.api import JWTBearer, map_txwtf_errors

    jwt = JWTBearer(engine, jwt_secret, jwt_algorithm)
    router = APIRouter(
        tags=["traffic"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
            403: {"description": "Forbidden"},
        },
    )

    async def _response(session, policy: cp.CountryPolicy) -> CountryPolicyResponse:
        try:
            available = geo.get_geo_service().is_available()
        except Exception:
            available = False
        data = policy.to_dict()
        data.pop("exempt_user_ids")
        return CountryPolicyResponse(
            **data,
            exempt_users=await cp.usernames_for(session, policy.exempt_user_ids),
            geoip_available=available,
        )

    @router.get("/admin/traffic/country-policy", response_model=CountryPolicyResponse)
    async def get_country_policy(
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """The country deny/allow policy (TRAFFIC_ANALYTICS.md, section 7)."""
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.TrafficCountryPolicyGet],
            ) as session:
                return await _response(session, await cp.read_policy(session))

    @router.put("/admin/traffic/country-policy", response_model=CountryPolicyResponse)
    async def put_country_policy(
        body: CountryPolicyBody,
        token_payload: Annotated[dict, Depends(jwt)] = None,
    ):
        """Replace the country deny/allow policy.

        Takes effect on this node at once and on the others within a few
        seconds. Exempt accounts are named by username.
        """
        async with map_txwtf_errors(code_map=_ERROR_STATUS):
            async with get_session(
                engine,
                user_id=token_payload["user_id"],
                required_perms=[PermissionCode.TrafficCountryPolicySet],
            ) as session:
                user_ids = await cp.user_ids_for(session, body.exempt_users)
                fields = body.model_dump()
                fields.pop("exempt_users")
                try:
                    policy = cp.policy_from_dict(
                        {**fields, "exempt_user_ids": user_ids}
                    )
                except ValueError as e:
                    raise HTTPException(status_code=400, detail=str(e))
                await cp.write_policy(session, policy)
                logger.info(
                    "Country policy set by user %s: %s",
                    token_payload["user_id"],
                    policy.to_dict(),
                )
                return await _response(session, policy)

    return router
