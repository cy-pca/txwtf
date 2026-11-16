"""OIDC authorization-code flow — core logic (Phase 2/3).

This module implements the server side of the OpenID Connect
**authorization-code flow with PKCE** on top of the Phase-1 signing keys and
discovery surface in :mod:`txwtf.core.oidc`. It is deliberately hand-rolled on
``pyjwt`` + ``cryptography`` + ``werkzeug`` (no ``authlib``, no new runtime
deps) and mirrors the repo's async-SQLModel conventions.

Security properties enforced here (see also ``docs/roadmap/OIDC_PROVIDER_DESIGN.md``):

- **PKCE is mandatory** (S256 only). The token exchange recomputes
  ``base64url(sha256(code_verifier))`` and compares it, constant-length, to the
  challenge captured at ``/oauth/authorize``.
- **Authorization codes are single-use**, short-lived (~60s), and bound to the
  issuing client and the exact redirect URI. Only their SHA-256 digest is
  stored.
- **Client secrets** are stored as werkzeug hashes and verified with
  ``check_password_hash`` (constant-time ``hmac.compare_digest`` internally).
  Public clients (``token_endpoint_auth_method`` ``none``) carry no secret and
  are bound to their authorization exclusively through mandatory PKCE.
- **Access tokens** are opaque random strings stored only as SHA-256 digests,
  and are revocable.
- **Refresh tokens** (granted only with the ``offline_access`` scope) rotate on
  every use; reuse of a superseded token revokes its whole family.

A consent screen lives in :mod:`txwtf.api.oidc`. Dynamic client registration
(RFC 7591) lives in :mod:`txwtf.api.oidc_registration` and is disabled unless
an initial access token is configured.
"""

import base64
import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import anyio
import jwt
from sqlalchemy import update
from sqlmodel import select
from sqlalchemy.ext.asyncio import AsyncSession
from werkzeug.security import check_password_hash, generate_password_hash

from txwtf.core.codes import SystemLogEventCode
from txwtf.core.db import is_missing_schema
from txwtf.core.model import (
    AuthorizedSession,
    OIDCAuthorizationCode,
    OIDCClient,
    OIDCConsent,
    OIDCDeviceAuthorization,
    OIDCRefreshToken,
    OIDCToken,
    Group,
    GroupAssociation,
    User,
)
from txwtf.core.oidc import (
    SIGNING_ALG,
    get_active_signing_key,
    load_signing_key,
    oidc_issuer,
)

logger = logging.getLogger(__name__)

# Default lifetimes (seconds).
AUTHORIZATION_CODE_TTL_SECONDS = 60  # short-lived, single-use
ACCESS_TOKEN_TTL_SECONDS = 3600  # ~1 hour
ID_TOKEN_TTL_SECONDS = 600  # ~10 minutes
REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600  # ~30 days, renewed on each rotation

DEFAULT_SCOPES = "openid profile email groups"

# Must be requested (and allowed for the client) for a refresh token to be
# issued alongside the access token (OIDC Core §11).
OFFLINE_ACCESS_SCOPE = "offline_access"

# The scope whose access tokens can be exchanged for a full tx.wtf API session
# at POST /user/login/oidc. Only a client an administrator flagged first-party
# may hold it: a session acts as the user everywhere, so a third-party relying
# party's token must never be able to become one.
API_SCOPE = "txwtf.api"

# Device Authorization Grant (RFC 8628).
DEVICE_CODE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
DEVICE_CODE_TTL_SECONDS = 600  # lifetime of both the device and the user code
DEVICE_POLL_INTERVAL_SECONDS = 5  # RFC 8628 §3.2 default
DEVICE_SLOW_DOWN_STEP_SECONDS = 5  # RFC 8628 §3.5: added on every slow_down
# RFC 8628 §6.1: base-20 consonants, no vowels (so no accidental words) and
# nothing that reads like a digit. Eight characters is ~34.6 bits, enough with
# the per-address rate limit on the entry form and a ten-minute lifetime.
USER_CODE_ALPHABET = "BCDFGHJKLMNPQRSTVWXZ"
USER_CODE_LENGTH = 8


# ---------------------------------------------------------------------------
# Typed errors — map cleanly onto OAuth 2.0 / OIDC error responses
# ---------------------------------------------------------------------------


class OIDCFlowError(Exception):
    """A flow failure that maps to an OAuth 2.0 error response.

    ``error`` is the RFC 6749 error code string (e.g. ``invalid_grant``),
    ``description`` is a human-readable detail, and ``status_code`` is the HTTP
    status the token/userinfo endpoint should return.
    """

    def __init__(
        self,
        error: str,
        description: str = "",
        status_code: int = 400,
    ):
        super().__init__(f"{error}: {description}")
        self.error = error
        self.description = description
        self.status_code = status_code


async def _audit(
    session: AsyncSession, event_code, description: str, user_id: Optional[int] = None
) -> None:
    """Record an OIDC event in the system log.

    Best-effort: an audit write must never be the reason a token exchange or a
    revocation fails. Imported lazily because txwtf.core imports this module.
    """
    try:
        from txwtf.core import log_system_change

        await log_system_change(session, event_code, description, user_id=user_id)
    except Exception as exc:
        # An absent schema is an operator error the caller reports clearly on
        # its own; a stack trace here only buries that message. Anything else
        # is unexpected and keeps its traceback.
        if is_missing_schema(exc):
            logger.warning(
                "Skipping OIDC audit event %s: database has no system log table",
                event_code,
            )
        else:
            logger.exception("Failed to write OIDC audit event %s", event_code)


# ---------------------------------------------------------------------------
# base64url / hashing / PKCE helpers (pure functions)
# ---------------------------------------------------------------------------


def _b64url_nopad(data: bytes) -> str:
    """Base64url-encode with padding stripped (RFC 7636 / RFC 7515 convention)."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def s256_challenge(verifier: str) -> str:
    """Return the PKCE S256 challenge for ``verifier``.

    ``challenge = base64url(sha256(ascii(verifier)))`` with no ``=`` padding
    (RFC 7636 §4.2).
    """
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return _b64url_nopad(digest)


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    """Constant-length compare of the S256 challenge derived from the verifier.

    Uses :func:`secrets.compare_digest` so a mismatch does not leak timing.
    RFC 7636 §4.1 restricts the verifier charset to unreserved ASCII, so a
    verifier that cannot be ASCII-encoded is simply a failed verification —
    never an exception out of the token endpoint.
    """
    if not code_verifier or not code_challenge:
        return False
    try:
        # Compare as bytes: ``compare_digest`` raises TypeError on str inputs
        # containing non-ASCII, and the stored challenge is attacker-supplied
        # too (it arrives at /oauth/authorize), so neither side may be trusted
        # to be ASCII here.
        return secrets.compare_digest(
            s256_challenge(code_verifier).encode("ascii"),
            code_challenge.encode("ascii"),
        )
    except UnicodeEncodeError:
        return False


def hash_token(raw: str) -> str:
    """Return the SHA-256 hex digest used to store codes / access tokens."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_scope(scope: Optional[str]) -> List[str]:
    """Split a space-delimited scope string into a de-duplicated, ordered list."""
    if not scope:
        return []
    seen: Dict[str, None] = {}
    for tok in scope.split():
        if tok not in seen:
            seen[tok] = None
    return list(seen.keys())


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(dt: datetime) -> datetime:
    """Treat naive datetimes (SQLite round-trips) as UTC for safe comparison."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


# ---------------------------------------------------------------------------
# Client registration & authentication
# ---------------------------------------------------------------------------


# Loopback hosts where a plain-http redirect is legitimate: a native app
# receives its callback on a locally-bound port (RFC 8252 §7.3).
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}

# Schemes that execute rather than navigate. A redirect URI is rendered into
# the authorize response -- and into the form action of a form_post response --
# so one of these registered as a redirect target is stored XSS, not a redirect.
_DANGEROUS_SCHEMES = {
    "javascript",
    "data",
    "vbscript",
    "file",
    "blob",
    "about",
    "filesystem",
}

# str.splitlines() splits on far more than "\n": \r, \v, \f, \x1c-\x1e, \x85,
# U+2028 and U+2029 all count. Redirect URIs are persisted newline-joined and
# read back with splitlines(), so any of these smuggles a second, never-
# validated entry into an allow-list that is otherwise matched exactly.
_LINE_BREAK_CHARS = "\n\r\v\f\x1c\x1d\x1e\x85  "


def validate_redirect_uri(uri: str) -> Optional[str]:
    """Return a reason ``uri`` is unusable as a redirect target, or ``None``.

    Registration was admin-only to begin with, so a malformed URI was the
    registrant's own problem. Dynamic registration makes it a security
    boundary: the redirect URI is where an authorization code is delivered,
    and it is matched exactly at authorization time, so anything that cannot
    be matched exactly -- or that leaks the code -- must be refused up front
    rather than producing a client that fails only mid-flow.
    """
    from urllib.parse import urlparse

    if not uri or not uri.strip():
        return "a redirect URI may not be empty"
    if uri != uri.strip():
        return f"redirect URI has leading or trailing whitespace: {uri!r}"
    if "*" in uri:
        # Matching is exact, so a wildcard is never expanded -- it would
        # silently be a URI no browser will ever send.
        return f"wildcards are not supported in redirect URIs: {uri}"

    # Checked before parsing, because the danger is in how the value is STORED
    # rather than how it parses: entries are newline-joined and read back with
    # splitlines(), so an embedded break registers a second URI that this
    # function never saw.
    for ch in _LINE_BREAK_CHARS:
        if ch in uri:
            return (
                f"redirect URI contains a line break ({ch!r}), which would "
                f"smuggle an unvalidated second entry into the allow-list"
            )
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in uri):
        return f"redirect URI contains a control character: {uri!r}"
    if "\\" in uri:
        # urlsplit and a WHATWG-compliant browser disagree about where the
        # authority ends when a backslash is present, so the host this
        # validates is not necessarily the host the browser will contact.
        return f"redirect URI may not contain a backslash: {uri}"

    try:
        parsed = urlparse(uri)
    except ValueError as exc:
        return f"unparseable redirect URI {uri}: {exc}"

    if not parsed.scheme:
        return f"redirect URI must be absolute (no scheme): {uri}"
    if parsed.fragment or uri.endswith("#"):
        # OIDC Core 3.1.2.1: the redirect URI must not contain a fragment.
        # The fragment is also where an implicit-flow response would land.
        return f"redirect URI must not contain a fragment: {uri}"

    scheme = parsed.scheme.lower()
    if scheme == "http":
        host = (parsed.hostname or "").lower()
        if host not in _LOOPBACK_HOSTS:
            # Plaintext anywhere else exposes the authorization code to the
            # network on the one hop that carries it.
            return f"http is only allowed for loopback redirect URIs, not {uri}"
    elif scheme == "https":
        if not parsed.netloc:
            return f"https redirect URI has no host: {uri}"
    elif scheme in _DANGEROUS_SCHEMES:
        # These execute rather than navigate. The redirect URI is rendered
        # into the authorize response -- including the form action of a
        # form_post response -- so accepting one is stored XSS wearing a
        # redirect's clothing.
        return f"redirect URI scheme {scheme!r} is not a navigable scheme: {uri}"
    elif "." not in scheme:
        # Remaining schemes are private-use, for native apps. RFC 8252 §7.1
        # says those SHOULD be reverse-DNS-named ("com.example.app:/cb"), and
        # requiring the dot is what keeps this branch from being a catch-all
        # that readmits every scheme the check above just rejected.
        return (
            f"private-use redirect scheme {scheme!r} must be reverse-DNS "
            f"named (e.g. com.example.app:/callback): {uri}"
        )
    return None


def validate_backchannel_logout_uri(
    uri: str, *, resolve: bool = False
) -> Optional[str]:
    """Return a reason ``uri`` is unsafe as a logout endpoint, or ``None``.

    Unlike a redirect URI, which the *browser* fetches, this one the **server**
    fetches -- which makes an unvalidated value a server-side request forgery
    primitive pointed at whatever the provider can reach. The repo already has
    :mod:`txwtf.core.net_guard` for exactly this and applies it to every other
    outbound fetch; this goes through the same door.

    Requires https: a logout token is a signed assertion naming a user, and
    sending it in clear text hands it to anyone on the path.

    ``resolve`` controls DNS. Registration validates the *shape* only, so a
    momentary resolver failure cannot stop an administrator registering a
    legitimate relying party -- and a name that resolves safely today can be
    repointed tomorrow, so a registration-time answer would be worth little
    anyway. Delivery passes ``resolve=True``, which is the moment the request
    actually leaves the box and the only check that can be authoritative.
    """
    from urllib.parse import urlparse

    from txwtf.core.net_guard import UnsafeURLError, _is_blocked_ip, assert_safe_url

    if not uri or not uri.strip():
        return "back-channel logout URI may not be empty"
    if uri != uri.strip():
        return "back-channel logout URI has leading or trailing whitespace"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in uri):
        return "back-channel logout URI contains a control character"

    if resolve:
        try:
            assert_safe_url(uri, allow_schemes=("https",))
        except UnsafeURLError as exc:
            return f"unsafe back-channel logout URI: {exc}"
        return None

    try:
        parsed = urlparse(uri)
    except ValueError as exc:
        return f"unparseable back-channel logout URI: {exc}"
    if (parsed.scheme or "").lower() != "https":
        return "back-channel logout URI must be https"
    host = parsed.hostname
    if not host:
        return "back-channel logout URI has no host"

    # A literal address needs no resolver, so it can be rejected up front
    # rather than waiting until the first logout tries to reach it.
    import ipaddress

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if _is_blocked_ip(ip):
        return f"back-channel logout URI points at a non-routable address: {ip}"
    return None


def validate_https_asset_uri(uri: str, field: str = "logo_uri") -> Optional[str]:
    """Return a reason ``uri`` is unsafe as an authorize-page asset, or ``None``.

    Shared by every https asset the authorize-flow pages render for a client
    (``logo_uri``, ``background_uri``, ``background_video_uri``). Stricter than a
    generic URL check because of where the value ends up: it is interpolated
    into an ``<img>``/``<video>``/CSS ``url()`` on the page where a user is
    about to type a password. https only -- never ``javascript:``, ``data:`` or
    plain http -- and it must name a host. The *browser* fetches it (not the
    server), so no SSRF resolution pass is needed.

    The residual trade: the asset host -- which the client chooses and which is
    NOT required to match the client's redirect_uri origin -- learns the IP,
    User-Agent and timing of every visitor who reaches the sign-in page. The
    authorize responses set ``Referrer-Policy: no-referrer`` so the authorize
    URL (and any ``login_hint``) does not leak with that fetch. Hosts are left
    unrestricted so a CDN-hosted logo stays possible; that beacon exposure is
    the price of the flexibility.
    """
    from urllib.parse import urlparse

    if not uri or not uri.strip():
        return f"{field} may not be empty"
    if uri != uri.strip():
        return f"{field} has leading or trailing whitespace"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in uri):
        return f"{field} contains a control character"
    if len(uri) > 512:
        return f"{field} exceeds 512 characters"
    try:
        parsed = urlparse(uri)
    except ValueError as exc:
        return f"unparseable {field}: {exc}"
    if (parsed.scheme or "").lower() != "https":
        return f"{field} must be https"
    if not parsed.hostname:
        return f"{field} has no host"
    # These URLs land in TWO sink contexts: an HTML attribute (<img src>,
    # <source src>, poster=) AND a CSS url('...') in the per-client <style>.
    # HTML escaping guards the attribute; nothing escapes inside <style>, so a
    # raw quote/paren/backslash/angle-bracket/whitespace could break out of the
    # url() and inject CSS. A legitimate asset URL never needs those raw -- they
    # are percent-encoded -- so reject them outright and both sinks are safe.
    if any(c in uri for c in "\"'()<>`\\ \t"):
        return f"{field} contains a character that must be percent-encoded"
    return None


def validate_logo_uri(uri: str) -> Optional[str]:
    """Return a reason ``uri`` is unsafe as an RFC 7591 ``logo_uri``, or ``None``."""
    return validate_https_asset_uri(uri, "logo_uri")


# A CSS colour value the authorize page will interpolate INTO a stylesheet.
# This is the load-bearing check: ``bg_color``/``accent_color`` end up inside a
# ``<style>`` block, so anything other than a bare colour token would be CSS
# injection on the password page. Accept only #rgb/#rgba/#rrggbb/#rrggbbaa and
# rgb()/rgba() with numeric (optionally %) components -- no ``;``, ``{``, ``}``,
# ``url(``, ``/*``, ``expression``, or names. Anchored, so a trailing payload
# cannot ride along.
import re as _re  # noqa: E402  (local alias; module already imports what it needs)

_HEX_COLOR = _re.compile(r"^#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_RGB_COLOR = _re.compile(
    r"^rgba?\(\s*"
    r"(?:\d{1,3}(?:\.\d+)?%?\s*,\s*){2}"  # r, g
    r"\d{1,3}(?:\.\d+)?%?"  # b
    r"(?:\s*,\s*(?:0|1|0?\.\d+|\d{1,3}%))?"  # optional alpha
    r"\s*\)$"
)


def validate_css_color(value: str, field: str = "color") -> Optional[str]:
    """Return a reason ``value`` is not a safe CSS colour token, or ``None``.

    Strict allow-list: hex or rgb()/rgba() only. Rejects anything that could
    escape the CSS value context (semicolons, braces, comments, ``url(``,
    ``expression``, whitespace-smuggled payloads). This is what lets the colour
    be interpolated into the authorize page's ``<style>`` block safely.
    """
    if value is None or not value.strip():
        return f"{field} may not be empty"
    if value != value.strip():
        return f"{field} has leading or trailing whitespace"
    if len(value) > 32:
        return f"{field} exceeds 32 characters"
    v = value.strip()
    if _HEX_COLOR.match(v) or _RGB_COLOR.match(v):
        return None
    return f"{field} must be a hex (#rrggbb) or rgb()/rgba() colour"


def validate_redirect_uris(uris: List[str]) -> Optional[str]:
    """Return the first problem across ``uris``, or ``None`` if all are usable."""
    if not uris:
        return "at least one redirect URI is required"
    for uri in uris:
        problem = validate_redirect_uri(uri)
        if problem:
            return problem
    return None


def client_redirect_uris(client: OIDCClient) -> List[str]:
    """Return the client's registered redirect URIs (exact-match allow-list)."""
    return [u.strip() for u in (client.redirect_uris or "").splitlines() if u.strip()]


def client_allowed_scopes(client: OIDCClient) -> List[str]:
    """Return the client's allowed scopes as a list."""
    return parse_scope(client.allowed_scopes)


def client_post_logout_uris(client: OIDCClient) -> List[str]:
    """Return the client's registered post-logout redirect URIs.

    Exact-match allow-list, same as ``redirect_uris``: an unvalidated
    post-logout redirect is an open redirect reached with no authentication.
    """
    raw = getattr(client, "post_logout_redirect_uris", None) or ""
    return [u.strip() for u in raw.splitlines() if u.strip()]


def redirect_uri_matches(registered: str, requested: str) -> bool:
    """Whether ``requested`` is the registered redirect URI ``registered``.

    Exact string equality, with the one exception RFC 8252 §7.3 requires: for
    a plain-http loopback redirect the PORT is not part of the match. A native
    app asks the OS for a free port when it starts listening, so it cannot know
    the port at registration time; requiring an exact port would make every
    standards-conformant native client fail here. Scheme, host, path and query
    must still match exactly, so the code can only ever be delivered to the
    loopback interface at the registered path.
    """
    if registered == requested:
        return True
    from urllib.parse import urlsplit

    try:
        reg = urlsplit(registered)
        req = urlsplit(requested)
        # .port raises ValueError for a non-numeric or out-of-range port.
        req.port
        reg.port
    except ValueError:
        return False
    if reg.scheme != "http" or req.scheme != "http":
        return False
    reg_host = (reg.hostname or "").lower()
    if reg_host not in _LOOPBACK_HOSTS:
        return False
    if (req.hostname or "").lower() != reg_host:
        return False
    if req.username is not None or req.password is not None:
        # "http://127.0.0.1@evil.example/" parses with a loopback-looking
        # prefix; a URI carrying userinfo is never a loopback callback.
        return False
    return (
        req.path == reg.path
        and req.query == reg.query
        and not req.fragment
        and not requested.endswith("#")
    )


def client_allows_redirect_uri(client: OIDCClient, uri: str) -> bool:
    """Whether ``uri`` may receive this client's authorization responses."""
    if not uri:
        return False
    return any(redirect_uri_matches(r, uri) for r in client_redirect_uris(client))


def scope_policy_problem(scopes: List[str], is_first_party: bool) -> Optional[str]:
    """Return why a client may not hold ``scopes``, or ``None``.

    ``txwtf.api`` is reserved for first-party clients. Enforced when a client
    is registered or edited, and again on every authorization and exchange, so
    a row edited by hand still cannot hand the scope to a third party.
    """
    if API_SCOPE in scopes and not is_first_party:
        return (
            f"the {API_SCOPE} scope may only be allowed for a first-party client "
            "(it lets the client sign in to the tx.wtf API as the user)"
        )
    return None


async def deactivate_oidc_sessions(
    session: AsyncSession, client_id: str, user_id: Optional[int] = None
) -> int:
    """Sign out the API sessions a client minted at POST /user/login/oidc.

    Scoped to one user when ``user_id`` is given, else every user of the
    client. Called wherever the client's grant is withdrawn (consent revoked,
    RP-initiated logout, client deleted or secret rotated, stolen refresh
    token detected, first-party status removed): revoking the grant has to
    revoke what was obtained with it, or the exchanged sessions would outlive
    the decision to cut the application off.
    """
    statement = update(AuthorizedSession).where(
        AuthorizedSession.oidc_client_id == client_id,
        AuthorizedSession.active == True,  # noqa: E712
    )
    if user_id is not None:
        statement = statement.where(AuthorizedSession.user_id == user_id)
    result = await session.exec(statement.values(active=False))
    return result.rowcount or 0


async def register_oidc_client(
    session: AsyncSession,
    client_name: str,
    redirect_uris: List[str],
    scopes: str = DEFAULT_SCOPES,
    is_confidential: bool = True,
    backchannel_logout_uri: Optional[str] = None,
    client_id: Optional[str] = None,
    logo_uri: Optional[str] = None,
    background_uri: Optional[str] = None,
    background_video_uri: Optional[str] = None,
    bg_color: Optional[str] = None,
    accent_color: Optional[str] = None,
    is_first_party: bool = False,
    allow_device_grant: bool = False,
    do_commit: bool = True,
) -> Tuple[str, Optional[str]]:
    """Register an OIDC client and return ``(client_id, client_secret)``.

    Confidential clients get a ``client_secret`` generated with
    ``secrets.token_urlsafe``; only its werkzeug hash is stored and the raw
    secret is returned ONCE, never recoverable afterwards. Public clients
    (``is_confidential=False`` — SPAs, native apps) get NO secret
    (``client_secret`` is ``None``): they authenticate at the token endpoint as
    method ``none``, relying on mandatory PKCE to bind the code exchange.

    ``client_id`` is normally generated. It is accepted here only so federated
    auth can derive one deterministically from the peer domain (see
    ``txwtf.core.fed_auth.issue_peer_client``), which is what makes a peer's
    re-registration idempotent instead of accumulating stale clients.

    ``is_first_party`` marks an application an administrator vouches for; only
    such a client may be allowed the ``txwtf.api`` scope. ``allow_device_grant``
    opts the client into the Device Authorization Grant (RFC 8628). Neither is
    reachable from dynamic registration.
    """
    if not redirect_uris:
        raise ValueError("At least one redirect_uri is required")
    problem = scope_policy_problem(parse_scope(scopes), is_first_party)
    if problem:
        raise ValueError(problem)

    # Enforced in core rather than only at each API surface, so no caller --
    # admin API, dynamic registration, or CLI -- can register a client the
    # rest of this module then treats as trustworthy.
    problem = validate_redirect_uris(redirect_uris)
    if problem:
        raise ValueError(problem)
    if backchannel_logout_uri and backchannel_logout_uri.strip():
        problem = validate_backchannel_logout_uri(backchannel_logout_uri.strip())
        if problem:
            raise ValueError(problem)
    if logo_uri and logo_uri.strip():
        problem = validate_logo_uri(logo_uri.strip())
        if problem:
            raise ValueError(problem)
    if background_uri and background_uri.strip():
        problem = validate_https_asset_uri(background_uri.strip(), "background_uri")
        if problem:
            raise ValueError(problem)
    if background_video_uri and background_video_uri.strip():
        problem = validate_https_asset_uri(
            background_video_uri.strip(), "background_video_uri"
        )
        if problem:
            raise ValueError(problem)
    if bg_color and bg_color.strip():
        problem = validate_css_color(bg_color.strip(), "bg_color")
        if problem:
            raise ValueError(problem)
    if accent_color and accent_color.strip():
        problem = validate_css_color(accent_color.strip(), "accent_color")
        if problem:
            raise ValueError(problem)

    client_id = client_id or secrets.token_urlsafe(24)
    client_secret: Optional[str] = None
    client_secret_hash: Optional[str] = None
    if is_confidential:
        client_secret = secrets.token_urlsafe(32)
        client_secret_hash = generate_password_hash(client_secret)

    client = OIDCClient(
        client_id=client_id,
        client_secret_hash=client_secret_hash,
        client_name=client_name,
        redirect_uris="\n".join(u.strip() for u in redirect_uris),
        allowed_scopes=scopes,
        is_confidential=is_confidential,
        backchannel_logout_uri=(backchannel_logout_uri or "").strip() or None,
        logo_uri=(logo_uri or "").strip() or None,
        background_uri=(background_uri or "").strip() or None,
        background_video_uri=(background_video_uri or "").strip() or None,
        bg_color=(bg_color or "").strip() or None,
        accent_color=(accent_color or "").strip() or None,
        is_first_party=bool(is_first_party),
        allow_device_grant=bool(allow_device_grant),
    )
    session.add(client)
    flags = ["confidential" if is_confidential else "public"]
    if is_first_party:
        flags.append("first-party")
    if allow_device_grant:
        flags.append("device grant")
    await _audit(
        session,
        SystemLogEventCode.OIDCClientRegistered,
        f"OIDC client '{client_name}' registered ({client_id}, {', '.join(flags)})",
    )
    if do_commit:
        await session.commit()
        await session.refresh(client)
    return client_id, client_secret


async def get_oidc_client(
    session: AsyncSession, client_id: str
) -> Optional[OIDCClient]:
    """Return the client with ``client_id`` or ``None``."""
    if not client_id:
        return None
    return (
        await session.exec(select(OIDCClient).where(OIDCClient.client_id == client_id))
    ).first()


async def _revoke_all_grants_for_client(
    session: AsyncSession, client: OIDCClient
) -> int:
    """Revoke every live token this client holds, for every user.

    The all-users counterpart to :func:`revoke_all_for_user_client`. Used when
    the client itself goes away (:func:`delete_oidc_client`) or its secret is
    rotated (:func:`rotate_client_secret`), where the question is not "does
    this user still trust the app" but "should any credential issued under
    this registration still work".
    """
    access = await session.exec(
        update(OIDCToken)
        .where(
            OIDCToken.client_id == client.client_id,
            OIDCToken.revoked == False,  # noqa: E712
        )
        .values(revoked=True)
    )
    refresh = await session.exec(
        update(OIDCRefreshToken)
        .where(
            OIDCRefreshToken.client_id == client.client_id,
            OIDCRefreshToken.revoked == False,  # noqa: E712
        )
        .values(revoked=True)
    )
    await deactivate_oidc_sessions(session, client.client_id)
    return (access.rowcount or 0) + (refresh.rowcount or 0)


async def list_oidc_clients(session: AsyncSession) -> List[OIDCClient]:
    """Return every registered client, newest first.

    Never exposes secrets: only the werkzeug hash is stored, so there is
    nothing here to leak even if a caller serialises the row wholesale.
    """
    return list(
        (await session.exec(select(OIDCClient).order_by(OIDCClient.id.desc()))).all()
    )


async def delete_oidc_client(
    session: AsyncSession, client_id: str, do_commit: bool = True
) -> bool:
    """Delete a client. Returns ``False`` if it did not exist.

    Deleting the registration does not by itself invalidate access tokens that
    are already out there -- they are self-contained and simply expire -- so
    every grant belonging to the client is revoked first. Without that, an RP
    removed after a compromise would keep working until its longest-lived token
    aged out.
    """
    client = await get_oidc_client(session, client_id)
    if client is None:
        return False

    name = client.client_name
    await _revoke_all_grants_for_client(session, client)
    # Standing consent to an application that no longer exists is meaningless,
    # and leaving the rows behind would show users a phantom entry in their
    # authorized-applications list that they could never meaningfully revoke.
    await session.exec(
        update(OIDCConsent)
        .where(
            OIDCConsent.client_id == client.client_id,
            OIDCConsent.revoked == False,  # noqa: E712
        )
        .values(revoked=True)
    )
    await session.delete(client)
    await _audit(
        session,
        SystemLogEventCode.OIDCClientDeleted,
        f"OIDC client '{name}' deleted ({client_id}); outstanding grants revoked",
    )
    if do_commit:
        await session.commit()
    return True


async def update_oidc_client(
    session: AsyncSession,
    client_id: str,
    *,
    client_name: Optional[str] = None,
    redirect_uris: Optional[List[str]] = None,
    scopes: Optional[str] = None,
    backchannel_logout_uri: Optional[str] = None,
    post_logout_redirect_uris: Optional[List[str]] = None,
    subject_format: Optional[str] = None,
    logo_uri: Optional[str] = None,
    background_uri: Optional[str] = None,
    background_video_uri: Optional[str] = None,
    bg_color: Optional[str] = None,
    accent_color: Optional[str] = None,
    is_first_party: Optional[bool] = None,
    allow_device_grant: Optional[bool] = None,
    do_commit: bool = True,
) -> Optional[OIDCClient]:
    """Edit a client's metadata in place. Returns ``None`` if it does not exist.

    Only the fields passed are touched; ``None`` means "leave alone". Existed
    because the only previous way to fix a typo in a redirect URI was to delete
    the client and register a new one -- which revokes every token, withdraws
    every consent, and changes the ``client_id`` the relying party is
    configured with. That is a catastrophic way to correct a typo.

    Deliberately NOT editable here:

    * ``client_secret`` -- that is :func:`rotate_client_secret`, which also
      revokes. Letting a metadata edit quietly replace a credential would blur
      two operations with very different blast radii.
    * ``is_confidential`` -- it determines the token endpoint's auth method.
      Flipping it would leave a client whose stored secret no longer matches
      how it authenticates; re-register instead.

    Editing metadata does **not** revoke anything. Narrowing ``redirect_uris``
    stops future authorizations going anywhere new, but tokens already issued
    stay valid: they were obtained under a redirect URI that was legitimate at
    the time. Revoke explicitly if an edit is a response to a compromise.

    The one exception is removing first-party status, which signs out every
    API session the client minted: those sessions exist only because the
    client was trusted to hold them, so withdrawing the trust withdraws them.
    """
    client = await get_oidc_client(session, client_id)
    if client is None:
        return None

    changed = []

    if client_name is not None:
        name = client_name.strip()
        if not name:
            raise ValueError("client_name may not be blank")
        if name != client.client_name:
            changed.append("client_name")
            client.client_name = name

    if redirect_uris is not None:
        problem = validate_redirect_uris(redirect_uris)
        if problem:
            raise ValueError(problem)
        joined = "\n".join(u.strip() for u in redirect_uris)
        if joined != client.redirect_uris:
            changed.append("redirect_uris")
            client.redirect_uris = joined

    if scopes is not None:
        scope = scopes.strip()
        if not scope:
            raise ValueError("scopes may not be blank")
        if scope != client.allowed_scopes:
            changed.append("allowed_scopes")
            client.allowed_scopes = scope

    if backchannel_logout_uri is not None:
        uri = backchannel_logout_uri.strip()
        if uri:
            problem = validate_backchannel_logout_uri(uri)
            if problem:
                raise ValueError(problem)
        else:
            # An explicit empty string means "stop notifying this client",
            # which is different from omitting the field entirely.
            uri = None
        if uri != client.backchannel_logout_uri:
            changed.append("backchannel_logout_uri")
            client.backchannel_logout_uri = uri

    if subject_format is not None:
        from txwtf.core.oidc_subject import SUBJECT_FORMATS

        fmt = subject_format.strip().lower()
        if fmt and fmt not in SUBJECT_FORMATS:
            raise ValueError(
                f"subject_format must be one of {SUBJECT_FORMATS} (or empty to "
                f"follow the deployment setting)"
            )
        # An empty string clears the override and returns this client to the
        # deployment default -- distinct from omitting the field.
        fmt = fmt or None
        if fmt != client.subject_format:
            # This changes the `sub` the relying party sees, which unlinks the
            # accounts it has keyed on the old value. Recorded in the audit log
            # for exactly that reason.
            changed.append("subject_format")
            client.subject_format = fmt
    if logo_uri is not None:
        uri = logo_uri.strip()
        if uri:
            problem = validate_logo_uri(uri)
            if problem:
                raise ValueError(problem)
        else:
            # Same convention as backchannel_logout_uri: an explicit empty
            # string clears the logo, omitting the field leaves it alone.
            uri = None
        if uri != client.logo_uri:
            changed.append("logo_uri")
            client.logo_uri = uri

    # Theming fields, all with the same "empty string clears, omit leaves
    # alone" convention as logo_uri above.
    for field, incoming, validator in (
        (
            "background_uri",
            background_uri,
            lambda v: validate_https_asset_uri(v, "background_uri"),
        ),
        (
            "background_video_uri",
            background_video_uri,
            lambda v: validate_https_asset_uri(v, "background_video_uri"),
        ),
        ("bg_color", bg_color, lambda v: validate_css_color(v, "bg_color")),
        ("accent_color", accent_color, lambda v: validate_css_color(v, "accent_color")),
    ):
        if incoming is None:
            continue
        val = incoming.strip()
        if val:
            problem = validator(val)
            if problem:
                raise ValueError(problem)
        else:
            val = None
        if val != getattr(client, field):
            changed.append(field)
            setattr(client, field, val)

    lost_first_party = False
    if is_first_party is not None and bool(is_first_party) != bool(
        client.is_first_party
    ):
        changed.append("is_first_party")
        lost_first_party = not is_first_party
        client.is_first_party = bool(is_first_party)

    if allow_device_grant is not None and bool(allow_device_grant) != bool(
        client.allow_device_grant
    ):
        changed.append("allow_device_grant")
        client.allow_device_grant = bool(allow_device_grant)

    # Checked on the RESULT, so an edit cannot reach a forbidden state in two
    # steps (add the scope, or drop the flag while the scope stays).
    problem = scope_policy_problem(
        client_allowed_scopes(client), bool(client.is_first_party)
    )
    if problem:
        raise ValueError(problem)

    if post_logout_redirect_uris is not None:
        problem = (
            validate_redirect_uris(post_logout_redirect_uris)
            if post_logout_redirect_uris
            else None
        )
        if problem:
            raise ValueError(problem)
        joined = "\n".join(u.strip() for u in post_logout_redirect_uris) or None
        if joined != client.post_logout_redirect_uris:
            changed.append("post_logout_redirect_uris")
            client.post_logout_redirect_uris = joined

    if not changed:
        return client

    session.add(client)
    if lost_first_party:
        await deactivate_oidc_sessions(session, client.client_id)
    await _audit(
        session,
        SystemLogEventCode.OIDCClientUpdated,
        f"OIDC client '{client.client_name}' updated ({client_id}); "
        f"changed: {', '.join(changed)}",
    )
    if do_commit:
        await session.commit()
        await session.refresh(client)
    return client


async def rotate_client_secret(
    session: AsyncSession, client_id: str, do_commit: bool = True
) -> Optional[Tuple[str, int]]:
    """Rotate a confidential client's secret. Returns ``(secret, revoked)``.

    The secret is returned ONCE. ``revoked`` is how many live tokens were
    invalidated along with it.

    Returns ``None`` if the client is unknown or public. A public client has no
    secret by design -- it authenticates as method ``none`` and relies on
    mandatory PKCE -- so silently minting one would hand it a credential the
    token endpoint will never accept.

    **Rotation revokes every token the client holds, for every user.** A
    rotation is what an operator does after a secret leaks, and the whole point
    is that the leaked credential stops being useful. Replacing the hash alone
    would not achieve that: it blocks the client-authenticated calls (refresh,
    revocation, introspection) but leaves access tokens already in circulation
    working at ``/oauth/userinfo`` until they expire -- up to an hour during
    which whoever holds the leaked secret still has whatever they obtained with
    it. So this is deliberately the same blast radius as deleting the client,
    minus the deletion.

    The cost is that users are signed out of the relying party and have to
    authorize again, on top of the RP being broken until it is redeployed with
    the new secret. Both are the intended price of a rotation; an operator who
    wants a new secret *without* cutting off access does not want a rotation.
    """
    client = await get_oidc_client(session, client_id)
    if client is None or not client.is_confidential:
        return None

    secret = secrets.token_urlsafe(32)
    client.client_secret_hash = generate_password_hash(secret)
    session.add(client)
    revoked = await _revoke_all_grants_for_client(session, client)
    await _audit(
        session,
        SystemLogEventCode.OIDCClientSecretRotated,
        f"OIDC client '{client.client_name}' secret rotated ({client_id}); "
        f"the previous secret is now invalid and {revoked} token(s) revoked",
    )
    if do_commit:
        await session.commit()
    return secret, revoked


# Fixed decoy hash used to equalize response time when a ``client_id`` is
# unknown (or the client stores no secret). Generated once at import with the
# same werkzeug defaults as real client secrets so a failed check against it
# costs the same as a genuine failed check — closing the timing side channel
# that would otherwise reveal whether a ``client_id`` exists.
_DECOY_CLIENT_SECRET_HASH = generate_password_hash(secrets.token_urlsafe(32))


def verify_client_secret(client: Optional[OIDCClient], secret: Optional[str]) -> bool:
    """Constant-time verification of a confidential client's secret.

    Always runs exactly one werkzeug ``check_password_hash`` — including when
    ``client`` is ``None`` or has no stored secret — so the ``/token`` endpoint
    cannot leak whether a ``client_id`` exists via response timing. In the
    unknown / no-secret case the check runs against a fixed decoy hash and the
    result is always ``False``. Callers must therefore invoke this even when the
    client lookup returned ``None`` (do not short-circuit on ``client is None``).
    """
    stored_hash = client.client_secret_hash if client is not None else None
    if not stored_hash or not secret:
        # Pay the same hashing cost against a decoy so an unknown/invalid client
        # is indistinguishable by timing from a known one with a wrong secret.
        check_password_hash(_DECOY_CLIENT_SECRET_HASH, secret or "decoy")
        return False
    return check_password_hash(stored_hash, secret)


async def authenticate_token_client(
    session: AsyncSession,
    client_id: Optional[str],
    client_secret: Optional[str],
) -> OIDCClient:
    """Authenticate the caller of the token endpoint and return its client.

    Confidential clients must present their secret (``client_secret_basic`` or
    ``client_secret_post``). Public clients authenticate as method ``none``:
    the ``client_id`` alone identifies them (an extraneous secret is ignored —
    there is nothing to check it against) and mandatory PKCE binds the code
    exchange to the browser session that started it. Unknown client ids pay the
    same decoy-hash cost as a wrong secret (see :func:`verify_client_secret`).

    Raises :class:`OIDCFlowError` (``invalid_client``, 401) on failure.
    """
    client = await get_oidc_client(session, client_id or "")
    if client is None or client.is_confidential:
        # The werkzeug hash check costs ~100ms of pure CPU (that cost IS the
        # timing-equalization property) — run it off the event loop so a burst
        # of bogus token requests cannot stall every other request on the
        # worker while it hashes.
        ok = await anyio.to_thread.run_sync(verify_client_secret, client, client_secret)
        if not ok:
            raise OIDCFlowError(
                "invalid_client", "Client authentication failed", status_code=401
            )
    return client


# ---------------------------------------------------------------------------
# Authorization codes
# ---------------------------------------------------------------------------


async def issue_authorization_code(
    session: AsyncSession,
    client: OIDCClient,
    user_id: int,
    redirect_uri: str,
    scope: str,
    nonce: Optional[str],
    code_challenge: str,
    code_challenge_method: str = "S256",
    auth_time: Optional[datetime] = None,
    ttl_seconds: int = AUTHORIZATION_CODE_TTL_SECONDS,
    do_commit: bool = True,
) -> str:
    """Mint a single-use authorization code and return the RAW code.

    Only the SHA-256 digest of the code is stored. ``auth_time`` records when
    the end user authenticated (defaults to now) and is echoed into the ID
    token later.
    """
    if code_challenge_method != "S256":
        raise OIDCFlowError(
            "invalid_request", "Only S256 code_challenge_method is supported"
        )
    if not code_challenge:
        raise OIDCFlowError("invalid_request", "code_challenge is required (PKCE)")

    now = _now()
    raw_code = secrets.token_urlsafe(32)
    record = OIDCAuthorizationCode(
        code_hash=hash_token(raw_code),
        client_id=client.client_id,
        user_id=user_id,
        redirect_uri=redirect_uri,
        scope=scope,
        nonce=nonce,
        code_challenge=code_challenge,
        code_challenge_method=code_challenge_method,
        auth_time=auth_time or now,
        expires_time=now + timedelta(seconds=ttl_seconds),
        used=False,
    )
    session.add(record)
    if do_commit:
        await session.commit()
        await session.refresh(record)
    return raw_code


async def consume_authorization_code(
    session: AsyncSession,
    raw_code: str,
    client_id: str,
    redirect_uri: str,
    code_verifier: str,
    do_commit: bool = True,
) -> OIDCAuthorizationCode:
    """Atomically validate and consume an authorization code.

    Validates, in order: the code exists, is unused, is unexpired, was issued
    to ``client_id``, was bound to this exact ``redirect_uri``, and that the
    PKCE ``code_verifier`` matches the stored S256 challenge. On success the
    code is marked ``used=True`` (single-use) and returned. Any failure raises
    :class:`OIDCFlowError` (``invalid_grant`` / ``invalid_request``); the code
    is never returned in a partially-valid state.
    """
    if not raw_code:
        raise OIDCFlowError("invalid_request", "Missing authorization code")

    record = (
        await session.exec(
            select(OIDCAuthorizationCode).where(
                OIDCAuthorizationCode.code_hash == hash_token(raw_code)
            )
        )
    ).first()

    if record is None:
        raise OIDCFlowError("invalid_grant", "Unknown authorization code")
    if record.used:
        # A code surfacing twice means it leaked (RFC 6749 §4.1.2): deny AND
        # revoke every token the first exchange produced. Committed here even
        # though the request fails — the revocation must outlive the error.
        logger.warning(
            "OIDC authorization-code replay detected; revoking tokens issued "
            "from it (client_id=%s user_id=%s code_id=%s)",
            record.client_id,
            record.user_id,
            record.id,
        )
        await _audit(
            session,
            SystemLogEventCode.OIDCCodeReplayDetected,
            f"authorization code replayed for client {record.client_id}; "
            "tokens issued from it revoked",
            user_id=record.user_id,
        )
        await _revoke_tokens_for_code(session, record.id)
        await session.commit()
        raise OIDCFlowError("invalid_grant", "Authorization code already used")
    if _as_aware(record.expires_time) < _now():
        raise OIDCFlowError("invalid_grant", "Authorization code expired")
    if record.client_id != client_id:
        raise OIDCFlowError(
            "invalid_grant", "Authorization code was issued to a different client"
        )
    if record.redirect_uri != redirect_uri:
        raise OIDCFlowError("invalid_grant", "redirect_uri mismatch")
    if record.code_challenge_method != "S256":
        raise OIDCFlowError("invalid_grant", "Unsupported PKCE method")
    if not verify_pkce_s256(code_verifier or "", record.code_challenge):
        raise OIDCFlowError("invalid_grant", "PKCE verification failed")

    # Single-use burn — ATOMIC. Every check above ran against the snapshot we
    # loaded, so on Postgres/MySQL two concurrent token requests carrying the
    # same code can both pass the ``record.used`` check. Claim the code with a
    # conditional UPDATE (``WHERE id = :id AND used = False``) instead: the DB
    # serialises the two writers on the row, exactly one gets ``rowcount == 1``,
    # and the loser gets ``rowcount == 0`` — which we treat as "already used".
    # This closes the check-then-set race a plain ``record.used = True`` leaves.
    result = await session.exec(
        update(OIDCAuthorizationCode)
        .where(
            OIDCAuthorizationCode.id == record.id,
            OIDCAuthorizationCode.used == False,  # noqa: E712
        )
        .values(used=True)
    )
    if result.rowcount == 0:
        # Lost the race (or a sequential replay slipped past the check above):
        # the code has already been consumed by another exchange — same leak
        # signal as the ``used`` check, so revoke that exchange's tokens too.
        logger.warning(
            "OIDC authorization-code double-spend lost the burn race; revoking "
            "tokens issued from it (client_id=%s user_id=%s code_id=%s)",
            record.client_id,
            record.user_id,
            record.id,
        )
        await _revoke_tokens_for_code(session, record.id)
        await session.commit()
        raise OIDCFlowError("invalid_grant", "Authorization code already used")

    if do_commit:
        await session.commit()
        await session.refresh(record)
    return record


async def _revoke_tokens_for_code(session: AsyncSession, code_id: int) -> None:
    """Revoke every access token and refresh family descended from a code.

    Called when an authorization code is presented more than once — the
    RFC 6749 §4.1.2 leak signal. Rotated refresh tokens inherit ``code_id``,
    so revoking by it kills the whole family regardless of rotation depth.
    """
    await session.exec(
        update(OIDCToken)
        .where(OIDCToken.code_id == code_id, OIDCToken.revoked == False)  # noqa: E712
        .values(revoked=True)
    )
    await session.exec(
        update(OIDCRefreshToken)
        .where(
            OIDCRefreshToken.code_id == code_id,
            OIDCRefreshToken.revoked == False,  # noqa: E712
        )
        .values(revoked=True)
    )


# ---------------------------------------------------------------------------
# Access tokens (opaque, revocable)
# ---------------------------------------------------------------------------


async def issue_access_token(
    session: AsyncSession,
    client_id: str,
    user_id: int,
    scope: str,
    code_id: Optional[int] = None,
    ttl_seconds: int = ACCESS_TOKEN_TTL_SECONDS,
    do_commit: bool = True,
) -> str:
    """Mint an opaque access token and return the RAW token (stored hashed).

    ``code_id`` links the token to the authorization code it descends from so
    a later replay of that code can revoke it.
    """
    raw_token = secrets.token_urlsafe(32)
    record = OIDCToken(
        token_hash=hash_token(raw_token),
        client_id=client_id,
        user_id=user_id,
        scope=scope,
        code_id=code_id,
        expires_time=_now() + timedelta(seconds=ttl_seconds),
        revoked=False,
    )
    session.add(record)
    if do_commit:
        await session.commit()
        await session.refresh(record)
    return raw_token


async def resolve_access_token(
    session: AsyncSession, raw_token: str
) -> Optional[OIDCToken]:
    """Resolve a raw opaque access token to its record, or ``None``.

    Returns ``None`` when the token is unknown, revoked, or expired.
    """
    if not raw_token:
        return None
    record = (
        await session.exec(
            select(OIDCToken).where(OIDCToken.token_hash == hash_token(raw_token))
        )
    ).first()
    if record is None:
        return None
    if record.revoked:
        return None
    if _as_aware(record.expires_time) < _now():
        return None
    return record


# ---------------------------------------------------------------------------
# Refresh tokens (rotating, reuse-detected — offline_access only)
# ---------------------------------------------------------------------------


def wants_refresh_token(scope: str) -> bool:
    """True when the granted ``scope`` includes ``offline_access``."""
    return OFFLINE_ACCESS_SCOPE in parse_scope(scope)


async def issue_refresh_token(
    session: AsyncSession,
    client_id: str,
    user_id: int,
    scope: str,
    auth_time: datetime,
    family_id: Optional[str] = None,
    code_id: Optional[int] = None,
    ttl_seconds: int = REFRESH_TOKEN_TTL_SECONDS,
    do_commit: bool = True,
) -> str:
    """Mint a refresh token and return the RAW token (stored hashed).

    ``family_id`` ties every rotation of one authorization together; omit it
    for the first token of a new grant and pass the predecessor's family when
    rotating. ``code_id`` records the issuing authorization code (inherited
    across rotations) so a code replay can revoke the family.
    """
    raw_token = secrets.token_urlsafe(48)
    record = OIDCRefreshToken(
        token_hash=hash_token(raw_token),
        client_id=client_id,
        user_id=user_id,
        scope=scope,
        family_id=family_id or secrets.token_urlsafe(24),
        code_id=code_id,
        auth_time=auth_time,
        expires_time=_now() + timedelta(seconds=ttl_seconds),
        used=False,
        revoked=False,
    )
    session.add(record)
    if do_commit:
        await session.commit()
        await session.refresh(record)
    return raw_token


async def _revoke_refresh_family(session: AsyncSession, family_id: str) -> None:
    """Revoke every refresh token descended from one authorization.

    Runs the UPDATE repeatedly until a pass matches no rows. A single UPDATE
    is not enough under READ COMMITTED: a successor minted by a concurrent
    rotation commits after this statement took its snapshot and would survive
    a one-shot revocation. Each loop iteration is a fresh statement (fresh
    snapshot), so the pass after the racing rotation commits catches its
    successor; the bound only guards against pathological interleavings.
    """
    for _ in range(8):
        result = await session.exec(
            update(OIDCRefreshToken)
            .where(
                OIDCRefreshToken.family_id == family_id,
                OIDCRefreshToken.revoked == False,  # noqa: E712
            )
            .values(revoked=True)
        )
        if result.rowcount == 0:
            break


async def rotate_refresh_token(
    session: AsyncSession,
    raw_token: str,
    client_id: str,
    requested_scope: Optional[str] = None,
    do_commit: bool = True,
) -> Tuple[OIDCRefreshToken, str, str]:
    """Validate, burn, and replace a refresh token (RFC 6749 §6 + rotation).

    Returns ``(consumed_record, new_raw_refresh_token, effective_scope)``.
    ``effective_scope`` is the scope the new access/ID tokens should carry:
    the original grant, optionally narrowed by ``requested_scope`` (which must
    be a subset — RFC 6749 §6). The successor refresh token always keeps the
    ORIGINAL grant scope so narrowing one refresh does not shrink later ones.

    Reuse detection: presenting a token that was already rotated (``used``)
    means either the legitimate client or a thief is replaying an old token —
    the entire family is revoked and ``invalid_grant`` raised, forcing a fresh
    interactive authorization. The burn is the same atomic conditional UPDATE
    as the authorization-code burn, so two concurrent refreshes of one token
    cannot both succeed; the loser triggers family revocation.

    ``do_commit`` gates only the SUCCESS path (so a caller can defer the
    burn+successor commit until the whole token response is assembled); the
    revocation branches always commit before raising — a detected theft must
    be persisted even though the request itself fails.
    """
    if not raw_token:
        raise OIDCFlowError("invalid_request", "Missing refresh_token")

    record = (
        await session.exec(
            select(OIDCRefreshToken).where(
                OIDCRefreshToken.token_hash == hash_token(raw_token)
            )
        )
    ).first()

    if record is None:
        raise OIDCFlowError("invalid_grant", "Unknown refresh token")
    if record.revoked:
        raise OIDCFlowError("invalid_grant", "Refresh token revoked")
    if record.client_id != client_id:
        # A refresh token surfacing at the wrong client is stolen by definition.
        logger.warning(
            "OIDC refresh token presented by the wrong client; revoking family "
            "(issued_to=%s presented_by=%s user_id=%s family=%s)",
            record.client_id,
            client_id,
            record.user_id,
            record.family_id,
        )
        await _audit(
            session,
            SystemLogEventCode.OIDCRefreshReuseDetected,
            f"refresh token issued to {record.client_id} presented by "
            f"{client_id}; grant family {record.family_id} revoked",
            user_id=record.user_id,
        )
        await _revoke_refresh_family(session, record.family_id)
        await deactivate_oidc_sessions(
            session, record.client_id, user_id=record.user_id
        )
        await session.commit()
        raise OIDCFlowError(
            "invalid_grant", "Refresh token was issued to a different client"
        )
    if record.used:
        # Rotation reuse — treat as theft and kill every descendant.
        logger.warning(
            "OIDC refresh-token reuse detected; revoking family "
            "(client_id=%s user_id=%s family=%s)",
            record.client_id,
            record.user_id,
            record.family_id,
        )
        await _audit(
            session,
            SystemLogEventCode.OIDCRefreshReuseDetected,
            f"refresh token reuse detected for client {record.client_id}; "
            f"grant family {record.family_id} revoked",
            user_id=record.user_id,
        )
        await _revoke_refresh_family(session, record.family_id)
        # A thief holding the refresh token may already have exchanged an
        # access token for an API session. The family alone cannot say which
        # sessions those are, so every session this client minted for the
        # user goes too -- the same direction of error as the family revoke.
        await deactivate_oidc_sessions(
            session, record.client_id, user_id=record.user_id
        )
        await session.commit()
        raise OIDCFlowError(
            "invalid_grant", "Refresh token reuse detected; grant revoked"
        )
    if _as_aware(record.expires_time) < _now():
        raise OIDCFlowError("invalid_grant", "Refresh token expired")

    granted = parse_scope(record.scope)
    if requested_scope:
        requested = parse_scope(requested_scope)
        if not set(requested).issubset(set(granted)):
            raise OIDCFlowError(
                "invalid_scope",
                "Requested scope exceeds the originally granted scope",
            )
        effective_scope = " ".join(requested)
    else:
        effective_scope = record.scope

    result = await session.exec(
        update(OIDCRefreshToken)
        .where(
            OIDCRefreshToken.id == record.id,
            OIDCRefreshToken.used == False,  # noqa: E712
            OIDCRefreshToken.revoked == False,  # noqa: E712
        )
        .values(used=True)
    )
    if result.rowcount == 0:
        # Lost a concurrent rotation race — same signal as replaying a rotated
        # token, so the family dies here too.
        logger.warning(
            "OIDC refresh-token rotation race lost; revoking family "
            "(client_id=%s user_id=%s family=%s)",
            record.client_id,
            record.user_id,
            record.family_id,
        )
        await _revoke_refresh_family(session, record.family_id)
        await deactivate_oidc_sessions(
            session, record.client_id, user_id=record.user_id
        )
        await session.commit()
        raise OIDCFlowError(
            "invalid_grant", "Refresh token reuse detected; grant revoked"
        )

    new_raw = await issue_refresh_token(
        session,
        client_id=record.client_id,
        user_id=record.user_id,
        scope=record.scope,
        auth_time=record.auth_time,
        family_id=record.family_id,
        code_id=record.code_id,
        do_commit=False,
    )
    if do_commit:
        await session.commit()
        await session.refresh(record)
    return record, new_raw, effective_scope


# ---------------------------------------------------------------------------
# Device Authorization Grant (RFC 8628)
# ---------------------------------------------------------------------------


def normalize_user_code(raw: Optional[str]) -> str:
    """Canonical form of a typed user code: upper case, separators dropped.

    People type "bcdf-ghjk", "BCDF GHJK" or "bcdfghjk" for the code displayed
    as ``BCDF-GHJK``; all of them are the same code (RFC 8628 §6.1).
    """
    if not raw:
        return ""
    return "".join(ch for ch in raw.upper() if ch.isalnum())[:32]


def format_user_code(code: str) -> str:
    """Display form: two groups of four, as shown on the device."""
    half = len(code) // 2
    return f"{code[:half]}-{code[half:]}" if code else ""


def _generate_user_code() -> str:
    return "".join(secrets.choice(USER_CODE_ALPHABET) for _ in range(USER_CODE_LENGTH))


def _device_expired(record: OIDCDeviceAuthorization) -> bool:
    return _as_aware(record.expires_time) <= _now()


async def create_device_authorization(
    session: AsyncSession,
    client: OIDCClient,
    scope: str,
    ttl_seconds: int = DEVICE_CODE_TTL_SECONDS,
    interval: int = DEVICE_POLL_INTERVAL_SECONDS,
) -> Tuple[str, str, OIDCDeviceAuthorization]:
    """Start a device authorization; return ``(device_code, user_code, row)``.

    ``user_code`` is in its canonical (unformatted) form. Neither raw code is
    stored. A new user code is drawn until it collides with no live request,
    so a typed code can only ever name one pending authorization.
    """
    now = _now()
    for _ in range(8):
        user_code = _generate_user_code()
        clash = (
            await session.exec(
                select(OIDCDeviceAuthorization.id).where(
                    OIDCDeviceAuthorization.user_code_hash == hash_token(user_code),
                    OIDCDeviceAuthorization.status == "pending",
                    OIDCDeviceAuthorization.expires_time > now,
                )
            )
        ).first()
        if clash is None:
            break
    else:  # pragma: no cover - 8 collisions in a 2.5e10 space
        raise OIDCFlowError("temporarily_unavailable", "Try again", 503)

    device_code = secrets.token_urlsafe(32)
    record = OIDCDeviceAuthorization(
        device_code_hash=hash_token(device_code),
        user_code_hash=hash_token(user_code),
        client_id=client.client_id,
        scope=scope,
        status="pending",
        interval=interval,
        expires_time=now + timedelta(seconds=ttl_seconds),
    )
    session.add(record)
    await session.commit()
    await session.refresh(record)
    return device_code, user_code, record


async def find_pending_device_authorization(
    session: AsyncSession, user_code: str
) -> Optional[OIDCDeviceAuthorization]:
    """The live, still-pending authorization a typed user code names, if any."""
    code = normalize_user_code(user_code)
    if len(code) != USER_CODE_LENGTH:
        return None
    record = (
        await session.exec(
            select(OIDCDeviceAuthorization).where(
                OIDCDeviceAuthorization.user_code_hash == hash_token(code),
                OIDCDeviceAuthorization.status == "pending",
            )
        )
    ).first()
    if record is None or _device_expired(record):
        return None
    return record


async def issue_device_ref(
    session: AsyncSession, record: OIDCDeviceAuthorization
) -> str:
    """Mint the browser's handle on a device authorization; return it raw.

    Issued only after the user code was typed correctly, which is the one
    rate-limited step. Every later page in the sign-in flow carries this
    192-bit handle instead of the user code, so no page there is a way to test
    user codes. Re-entering the code issues a new handle and retires the old.
    """
    ref = secrets.token_urlsafe(24)
    record.ref_hash = hash_token(ref)
    session.add(record)
    await session.commit()
    await session.refresh(record)
    return ref


async def resolve_device_ref(
    session: AsyncSession, ref: Optional[str], user_code: Optional[str] = None
) -> Optional[OIDCDeviceAuthorization]:
    """The pending authorization a browser handle names, or ``None``.

    When ``user_code`` is given (the code shown back to the user for
    confirmation) it must be the code of that same authorization, so a
    tampered hidden field cannot show the user one code while approving
    another.
    """
    if not ref or len(ref) > 64:
        return None
    record = (
        await session.exec(
            select(OIDCDeviceAuthorization).where(
                OIDCDeviceAuthorization.ref_hash == hash_token(ref),
                OIDCDeviceAuthorization.status == "pending",
            )
        )
    ).first()
    if record is None or _device_expired(record):
        return None
    if user_code is not None and not secrets.compare_digest(
        hash_token(normalize_user_code(user_code)), record.user_code_hash
    ):
        return None
    return record


async def decide_device_authorization(
    session: AsyncSession,
    record_id: int,
    approve: bool,
    user_id: int,
    auth_time: Optional[datetime] = None,
) -> bool:
    """Approve or deny a pending authorization. False if it was not pending.

    A conditional UPDATE, so of two concurrent decisions (two tabs, a replayed
    form) exactly one lands, and an expired request can no longer be approved.
    """
    now = _now()
    values: Dict[str, Any] = {"status": "approved" if approve else "denied"}
    if approve:
        values["user_id"] = user_id
        values["auth_time"] = auth_time or now
    result = await session.exec(
        update(OIDCDeviceAuthorization)
        .where(
            OIDCDeviceAuthorization.id == record_id,
            OIDCDeviceAuthorization.status == "pending",
            OIDCDeviceAuthorization.expires_time > now,
        )
        .values(**values)
        # Not "evaluate": SQLite hands back naive datetimes, which Python
        # cannot compare against the aware ``now`` in the WHERE clause.
        .execution_options(synchronize_session=False)
    )
    if (result.rowcount or 0) == 0:
        return False
    record = await session.get(OIDCDeviceAuthorization, record_id)
    await _audit(
        session,
        (
            SystemLogEventCode.OIDCDeviceAuthorizationApproved
            if approve
            else SystemLogEventCode.OIDCDeviceAuthorizationDenied
        ),
        f"device sign-in for client {record.client_id} "
        f"{'approved' if approve else 'denied'} (scope '{record.scope}')",
        user_id=user_id,
    )
    await session.commit()
    return True


async def find_device_code(
    session: AsyncSession, raw_device_code: str
) -> Optional[OIDCDeviceAuthorization]:
    """Look up the authorization a polled ``device_code`` names."""
    if not raw_device_code or len(raw_device_code) > 128:
        return None
    return (
        await session.exec(
            select(OIDCDeviceAuthorization).where(
                OIDCDeviceAuthorization.device_code_hash == hash_token(raw_device_code)
            )
        )
    ).first()


async def redeem_device_code(
    session: AsyncSession, record: OIDCDeviceAuthorization, client_id: str
) -> OIDCDeviceAuthorization:
    """Answer one token-endpoint poll for ``record`` (RFC 8628 §3.5).

    Returns the record once it is approved, having burned it (``consumed``)
    with a conditional UPDATE, so tokens are issued for it exactly once. Until
    then raises :class:`OIDCFlowError` with ``authorization_pending``,
    ``slow_down`` (and the interval grows by five seconds), ``access_denied``,
    ``expired_token``, or ``invalid_grant`` for a code redeemed already or one
    issued to another client. The caller commits after minting the tokens, so
    a failure between the burn and the response un-burns it.
    """
    if record.client_id != client_id:
        raise OIDCFlowError(
            "invalid_grant", "device_code was issued to a different client"
        )
    if record.status == "consumed":
        raise OIDCFlowError("invalid_grant", "device_code already used")
    if _device_expired(record):
        raise OIDCFlowError("expired_token", "device_code expired")
    if record.status == "denied":
        raise OIDCFlowError("access_denied", "The user denied the request")

    if record.status == "approved":
        result = await session.exec(
            update(OIDCDeviceAuthorization)
            .where(
                OIDCDeviceAuthorization.id == record.id,
                OIDCDeviceAuthorization.status == "approved",
            )
            .values(status="consumed", last_poll_time=_now())
        )
        if (result.rowcount or 0) == 0:
            raise OIDCFlowError("invalid_grant", "device_code already used")
        return record

    # Still pending. Pace the client: a poll sooner than the interval is a
    # slow_down, and the interval it must keep from now on grows.
    now = _now()
    too_fast = record.last_poll_time is not None and (
        now - _as_aware(record.last_poll_time)
    ) < timedelta(seconds=record.interval)
    record.last_poll_time = now
    if too_fast:
        record.interval = record.interval + DEVICE_SLOW_DOWN_STEP_SECONDS
    session.add(record)
    await session.commit()
    if too_fast:
        raise OIDCFlowError(
            "slow_down", f"Poll at most every {record.interval} seconds"
        )
    raise OIDCFlowError("authorization_pending", "The user has not yet approved")


# ---------------------------------------------------------------------------
# Exchanging an access token for an API session
# ---------------------------------------------------------------------------


async def resolve_api_session_grant(
    session: AsyncSession, raw_token: str
) -> Tuple[OIDCToken, OIDCClient, User]:
    """Check an access token may become a tx.wtf API session.

    The token must be live (issued by THIS provider, unexpired, unrevoked),
    carry ``txwtf.api``, belong to a client that is still registered and still
    first-party, and name an enabled user. Anything else raises
    :class:`OIDCFlowError`: ``invalid_token`` (401) for a token this provider
    does not honour, ``insufficient_scope`` (403) for one it does but that is
    not an API credential.

    Opaque access tokens resolve only against this provider's own table, so a
    token from another issuer, an ID token or a session JWT simply is unknown.
    """
    record = await resolve_access_token(session, raw_token)
    if record is None:
        raise OIDCFlowError(
            "invalid_token", "Missing, expired, or revoked access token", 401
        )
    if API_SCOPE not in parse_scope(record.scope):
        raise OIDCFlowError(
            "insufficient_scope",
            f"The access token does not carry the {API_SCOPE} scope",
            403,
        )
    client = await get_oidc_client(session, record.client_id)
    if client is None or not client.is_first_party:
        # The scope was granted while the client was trusted; it no longer is.
        raise OIDCFlowError(
            "insufficient_scope",
            "This application may not sign in to the tx.wtf API",
            403,
        )
    user = (await session.exec(select(User).where(User.id == record.user_id))).first()
    if user is None or not user.enabled:
        raise OIDCFlowError(
            "invalid_token", "User no longer exists or is disabled", 401
        )
    return record, client, user


# ---------------------------------------------------------------------------
# Consent
# ---------------------------------------------------------------------------


async def get_consent(
    session: AsyncSession, user_id: int, client_id: str
) -> Optional[OIDCConsent]:
    """Return the user's live consent row for a client, if any."""
    return (
        await session.exec(
            select(OIDCConsent)
            .where(
                OIDCConsent.user_id == user_id,
                OIDCConsent.client_id == client_id,
                OIDCConsent.revoked == False,  # noqa: E712
            )
            .order_by(OIDCConsent.id.desc())
        )
    ).first()


async def has_consent_for(
    session: AsyncSession, user_id: int, client_id: str, scope: str
) -> bool:
    """Whether the user already consented to at least ``scope`` for a client.

    A previously-granted set covers any SUBSET of itself: asking for less than
    was approved needs no new prompt. Asking for anything wider does — that is
    the whole point of recording what was approved.
    """
    record = await get_consent(session, user_id, client_id)
    if record is None:
        return False
    granted = set(parse_scope(record.scope))
    return set(parse_scope(scope)).issubset(granted)


async def record_consent(
    session: AsyncSession,
    user_id: int,
    client_id: str,
    scope: str,
    do_commit: bool = True,
) -> OIDCConsent:
    """Record (or widen) a user's consent for a client.

    Widening merges into the existing row rather than adding a second one, so
    "what has this user approved for this client" stays a single answer.
    """
    existing = await get_consent(session, user_id, client_id)
    merged = parse_scope(scope)
    if existing is not None:
        merged = parse_scope(f"{existing.scope} {scope}")
        widened = set(merged) != set(parse_scope(existing.scope))
        existing.scope = " ".join(merged)
        session.add(existing)
        if widened:
            # Audit the WIDENING too, not just the first grant. Otherwise the
            # log claims the user approved only their original scopes while the
            # standing grant has since grown — including, potentially, to
            # offline_access, which is what unlocks long-lived refresh tokens.
            await _audit(
                session,
                SystemLogEventCode.OIDCConsentGranted,
                f"consent widened for client {client_id} to scope "
                f"'{' '.join(merged)}'",
                user_id=user_id,
            )
        if do_commit:
            await session.commit()
            await session.refresh(existing)
        return existing

    record = OIDCConsent(
        user_id=user_id, client_id=client_id, scope=" ".join(merged), revoked=False
    )
    session.add(record)
    await _audit(
        session,
        SystemLogEventCode.OIDCConsentGranted,
        f"consent granted to client {client_id} for scope '{' '.join(merged)}'",
        user_id=user_id,
    )
    if do_commit:
        await session.commit()
        await session.refresh(record)
    return record


async def revoke_consent(
    session: AsyncSession, user_id: int, client_id: str, do_commit: bool = True
) -> int:
    """Withdraw consent AND revoke the client's live tokens for that user.

    Withdrawing consent while leaving tokens live would be cosmetic — the
    application would keep its access until they expired.
    """
    await session.exec(
        update(OIDCConsent)
        .where(
            OIDCConsent.user_id == user_id,
            OIDCConsent.client_id == client_id,
            OIDCConsent.revoked == False,  # noqa: E712
        )
        .values(revoked=True)
    )
    revoked = await revoke_all_for_user_client(
        session, user_id, client_id, do_commit=False
    )
    await _audit(
        session,
        SystemLogEventCode.OIDCConsentRevoked,
        f"consent withdrawn from client {client_id}; {revoked} token(s) revoked",
        user_id=user_id,
    )
    if do_commit:
        await session.commit()
    return revoked


async def list_consents(session: AsyncSession, user_id: int) -> List[OIDCConsent]:
    """Every application a user has authorized (for an account settings view)."""
    return list(
        (
            await session.exec(
                select(OIDCConsent)
                .where(
                    OIDCConsent.user_id == user_id,
                    OIDCConsent.revoked == False,  # noqa: E712
                )
                .order_by(OIDCConsent.id.desc())
            )
        ).all()
    )


# ---------------------------------------------------------------------------
# Revocation & introspection (RFC 7009 / RFC 7662)
# ---------------------------------------------------------------------------


async def _revoke_access_tokens_for_grant(
    session: AsyncSession, refresh_record: OIDCRefreshToken
) -> None:
    """Revoke the access tokens issued from the same grant as a refresh token.

    Prefers the authorization code both descend from (``code_id``), which is
    the precise grant boundary. Rows predating that column carry no
    ``code_id``, so those fall back to the (user, client) pair — broader than
    the grant, but erring toward revoking too much is the right direction for
    a revocation call.
    """
    if refresh_record.code_id is not None:
        await session.exec(
            update(OIDCToken)
            .where(
                OIDCToken.code_id == refresh_record.code_id,
                OIDCToken.revoked == False,  # noqa: E712
            )
            .values(revoked=True)
        )
        return

    await session.exec(
        update(OIDCToken)
        .where(
            OIDCToken.user_id == refresh_record.user_id,
            OIDCToken.client_id == refresh_record.client_id,
            OIDCToken.revoked == False,  # noqa: E712
        )
        .values(revoked=True)
    )


async def revoke_token(
    session: AsyncSession,
    raw_token: str,
    client_id: str,
    token_type_hint: Optional[str] = None,
    do_commit: bool = True,
) -> bool:
    """Revoke an access or refresh token. Returns whether anything was revoked.

    RFC 7009 §2.1: the hint is an optimisation, not a constraint — if it is
    wrong or absent the server must still find the token, so both stores are
    searched. A token belonging to a *different* client is left untouched: a
    client must not be able to revoke another client's grants.

    Revoking a refresh token kills its whole family. Otherwise "log me out
    everywhere" would leave the successor of the presented token live, which
    is precisely the credential an attacker who stole it would hold.
    """
    if not raw_token:
        return False

    digest = hash_token(raw_token)
    order = ["refresh_token", "access_token"]
    if token_type_hint == "access_token":
        order = ["access_token", "refresh_token"]

    for kind in order:
        if kind == "refresh_token":
            record = (
                await session.exec(
                    select(OIDCRefreshToken).where(
                        OIDCRefreshToken.token_hash == digest
                    )
                )
            ).first()
            if record is not None:
                if record.client_id != client_id:
                    return False
                await _revoke_refresh_family(session, record.family_id)
                # RFC 7009 §2.1: revoking a refresh token SHOULD also
                # invalidate the access tokens issued from the same grant.
                # Killing only the refresh family would leave the stolen
                # access token usable for up to its full hour — which is
                # exactly the credential the RP is trying to cut off when it
                # reports a breach.
                await _revoke_access_tokens_for_grant(session, record)
                if do_commit:
                    await session.commit()
                return True
        else:
            record = (
                await session.exec(
                    select(OIDCToken).where(OIDCToken.token_hash == digest)
                )
            ).first()
            if record is not None:
                if record.client_id != client_id:
                    return False
                record.revoked = True
                session.add(record)
                if do_commit:
                    await session.commit()
                return True
    return False


async def introspect_token(
    session: AsyncSession,
    raw_token: str,
    client_id: str,
    token_type_hint: Optional[str] = None,
) -> Dict[str, Any]:
    """Describe a token for its owning client (RFC 7662).

    Returns ``{"active": false}`` for anything unknown, expired, revoked, or
    belonging to another client. That single response for every failure mode is
    deliberate: distinguishing "no such token" from "not yours" would turn this
    endpoint into an oracle for probing other clients' tokens.
    """
    inactive = {"active": False}
    if not raw_token:
        return inactive

    digest = hash_token(raw_token)
    now = _now()

    async def _subject(user_id: int) -> str:
        """The ``sub`` this client would see in an ID token for ``user_id``.

        Introspection must agree with the ID token, or a resource server that
        correlates the two sees two different people.
        """
        from txwtf.core.oidc_subject import user_subject

        user = (await session.exec(select(User).where(User.id == user_id))).first()
        if user is None:
            return str(user_id)
        client = await get_oidc_client(session, client_id)
        return await user_subject(session, user, client)

    async def _user_is_active(user_id: int) -> bool:
        """A token belonging to a disabled or deleted user is not active.

        Every other path already refuses these (the token endpoint and
        /oauth/userinfo both check ``enabled``), so reporting ``active: true``
        here would tell a resource server to honour a credential this provider
        would itself reject.
        """
        row = (await session.exec(select(User).where(User.id == user_id))).first()
        return row is not None and row.enabled

    order = ["access_token", "refresh_token"]
    if token_type_hint == "refresh_token":
        order = ["refresh_token", "access_token"]

    for kind in order:
        if kind == "access_token":
            record = (
                await session.exec(
                    select(OIDCToken).where(OIDCToken.token_hash == digest)
                )
            ).first()
            if record is None:
                continue
            if (
                record.client_id != client_id
                or record.revoked
                or _as_aware(record.expires_time) < now
                or not await _user_is_active(record.user_id)
            ):
                return inactive
            return {
                "active": True,
                "token_type": "Bearer",
                "scope": record.scope,
                "client_id": record.client_id,
                "sub": await _subject(record.user_id),
                "exp": int(_as_aware(record.expires_time).timestamp()),
            }

        record = (
            await session.exec(
                select(OIDCRefreshToken).where(OIDCRefreshToken.token_hash == digest)
            )
        ).first()
        if record is None:
            continue
        if (
            record.client_id != client_id
            or record.revoked
            or record.used
            or _as_aware(record.expires_time) < now
            or not await _user_is_active(record.user_id)
        ):
            return inactive
        return {
            "active": True,
            "token_type": "refresh_token",
            "scope": record.scope,
            "client_id": record.client_id,
            "sub": await _subject(record.user_id),
            "exp": int(_as_aware(record.expires_time).timestamp()),
        }

    return inactive


async def revoke_all_for_user_client(
    session: AsyncSession, user_id: int, client_id: str, do_commit: bool = True
) -> int:
    """Revoke every live token a client holds for a user. Returns the count.

    Used by RP-initiated logout and by consent withdrawal, where the point is
    that the application stops having access — leaving live tokens behind would
    make either action cosmetic.
    """
    access = await session.exec(
        update(OIDCToken)
        .where(
            OIDCToken.user_id == user_id,
            OIDCToken.client_id == client_id,
            OIDCToken.revoked == False,  # noqa: E712
        )
        .values(revoked=True)
    )
    refresh = await session.exec(
        update(OIDCRefreshToken)
        .where(
            OIDCRefreshToken.user_id == user_id,
            OIDCRefreshToken.client_id == client_id,
            OIDCRefreshToken.revoked == False,  # noqa: E712
        )
        .values(revoked=True)
    )
    await deactivate_oidc_sessions(session, client_id, user_id=user_id)
    if do_commit:
        await session.commit()
    return (access.rowcount or 0) + (refresh.rowcount or 0)


# ---------------------------------------------------------------------------
# Claims (scope-gated) & ID token
# ---------------------------------------------------------------------------


async def _user_group_names(session: AsyncSession, user_id: int) -> List[str]:
    """Return the names of the groups the user belongs to (authorization signal)."""
    rows = (
        await session.exec(
            select(Group.name)
            .join(GroupAssociation, GroupAssociation.group_id == Group.id)
            .where(GroupAssociation.user_id == user_id)
            .order_by(Group.name.asc())
        )
    ).all()
    return [r for r in rows]


def _split_name(name: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Best-effort split of a single display name into ``(given, family)``.

    tx.wtf stores one display name, but relying parties that surface a
    first/last name read the OIDC ``given_name``/``family_name`` claims. The
    first whitespace-delimited token is taken as the given name and the
    remainder as the family name. Returns ``(None, None)`` for an empty name and
    ``(given, None)`` for a single-token name.
    """
    if not name or not name.strip():
        return None, None
    parts = name.strip().split(None, 1)
    return parts[0], (parts[1] if len(parts) > 1 else None)


# A private (vendor) claim: no OIDC standard claim covers a free-text bio.
# Prefixed to keep it out of the way of any future standard claim of the same
# shape, per RFC 7519's guidance on collision-resistant private claim names.
DESCRIPTION_CLAIM = "txwtf_description"

# User.description allows up to 10240 chars (core/model.py). An ID token can
# end up in a header (Authorization-adjacent flows) or a query string
# (id_token_hint on RP-initiated logout); a full bio in either blows past
# ordinary size limits for both. Truncate hard so the claim is a preview --
# an RP that wants the full text should read the tx.wtf profile directly
# rather than round-trip it through every token.
DESCRIPTION_CLAIM_MAX_CHARS = 500


def _truncate_claim_text(
    text: str, max_chars: int = DESCRIPTION_CLAIM_MAX_CHARS
) -> str:
    """Truncate ``text`` to ``max_chars``, appending an ellipsis if cut.

    Assumes ``text`` is already non-empty and stripped -- callers check that
    before deciding whether to include the claim at all.
    """
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 1].rstrip() + "…"


def _absolutize_url(url: str, issuer: str) -> str:
    """Return ``url`` as an absolute URL rooted at ``issuer``.

    Under the default filesystem storage backend the avatar resolves to a
    root-relative path (``/uploads/...``); a relying party on another origin
    cannot fetch that. An already-absolute URL — an S3/CDN ``public_url``, a
    protocol-relative ``//host/...``, or anything carrying a scheme — is
    returned unchanged.
    """
    if not url:
        return url
    if "://" in url or url.startswith("//"):
        return url
    base = issuer.rstrip("/")
    return f"{base}{url}" if url.startswith("/") else f"{base}/{url}"


async def build_userinfo(
    session: AsyncSession,
    user: User,
    scope: str,
    client: Optional[OIDCClient] = None,
) -> Dict[str, Any]:
    """Build the scope-gated UserInfo claim set.

    ``sub`` is always present, in whatever format this deployment (or this
    client's override) is configured for — see txwtf.core.oidc_subject. ``email``
    scope adds ``email``/``email_verified``; ``profile`` scope adds
    ``name``/``preferred_username`` (plus ``given_name``/``family_name``, an
    absolute ``picture``, ``zoneinfo`` when available, and a truncated
    ``txwtf_description`` bio when set); ``groups`` scope adds ``groups`` — the
    list of the user's group names, which is the authorization signal an RP
    consumes.

    For a brokered identity (a shadow account whose credentials live on a peer)
    ``preferred_username`` is already the namespaced ``bob@peer`` form, and two
    extra claims mark the provenance so a relying party can tell a local person
    from a federated one without parsing ``sub``.
    """
    from txwtf.core.oidc_subject import user_subject

    scopes = set(parse_scope(scope))
    claims: Dict[str, Any] = {"sub": await user_subject(session, user, client)}
    if user.home_domain:
        claims["federated"] = True
        claims["home_domain"] = user.home_domain

    if "email" in scopes:
        claims["email"] = user.email
        claims["email_verified"] = bool(user.email_verified)

    if "profile" in scopes:
        claims["name"] = user.name
        claims["preferred_username"] = user.username
        given, family = _split_name(user.name)
        if given:
            claims["given_name"] = given
        if family:
            claims["family_name"] = family
        # Resolve the avatar the way the rest of the app does, so an uploaded
        # avatar (avatar_file_id -> UserFile) and the configured default avatars
        # are honored -- not only the legacy avatar_url column, which is empty
        # for anyone who uploaded their picture. Local import mirrors
        # txwtf.core.social's pattern for dodging the core <-> oidc_flow import
        # cycle.
        from txwtf.core import resolve_user_avatar_url

        picture = await resolve_user_avatar_url(session, user)
        if picture:
            issuer = await oidc_issuer(session)
            claims["picture"] = _absolutize_url(picture, issuer)
        if getattr(user, "timezone", None):
            claims["zoneinfo"] = user.timezone
        description = (getattr(user, "description", None) or "").strip()
        if description:
            claims[DESCRIPTION_CLAIM] = _truncate_claim_text(description)

    if "groups" in scopes:
        claims["groups"] = await _user_group_names(session, user.id)

    return claims


def at_hash(access_token: str) -> str:
    """OIDC Core 3.1.3.6 ``at_hash``: base64url of the left-most half of the
    SHA-256 of the access token.

    Lets a relying party verify that the access token it received belongs with
    this ID token, which is what stops an attacker swapping in a different
    (e.g. their own) access token.
    """
    digest = hashlib.sha256(access_token.encode("ascii")).digest()
    return _b64url_nopad(digest[: len(digest) // 2])


async def build_id_token_claims(
    session: AsyncSession,
    user: User,
    client_id: str,
    nonce: Optional[str],
    scope: str,
    auth_time: datetime,
    ttl_seconds: int = ID_TOKEN_TTL_SECONDS,
    access_token: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the ID token claim set (identity claims + OIDC required claims)."""
    issuer = await oidc_issuer(session)
    now = _now()
    now_ts = int(now.timestamp())

    client = await get_oidc_client(session, client_id)
    claims: Dict[str, Any] = await build_userinfo(session, user, scope, client)
    claims.update(
        {
            "iss": issuer,
            "aud": client_id,
            "iat": now_ts,
            "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),
            "auth_time": int(_as_aware(auth_time).timestamp()),
        }
    )
    if nonce:
        claims["nonce"] = nonce
    if access_token:
        claims["at_hash"] = at_hash(access_token)
    return claims


async def sign_id_token(session: AsyncSession, claims: Dict[str, Any]) -> str:
    """Sign the ID token (RS256) with the ACTIVE signing key.

    The ``kid`` comes from the same row as the key material. Resolving them
    through two independent lookups could advertise one key's kid on a token
    signed by another — a token no relying party can verify.
    """
    record = await get_active_signing_key(session)
    private_key = load_signing_key(record)
    return jwt.encode(
        claims, private_key, algorithm=SIGNING_ALG, headers={"kid": record.kid}
    )


# ---------------------------------------------------------------------------
# Back-Channel Logout (OpenID Connect Back-Channel Logout 1.0)
# ---------------------------------------------------------------------------

BACKCHANNEL_LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"

# A logout token is consumed immediately by the RP; a long life would only
# widen the replay window.
LOGOUT_TOKEN_TTL_SECONDS = 120

# Bounds on delivery. A relying party that hangs must not hold the provider's
# worker, and back-channel notification is best-effort by design.
BACKCHANNEL_TIMEOUT_SECONDS = 5.0

# How many relying parties are contacted at once. Delivery is best-effort and
# runs off the request path, so there is no reason to open every socket at
# once.
BACKCHANNEL_MAX_CONCURRENCY = 5


async def create_logout_token(
    session: AsyncSession, client_id: str, user_id: int
) -> str:
    """Mint a signed logout token for ``client_id`` about ``user_id``.

    Per the spec the token carries ``sub`` and/or ``sid``, an ``events`` claim
    naming the back-channel logout event, and a ``jti`` so the RP can reject a
    replay. It MUST NOT carry a ``nonce`` -- that is what distinguishes it
    from an ID token, and an RP that accepted one as an ID token would treat a
    logout as a login.
    """
    from txwtf.core.oidc_subject import user_subject

    issuer = await oidc_issuer(session)
    now = _now()
    # The RP matches this token against the session it opened, so `sub` has to
    # be the same identifier the ID token carried -- including this client's
    # subject-format override.
    user = (await session.exec(select(User).where(User.id == user_id))).first()
    client = await get_oidc_client(session, client_id)
    sub = await user_subject(session, user, client) if user else str(user_id)
    claims: Dict[str, Any] = {
        "iss": issuer,
        "aud": client_id,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(seconds=LOGOUT_TOKEN_TTL_SECONDS)).timestamp()),
        "jti": secrets.token_urlsafe(16),
        "sub": sub,
        "events": {BACKCHANNEL_LOGOUT_EVENT: {}},
    }
    return await sign_id_token(session, claims)


async def clients_to_notify_on_logout(
    session: AsyncSession, user_id: int, exclude_client_id: Optional[str] = None
) -> List[OIDCClient]:
    """Clients with a back-channel endpoint and a live grant for ``user_id``.

    Only clients the user actually has an active token with are notified.
    Telling every registered relying party that some user logged out would
    leak which accounts exist to applications they never used.
    """
    live = (
        await session.exec(
            select(OIDCToken.client_id)
            .where(
                OIDCToken.user_id == user_id,
                OIDCToken.revoked == False,  # noqa: E712
            )
            .distinct()
        )
    ).all()
    client_ids = {c for c in live if c and c != exclude_client_id}
    if not client_ids:
        return []

    clients = (
        await session.exec(
            select(OIDCClient).where(OIDCClient.client_id.in_(client_ids))
        )
    ).all()
    return [c for c in clients if (c.backchannel_logout_uri or "").strip()]


async def _deliver_logout_token(client: OIDCClient, logout_token: str) -> bool:
    """POST one logout token. Returns whether the RP accepted it.

    Never raises: a relying party that is down, slow, or misconfigured must
    not turn the user's logout into an error.
    """
    import httpx

    # Re-checked at delivery, not just at registration: the URI was validated
    # when it was stored, but DNS can be repointed at anything afterwards, and
    # this is the moment the request actually leaves the box.
    problem = validate_backchannel_logout_uri(
        client.backchannel_logout_uri or "", resolve=True
    )
    if problem:
        logger.warning(
            "Refusing back-channel logout delivery for client %s: %s",
            client.client_id,
            problem,
        )
        return False

    try:
        async with httpx.AsyncClient(
            timeout=BACKCHANNEL_TIMEOUT_SECONDS,
            # A redirect here would mean re-POSTing the token to somewhere
            # the client did not register.
            follow_redirects=False,
        ) as http:
            # Streamed, and the body is never read. Only the status matters,
            # and a non-streaming post() would buffer whatever the relying
            # party chose to send -- unbounded, into the worker's memory.
            async with http.stream(
                "POST",
                client.backchannel_logout_uri,
                data={"logout_token": logout_token},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            ) as resp:
                status_code = resp.status_code
    except Exception as exc:
        logger.warning(
            "Back-channel logout delivery failed for client %s: %s",
            client.client_id,
            exc,
        )
        return False

    if 200 <= status_code < 300:
        return True
    logger.warning(
        "Back-channel logout refused by client %s: HTTP %s",
        client.client_id,
        status_code,
    )
    return False


async def propagate_backchannel_logout(
    engine, user_id: int, exclude_client_id: Optional[str] = None
) -> int:
    """Notify every eligible relying party that ``user_id`` has logged out.

    Returns the number that accepted. Deliveries run concurrently and the
    whole batch is bounded, because this runs after the user's logout response
    and a slow RP must not keep a worker alive indefinitely.
    """
    from txwtf.core.db import get_session, SYSTEM_USER_ID

    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        clients = await clients_to_notify_on_logout(
            session, user_id, exclude_client_id=exclude_client_id
        )
        if not clients:
            return 0
        tokens = [
            (client, await create_logout_token(session, client.client_id, user_id))
            for client in clients
        ]

    delivered = 0
    # Bounded fan-out. Without this, one logout opens a connection per
    # notified client simultaneously, and every concurrent logout multiplies
    # that -- unbounded outbound sockets from a background task.
    limiter = anyio.CapacityLimiter(BACKCHANNEL_MAX_CONCURRENCY)

    async def _one(client: OIDCClient, token: str) -> None:
        nonlocal delivered
        async with limiter:
            if await _deliver_logout_token(client, token):
                delivered += 1

    try:
        with anyio.fail_after(BACKCHANNEL_TIMEOUT_SECONDS * 2):
            async with anyio.create_task_group() as tg:
                for client, token in tokens:
                    tg.start_soon(_one, client, token)
    except TimeoutError:
        logger.warning(
            "Back-channel logout propagation timed out for user_id=%s "
            "(%d of %d delivered)",
            user_id,
            delivered,
            len(tokens),
        )

    if delivered:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as audit_session:
            await _audit(
                audit_session,
                SystemLogEventCode.OIDCSessionEnded,
                f"back-channel logout delivered to {delivered} of "
                f"{len(tokens)} relying part"
                f"{'y' if len(tokens) == 1 else 'ies'}",
                user_id=user_id,
            )
            await audit_session.commit()
    return delivered


async def verify_id_token(
    session: AsyncSession, token: str, verify_exp: bool = True
) -> Dict[str, Any]:
    """Verify an ID token this provider issued and return its claims.

    Tries every currently-published key, so a token signed just before a
    rotation still verifies. ``verify_exp=False`` is for RP-initiated logout,
    where an expired ``id_token_hint`` is the normal case — the signature and
    issuer are still checked, so a caller cannot forge a hint naming someone
    else's client.
    """
    from txwtf.core.oidc import get_publishable_keys, load_signing_key

    issuer = await oidc_issuer(session)
    last_error: Optional[Exception] = None
    for record in await get_publishable_keys(session):
        try:
            return jwt.decode(
                token,
                load_signing_key(record).public_key(),
                algorithms=[SIGNING_ALG],
                issuer=issuer,
                options={"verify_exp": verify_exp, "verify_aud": False},
            )
        except Exception as exc:  # try the next published key
            last_error = exc
    raise OIDCFlowError(
        "invalid_grant",
        f"ID token verification failed: {last_error}",
    )


async def issue_id_token(
    session: AsyncSession,
    user: User,
    client_id: str,
    nonce: Optional[str],
    scope: str,
    auth_time: datetime,
    access_token: Optional[str] = None,
) -> str:
    """Convenience: build the ID token claims and return a signed JWT.

    Pass ``access_token`` so the ``at_hash`` claim binds the two together.
    """
    claims = await build_id_token_claims(
        session, user, client_id, nonce, scope, auth_time, access_token=access_token
    )
    return await sign_id_token(session, claims)
