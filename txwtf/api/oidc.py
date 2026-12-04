"""OIDC discovery endpoints (see docs/roadmap/OIDC_PROVIDER_DESIGN.md).

Phase 1 exposes the *public, unauthenticated* OpenID Connect discovery surface
relying parties use to find and trust this deployment as an identity provider:

- ``GET /.well-known/openid-configuration`` — OpenID Provider metadata.
- ``GET /.well-known/jwks.json`` — the RSA public signing key (JWK Set) used to
  verify ID Token (RS256) signatures.

Both endpoints are anonymous and never expose private key material. The
authorization/token/userinfo endpoints advertised in the metadata document are
implemented in later phases.
"""

import base64
import binascii
import html
import json
import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, BackgroundTasks, Form, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select

from txwtf.core import (
    authorized_session_deactivate,
    authorized_session_launch,
    authorized_session_verify,
    decode_jwt,
    execute_login,
    register_user,
    verify_login_2fa,
    oidc,
    oidc_flow,
    request_compat,
    set_session_user,
)
from txwtf.core import fed_auth
from txwtf.core.codes import SystemLogEventCode
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.defaults import DEFAULT_JWT_ALGORITHM
from txwtf.core.errors import CountryRefusedError, FederationError, TXWTFError
from txwtf.core.model import AuthorizedSession, User

logger = logging.getLogger(__name__)

# The interactive authorization endpoint identifies the browser user from a
# signed session cookie carrying their txwtf JWT (SameSite=Lax so it survives
# the top-level redirect the RP performs to /oauth/authorize; a custom
# Authorization header never survives that navigation, which is why the flow
# cannot be gated on a bearer header).
OIDC_SESSION_COOKIE = "txwtf_oidc_session"

# Double-submit CSRF cookie protecting the login and consent form POSTs.
OIDC_CSRF_COOKIE = "txwtf_oidc_csrf"

# Discovery documents are safe to cache briefly; keys rotate rarely.
_CACHE_CONTROL = "public, max-age=300"

# Token responses carry credentials and MUST NOT be cached (RFC 6749 §5.1).
_NO_STORE_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def get_oidc_router(
    engine: AsyncEngine, jwt_secret: str = None, jwt_algorithm: str = None
) -> APIRouter:
    """Create the public OIDC discovery router (keys + provider metadata).

    Mounted with no prefix so both routes resolve at the site root, matching how
    federation serves ``/.well-known/txwtf``.
    """

    router = APIRouter(
        tags=["oidc"],
        responses={404: {"description": "Not found"}},
    )

    @router.get("/.well-known/openid-configuration")
    async def openid_configuration():
        """Return this deployment's OpenID Provider metadata document."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            config = await oidc.openid_configuration(session)
        return JSONResponse(
            content=config,
            media_type="application/json",
            headers={"Cache-Control": _CACHE_CONTROL},
        )

    @router.get("/.well-known/jwks.json")
    async def jwks():
        """Return the JWK Set of public signing keys (ID Token verification)."""
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            keys = await oidc.oidc_jwks(session)
        return JSONResponse(
            content=keys,
            media_type="application/json",
            headers={"Cache-Control": _CACHE_CONTROL},
        )

    return router


# ---------------------------------------------------------------------------
# OIDC authorization-code flow endpoints (authorize / token / userinfo)
# ---------------------------------------------------------------------------


def _redirect_with_params(redirect_uri: str, params: dict) -> str:
    """Append ``params`` to ``redirect_uri`` as query parameters (spec-safe)."""
    parts = urlsplit(redirect_uri)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.update({k: v for k, v in params.items() if v is not None})
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment)
    )


# OAuth 2.0 Multiple Response Type Encoding Practices / OAuth 2.0 Form Post
# Response Mode. "query" is the default for the authorization-code flow and is
# what every response used before this existed.
RESPONSE_MODES_SUPPORTED = ("query", "fragment", "form_post")


def _redirect_with_fragment(redirect_uri: str, params: dict) -> str:
    """Put ``params`` in the URL fragment rather than the query string.

    The fragment never reaches the server, so this keeps the code out of the
    RP's access logs and Referer headers at the cost of needing script at the
    redirect target to read it.
    """
    parts = urlsplit(redirect_uri)
    existing = dict(parse_qsl(parts.fragment, keep_blank_values=True))
    existing.update({k: v for k, v in params.items() if v is not None})
    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, parts.query, urlencode(existing))
    )


def _form_post_html(redirect_uri: str, params: dict) -> str:
    """Render the self-submitting form for ``response_mode=form_post``.

    The parameters travel in a POST body instead of the URL, so they stay out
    of browser history, Referer headers and server logs -- the reason an RP
    asks for this mode.

    Every value is HTML-escaped, including the action URL. These are
    attacker-influenced (``state`` comes straight from the RP's request), and
    this is the one response path that puts them into a document rather than a
    header, so escaping is what keeps it from being an XSS sink.
    """
    fields = "\n".join(
        f'    <input type="hidden" name="{html.escape(str(k))}" '
        f'value="{html.escape(str(v))}">'
        for k, v in params.items()
        if v is not None
    )
    return f"""<!DOCTYPE html>
<html>
<head><title>Submitting…</title></head>
<body onload="document.forms[0].submit()">
  <form method="post" action="{html.escape(redirect_uri)}">
{fields}
    <noscript><button type="submit">Continue</button></noscript>
  </form>
</body>
</html>"""


def _authz_response(redirect_uri: str, params: dict, response_mode: Optional[str]):
    """Return the authorization response in the mode the RP asked for.

    Every reply that goes back to the relying party -- success or error --
    routes through here, so a mode is honoured consistently rather than only
    on the happy path. An RP that asked for form_post and got a 302 on the
    error branch would be a spec violation and, worse, would leak the error in
    the URL it was trying to keep parameters out of.
    """
    mode = response_mode or "query"
    if mode == "fragment":
        return RedirectResponse(
            _redirect_with_fragment(redirect_uri, params), status_code=302
        )
    if mode == "form_post":
        # no-store: this document carries the authorization code.
        return HTMLResponse(
            _form_post_html(redirect_uri, params),
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )
    return RedirectResponse(
        _redirect_with_params(redirect_uri, params), status_code=302
    )


def _oauth_error(
    error: str,
    description: str = "",
    status_code: int = 400,
    headers: Optional[dict] = None,
) -> JSONResponse:
    """Return an RFC 6749 error JSON response."""
    body = {"error": error}
    if description:
        body["error_description"] = description
    return JSONResponse(status_code=status_code, content=body, headers=headers or {})


def _parse_client_auth(request: Request, form) -> tuple:
    """Extract (client_id, client_secret) from Basic header or POST body.

    Supports ``client_secret_basic`` (HTTP Basic) and ``client_secret_post``
    (form fields). The Basic header takes precedence when present.
    """
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Basic "):
        try:
            raw = base64.b64decode(auth[len("Basic ") :]).decode("utf-8")
            client_id, _, client_secret = raw.partition(":")
            return client_id, client_secret
        except (binascii.Error, ValueError, UnicodeDecodeError):
            return None, None
    return form.get("client_id"), form.get("client_secret")


async def _load_user(session, user_id: int) -> Optional[User]:
    return (await session.exec(select(User).where(User.id == user_id))).first()


async def _session_auth_time(session, session_uuid: str):
    """Return when the browser session's user actually authenticated.

    The OIDC ``auth_time`` claim must report the end user's authentication
    time, not the consent time — a user recognized from an existing session
    cookie may have logged in long before this authorization. Falls back to
    None (issue_authorization_code then defaults to now) if the session row
    cannot be found.
    """
    row = (
        await session.exec(
            select(AuthorizedSession).where(AuthorizedSession.uuid == session_uuid)
        )
    ).first()
    return row.created_time if row is not None else None


# ---------------------------------------------------------------------------
# Interactive authorization: session cookie + login/consent
# ---------------------------------------------------------------------------

# The OIDC request parameters we round-trip through the login/consent forms so
# the flow can resume after the user authenticates.
_FLOW_PARAMS = (
    "response_type",
    "client_id",
    "redirect_uri",
    "scope",
    "state",
    "nonce",
    "code_challenge",
    "code_challenge_method",
    "prompt",
    "max_age",
    "login_hint",
    # Carried through the login/consent round trip as a hidden field so the
    # final response still honours the mode the RP asked for. A mode that
    # survived only to the consent screen and then silently reverted to a
    # query redirect would be worse than not supporting it.
    "response_mode",
    # Device Authorization Grant (RFC 8628). When ``device_ref`` is present the
    # same sign-in pages (password, 2FA, sign-up, "sign in with your home
    # instance") serve the device verification flow instead of an
    # authorization request: ``device_ref`` is the browser's unguessable handle
    # on the pending request and ``user_code`` is the code shown back to the
    # user to confirm. See _validate_device.
    "device_ref",
    "user_code",
)

# Upper bounds for attacker-controlled flow parameters, sized to the columns
# they land in (see migrations/versions/a9b0c1_add_oidc_flow_tables.py).
_PARAM_MAX_LEN = {
    "response_mode": 16,
    "client_id": 64,
    "redirect_uri": 1024,
    "scope": 512,
    "state": 512,
    "nonce": 512,
    "code_challenge": 256,
    "prompt": 64,
    "max_age": 16,
    "login_hint": 256,
    "device_ref": 64,
    "user_code": 16,
}

# base64url(SHA-256) with padding stripped is always 43 characters.
_S256_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")

# Upper bound for the unauthenticated ``id_token_hint`` at /oauth/logout.
# Comfortably above a real RS256 ID token (~1KB) while keeping junk away from
# signature verification, which deserializes every published signing key.
_MAX_ID_TOKEN_HINT = 8192


def _is_local_request(request: Request) -> bool:
    """True only for plain-http loopback dev traffic.

    Used to decide whether omitting ``Secure`` is acceptable. Anything that is
    not literally localhost is treated as production.
    """
    host = (request.url.hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1", "testserver")


def _cookie_is_secure(request: Request) -> bool:
    """Whether cookies must carry ``Secure``.

    Deliberately NOT ``request.url.scheme == "https"``: behind a
    TLS-terminating proxy uvicorn only rewrites the scheme from
    ``X-Forwarded-Proto`` when the peer is in ``forwarded_allow_ips`` (default
    ``127.0.0.1``), which a container behind nginx is not — so the scheme reads
    ``http`` on a genuinely HTTPS request and the cookie would ship without
    ``Secure``. That cookie carries the user's full txwtf JWT, so an on-path
    attacker who can force one plaintext top-level navigation would capture a
    full-privilege credential. Fail closed: Secure everywhere except loopback
    http, and honour the forwarded header when present.
    """
    forwarded = request.headers.get("x-forwarded-proto", "")
    if forwarded:
        # May be a comma-separated chain; the client-most entry is first.
        return forwarded.split(",")[0].strip().lower() == "https"
    if request.url.scheme == "https":
        return True
    return not _is_local_request(request)


def _set_session_cookie(response, token: str, request: Request) -> None:
    """Attach the OIDC browser-session cookie carrying the user's txwtf JWT.

    HttpOnly (no JS access), SameSite=Lax (sent on the RP's top-level redirect
    but not on cross-site sub-requests), and Secure everywhere except plain
    loopback development (see :func:`_cookie_is_secure`).
    """
    response.set_cookie(
        OIDC_SESSION_COOKIE,
        token,
        httponly=True,
        secure=_cookie_is_secure(request),
        samesite="lax",
        path="/",
    )


def _set_csrf_cookie(response, request: Request, token: str) -> None:
    """Attach the double-submit CSRF cookie matching a form's hidden field.

    The same random value goes into an HttpOnly cookie and into the form. A
    cross-site attacker can neither read nor set the victim's cookie, so a
    forged POST cannot present a matching pair.

    This specifically defeats *login* CSRF — an attacker auto-submitting a form
    carrying THEIR credentials to plant their own session in the victim's
    browser, so that the victim's subsequent "Sign in with tx.wtf" mints codes
    for the attacker's account. That attack needs no cookie of the victim's, so
    SameSite alone does not stop it.
    """
    response.set_cookie(
        OIDC_CSRF_COOKIE,
        token,
        httponly=True,
        secure=_cookie_is_secure(request),
        samesite="lax",
        path="/",
    )


def _csrf_ok(request: Request, submitted: Optional[str]) -> bool:
    """Verify the double-submit pair, constant-time."""
    cookie = request.cookies.get(OIDC_CSRF_COOKIE)
    if not cookie or not submitted:
        return False
    return secrets.compare_digest(cookie, submitted)


def _origin_ok(request: Request) -> bool:
    """Reject obvious cross-site form posts (defense in depth beside CSRF).

    ``Sec-Fetch-Site`` is sent by current browsers on form submissions; when
    absent (older clients, non-browser callers) this check passes and the
    double-submit token remains the real gate.
    """
    site = request.headers.get("sec-fetch-site", "")
    return site in ("", "same-origin", "same-site", "none")


async def _authenticated_user(
    request: Request,
    engine: AsyncEngine,
    jwt_secret: str,
    jwt_algorithm: str,
) -> Optional[dict]:
    """Return the JWT payload of the logged-in browser user, or None.

    Reads the session cookie and validates it exactly as JWTBearer does
    (signature + live AuthorizedSession), so a revoked/expired session is
    rejected here too.
    """
    token = request.cookies.get(OIDC_SESSION_COOKIE)
    if not token:
        return None
    try:
        payload = decode_jwt(jwt_secret, jwt_algorithm, token)
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            await authorized_session_verify(session, payload["uuid"], jwt_secret)
        return payload
    except Exception:
        # Any decode/verify failure (bad signature, expired, revoked session,
        # malformed cookie) => treat as anonymous. Fail closed, never raise.
        return None


def _error_text(exc: Exception) -> str:
    """The human-readable half of a TXWTFError, without the enum repr."""
    args = getattr(exc, "args", ())
    for candidate in reversed(args):
        if isinstance(candidate, str) and candidate:
            return candidate
    return "Registration failed."


def _flow_qs(params: dict) -> str:
    """The flow parameters as a query string, for links that resume the flow."""
    return urlencode(
        [
            (name, str(params[name]))
            for name in _FLOW_PARAMS
            if params.get(name) not in (None, "")
        ]
    )


def _is_device(params: dict) -> bool:
    """Whether these flow parameters belong to a device verification."""
    return bool(params.get("device_ref"))


def _resume_href(params: dict) -> str:
    """Where "start this sign-in over" links point.

    An authorization request restarts at /oauth/authorize; a device
    verification at /oauth/device, which takes the browser handle back to the
    sign-in page without asking for the user code again.
    """
    if _is_device(params):
        return "/oauth/device?" + urlencode(
            [
                ("device_ref", str(params.get("device_ref") or "")),
                ("user_code", str(params.get("user_code") or "")),
            ]
        )
    return "/oauth/authorize?" + _flow_qs(params)


def _may_skip_consent(params: dict, scope_str: str) -> bool:
    """Whether a recorded consent may stand in for the consent screen.

    Always, except for ``txwtf.api`` (full access to the account) delivered to
    a redirect URI that does not prove which application receives it. Anyone
    can send a public client's ``client_id`` with a loopback or private-use
    redirect, so a silent approval there would hand a full session to whatever
    local program asked first (RFC 8252 §8.6). An https redirect URI does prove
    it: only the registered site can receive the code.
    """
    if oidc_flow.API_SCOPE not in oidc_flow.parse_scope(scope_str):
        return True
    return urlsplit(params.get("redirect_uri") or "").scheme == "https"


def _hidden_fields(params: dict, csrf: Optional[str] = None) -> str:
    """Render the flow parameters as hidden form inputs (HTML-escaped)."""
    out = []
    for name in _FLOW_PARAMS:
        value = params.get(name)
        if value is None:
            continue
        out.append(
            f'<input type="hidden" name="{html.escape(name)}" '
            f'value="{html.escape(str(value))}">'
        )
    if csrf:
        out.append(
            f'<input type="hidden" name="csrf_token" value="{html.escape(csrf)}">'
        )
    return "\n".join(out)


_PAGE_CSS = (
    "body{font-family:system-ui,sans-serif;background:#0f1115;color:#e6e6e6;"
    "display:flex;min-height:100vh;align-items:center;justify-content:center;margin:0}"
    ".card{background:#181b21;border:1px solid #2a2e37;border-radius:12px;"
    "padding:28px 32px;max-width:360px;width:100%}"
    "h1{font-size:18px;margin:0 0 4px}p{color:#9aa0aa;font-size:13px;margin:4px 0 18px}"
    "label{display:block;font-size:12px;color:#9aa0aa;margin:12px 0 4px}"
    "input[type=text],input[type=password]{width:100%;box-sizing:border-box;"
    "padding:9px 10px;border-radius:7px;border:1px solid #2a2e37;background:#0f1115;"
    "color:#e6e6e6;font-size:14px}"
    "button{margin-top:18px;width:100%;padding:10px;border:0;border-radius:7px;"
    "font-size:14px;font-weight:600;cursor:pointer}"
    ".primary{background:#3b82f6;color:#fff}.secondary{background:#2a2e37;color:#e6e6e6;margin-top:8px}"
    ".err{color:#f87171;font-size:13px;margin:8px 0}"
    ".scopes{font-size:13px;color:#c7ccd4;margin:6px 0 0;padding-left:18px}.alt{font-size:13px;color:#9aa0aa;margin:14px 0 0;text-align:center}.alt a{color:#3b82f6}"
    ".stack{display:flex;flex-direction:column;gap:12px;max-width:360px;width:100%}"
    ".fed{padding:18px 32px}.fedhead{margin:0 0 6px}"
    ".brand{display:flex;align-items:center;gap:10px;margin:0 0 14px;"
    "padding:0 0 14px;border-bottom:1px solid #2a2e37}"
    ".brand img{width:40px;height:40px;border-radius:8px;object-fit:contain;"
    "background:#0f1115;flex:0 0 auto}"
    ".brand .to{font-size:12px;color:#9aa0aa;margin:0}"
    ".brand .who{font-size:14px;color:#e6e6e6;font-weight:600;margin:0}"
    ".scopes li.full{color:#fbbf24}"
    ".code{font:600 22px ui-monospace,monospace;letter-spacing:3px;color:#e6e6e6;"
    "text-align:center;margin:8px 0 14px}"
)


# The strongest CSP we can give the pages users type a password into. Locked
# to default-src 'none', so scripts (there are none), connect, object, etc. are
# forbidden -- defense-in-depth so a future interpolation regression could not
# escalate to script execution or repoint the form. Only what these pages
# actually use is opened:
#   style-src 'unsafe-inline'  -- the server-emitted <style> (WE control it; no
#                                 client CSS ever reaches it, only validated
#                                 colour tokens and https url()s)
#   img-src / media-src https: -- the client's logo + optional background
#                                 image/video, https-only per core validation
#   form-action 'self'         -- the login/2FA/consent forms only ever POST
#                                 back to this origin; a repointed form cannot
#                                 exfiltrate the typed password
#   base-uri 'none', frame-ancestors 'none' -- no <base> hijack, no framing
#                                 (consent-screen clickjacking, RFC 9700 §4.16)
# Referrer-Policy: no-referrer keeps the authorize URL (client_id/state/nonce/
# login_hint, which may be the user's email) from leaking to a theming-asset
# host the client chose.
_FRAME_DENY_HEADERS = {
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; img-src https:; "
        "media-src https:; form-action 'self'; base-uri 'none'; "
        "frame-ancestors 'none'"
    ),
    "Referrer-Policy": "no-referrer",
}

_PAGE_HEADERS = {**_NO_STORE_HEADERS, **_FRAME_DENY_HEADERS}


def _federated_section(
    params: dict, csrf: str, providers: list, allow_discovery: bool
) -> str:
    """Render the "sign in from another instance" chooser.

    Omitted entirely when federated authentication is off or no provider is
    configured, so a deployment that does not broker shows exactly the login
    form it showed before.
    """
    if not providers and not allow_discovery:
        return ""
    buttons = "".join(
        '<button class="secondary" type="submit" name="domain" value="'
        f'{html.escape(p["domain"])}">Sign in with '
        f'{html.escape(p["display_name"])}</button>'
        for p in providers
    )
    address_field = ""
    if allow_discovery:
        address_field = (
            "<label>Or your address on another instance</label>"
            '<input type="text" name="address" placeholder="you@other.example">'
            '<button class="secondary" type="submit">Continue</button>'
        )
    return f"""<form class="card fed" method="post" action="/oauth/authorize/federated">
<p class="fedhead">Your account lives somewhere else?</p>
{buttons}
{address_field}
{_hidden_fields(params, csrf)}
</form>"""


def _brand_of(client) -> dict:
    """The bits of a client the flow pages show: name, logo, and theming."""
    return {
        "client_name": client.client_name,
        "logo_uri": getattr(client, "logo_uri", None),
        "background_uri": getattr(client, "background_uri", None),
        "background_video_uri": getattr(client, "background_video_uri", None),
        "bg_color": getattr(client, "bg_color", None),
        "accent_color": getattr(client, "accent_color", None),
    }


def _brand_style(brand: Optional[dict]) -> str:
    """A per-client CSS override block, or '' when the client set no theme.

    Emitted AFTER _PAGE_CSS so these rules win. Every value here was validated
    in core: colours match a strict hex/rgb pattern (no CSS-breaking chars) and
    URLs are https with no character that could escape a ``url('...')``. So this
    interpolates client theming WITHOUT ever accepting client CSS -- the page
    that takes a password is never restyleable into an impersonation of another
    site.
    """
    if not brand:
        return ""
    bg = str(brand.get("bg_color") or "")
    accent = str(brand.get("accent_color") or "")
    bg_img = str(brand.get("background_uri") or "")
    bg_vid = str(brand.get("background_video_uri") or "")
    # These values are interpolated into a <style> element, which is HTML "raw
    # text": the parser does NOT decode entities inside it, so html.escape here
    # would be WRONG -- it turns a legitimate '&' (a URL query separator, a
    # signed/cache-busting background URL) into a literal '&amp;' the CSS parser
    # then requests verbatim, breaking the asset. The guard for this context is
    # VALIDATION, not escaping: validate_css_color restricts colours to a bare
    # hex/rgb token, and validate_https_asset_uri rejects every character that
    # could break out of url('...') ("'()<> etc). So interpolate raw.
    parts = []
    if bg:
        parts.append(f"body{{background-color:{bg}}}")
    if bg_img and not bg_vid:
        parts.append(
            f"body{{background-image:url('{bg_img}');"
            "background-size:cover;background-position:center;"
            "background-attachment:fixed}"
        )
    if bg_img or bg_vid:
        # A scrim keeps the card and banner readable over any media, and the
        # card is lifted above the fixed background layer.
        parts.append(
            "body::before{content:'';position:fixed;inset:0;"
            "background:rgba(6,8,14,.55);z-index:-1;pointer-events:none}"
        )
        parts.append(".card{position:relative;z-index:1}")
    if bg_vid:
        parts.append(
            ".bg-video{position:fixed;inset:0;width:100vw;height:100vh;"
            "object-fit:cover;z-index:-2;pointer-events:none}"
        )
    if accent:
        parts.append(f".primary{{background:{accent}}}")
        parts.append(f"input:focus{{outline:none;border-color:{accent}}}")
        parts.append(f".brand .who{{color:{accent}}}")
    if not parts:
        return ""
    return "<style>" + "".join(parts) + "</style>"


def _brand_background(brand: Optional[dict]) -> str:
    """The looping <video> background element, or '' when none is set.

    Placed first in <body> so it sits behind everything (z-index -2 via
    _brand_style). Muted + playsinline so it autoplays; the background image,
    if any, is its poster/first-frame fallback.
    """
    if not brand:
        return ""
    vid = str(brand.get("background_video_uri") or "")
    if not vid:
        return ""
    poster = str(brand.get("background_uri") or "")
    poster_attr = f' poster="{html.escape(poster)}"' if poster else ""
    return (
        f'<video class="bg-video" autoplay muted loop playsinline'
        f'{poster_attr}><source src="{html.escape(vid)}"></video>'
    )


def _client_return_link(client) -> Optional[str]:
    """A safe "return to the client" URL for the signed-out page, or None.

    Prefers a registered post_logout_redirect_uri; falls back to the ORIGIN of
    the client's first redirect_uri. Both are REGISTERED client data, never an
    attacker-supplied query parameter, and this is a link the user CLICKS -- not
    an automatic redirect -- so it is not an open-redirect surface even though
    it skips the exact-match the auto-redirect path applies.
    """
    if client is None:
        return None
    for uri in oidc_flow.client_post_logout_uris(client):
        return uri
    for ru in oidc_flow.client_redirect_uris(client):
        parts = urlsplit(ru)
        if parts.scheme in ("https", "http") and parts.netloc:
            return urlunsplit((parts.scheme, parts.netloc, "/", "", ""))
    return None


def _signed_out_html(client) -> str:
    """The RP-initiated-logout confirmation page.

    Branded like the rest of the flow when the client is known, and -- the point
    of this page -- offering a link back to the relying party instead of a dead
    end. When the client is unknown (no id_token_hint/client_id) it degrades to
    the plain "signed out of tx.wtf" confirmation.
    """
    brand = _brand_of(client) if client is not None else None
    name = html.escape(str(getattr(client, "client_name", "") or "")) if client else ""
    # Just the logo mark -- NOT _brand_header, whose "to continue to <name>"
    # copy is sign-in wording that would read wrong on a sign-out page.
    logo = str(brand.get("logo_uri") or "") if brand else ""
    logo_html = (
        f"<img src='{html.escape(logo)}' alt='' style='width:44px;height:44px;"
        "object-fit:contain;border-radius:8px;margin:0 auto 12px;display:block'>"
        if logo
        else ""
    )
    ret = _client_return_link(client)
    back = ""
    if ret:
        label = f"Return to {name}" if name else "Return to the site"
        back = (
            f"<a class='primary' href='{html.escape(ret)}' "
            "style='display:block;margin-top:18px;padding:10px;border-radius:7px;"
            "text-align:center;text-decoration:none;font-weight:600'>"
            f"{label}</a>"
        )
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Signed out — tx.wtf</title><style>{_PAGE_CSS}</style>"
        f"{_brand_style(brand)}</head><body>{_brand_background(brand)}"
        f"<div class='card'>{logo_html}"
        "<h1>Signed out</h1>"
        "<p>You have been signed out of tx.wtf.</p>"
        f"{back}</div></body></html>"
    )


def _brand_header(brand: Optional[dict]) -> str:
    """Render the "to continue to <client>" banner, or '' when unbranded.

    A user lands on these pages from someone ELSE's site, so the first thing
    the card answers is why they are here. Everything interpolated is escaped;
    the logo URL was https-validated at registration and the page CSP repeats
    the restriction.
    """
    if not brand or not brand.get("client_name"):
        return ""
    name = html.escape(str(brand["client_name"]))
    logo = str(brand.get("logo_uri") or "")
    img = f'<img src="{html.escape(logo)}" alt="">' if logo else ""
    return (
        f'<div class="brand">{img}'
        f'<div><p class="to">to continue to</p>'
        f'<p class="who">{name}</p></div></div>'
    )


def _login_page(
    params: dict,
    request: Request,
    error: Optional[str] = None,
    providers: Optional[list] = None,
    allow_discovery: bool = False,
    brand: Optional[dict] = None,
) -> HTMLResponse:
    """Server-rendered login form; posts back to /oauth/authorize/login.

    When this deployment brokers logins for peer instances, the page also
    carries an instance chooser posting to /oauth/authorize/federated. Both
    forms share one CSRF token, since both are protected by the same
    double-submit cookie set on this response.
    """
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    # login_hint (OIDC Core 3.1.2.1) prefills the identifier the RP expects.
    # Escaped like every other reflected parameter.
    login_hint = html.escape(str(params.get("login_hint") or ""))
    csrf = secrets.token_urlsafe(32)
    federated = _federated_section(params, csrf, providers or [], allow_discovery)
    # Registration happens INSIDE the authorization request rather than by
    # sending the user off to the app: an account created elsewhere leaves them
    # stranded, having to find their way back to the relying party and start
    # the flow again.  Same idiom the 2FA page uses to offer a restart.
    register_href = html.escape("/oauth/authorize/register?" + _flow_qs(params))
    body = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign in — tx.wtf</title><style>{_PAGE_CSS}</style>{_brand_style(brand)}</head><body>
{_brand_background(brand)}<div class="stack">
<form class="card" method="post" action="/oauth/authorize/login" autocomplete="on">
{_brand_header(brand)}
<h1>Sign in to tx.wtf</h1>
<p>{"Use your tx.wtf account to continue." if brand else "An application is requesting access to your account."}</p>
{err}
<label>Username</label><input type="text" name="username" value="{login_hint}" autofocus required>
<label>Password</label><input type="password" name="password" required>
{_hidden_fields(params, csrf)}
<button class="primary" type="submit">Sign in</button>
<p class="alt">No account? <a href="{register_href}">Create one</a> and you will be
returned here to finish signing in.</p>
</form>
{federated}
</div></body></html>"""
    resp = HTMLResponse(content=body, headers=dict(_PAGE_HEADERS))
    _set_csrf_cookie(resp, request, csrf)
    return resp


def _register_page(
    params: dict,
    request: Request,
    *,
    invite_required: bool,
    error: Optional[str] = None,
    values: Optional[dict] = None,
    brand: Optional[dict] = None,
) -> HTMLResponse:
    """Server-rendered sign-up form, inside the authorization request.

    The authorize page previously offered no way to create an account, so a
    newcomer sent here by a relying party hit a password prompt with nowhere to
    go: they had to discover the app on their own, register, and then restart
    the flow from the relying party. This keeps them in the request — on
    success they are signed in and continue straight to consent.

    Field values are echoed back on error so a rejected password does not cost
    the user everything else they typed.
    """
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    v = values or {}

    def _val(key: str) -> str:
        return html.escape(str(v.get(key) or ""))

    invite = ""
    if invite_required:
        invite = f"""<label>Invite code</label>
<input type="text" name="invite_code" value="{_val("invite_code")}" required>"""

    csrf = secrets.token_urlsafe(32)
    back_href = html.escape(_resume_href(params))
    body = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Create an account — tx.wtf</title><style>{_PAGE_CSS}</style></head><body>
<form class="card" method="post" action="/oauth/authorize/register" autocomplete="on">
{_brand_header(brand)}
<h1>Create a tx.wtf account</h1>
<p>You will be signed in and returned to the application that sent you here.</p>
{err}
<label>Username</label><input type="text" name="username" value="{_val("username")}" autofocus required>
<label>Display name</label><input type="text" name="name" value="{_val("name")}" required>
<label>Email</label><input type="text" name="email" value="{_val("email")}" required>
<label>Password</label><input type="password" name="password" required>
<label>Confirm password</label><input type="password" name="verify_password" required>
{invite}
{_hidden_fields(params, csrf)}
<button class="primary" type="submit">Create account</button>
<p class="alt">Already have one? <a href="{back_href}">Sign in</a></p>
</form></body></html>"""
    resp = HTMLResponse(content=body, headers=dict(_PAGE_HEADERS))
    _set_csrf_cookie(resp, request, csrf)
    return resp


async def _country_refused_page(
    engine: AsyncEngine,
    params: dict,
    request: Request,
    exc: CountryRefusedError,
    brand: Optional[dict] = None,
) -> HTMLResponse:
    """The login form again, saying the country policy refused the sign-in.

    403, like the API's refusal. Only an exempt account can sign in from a
    refused country, and the page says the same whatever was typed.
    """
    resp = await _login_page_for(
        engine, params, request, error=str(exc._msg), brand=brand
    )
    resp.status_code = 403
    return resp


async def _login_page_for(
    engine: AsyncEngine,
    params: dict,
    request: Request,
    error: Optional[str] = None,
    brand: Optional[dict] = None,
) -> HTMLResponse:
    """``_login_page`` with the instance chooser filled in from the database.

    Chooser lookup failures are swallowed: a broken provider list must degrade
    to a plain password form, never to an unusable login page.
    """
    providers: list = []
    allow_discovery = False
    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            if await fed_auth.is_auth_enabled(session):
                allow_discovery = await fed_auth.allow_discovery(session)
                providers = [
                    {"domain": p.domain, "display_name": p.display_name or p.domain}
                    for p in await fed_auth.list_providers(session, enabled_only=True)
                ]
    except Exception:  # noqa: BLE001
        logger.warning("Could not load federated-auth providers", exc_info=True)
    return _login_page(params, request, error, providers, allow_discovery, brand)


def _two_factor_page(
    params: dict,
    request: Request,
    challenge: str,
    error: Optional[str] = None,
    brand: Optional[dict] = None,
) -> HTMLResponse:
    """Server-rendered emailed-code form for accounts with the login second
    factor on (#16); posts back to /oauth/authorize/2fa. The challenge handle
    is carried as a hidden field like the flow parameters. A link back to the
    password form (GET /oauth/authorize with the same flow parameters) is
    always offered: after a burned or expired challenge re-submitting the
    code form can never succeed, and only a fresh password step mints a new
    challenge."""
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    csrf = secrets.token_urlsafe(32)
    restart_href = html.escape(_resume_href(params))
    body = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sign-in code — tx.wtf</title><style>{_PAGE_CSS}</style>{_brand_style(brand)}</head><body>
{_brand_background(brand)}<form class="card" method="post" action="/oauth/authorize/2fa" autocomplete="off">
{_brand_header(brand)}
<h1>Enter your sign-in code</h1>
<p>We emailed a 6-digit code to the address on your account. Enter it to
finish signing in.</p>
{err}
<label>Sign-in code</label><input type="text" name="code" inputmode="numeric" autocomplete="one-time-code" maxlength="6" autofocus required>
<input type="hidden" name="challenge" value="{html.escape(challenge)}">
{_hidden_fields(params, csrf)}
<button class="primary" type="submit">Verify</button>
<p style="margin:14px 0 0"><a href="{restart_href}" style="color:#9aa0aa">Sign in with your password again to get a new code</a></p>
</form></body></html>"""
    resp = HTMLResponse(content=body, headers=dict(_PAGE_HEADERS))
    _set_csrf_cookie(resp, request, csrf)
    return resp


def _scope_items(scopes: list) -> str:
    """The consent screen's list of what is being granted.

    Scopes are listed by name, except ``txwtf.api``, which is spelled out: it
    is not "some of your data" but the account itself, and the person deciding
    has to be told that in plain words.
    """
    items = []
    for s in scopes:
        if s == oidc_flow.API_SCOPE:
            items.append(
                '<li class="full"><b>Full access to your account.</b> It can '
                "do anything you can do on tx.wtf: post, send messages and "
                "move money. Allow this only for an app you installed "
                f"yourself. ({html.escape(s)})</li>"
            )
        else:
            items.append(f"<li>{html.escape(s)}</li>")
    return "".join(items)


def _consent_page(
    params: dict, request: Request, username: str, brand: dict
) -> HTMLResponse:
    """Server-rendered consent form.

    Posts to /oauth/authorize/decision, or for a device verification to
    /oauth/device/decision, where it also shows the user code so the person
    can check it matches their device (RFC 8628 §5.4).
    """
    client_name = str(brand.get("client_name") or "")
    scopes = oidc_flow.parse_scope(params.get("scope") or "")
    csrf = secrets.token_urlsafe(32)
    action = "/oauth/authorize/decision"
    device = ""
    if _is_device(params):
        action = "/oauth/device/decision"
        device = (
            "<p>Only continue if this code is the one shown on your device:</p>"
            f'<p class="code">{html.escape(str(params.get("user_code") or ""))}</p>'
            "<p>If someone sent you this link or code, deny it.</p>"
        )
    body = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Authorize — tx.wtf</title><style>{_PAGE_CSS}</style>{_brand_style(brand)}</head><body>
{_brand_background(brand)}<form class="card" method="post" action="{action}">
{_brand_header(brand)}
<h1>Authorize {html.escape(client_name)}</h1>
{device}
<p>Signed in as <b>{html.escape(username)}</b>. This application will be able to
access:</p>
<ul class="scopes">{_scope_items(scopes)}</ul>
{_hidden_fields(params, csrf)}
<button class="primary" type="submit" name="decision" value="approve">Allow</button>
<button class="secondary" type="submit" name="decision" value="deny">Deny</button>
</form></body></html>"""
    resp = HTMLResponse(content=body, headers=dict(_PAGE_HEADERS))
    _set_csrf_cookie(resp, request, csrf)
    return resp


def _device_message_page(
    title: str, message: str, status_code: int = 200
) -> HTMLResponse:
    """A device-flow outcome page: approved, denied, or expired."""
    body = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{html.escape(title)} — tx.wtf</title><style>{_PAGE_CSS}</style></head><body>
<div class="card"><h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>
<p class="alt"><a href="/oauth/device">Enter a different code</a></p></div>
</body></html>"""
    return HTMLResponse(
        content=body, status_code=status_code, headers=dict(_PAGE_HEADERS)
    )


def _device_entry_page(
    request: Request, user_code: str = "", error: Optional[str] = None
) -> HTMLResponse:
    """The verification page (RFC 8628 §3.3): type the code from the device.

    Rendered pre-filled when reached through ``verification_uri_complete``,
    but still submitted by the user rather than looked up on GET: the POST is
    the rate-limited step, and a lookup on GET would be a way around it.
    """
    err = f'<div class="err">{html.escape(error)}</div>' if error else ""
    csrf = secrets.token_urlsafe(32)
    body = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connect a device — tx.wtf</title><style>{_PAGE_CSS}</style></head><body>
<form class="card" method="post" action="/oauth/device" autocomplete="off">
<h1>Connect a device</h1>
<p>Enter the code shown on your device or terminal.</p>
{err}
<label>Code</label><input type="text" name="user_code" value="{html.escape(user_code)}" autocapitalize="characters" spellcheck="false" maxlength="16" autofocus required>
<input type="hidden" name="csrf_token" value="{html.escape(csrf)}">
<button class="primary" type="submit">Continue</button>
</form></body></html>"""
    resp = HTMLResponse(content=body, headers=dict(_PAGE_HEADERS))
    _set_csrf_cookie(resp, request, csrf)
    return resp


async def _validate_authorize(session, params: dict) -> tuple:
    """Validate an authorization request against the registered client.

    Returns ``(client, scope_str, error)``. ``error`` is a Response to return
    immediately: a 400 JSON when the client/redirect_uri is untrusted (never
    redirect to an unregistered destination — open-redirect / code exfil), or a
    302 back to the RP for protocol errors once the redirect target IS trusted.
    On success ``error`` is None. This runs at BOTH the GET authorize and the
    POST decision so a tampered hidden field can never smuggle a bad request
    past the consent form (fail closed on every entry point).
    """
    client_id = params.get("client_id") or ""
    redirect_uri = params.get("redirect_uri") or ""
    state = params.get("state")

    # Reject oversized parameters before anything touches the DB or echoes
    # them back. The columns behind these are VARCHAR(512)/(256), so an
    # oversized value is a 500 on Postgres/strict MySQL (after the user has
    # already typed their password) or a silent truncation that breaks the
    # RP's nonce check. They are also echoed into the form HTML and the
    # Location header, so bounding them caps the amplification too.
    for name, limit in _PARAM_MAX_LEN.items():
        value = params.get(name)
        if value is not None and len(str(value)) > limit:
            return (
                None,
                None,
                _oauth_error(
                    "invalid_request",
                    f"{name} exceeds the maximum length of {limit} characters",
                    status_code=400,
                ),
            )

    if _is_device(params):
        return await _validate_device(session, params)

    client = await oidc_flow.get_oidc_client(session, client_id)
    if client is None:
        return (
            None,
            None,
            _oauth_error("invalid_client", "Unknown client_id", status_code=400),
        )
    # Exact match, except that a loopback redirect may name any port
    # (RFC 8252 §7.3) -- see oidc_flow.redirect_uri_matches.
    if not oidc_flow.client_allows_redirect_uri(client, redirect_uri):
        return (
            None,
            None,
            _oauth_error(
                "invalid_request",
                "redirect_uri is not registered for this client",
                status_code=400,
            ),
        )

    # Redirect target is trusted from here; protocol errors go back to the RP.

    # Validate response_mode before anything is allowed to use it. An
    # unrecognised mode is reported in the DEFAULT mode, never the requested
    # one -- honouring an unknown value is what it means for it to be invalid,
    # and dispatching on unvalidated input is how you end up with a response
    # channel nobody audited.
    requested_mode = params.get("response_mode") or ""
    if requested_mode and requested_mode not in RESPONSE_MODES_SUPPORTED:
        return (
            None,
            None,
            _authz_response(
                redirect_uri,
                {
                    "error": "invalid_request",
                    "error_description": "unsupported response_mode",
                    "state": params.get("state"),
                },
                None,
            ),
        )

    if (params.get("response_type") or "") != "code":
        return (
            None,
            None,
            _authz_response(
                redirect_uri,
                {"error": "unsupported_response_type", "state": state},
                params.get("response_mode"),
            ),
        )
    # A valid S256 challenge is always exactly 43 base64url characters. Shape-
    # checking here (not just non-emptiness) keeps non-ASCII and oversized
    # values out of the DB and out of the constant-time compare at exchange.
    if (
        not _S256_CHALLENGE_RE.match(params.get("code_challenge") or "")
        or params.get("code_challenge_method") != "S256"
    ):
        return (
            None,
            None,
            _authz_response(
                redirect_uri,
                {
                    "error": "invalid_request",
                    "error_description": "PKCE S256 code_challenge required",
                    "state": state,
                },
                params.get("response_mode"),
            ),
        )

    requested = oidc_flow.parse_scope(params.get("scope") or "")
    allowed = set(oidc_flow.client_allowed_scopes(client))
    if (
        "openid" not in requested
        or not set(requested).issubset(allowed)
        # Re-checked here, not only at registration, so a client whose
        # first-party flag was withdrawn (or a row edited by hand) can never
        # obtain a token that becomes an API session.
        or oidc_flow.scope_policy_problem(requested, bool(client.is_first_party))
    ):
        return (
            None,
            None,
            _authz_response(
                redirect_uri,
                {"error": "invalid_scope", "state": state},
                params.get("response_mode"),
            ),
        )

    return client, " ".join(requested), None


async def _validate_device(session, params: dict) -> tuple:
    """The device-verification counterpart of :func:`_validate_authorize`.

    Resolves the browser's handle to a still-pending device authorization and
    returns ``(client, scope_str, error)`` like its sibling. There is no
    redirect URI to report an error to, so a failure is a page telling the
    user to start again.

    On success the request's client and scope are written into ``params``:
    the consent page renders what the DEVICE asked for, read from the
    database, never what a form field claims.
    """
    record = await oidc_flow.resolve_device_ref(
        session, params.get("device_ref"), params.get("user_code") or ""
    )
    client = (
        await oidc_flow.get_oidc_client(session, record.client_id)
        if record is not None
        else None
    )
    if (
        record is None
        or client is None
        or not client.allow_device_grant
        or oidc_flow.scope_policy_problem(
            oidc_flow.parse_scope(record.scope), bool(client.is_first_party)
        )
    ):
        return (
            None,
            None,
            _device_message_page(
                "This sign-in request has expired",
                "Start signing in again on your device to get a new code.",
                status_code=400,
            ),
        )
    params["client_id"] = client.client_id
    params["scope"] = record.scope
    params["user_code"] = oidc_flow.format_user_code(
        oidc_flow.normalize_user_code(params.get("user_code"))
    )
    return client, record.scope, None


def _prompt_none_error(params: dict, error: str):
    """Return the OIDC error for a ``prompt=none`` request needing interaction.

    Goes back to the RP as a redirect (the redirect_uri is already validated by
    this point) rather than rendering anything — the entire contract of
    ``prompt=none`` is that the user sees no UI.
    """
    return _authz_response(
        params.get("redirect_uri") or "",
        {"error": error, "state": params.get("state")},
        params.get("response_mode"),
    )


def _parse_max_age(raw) -> Optional[int]:
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


async def _needs_reauth(session, payload: dict, params: dict) -> bool:
    """Whether ``max_age`` requires a fresher authentication than we have.

    OIDC Core 3.1.2.1: when ``max_age`` is present the provider must
    re-authenticate if the elapsed time since ``auth_time`` exceeds it. Without
    this an RP asking for a fresh login for a sensitive operation would
    silently receive a session established days ago.
    """
    max_age = _parse_max_age(params.get("max_age"))
    if max_age is None:
        return False
    auth_time = await _session_auth_time(session, payload.get("uuid"))
    if auth_time is None:
        return True
    if auth_time.tzinfo is None:
        auth_time = auth_time.replace(tzinfo=timezone.utc)
    elapsed = (datetime.now(timezone.utc) - auth_time).total_seconds()
    return elapsed > max_age


async def _issue_code_redirect(session, params: dict, client, scope_str: str, payload):
    """Mint an authorization code and redirect back to the RP.

    Used on the paths that legitimately skip the consent screen: an existing
    recorded consent, or a successful ``prompt=none``.
    """
    raw_code = await oidc_flow.issue_authorization_code(
        session,
        client=client,
        user_id=payload["user_id"],
        redirect_uri=params.get("redirect_uri") or "",
        scope=scope_str,
        nonce=params.get("nonce"),
        code_challenge=params.get("code_challenge") or "",
        code_challenge_method=params.get("code_challenge_method") or "S256",
        auth_time=await _session_auth_time(session, payload.get("uuid")),
    )
    logger.info(
        "OIDC authorization code issued without prompt (client_id=%s user_id=%s)",
        client.client_id,
        payload["user_id"],
    )
    return _authz_response(
        params.get("redirect_uri") or "",
        {"code": raw_code, "state": params.get("state")},
        params.get("response_mode"),
    )


def get_oidc_flow_router(
    engine: AsyncEngine,
    jwt_secret: str = None,
    jwt_algorithm: str = DEFAULT_JWT_ALGORITHM,
) -> APIRouter:
    """Create the OIDC authorization-code flow router.

    - ``GET  /oauth/authorize`` — interactive authorization endpoint (PKCE
      required). The end user is authenticated in the browser via a session
      cookie; unauthenticated users get a login form, then a consent form.
    - ``POST /oauth/authorize/login`` — credential submit for the login form.
    - ``POST /oauth/authorize/decision`` — consent submit; issues the code.
    - ``POST /oauth/token`` — authorization-code exchange (client auth + PKCE).
    - ``GET  /oauth/userinfo`` — scope-gated claims for an opaque access token.

    These paths match what Phase-1 discovery already advertises.
    """
    router = APIRouter(
        tags=["oidc"],
        responses={
            400: {"description": "Bad Request"},
            401: {"description": "Unauthorized"},
        },
    )

    def _params_from(values: dict) -> dict:
        # code_challenge_method defaults to S256 (the only method we accept).
        p = {k: values.get(k) for k in _FLOW_PARAMS}
        p["code_challenge_method"] = values.get("code_challenge_method") or "S256"
        return p

    @router.get("/oauth/authorize")
    async def authorize(
        request: Request,
        response_type: str = "",
        client_id: str = "",
        redirect_uri: str = "",
        scope: str = "",
        state: Optional[str] = None,
        nonce: Optional[str] = None,
        code_challenge: str = "",
        code_challenge_method: str = "",
        prompt: str = "",
        max_age: str = "",
        login_hint: str = "",
        response_mode: str = "",
    ):
        """Interactive authorization endpoint.

        Validates the request against the registered client, then authenticates
        the browser user from the session cookie. An unauthenticated user gets
        a login form; an authenticated one whose consent is already on record
        is redirected straight back to the RP; otherwise a consent form.

        ``prompt`` (OIDC Core 3.1.2.1) is honoured: ``none`` forbids any UI,
        ``login`` forces re-authentication, ``consent`` forces a re-prompt.
        """
        params = _params_from(locals())
        prompts = set((prompt or "").split())

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            client, scope_str, error = await _validate_authorize(session, params)
            if error is not None:
                return error
            brand = _brand_of(client)

        payload = await _authenticated_user(request, engine, jwt_secret, jwt_algorithm)

        # prompt=none: no interaction whatsoever. Every reason we cannot
        # complete silently maps to a specific error back to the RP rather
        # than a rendered page.
        if "none" in prompts:
            if payload is None:
                return _prompt_none_error(params, "login_required")
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                if await _needs_reauth(session, payload, params):
                    return _prompt_none_error(params, "login_required")
                if not _may_skip_consent(
                    params, scope_str
                ) or not await oidc_flow.has_consent_for(
                    session, payload["user_id"], client.client_id, scope_str
                ):
                    return _prompt_none_error(params, "consent_required")
                return await _issue_code_redirect(
                    session, params, client, scope_str, payload
                )

        if payload is None or "login" in prompts:
            # prompt=login forces re-authentication even with a live session.
            return await _login_page_for(engine, params, request, brand=brand)

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            if await _needs_reauth(session, payload, params):
                # max_age exceeded: the RP asked for a fresher authentication
                # than this session can attest to.
                return await _login_page_for(engine, params, request, brand=brand)

            user = await _load_user(session, payload["user_id"])
            username = user.username if user is not None else str(payload["user_id"])

            # Consent already on record and wide enough: skip the screen.
            if (
                "consent" not in prompts
                and _may_skip_consent(params, scope_str)
                and await oidc_flow.has_consent_for(
                    session, payload["user_id"], client.client_id, scope_str
                )
            ):
                return await _issue_code_redirect(
                    session, params, client, scope_str, payload
                )

        return _consent_page(params, request, username, brand)

    @router.post("/oauth/authorize/login")
    async def authorize_login(
        request: Request,
        username: str = Form(...),
        password: str = Form(...),
        csrf_token: str = Form(""),
        response_type: str = Form(""),
        client_id: str = Form(""),
        redirect_uri: str = Form(""),
        scope: str = Form(""),
        state: Optional[str] = Form(None),
        nonce: Optional[str] = Form(None),
        code_challenge: str = Form(""),
        code_challenge_method: str = Form(""),
        response_mode: str = Form(""),
        device_ref: str = Form(""),
        user_code: str = Form(""),
    ):
        """Authenticate the login form, set the session cookie, show consent."""
        params = _params_from(locals())

        # Login CSRF: without this an attacker can auto-submit a cross-site
        # form carrying THEIR credentials and plant their session in the
        # victim's browser, so the victim then authorizes RPs into the
        # attacker's account. This POST needs no cookie of the victim's, so
        # SameSite does not protect it — the double-submit token does.
        if not _origin_ok(request) or not _csrf_ok(request, csrf_token):
            logger.warning("OIDC login rejected: CSRF validation failed")
            return await _login_page_for(
                engine, params, request, error="Your session expired. Please try again."
            )

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            client, _scope, error = await _validate_authorize(session, params)
            if error is not None:
                return error
            brand = _brand_of(client)
            try:
                user, token_payload = await execute_login(
                    session,
                    username,
                    password,
                    jwt_secret,
                    jwt_algorithm,
                    request_compat(request, request.headers.get("user-agent")),
                )
            except CountryRefusedError as exc:
                return await _country_refused_page(engine, params, request, exc, brand)
            except TXWTFError:
                return await _login_page_for(
                    engine,
                    params,
                    request,
                    error="Invalid username or password",
                    brand=brand,
                )

        if token_payload.get("two_factor_required"):
            # Password correct but the account wants the emailed code: no
            # session cookie yet, show the code form instead of consent.
            return _two_factor_page(
                params, request, token_payload["challenge"], brand=brand
            )

        resp = _consent_page(params, request, user.username, brand)
        _set_session_cookie(resp, token_payload["token"], request)
        return resp

    @router.get("/oauth/authorize/register")
    async def authorize_register_form(request: Request):
        """Show the sign-up form for an in-flight authorization request."""
        params = dict(request.query_params)
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            # Validate the flow before rendering: an invalid client_id or
            # redirect_uri must fail here exactly as it does on the sign-in
            # page, rather than after the user has typed a password.
            _client, _scope, error = await _validate_authorize(session, params)
            if error is not None:
                return error
            brand = _brand_of(_client)
            from txwtf.core.invites import is_invite_only_mode

            invite_required = await is_invite_only_mode(session)
        return _register_page(
            params, request, invite_required=invite_required, brand=brand
        )

    @router.post("/oauth/authorize/register")
    async def authorize_register(
        request: Request,
        username: str = Form(...),
        name: str = Form(...),
        email: str = Form(...),
        password: str = Form(...),
        verify_password: str = Form(...),
        invite_code: str = Form(""),
        csrf_token: str = Form(""),
        response_type: str = Form(""),
        client_id: str = Form(""),
        redirect_uri: str = Form(""),
        scope: str = Form(""),
        state: Optional[str] = Form(None),
        nonce: Optional[str] = Form(None),
        code_challenge: str = Form(""),
        code_challenge_method: str = Form(""),
        response_mode: str = Form(""),
        device_ref: str = Form(""),
        user_code: str = Form(""),
    ):
        """Create an account and continue the authorization request.

        On success the user is signed in and lands on consent, so registering
        completes the journey the relying party started instead of dropping
        them somewhere they have to navigate back from.
        """
        params = _params_from(locals())
        echo = {
            "username": username,
            "name": name,
            "email": email,
            "invite_code": invite_code,
        }

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            from txwtf.core.invites import is_invite_only_mode

            invite_required = await is_invite_only_mode(session)

        # Same double-submit defence the login POST carries: without it an
        # attacker can auto-submit a cross-site form and plant a session.
        if not _origin_ok(request) or not _csrf_ok(request, csrf_token):
            logger.warning("OIDC register rejected: CSRF validation failed")
            return _register_page(
                params,
                request,
                invite_required=invite_required,
                error="Your session expired. Please try again.",
                values=echo,
            )

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            client, _scope, error = await _validate_authorize(session, params)
            if error is not None:
                return error
            brand = _brand_of(client)

            try:
                await register_user(
                    session,
                    username,
                    password,
                    verify_password,
                    name,
                    email,
                    request_compat(request, request.headers.get("user-agent")),
                    add_user_to_default_group=True,
                    invite_code=invite_code or None,
                )
            except TXWTFError as exc:
                # The core errors are already user-facing ("Password should
                # have at least one uppercase letter", "Username taken"), so
                # surface them rather than a generic failure.
                logger.info("OIDC registration refused: %s", exc)
                return _register_page(
                    params,
                    request,
                    invite_required=invite_required,
                    error=_error_text(exc),
                    values=echo,
                    brand=brand,
                )

            # Sign the new account straight in, so registering does not end in
            # a second password prompt.
            user, token_payload = await execute_login(
                session,
                username,
                password,
                jwt_secret,
                jwt_algorithm,
                request_compat(request, request.headers.get("user-agent")),
            )

        if token_payload.get("two_factor_required"):
            return _two_factor_page(
                params, request, token_payload["challenge"], brand=brand
            )

        resp = _consent_page(params, request, user.username, brand)
        _set_session_cookie(resp, token_payload["token"], request)
        return resp

    @router.post("/oauth/authorize/2fa")
    async def authorize_2fa(
        request: Request,
        challenge: str = Form(...),
        code: str = Form(...),
        csrf_token: str = Form(""),
        response_type: str = Form(""),
        client_id: str = Form(""),
        redirect_uri: str = Form(""),
        scope: str = Form(""),
        state: Optional[str] = Form(None),
        nonce: Optional[str] = Form(None),
        code_challenge: str = Form(""),
        code_challenge_method: str = Form(""),
        response_mode: str = Form(""),
        device_ref: str = Form(""),
        user_code: str = Form(""),
    ):
        """Verify the emailed sign-in code, set the session cookie, show
        consent. Same CSRF/origin and authorize-request validation as the
        password step; a bad code re-renders the code form, and a burned or
        expired challenge sends the user back to the password form."""
        params = _params_from(locals())

        if not _origin_ok(request) or not _csrf_ok(request, csrf_token):
            logger.warning("OIDC 2FA rejected: CSRF validation failed")
            # _login_page_for, not _login_page: this drops the user back to the
            # password form, and a deployment that brokers peer logins must
            # still offer the instance chooser there. The bare helper renders
            # a password-only page, which would strand a federated user.
            return await _login_page_for(
                engine, params, request, error="Your session expired. Please try again."
            )

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            client, _scope, error = await _validate_authorize(session, params)
            if error is not None:
                return error
            brand = _brand_of(client)
            try:
                user, token_payload = await verify_login_2fa(
                    session,
                    challenge,
                    code,
                    jwt_secret,
                    jwt_algorithm,
                    request_compat(request, request.headers.get("user-agent")),
                )
            except CountryRefusedError as exc:
                return await _country_refused_page(engine, params, request, exc, brand)
            except TXWTFError:
                # The core burns the challenge on expiry / too many attempts
                # and it is single-use, so this page cannot tell "wrong code,
                # try again" from "start over" without leaking which. Offer
                # both: the code form again, with the link back to the
                # password form the code page always renders.
                return _two_factor_page(
                    params,
                    request,
                    challenge,
                    error=(
                        "Invalid or expired sign-in code. Try again, or use "
                        "the link below to sign in with your password and "
                        "get a new one."
                    ),
                    brand=brand,
                )

        resp = _consent_page(params, request, user.username, brand)
        _set_session_cookie(resp, token_payload["token"], request)
        return resp

    @router.post("/oauth/authorize/federated")
    async def authorize_federated(
        request: Request,
        domain: str = Form(""),
        address: str = Form(""),
        csrf_token: str = Form(""),
        response_type: str = Form(""),
        client_id: str = Form(""),
        redirect_uri: str = Form(""),
        scope: str = Form(""),
        state: Optional[str] = Form(None),
        nonce: Optional[str] = Form(None),
        code_challenge: str = Form(""),
        code_challenge_method: str = Form(""),
        prompt: str = Form(""),
        max_age: str = Form(""),
        login_hint: str = Form(""),
        response_mode: str = Form(""),
        device_ref: str = Form(""),
        user_code: str = Form(""),
    ):
        """Delegate this authorization to the user's home instance.

        The downstream request is re-validated first and then parked in a
        server-side row, so the user comes back to exactly the request they
        left -- not to whatever a tampered hidden field claims it was.
        """
        params = _params_from(locals())

        # Same CSRF gate as the password form: without it an attacker can
        # auto-submit a cross-site form that starts a delegated login to an
        # instance of their choosing and, on return, plants their session.
        if not _origin_ok(request) or not _csrf_ok(request, csrf_token):
            logger.warning("OIDC federated login rejected: CSRF validation failed")
            return await _login_page_for(
                engine, params, request, error="Your session expired. Please try again."
            )

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            client, _scope, error = await _validate_authorize(session, params)
            if error is not None:
                return error

            hint: Optional[str] = None
            target = (domain or "").strip().lower()
            try:
                if not target:
                    hint, target = fed_auth.parse_address(address)
                url, _row = await fed_auth.begin_auth(
                    session,
                    target,
                    mode="oidc",
                    flow_params=params,
                    login_hint=hint,
                )
            except FederationError as err:
                message = err.args[1] if len(err.args) > 1 else "Sign-in unavailable"
                logger.info(
                    "Federated login to %r refused: %s", target or address, message
                )
                return await _login_page_for(engine, params, request, error=message)

        logger.info(
            "Delegating authorization for client_id=%s to instance %s",
            client.client_id,
            target,
        )
        return RedirectResponse(url, status_code=302, headers=dict(_NO_STORE_HEADERS))

    @router.get("/federation/auth/callback")
    async def federated_callback(
        request: Request,
        code: str = "",
        state: str = "",
        error: str = "",
        error_description: str = "",
    ):
        """Return leg of a delegated login.

        Claims the in-flight request (single use), exchanges the code at the
        home instance, verifies the ID token against that instance's JWKS, maps
        the identity onto a local user, mints a local session, and resumes
        whatever the user was doing -- an RP's authorization, or a plain sign-in
        to this deployment's own UI.
        """
        if not state:
            return _oauth_error("invalid_request", "Missing state", status_code=400)

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            try:
                req = await fed_auth.consume_auth_request(session, state)
            except FederationError as err:
                message = err.args[1] if len(err.args) > 1 else "Sign-in failed"
                return _oauth_error("invalid_request", message, status_code=400)

            flow_params = (
                json.loads(req.flow_params_json) if req.flow_params_json else {}
            )

            # The upstream refused (user denied, expired, misconfigured). Report
            # it where the user came from rather than swallowing it.
            if error or not code:
                detail = error_description or error or "No authorization code"
                logger.info(
                    "Delegated login to %s did not complete: %s",
                    req.provider_domain,
                    detail,
                )
                if req.mode == "oidc" and flow_params.get("redirect_uri"):
                    return _authz_response(
                        flow_params["redirect_uri"],
                        {"error": "access_denied", "state": flow_params.get("state")},
                        flow_params.get("response_mode"),
                    )
                return _oauth_error("access_denied", detail, status_code=400)

            provider = await fed_auth.get_provider(session, req.provider_domain)
            if provider is None or not provider.enabled:
                return _oauth_error(
                    "invalid_request",
                    f"Provider {req.provider_domain} is no longer available",
                    status_code=400,
                )
            try:
                tokens = await fed_auth.exchange_code(
                    session, provider, code, req.code_verifier
                )
                claims = await fed_auth.verify_upstream_id_token(
                    session, provider, tokens["id_token"], req.nonce
                )
                user, _identity = await fed_auth.resolve_identity(
                    session, provider, claims
                )
            except FederationError as err:
                message = err.args[1] if len(err.args) > 1 else "Sign-in failed"
                logger.warning(
                    "Delegated login from %s failed: %s", req.provider_domain, message
                )
                return _oauth_error("access_denied", message, status_code=403)

            token_payload = await authorized_session_launch(
                session,
                user.id,
                jwt_secret,
                jwt_algorithm,
                request_compat(request, request.headers.get("user-agent")),
            )
            logger.info(
                "Federated login: %s authenticated via %s",
                user.username,
                req.provider_domain,
            )

            if req.mode != "oidc":
                # Plain sign-in to this deployment's own UI.
                destination = req.return_to or "/"
                if not destination.startswith("/") or destination.startswith("//"):
                    # Only same-site destinations: return_to reaches us through
                    # a redirect chain, so an absolute URL here is an open
                    # redirect with a fresh session cookie attached.
                    destination = "/"
                resp = RedirectResponse(
                    destination, status_code=302, headers=dict(_NO_STORE_HEADERS)
                )
                _set_session_cookie(resp, token_payload["token"], request)
                return resp

            # Resume the downstream authorization -- or device verification --
            # exactly where it paused.
            client, scope_str, validation_error = await _validate_authorize(
                session, flow_params
            )
            if validation_error is not None:
                return validation_error
            payload = {"user_id": user.id, "uuid": token_payload["uuid"]}
            # A device verification always ends at the consent screen, which
            # shows the code to check against the device (RFC 8628 §5.4).
            if (
                not _is_device(flow_params)
                and _may_skip_consent(flow_params, scope_str)
                and await oidc_flow.has_consent_for(
                    session, user.id, client.client_id, scope_str
                )
            ):
                resp = await _issue_code_redirect(
                    session, flow_params, client, scope_str, payload
                )
                _set_session_cookie(resp, token_payload["token"], request)
                return resp
            # Read before the session closes: a later commit expires the
            # instances, and touching them afterwards would try to refresh
            # through a closed session.
            brand = _brand_of(client)
            username = user.username

        resp = _consent_page(flow_params, request, username, brand)
        _set_session_cookie(resp, token_payload["token"], request)
        return resp

    @router.post("/oauth/authorize/decision")
    async def authorize_decision(
        request: Request,
        decision: str = Form(""),
        csrf_token: str = Form(""),
        response_type: str = Form(""),
        client_id: str = Form(""),
        redirect_uri: str = Form(""),
        scope: str = Form(""),
        state: Optional[str] = Form(None),
        nonce: Optional[str] = Form(None),
        code_challenge: str = Form(""),
        code_challenge_method: str = Form(""),
        response_mode: str = Form(""),
        device_ref: str = Form(""),
        user_code: str = Form(""),
    ):
        """Consent submit. Re-validates everything (never trusts the hidden
        fields) and requires a live session, then issues the code or returns
        access_denied to the RP."""
        params = _params_from(locals())
        if _is_device(params):
            # A device consent form posts to /oauth/device/decision; one that
            # arrives here is still a device decision, never a code.
            return await _device_decision(request, params, decision, csrf_token)

        payload = await _authenticated_user(request, engine, jwt_secret, jwt_algorithm)
        if payload is None:
            # Session expired between consent render and submit: restart login.
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                _client, _scope, error = await _validate_authorize(session, params)
                if error is not None:
                    return error
            return await _login_page_for(
                engine, params, request, error="Your session expired. Sign in again."
            )

        # Consent must be a deliberate act by the user in a first-party
        # context, never a cross-site auto-submit that silently mints a code.
        if not _origin_ok(request) or not _csrf_ok(request, csrf_token):
            logger.warning(
                "OIDC consent rejected: CSRF validation failed (client_id=%s)",
                client_id,
            )
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                _client, _scope, error = await _validate_authorize(session, params)
                if error is not None:
                    return error
                brand = _brand_of(_client)
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                user = await _load_user(session, payload["user_id"])
            username = user.username if user is not None else str(payload["user_id"])
            # Re-render consent with a fresh token rather than approving.
            return _consent_page(params, request, username, brand)

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            client, scope_str, error = await _validate_authorize(session, params)
            if error is not None:
                return error

            if decision != "approve":
                return _authz_response(
                    redirect_uri,
                    {"error": "access_denied", "state": state},
                    params.get("response_mode"),
                )

            # Record the grant so the screen is not shown again for the same
            # (or narrower) scopes, which is also what makes prompt=none
            # answerable.
            await oidc_flow.record_consent(
                session, payload["user_id"], client.client_id, scope_str
            )
            logger.info(
                "OIDC consent granted (client_id=%s user_id=%s scope=%s)",
                client.client_id,
                payload["user_id"],
                scope_str,
            )

            raw_code = await oidc_flow.issue_authorization_code(
                session,
                client=client,
                user_id=payload["user_id"],
                redirect_uri=redirect_uri,
                scope=scope_str,
                nonce=nonce,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method or "S256",
                auth_time=await _session_auth_time(session, payload["uuid"]),
            )

        return _authz_response(
            redirect_uri,
            {"code": raw_code, "state": state},
            params.get("response_mode"),
        )

    # ------------------------------------------------------------------
    # Device Authorization Grant (RFC 8628)
    # ------------------------------------------------------------------

    @router.post("/oauth/device_authorization")
    async def device_authorization(request: Request):
        """Start a device sign-in (RFC 8628 §3.1-3.2).

        Client authentication is the token endpoint's: a public client sends
        its ``client_id``, a confidential one its secret too. Only clients an
        operator opted in may use the grant. ``scope`` defaults to ``openid``
        and, as at /oauth/authorize, must include it and stay inside what the
        client is registered for.
        """
        form = await request.form()
        client_id, client_secret = _parse_client_auth(request, form)
        raw_scope = form.get("scope")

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
            if not client.allow_device_grant:
                return _oauth_error(
                    "unauthorized_client",
                    "This client is not allowed to use the device authorization "
                    "grant",
                    headers=_NO_STORE_HEADERS,
                )

            if raw_scope is not None and len(raw_scope) > _PARAM_MAX_LEN["scope"]:
                return _oauth_error(
                    "invalid_scope", "scope is too long", headers=_NO_STORE_HEADERS
                )
            requested = oidc_flow.parse_scope(raw_scope) or ["openid"]
            allowed = set(oidc_flow.client_allowed_scopes(client))
            if (
                "openid" not in requested
                or not set(requested).issubset(allowed)
                or oidc_flow.scope_policy_problem(
                    requested, bool(client.is_first_party)
                )
            ):
                return _oauth_error(
                    "invalid_scope",
                    "scope must include openid and only scopes this client is "
                    "registered for",
                    headers=_NO_STORE_HEADERS,
                )

            device_code, user_code, _record = (
                await oidc_flow.create_device_authorization(
                    session, client, " ".join(requested)
                )
            )
            issuer = await oidc.oidc_issuer(session)
            logger.info(
                "OIDC device authorization started (client_id=%s scope=%s)",
                client.client_id,
                " ".join(requested),
            )

        display = oidc_flow.format_user_code(user_code)
        verification_uri = f"{issuer}/oauth/device"
        return JSONResponse(
            content={
                "device_code": device_code,
                "user_code": display,
                "verification_uri": verification_uri,
                "verification_uri_complete": (
                    verification_uri + "?" + urlencode({"user_code": display})
                ),
                "expires_in": oidc_flow.DEVICE_CODE_TTL_SECONDS,
                "interval": oidc_flow.DEVICE_POLL_INTERVAL_SECONDS,
            },
            headers=_NO_STORE_HEADERS,
        )

    async def _device_continue(request: Request, params: dict):
        """Take a browser holding a valid device handle to its next page.

        Signed in: the consent screen. Not signed in: the same sign-in page
        /oauth/authorize uses -- password, emailed code, sign-up, and the
        "sign in with your home instance" chooser -- whose forms carry the
        handle and bring the user back to consent afterwards.
        """
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            client, _scope, error = await _validate_authorize(session, params)
            if error is not None:
                return error
            brand = _brand_of(client)

        payload = await _authenticated_user(request, engine, jwt_secret, jwt_algorithm)
        if payload is None:
            return await _login_page_for(engine, params, request, brand=brand)
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            user = await _load_user(session, payload["user_id"])
        username = user.username if user is not None else str(payload["user_id"])
        return _consent_page(params, request, username, brand)

    @router.get("/oauth/device")
    async def device_page(request: Request, user_code: str = "", device_ref: str = ""):
        """The verification URI (RFC 8628 §3.3).

        With ``user_code`` (``verification_uri_complete``) the code box is
        filled in; the user still submits it. With a ``device_ref`` -- the
        "sign in again" links on the sign-in pages -- the flow resumes where it
        was without asking for the code again.
        """
        if device_ref:
            return await _device_continue(
                request,
                {"device_ref": device_ref[:64], "user_code": user_code[:16]},
            )
        code = oidc_flow.normalize_user_code(user_code)
        prefill = (
            oidc_flow.format_user_code(code)
            if len(code) == oidc_flow.USER_CODE_LENGTH
            else ""
        )
        return _device_entry_page(request, user_code=prefill)

    @router.post("/oauth/device")
    async def device_submit(
        request: Request,
        user_code: str = Form(""),
        csrf_token: str = Form(""),
    ):
        """Check a typed user code and continue to sign-in or consent.

        This is the only place a user code is looked up, and it is on the
        ``auth_strict`` rate-limit tier. CSRF-protected like the sign-in forms,
        so a cross-site page cannot submit an attacker's code into a signed-in
        victim's browser; the victim has to type or confirm it here.
        """
        typed = (user_code or "")[:16]
        if not _origin_ok(request) or not _csrf_ok(request, csrf_token):
            return _device_entry_page(
                request, typed, error="Your session expired. Please try again."
            )
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            record = await oidc_flow.find_pending_device_authorization(session, typed)
            if record is None:
                logger.info("OIDC device verification: unknown or expired code")
                resp = _device_entry_page(
                    request,
                    typed,
                    error=(
                        "That code is not valid or has expired. Check it, or "
                        "start again on your device."
                    ),
                )
                resp.status_code = 400
                return resp
            ref = await oidc_flow.issue_device_ref(session, record)
        params = {
            "device_ref": ref,
            "user_code": oidc_flow.format_user_code(
                oidc_flow.normalize_user_code(typed)
            ),
        }
        return await _device_continue(request, params)

    async def _device_decision(request: Request, params: dict, decision, csrf_token):
        """Approve or deny a device sign-in; shared by both decision routes."""
        payload = await _authenticated_user(request, engine, jwt_secret, jwt_algorithm)
        if payload is None:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                _client, _scope, error = await _validate_authorize(session, params)
                if error is not None:
                    return error
            return await _login_page_for(
                engine, params, request, error="Your session expired. Sign in again."
            )

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            client, scope_str, error = await _validate_authorize(session, params)
            if error is not None:
                return error
            brand = _brand_of(client)
            if not _origin_ok(request) or not _csrf_ok(request, csrf_token):
                logger.warning(
                    "OIDC device consent rejected: CSRF validation failed "
                    "(client_id=%s)",
                    client.client_id,
                )
                user = await _load_user(session, payload["user_id"])
                username = (
                    user.username if user is not None else str(payload["user_id"])
                )
                return _consent_page(params, request, username, brand)

            record = await oidc_flow.resolve_device_ref(
                session, params.get("device_ref"), params.get("user_code") or ""
            )
            approve = decision == "approve"
            decided = (
                record is not None
                and await (
                    oidc_flow.decide_device_authorization(
                        session,
                        record.id,
                        approve,
                        payload["user_id"],
                        auth_time=await _session_auth_time(session, payload["uuid"]),
                    )
                )
            )
            if not decided:
                return _device_message_page(
                    "This sign-in request has expired",
                    "Start signing in again on your device to get a new code.",
                    status_code=400,
                )
            if approve:
                # Recorded like any other grant, so the app is listed under
                # Authorized Applications and withdrawing it there revokes
                # what the device was given.
                await oidc_flow.record_consent(
                    session, payload["user_id"], client.client_id, scope_str
                )
            client_name = client.client_name

        logger.info(
            "OIDC device sign-in %s (client_id=%s user_id=%s)",
            "approved" if approve else "denied",
            params.get("client_id"),
            payload["user_id"],
        )
        if approve:
            return _device_message_page(
                "Device connected",
                f"{client_name} is signing in. Go back to your device; you can "
                "close this page.",
            )
        return _device_message_page(
            "Request denied", f"{client_name} was not given access to your account."
        )

    @router.post("/oauth/device/decision")
    async def device_decision(
        request: Request,
        decision: str = Form(""),
        csrf_token: str = Form(""),
        device_ref: str = Form(""),
        user_code: str = Form(""),
    ):
        """Consent submit for a device sign-in."""
        params = {"device_ref": device_ref, "user_code": user_code}
        return await _device_decision(request, params, decision, csrf_token)

    @router.post("/oauth/token")
    async def token(request: Request):
        """Token endpoint: authorization-code exchange and refresh-token grant.

        Confidential clients authenticate with their secret (Basic or POST
        body); public clients authenticate as method ``none`` (client_id only —
        PKCE binds the exchange). When the grant carries ``offline_access`` a
        rotating refresh token is issued alongside the access token.
        """
        form = await request.form()
        client_id, client_secret = _parse_client_auth(request, form)
        grant_type = form.get("grant_type")

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            device_record = None
            if grant_type == oidc_flow.DEVICE_CODE_GRANT_TYPE:
                # Looked up BEFORE client authentication. A device polls every
                # few seconds, so this grant has a looser rate-limit tier than
                # the rest of the endpoint; checking the 256-bit device code
                # first means a flood of made-up codes costs one indexed lookup
                # each, never the secret hash an unknown client_id pays.
                device_record = await oidc_flow.find_device_code(
                    session, form.get("device_code") or ""
                )
                if device_record is None:
                    return _oauth_error(
                        "invalid_grant",
                        "Unknown device_code",
                        headers=_NO_STORE_HEADERS,
                    )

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

            # Every grant path burns its credential with do_commit=False and
            # the whole response is committed ONCE at the end: if anything
            # after the burn fails (signing error, DB hiccup), the rollback
            # un-burns the code / rotation and the client's retry still works.
            # The theft-detection branches inside the core commit their own
            # revocations before raising, so those persist regardless.
            if grant_type == "authorization_code":
                try:
                    record = await oidc_flow.consume_authorization_code(
                        session,
                        raw_code=form.get("code") or "",
                        client_id=client.client_id,
                        redirect_uri=form.get("redirect_uri") or "",
                        code_verifier=form.get("code_verifier") or "",
                        do_commit=False,
                    )
                except oidc_flow.OIDCFlowError as exc:
                    return _oauth_error(
                        exc.error,
                        exc.description,
                        status_code=exc.status_code,
                        headers=_NO_STORE_HEADERS,
                    )
                scope = record.scope
                nonce = record.nonce
                auth_time = record.auth_time
                user_id = record.user_id
                code_id = record.id
                # offline_access was validated against the client's allowed
                # scopes at /oauth/authorize and consented to by the user.
                issue_refresh = oidc_flow.wants_refresh_token(scope)
            elif grant_type == "refresh_token":
                try:
                    rt_record, new_refresh, scope = (
                        await oidc_flow.rotate_refresh_token(
                            session,
                            raw_token=form.get("refresh_token") or "",
                            client_id=client.client_id,
                            requested_scope=form.get("scope"),
                            do_commit=False,
                        )
                    )
                except oidc_flow.OIDCFlowError as exc:
                    return _oauth_error(
                        exc.error,
                        exc.description,
                        status_code=exc.status_code,
                        headers=_NO_STORE_HEADERS,
                    )
                # ID tokens minted on refresh keep the ORIGINAL auth_time and
                # carry no nonce (OIDC Core §12.2) — the nonce bound the
                # original authorization request, not this grant.
                nonce = None
                auth_time = rt_record.auth_time
                user_id = rt_record.user_id
                code_id = rt_record.code_id
                issue_refresh = False  # rotation already minted the successor
            elif grant_type == oidc_flow.DEVICE_CODE_GRANT_TYPE:
                if not client.allow_device_grant:
                    return _oauth_error(
                        "unauthorized_client",
                        "This client is not allowed to use the device "
                        "authorization grant",
                        headers=_NO_STORE_HEADERS,
                    )
                try:
                    record = await oidc_flow.redeem_device_code(
                        session, device_record, client.client_id
                    )
                except oidc_flow.OIDCFlowError as exc:
                    # authorization_pending, slow_down, access_denied,
                    # expired_token (RFC 8628 §3.5) or invalid_grant: all 400.
                    return _oauth_error(
                        exc.error,
                        exc.description,
                        status_code=exc.status_code,
                        headers=_NO_STORE_HEADERS,
                    )
                scope = record.scope
                nonce = None
                auth_time = record.auth_time or datetime.now(timezone.utc)
                user_id = record.user_id
                code_id = None
                issue_refresh = oidc_flow.wants_refresh_token(scope)
            else:
                return _oauth_error(
                    "unsupported_grant_type",
                    "Supported grant types: authorization_code, refresh_token, "
                    f"{oidc_flow.DEVICE_CODE_GRANT_TYPE}",
                    status_code=400,
                    headers=_NO_STORE_HEADERS,
                )

            user = await _load_user(session, user_id)
            if user is None or not user.enabled:
                # Disabling an account must cut off token minting exactly like
                # it kills interactive logins and cookie sessions elsewhere.
                return _oauth_error(
                    "invalid_grant",
                    "User no longer exists or is disabled",
                    status_code=400,
                    headers=_NO_STORE_HEADERS,
                )

            # Access token first: the ID token's at_hash binds to it, so it
            # has to exist before the ID token is built.
            access_token = await oidc_flow.issue_access_token(
                session,
                client_id=client.client_id,
                user_id=user.id,
                scope=scope,
                code_id=code_id,
                do_commit=False,
            )
            id_token = await oidc_flow.issue_id_token(
                session,
                user=user,
                client_id=client.client_id,
                nonce=nonce,
                scope=scope,
                auth_time=auth_time,
                access_token=access_token,
            )
            if issue_refresh:
                new_refresh = await oidc_flow.issue_refresh_token(
                    session,
                    client_id=client.client_id,
                    user_id=user.id,
                    scope=scope,
                    auth_time=auth_time,
                    code_id=code_id,
                    do_commit=False,
                )
            await session.commit()

        body = {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": oidc_flow.ACCESS_TOKEN_TTL_SECONDS,
            "scope": scope,
            "id_token": id_token,
        }
        if grant_type == "refresh_token" or issue_refresh:
            body["refresh_token"] = new_refresh
        return JSONResponse(content=body, headers=_NO_STORE_HEADERS)

    @router.post("/oauth/revoke")
    async def revoke(request: Request):
        """Revoke an access or refresh token (RFC 7009).

        Always returns 200 on a well-formed, client-authenticated request —
        including for a token that does not exist. RFC 7009 §2.2 requires this:
        the point of revocation is that the token is not usable afterwards, and
        reporting "no such token" would let a client probe for the existence of
        tokens it does not hold.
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

            revoked = await oidc_flow.revoke_token(
                session,
                raw_token=form.get("token") or "",
                client_id=client.client_id,
                token_type_hint=form.get("token_type_hint"),
            )

        if revoked:
            logger.info(
                "OIDC token revoked via /oauth/revoke (client_id=%s)",
                client.client_id,
            )
            async with get_session(engine, user_id=SYSTEM_USER_ID) as audit_session:
                await oidc_flow._audit(
                    audit_session,
                    SystemLogEventCode.OIDCTokenRevoked,
                    f"token revoked at /oauth/revoke by client {client.client_id}",
                )
                await audit_session.commit()
        return Response(status_code=200, headers=dict(_NO_STORE_HEADERS))

    @router.post("/oauth/introspect")
    async def introspect(request: Request):
        """Describe a token to its owning client (RFC 7662).

        Client authentication is mandatory: an unauthenticated introspection
        endpoint is a token-validity oracle for anyone who can reach it.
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

            result = await oidc_flow.introspect_token(
                session,
                raw_token=form.get("token") or "",
                client_id=client.client_id,
                token_type_hint=form.get("token_type_hint"),
            )

        return JSONResponse(content=result, headers=_NO_STORE_HEADERS)

    @router.get("/oauth/logout")
    async def end_session(
        request: Request,
        background_tasks: BackgroundTasks,
        id_token_hint: str = "",
        post_logout_redirect_uri: str = "",
        client_id: str = "",
        state: Optional[str] = None,
    ):
        """RP-initiated logout (OpenID Connect RP-Initiated Logout 1.0).

        Ends the IdP browser session by clearing the session cookie, and
        revokes the requesting client's tokens for that user so "log out" means
        the application actually loses access rather than merely forgetting
        locally.

        ``post_logout_redirect_uri`` is honoured ONLY when it exactly matches
        one registered for the client identified by ``id_token_hint`` (or
        ``client_id``). An unvalidated post-logout redirect is an open redirect
        wearing a different hat, and it is reached without any authentication.
        """
        # Bound the hint before it reaches signature verification: that path
        # deserializes every published signing key, and this endpoint is
        # unauthenticated. Every other attacker-controlled OIDC parameter is
        # capped the same way (see _PARAM_MAX_LEN).
        if len(id_token_hint) > _MAX_ID_TOKEN_HINT:
            logger.warning("OIDC logout: oversized id_token_hint ignored")
            id_token_hint = ""

        payload = await _authenticated_user(request, engine, jwt_secret, jwt_algorithm)
        user_id = payload["user_id"] if payload else None

        resolved_client = None
        hinted_user_id = None
        # Whether the client was established by a SIGNED id_token_hint rather
        # than an attacker-suppliable query parameter. This gates revocation.
        client_is_attested = False

        if id_token_hint:
            # The hint's signature and issuer are verified, so a caller cannot
            # name a client that is not theirs. An EXPIRED hint is still
            # accepted: logout is exactly when the ID token has usually aged
            # out, and refusing it would make the endpoint useless in its main
            # case.
            try:
                async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                    claims = await oidc_flow.verify_id_token(
                        session, id_token_hint, verify_exp=False
                    )
                    aud = claims.get("aud")
                    if aud:
                        resolved_client = await oidc_flow.get_oidc_client(session, aud)
                        client_is_attested = resolved_client is not None
                    hinted_user_id = claims.get("sub")
            except Exception:
                logger.warning("OIDC logout: unverifiable id_token_hint ignored")

        if resolved_client is None and client_id:
            # A bare client_id is enough to pick a post-logout redirect target
            # (still exact-matched against that client's allow-list) but NOT to
            # revoke anything — see below.
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                resolved_client = await oidc_flow.get_oidc_client(session, client_id)

        # Revoke the client's tokens for this user.
        #
        # Gated on a signed id_token_hint, NOT on a bare client_id. This
        # endpoint is an unauthenticated GET with a side effect, so anything it
        # does can be triggered cross-site — an <img src=".../oauth/logout?
        # client_id=known"> would otherwise let any page revoke a visitor's
        # tokens for a client of the attacker's choosing. Requiring the hint
        # means the caller had to have been given an ID token for that client.
        #
        # The user still comes from the session cookie: a hint alone must not
        # let a caller revoke a third party's tokens.
        if client_is_attested and resolved_client is not None and user_id is not None:
            if hinted_user_id is None or str(user_id) == str(hinted_user_id):
                count = 0
                async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                    count = await oidc_flow.revoke_all_for_user_client(
                        session, user_id, resolved_client.client_id
                    )
                if count:
                    logger.info(
                        "OIDC logout revoked %d token(s) (client_id=%s user_id=%s)",
                        count,
                        resolved_client.client_id,
                        user_id,
                    )
                    async with get_session(
                        engine, user_id=SYSTEM_USER_ID
                    ) as audit_session:
                        await oidc_flow._audit(
                            audit_session,
                            SystemLogEventCode.OIDCSessionEnded,
                            f"RP-initiated logout for client "
                            f"{resolved_client.client_id} revoked {count} token(s)",
                            user_id=user_id,
                        )
                        await audit_session.commit()

        # Tell the OTHER relying parties. Until now logout was local to
        # whichever RP the user clicked in: their session here ended and that
        # one client lost its tokens, but every other application they were
        # signed into stayed signed in.
        #
        # Queued as a background task so a slow or unreachable RP delays
        # nobody's logout; delivery is best-effort by design, and the user's
        # session is already gone regardless of who answers.
        if user_id is not None:
            background_tasks.add_task(
                oidc_flow.propagate_backchannel_logout,
                engine,
                user_id,
                (
                    resolved_client.client_id
                    if (client_is_attested and resolved_client is not None)
                    else None
                ),
            )

        target = None
        if post_logout_redirect_uri and resolved_client is not None:
            allowed = oidc_flow.client_post_logout_uris(resolved_client)
            if post_logout_redirect_uri in allowed:
                target = _redirect_with_params(
                    post_logout_redirect_uri, {"state": state}
                )
            else:
                logger.warning(
                    "OIDC logout: unregistered post_logout_redirect_uri refused "
                    "(client_id=%s)",
                    resolved_client.client_id,
                )

        if target is not None:
            response = RedirectResponse(target, status_code=302)
        else:
            # No post_logout_redirect_uri was passed/registered, so we render a
            # confirmation instead of redirecting. When we know which client the
            # user came from, give them a way back rather than a dead end.
            response = HTMLResponse(
                content=_signed_out_html(resolved_client),
                headers=dict(_PAGE_HEADERS),
            )

        # End the IdP session for real, not just in this browser.
        #
        # Deleting the cookie is a client-side instruction; the AuthorizedSession
        # row behind it stays active until it expires. That matters more here
        # than for a normal cookie because this one carries the user's FULL
        # txwtf JWT (see _set_session_cookie): anyone holding a copy — an
        # earlier exfiltration, a synced browser profile, a second browser the
        # user forgot — would keep a working credential against the entire API
        # and could keep minting authorization codes at /oauth/authorize.
        # Logging out has to revoke the session itself.
        if payload is not None:
            try:
                async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                    set_session_user(session, payload["user_id"])
                    await authorized_session_deactivate(
                        session,
                        payload["uuid"],
                        request_compat(request, request.headers.get("user-agent")),
                    )
                logger.info(
                    "OIDC logout deactivated session (user_id=%s)",
                    payload["user_id"],
                )
            except Exception:
                # Already gone, or a permissions edge — still clear the cookie
                # below rather than failing the logout.
                logger.warning(
                    "OIDC logout could not deactivate the session", exc_info=True
                )

        # Clear the browser cookies last, so it happens on every path.
        response.delete_cookie(OIDC_SESSION_COOKIE, path="/")
        response.delete_cookie(OIDC_CSRF_COOKIE, path="/")
        return response

    @router.get("/oauth/userinfo")
    async def userinfo(request: Request):
        """Return scope-gated claims for a valid opaque access token.

        Responses carry identity material tied to a bearer credential, so both
        the success and error paths are marked ``no-store`` (RFC 6749 §5.1).
        """
        auth = request.headers.get("Authorization", "")
        unauthorized = _oauth_error(
            "invalid_token",
            "Missing, expired, or revoked access token",
            status_code=401,
            headers={**_NO_STORE_HEADERS, "WWW-Authenticate": "Bearer"},
        )
        if not auth.startswith("Bearer "):
            return unauthorized
        raw_token = auth[len("Bearer ") :].strip()

        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            record = await oidc_flow.resolve_access_token(session, raw_token)
            if record is None:
                return unauthorized
            user = await _load_user(session, record.user_id)
            if user is None or not user.enabled:
                return unauthorized
            client = await oidc_flow.get_oidc_client(session, record.client_id)
            claims = await oidc_flow.build_userinfo(session, user, record.scope, client)

        return JSONResponse(content=claims, headers=_NO_STORE_HEADERS)

    return router
