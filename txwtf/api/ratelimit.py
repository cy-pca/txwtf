"""HTTP wiring for the general rate limiter.

Maps routes onto the policies in :mod:`txwtf.core.ratelimit` and enforces them
in one ASGI middleware, rather than decorating ~559 individual route handlers.
A single table is far easier to audit ("which endpoints are unprotected?") and
cannot be forgotten when someone adds a route: anything unmatched still gets a
default tier by HTTP method.

Keying
------

Requests are charged to the client address resolved by
:func:`txwtf.core.ratelimit.client_identity` (trusted-proxy aware — see the
note there on why the left-most ``X-Forwarded-For`` entry is never used),
grouped by :func:`txwtf.core.ratelimit.client_bucket`: an IPv4 address is its
own bucket, and an IPv6 address shares its /64's.

Auth endpoints are *additionally* charged to the submitted identifier
(username/email). A botnet with thousands of addresses defeats a purely
per-IP limit, but every one of those requests still targets one account, so
the per-identifier budget is what actually stops credential stuffing.
"""

import json
import logging
import os
import re
from typing import List, Optional, Pattern, Tuple

from starlette.responses import JSONResponse

from txwtf.core import ratelimit as rl

logger = logging.getLogger(__name__)


# Paths that must never be throttled: container/orchestrator probes.
_EXEMPT: Tuple[Pattern, ...] = tuple(
    re.compile(p)
    for p in (
        r"^/health$",
        r"^/healthz$",
        r"^/readyz$",
        r"^/favicon\.ico$",
    )
)


def _asset_prefixes() -> Tuple[str, ...]:
    """URL prefixes that serve static files or user media.

    ``TXWTF_STORAGE_URL`` is where uploaded media is mounted (default
    ``/uploads``); it is configurable, so it is read here rather than
    hard-coded. Getting this wrong is not a security hole but an outage: a
    feed page issues one request per post image and per avatar, so charging
    them to the ``read`` budget makes ordinary browsing 429 its own images.
    """
    storage_url = os.environ.get("TXWTF_STORAGE_URL", "/uploads").strip() or "/uploads"
    if not storage_url.startswith("/"):
        storage_url = "/" + storage_url
    return ("/static/", "/assets/", storage_url.rstrip("/") + "/")


def _rule(pattern: str, tier: str, methods: Optional[Tuple[str, ...]] = None):
    return (re.compile(pattern), tier, methods)


# Ordered most-specific-first; the first match wins. Every pattern here is
# asserted against the real route table in tests/test_ratelimit.py — a rule
# that matches no live route is a silently-unprotected endpoint, not a no-op.
_RULES: List[Tuple[Pattern, str, Optional[Tuple[str, ...]]]] = [
    # ---- image/blob GETs: same reasoning as the asset prefixes ----------
    # A feed renders one request per custom emoji and per attachment, so these
    # must not share the ordinary read burst or a busy page 429s its own
    # images. Listed before the broader rules below that would otherwise
    # capture them.
    _rule(r"^/social/emojis/[^/]+/image$", "asset", ("GET",)),
    _rule(r"^/social/files/[^/]+$", "asset", ("GET",)),
    _rule(r"^/site/(logo(/small)?|login-hero)/file$", "asset", ("GET",)),
    _rule(r"^/media/encrypted/[^/]+$", "asset", ("GET",)),
    _rule(r"^/media/encrypted/federated/[^/]+/blob$", "asset", ("GET",)),
    _rule(r"^/federation/media/blob/", "asset", ("GET",)),
    # ---- credential surfaces (each attempt costs a scrypt hash) ----------
    _rule(r"^/user/login$", "auth_strict", ("POST",)),
    # Second step of an email-2FA login: a 6-digit code with 5 guesses per
    # challenge, so guessing gets the same cap as the password step.
    _rule(r"^/user/login/2fa$", "auth_strict", ("POST",)),
    _rule(r"^/oauth/authorize/login$", "auth_strict", ("POST",)),
    _rule(r"^/oauth/authorize/2fa$", "auth_strict", ("POST",)),
    _rule(r"^/user/password/reset/confirm$", "auth_strict", ("POST",)),
    _rule(r"^/oauth/token$", "auth_strict", ("POST",)),
    # Exchanging an OIDC access token for an API session is a login.
    _rule(r"^/user/login/oidc$", "auth_strict", ("POST",)),
    # Guest sign-in (CALLS_AND_GUESTS.md, C1a): each challenge is a sign-in
    # attempt, each login checks a signature and may make a row (which
    # guest_create limits as well), and a merge spends a guest's session.
    # /guest/login/hub is not here: it takes no credential, its caller is a
    # hub's own signed-in service account, and a hub signs in all of its NMDC
    # clients from one address, so it stays on the ordinary write tier.
    _rule(r"^/guest/challenge$", "auth_strict", ("POST",)),
    _rule(r"^/guest/login$", "auth_strict", ("POST",)),
    _rule(r"^/guest/merge$", "auth_strict", ("POST",)),
    # Starting a device sign-in authenticates the client (a hash for a
    # confidential or unknown one) and adds a live user code to the space an
    # attacker guesses in; checking a typed user code IS the guess. The budget
    # on the second is what makes an 8-character code safe (RFC 8628 §5.1).
    _rule(r"^/oauth/device_authorization$", "auth_strict", ("POST",)),
    _rule(r"^/oauth/device$", "auth_strict", ("POST",)),
    # Revocation and introspection both authenticate the client, which costs a
    # scrypt hash per call (or a decoy hash for an unknown client_id), so they
    # belong on the credential budget rather than the generic write tier.
    _rule(r"^/oauth/revoke$", "auth_strict", ("POST",)),
    _rule(r"^/oauth/introspect$", "auth_strict", ("POST",)),
    # Logout verifies an id_token_hint against every published signing key.
    _rule(r"^/oauth/logout$", "auth_strict", ("GET",)),
    # Low-entropy 6-digit code: guessing must be as tightly capped as the
    # password-reset confirm it mirrors.
    _rule(r"^/email/verify$", "auth_strict", ("POST",)),
    # ---- surfaces that send mail or create accounts ----------------------
    _rule(r"^/user/register$", "auth_email", ("POST",)),
    _rule(r"^/user/password/reset/request$", "auth_email", ("POST",)),
    _rule(r"^/email/verify/send$", "auth_email", ("POST",)),
    _rule(r"^/email/test/", "auth_email", ("POST",)),
    # ---- enumeration oracles --------------------------------------------
    _rule(r"^/invite/validate/", "auth_strict", ("GET",)),
    _rule(r"^/\.well-known/webfinger", "read", ("GET",)),
    # ---- signed server-to-server ----------------------------------------
    _rule(r"^/federation/", "federation_s2s"),
    # ---- public traffic figures (no login; served from a cache) ---------
    _rule(r"^/stats/public$", "public_stats", ("GET",)),
    # ---- call-signing public keys (no login; a relay's timer and clients
    # checking one another's call tokens read them) -----------------------
    _rule(r"^/calls/keys$", "read", ("GET",)),
    # ---- interactive search (debounced typeahead needs burst headroom) ---
    _rule(r"^/search", "search", ("GET",)),
    # ---- outbound fetches / media processing / external APIs -------------
    _rule(r"^/social/links/preview", "expensive"),
    _rule(r"^/social/links$", "expensive", ("POST",)),
    _rule(r"^/social/posts$", "expensive", ("POST",)),
    _rule(r"^/social/files", "expensive", ("POST", "PATCH", "PUT")),
    _rule(r"^/media/encrypted", "expensive", ("POST", "PATCH", "PUT")),
    _rule(r"^/social/emojis/import/", "expensive", ("POST",)),
    # Mail WRITES hit SMTP/Mail-in-a-Box; mail reads are ordinary browsing and
    # would otherwise cap a user at ~30 opened messages a minute.
    _rule(r"^/mail/", "expensive", ("POST", "PUT", "PATCH", "DELETE")),
    _rule(r"^/mail/", "read", ("GET",)),
    # Key *uploads* are the costly side; bundle fetches happen once per group
    # member in a loop, so they must not be on a 60/min hard stop.
    _rule(r"^/e2ee/keys/", "read", ("GET",)),
    _rule(r"^/webhooks/", "expensive", ("POST",)),
    _rule(r"^/billing/", "expensive", ("POST",)),
]

# Endpoints whose form/JSON body carries the account being targeted. The
# submitted identifier gets its own budget so an IP-rotating botnet still
# cannot grind a single account.
_IDENTIFIER_ROUTES: Tuple[Pattern, ...] = tuple(
    re.compile(p)
    for p in (
        r"^/user/login$",
        r"^/user/login/2fa$",
        r"^/oauth/authorize/login$",
        r"^/oauth/authorize/2fa$",
        r"^/user/password/reset/request$",
        r"^/user/password/reset/confirm$",
    )
)

# ``challenge`` is the handle of an email-2FA login: it is bound to exactly
# one user and one password-verified attempt, so charging it is charging that
# account's login without the middleware having to resolve it in the DB.
_IDENTIFIER_FIELDS = ("username", "email", "identifier", "challenge")

# Bodies larger than this are not parsed for an identifier. Parsing megabytes
# per request would make the limiter its own DoS.
_MAX_IDENTIFIER_BODY = 64 * 1024

# Charged instead when an auth request's body cannot be parsed for an
# identifier — oversized, unknown content type, malformed. Without this, any of
# those is a free lane around the per-account budget: pad the JSON with 64 KiB
# of insignificant whitespace, or send the exact same body as
# ``application/JSON``, and the per-account defence silently switches off.
_UNPARSED_IDENTIFIER = "__unparsed__"


def resolve_tier(method: str, path: str) -> Optional[str]:
    """Return the policy name for a request, or None when exempt."""
    for pattern in _EXEMPT:
        if pattern.search(path):
            return None
    for prefix in _asset_prefixes():
        if path.startswith(prefix):
            return "asset"
    for pattern, tier, methods in _RULES:
        if pattern.search(path) and (methods is None or method in methods):
            return tier
    # Unmatched: a safe default by method, so a newly added route is protected
    # without anyone having to remember this file.
    return "read" if method in ("GET", "HEAD", "OPTIONS") else "write"


# A device-code poll arrives at the token endpoint, which is otherwise on
# ``auth_strict``. Only the grant type in the body tells them apart.
_DEVICE_POLL_PATH = "/oauth/token"
_DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"


def _is_device_poll(body: bytes, content_type: str) -> bool:
    """Whether a token request's form body is a device-code poll."""
    if content_type != "application/x-www-form-urlencoded" or not body:
        return False
    if len(body) > _MAX_IDENTIFIER_BODY:
        return False
    from urllib.parse import parse_qs

    try:
        grant = parse_qs(body.decode("utf-8", "replace")).get("grant_type")
    except Exception:
        return False
    # Every grant_type in the body must be the device one: the handler reads
    # the first, so a second one must not be able to pick the tier.
    return bool(grant) and all(g == _DEVICE_GRANT_TYPE for g in grant)


def _wants_identifier(path: str) -> bool:
    return any(p.search(path) for p in _IDENTIFIER_ROUTES)


def _normalize_content_type(raw: Optional[str]) -> str:
    """Media type only, lower-cased.

    Media types are case-insensitive and Starlette parses them that way, so
    comparing the raw header byte-for-byte means ``application/JSON`` reaches
    the handler while the limiter fails to understand it.
    """
    return (raw or "").split(";")[0].strip().lower()


def _identifiers_from_body(body: bytes, content_type: str) -> List[str]:
    """Every account identifier an auth request appears to target.

    Returns a LIST, not the first match. Route handlers bind different field
    names (the password-reset models take ``email`` only and ignore extras),
    so picking the first field from a fixed precedence list lets an attacker
    add a junk ``username`` to shadow the real ``email``: the limiter charges a
    fresh random bucket while the handler acts on the victim. Charging every
    identifier-looking value means an injected field can only ADD a bucket,
    never replace one.

    An empty list means "could not parse" — callers must treat that as
    abusive rather than as "no limit applies".
    """
    if not body:
        return []
    if len(body) > _MAX_IDENTIFIER_BODY:
        return []

    found: List[str] = []

    def _add(value) -> None:
        if isinstance(value, str) and value.strip():
            cleaned = value.strip().lower()[:128]
            if cleaned not in found:
                found.append(cleaned)

    try:
        if content_type == "application/json" or content_type.endswith("+json"):
            data = json.loads(body)
            if not isinstance(data, dict):
                return []
            for field in _IDENTIFIER_FIELDS:
                _add(data.get(field))
        elif content_type == "application/x-www-form-urlencoded":
            from urllib.parse import parse_qs

            data = parse_qs(body.decode("utf-8", "replace"))
            for field in _IDENTIFIER_FIELDS:
                values = data.get(field)
                if values:
                    _add(values[0])
        elif content_type.startswith("multipart/form-data"):
            # Cheap scan rather than a full multipart parse: enough to find the
            # identifier so multipart is not a bypass lane.
            text = body[:_MAX_IDENTIFIER_BODY].decode("utf-8", "replace")
            for field in _IDENTIFIER_FIELDS:
                match = re.search(
                    r'name="%s"\r?\n\r?\n([^\r\n]{1,128})' % re.escape(field), text
                )
                if match:
                    _add(match.group(1))
    except Exception:
        return []
    return found


def _log_refusal(scope, method: str, path: str, identity: str, headers) -> None:
    """Put a refused request in the request log (TA1).

    The rate limiter answers before the request-logging middleware runs, so
    without this a flood and its 429s never show up. Recording is a list
    append on the batched writer (txwtf.core.request_log), and the writer's
    queue is bounded, so logging a flood can't become its own cost.
    """
    try:
        from txwtf.core.geo import country_code
        from txwtf.core.request_log import (
            client_region,
            connection_tls,
            record_request,
        )

        addr = None if identity == "unknown" else identity
        try:
            country = country_code(addr) if addr else None
        except Exception:
            country = None
        user_agent = headers.get("user-agent")
        referrer = headers.get("referer")
        record_request(
            endpoint=(path or "")[:256] or None,
            method=method,
            status_code=429,
            response_time_ms=0.0,
            _refusal="rate_limit",
            _region=client_region(addr) if country else None,
            _tls=connection_tls(scope),
            remote_addr=addr[:256] if addr else None,
            geo_country_code=country,
            user_agent=user_agent[:512] if user_agent else None,
            referrer=referrer[:512] if referrer else None,
        )
    except Exception as e:  # pragma: no cover - logging must not fail the 429
        logger.debug("Could not log a refused request: %s", e)


class RateLimitMiddleware:
    """Enforce the per-tier request budgets.

    Written as raw ASGI middleware, like the other middleware in this package,
    rather than ``BaseHTTPMiddleware``. That is deliberate: identifying which
    account an auth request targets means reading the request body, and reading
    it through ``BaseHTTPMiddleware`` consumes the receive stream so the route
    handler downstream would see an empty body. Here the body is buffered and
    replayed explicitly, so the handler still gets it.

    On rejection this returns ``429`` with ``Retry-After`` so well-behaved
    clients back off; ``X-RateLimit-*`` headers ride along on success too.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not rl.rate_limiting_enabled():
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        path = scope.get("path", "")
        tier = resolve_tier(method, path)
        if tier is None:
            await self.app(scope, receive, send)
            return

        headers = {}
        for raw_key, raw_value in scope.get("headers", []):
            key = raw_key.decode("latin-1").lower()
            value = raw_value.decode("latin-1")
            # Repeated headers: keep the first, matching how a single-valued
            # lookup behaves elsewhere, so a duplicate cannot mask the first.
            headers.setdefault(key, value)

        client = scope.get("client")
        peer = client[0] if client else None
        identity = rl.client_identity(peer, headers.get("x-forwarded-for"))

        # Deployment-configured bypass, empty unless opted into. Checked
        # before any budget is consulted or charged so an exempt caller leaves
        # no trace in the buckets either.
        if rl.is_exempt(identity):
            await self.app(scope, receive, send)
            return

        # Only a form-encoded body can be a device poll (RFC 6749 §4.1.3 /
        # RFC 8628 §3.4), so nothing else is read here: the body stays
        # unbuffered and the request keeps auth_strict.
        if (
            method == "POST"
            and path == _DEVICE_POLL_PATH
            and _normalize_content_type(headers.get("content-type"))
            == "application/x-www-form-urlencoded"
        ):
            body, receive = await _buffer_body(receive)
            if _is_device_poll(body, "application/x-www-form-urlencoded"):
                tier = "oauth_device_poll"

        policy = rl.get_policy(tier)

        # An IPv6 client is charged by its /64 (rl.client_bucket).
        decision = await rl.check_rate_limit(f"ip:{rl.client_bucket(identity)}", policy)

        # Per-account budgets are enforced here but CHARGED only after the
        # handler, and only on failure — see _charge_identifiers below.
        identifiers: List[str] = []
        id_policy = rl.get_policy("auth_identifier")
        if decision.allowed and _wants_identifier(path):
            body, receive = await _buffer_body(receive)
            identifiers = _identifiers_from_body(
                body, _normalize_content_type(headers.get("content-type"))
            )
            if not identifiers and body:
                # Unparseable body on an auth route. Do NOT treat this as "no
                # account targeted" — that is exactly the bypass (pad the JSON,
                # or vary the content type). Charge a shared penalty bucket so
                # the lane is not free.
                identifiers = [_UNPARSED_IDENTIFIER]
            for identifier in identifiers:
                if await rl.over_limit(f"id:{identifier}", id_policy):
                    decision = rl.RateDecision(
                        False,
                        id_policy.limit,
                        0,
                        id_policy.window_seconds,
                        id_policy.name,
                    )
                    break

        if not decision.allowed:
            logger.warning(
                "Rate limit exceeded: %s %s (policy=%s, client=%s)",
                method,
                path,
                decision.policy,
                identity,
            )
            response = JSONResponse(
                status_code=429,
                content={
                    "detail": (
                        "Too many requests. Please slow down and try again "
                        "in a moment."
                    ),
                    "retry_after": decision.retry_after,
                },
                headers=decision.headers,
            )
            await response(scope, receive, send)
            _log_refusal(scope, method, path, identity, headers)
            return

        extra = [
            (k.encode("latin-1"), v.encode("latin-1"))
            for k, v in decision.headers.items()
        ]
        status_seen = {"code": 0}

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                status_seen["code"] = message.get("status", 0)
                message = dict(message)
                existing = {k.lower() for k, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [
                    (k, v) for k, v in extra if k.lower() not in existing
                ]
            await send(message)

        try:
            await self.app(scope, receive, send_with_headers)
        finally:
            if identifiers and _is_auth_failure(status_seen["code"]):
                await _charge_identifiers(identifiers, id_policy)


# Statuses that mean "this credential attempt did not succeed". Charging only
# these is what keeps the per-account budget from becoming an account-lockout
# weapon: a legitimate owner's correct password costs them nothing, so an
# attacker cannot spend a victim's budget on the victim's behalf.
_AUTH_FAILURE_STATUSES = frozenset({400, 401, 403, 404, 409, 422, 429, 500})


def _is_auth_failure(status: int) -> bool:
    return status in _AUTH_FAILURE_STATUSES or status >= 500


async def _charge_identifiers(identifiers: List[str], policy) -> None:
    """Record a failed credential attempt against each targeted account."""
    for identifier in identifiers:
        await rl.check_rate_limit(f"id:{identifier}", policy)


# ---------------------------------------------------------------------------
# WebSocket admission
# ---------------------------------------------------------------------------

# Application-defined close code for "you are being throttled", matching the
# 4xxx convention this codebase already uses (4003 = no valid channels).
WS_CLOSE_RATE_LIMITED = 4029


def websocket_identity(websocket) -> str:
    """Resolve the client address for a WebSocket, same rules as HTTP."""
    client = getattr(websocket, "client", None)
    peer = client.host if client else None
    forwarded = None
    try:
        forwarded = websocket.headers.get("x-forwarded-for")
    except Exception:
        pass
    return rl.client_identity(peer, forwarded)


class WebSocketGuard:
    """Admission control and message throttling for one WebSocket connection.

    WebSockets bypass :class:`RateLimitMiddleware` entirely — it only handles
    the ``http`` scope — so without this a client can hold unlimited
    connections open, each spawning an asyncio task per subscribed channel,
    and flood messages on them forever.

    Three separate limits, because they bound different things:

    - **Handshake rate** — connecting is not free even when the connection is
      immediately dropped: it costs a JWT decode, a DB session, and a
      permission lookup.
    - **Concurrent connections** — the resource actually being exhausted.
      Counted per client address, and additionally per authenticated user so
      one account cannot sidestep the address cap by moving around.
    - **Message rate** — an established connection is otherwise an unbounded
      loop, and ``subscribe`` creates a task per channel.

    Admission is two-phase so the handshake budget is spent BEFORE the
    expensive part: ``check_handshake`` runs first and rejects without ever
    decoding a JWT or touching the database, then ``admit`` takes the
    concurrency slots once the user is known.

    Usage::

        guard = WebSocketGuard(websocket)
        if not await guard.check_handshake():
            return          # guard has already closed the socket
        user_id = await authenticate(...)
        if not await guard.admit(user_id):
            return
        try:
            ...
        finally:
            guard.release()
    """

    def __init__(self, websocket):
        self.websocket = websocket
        self.user_id: Optional[int] = None
        self.identity = websocket_identity(websocket)
        #: What address-keyed budgets are charged to: IPv6 by its /64.
        self.bucket = rl.client_bucket(self.identity)
        self._held: List[str] = []

    async def check_handshake(self) -> bool:
        """Charge the connection attempt. Closes the socket on rejection."""
        if not rl.rate_limiting_enabled():
            return True
        decision = await rl.check_rate_limit(
            f"ws:{self.bucket}", rl.get_policy("ws_connect")
        )
        if not decision.allowed:
            await self._reject("Connection rate exceeded")
            return False
        return True

    async def admit(self, user_id: Optional[int] = None) -> bool:
        """Take the concurrency slots. Closes the socket on rejection.

        An authenticated connection is bounded by its USER, not its address.
        Keying on the address alone collapses everyone behind one NAT — an
        office, a university, or carrier-grade NAT with thousands of mobile
        subscribers — into a single 10-connection budget, which is a denial of
        service against ordinary users rather than a defence. A logged-in user
        is a far better identity than an address, and creating accounts to
        multiply the budget is itself rate limited.

        Anonymous connections have no better identity available, so they keep
        the per-address cap.
        """
        if not rl.rate_limiting_enabled():
            return True
        self.user_id = user_id

        if user_id is not None:
            slots = [(f"wsconn:user:{user_id}", rl.WS_MAX_CONNECTIONS_PER_USER)]
        else:
            slots = [(f"wsconn:ip:{self.bucket}", rl.WS_MAX_CONNECTIONS_PER_CLIENT)]

        for key, limit in slots:
            if not rl.acquire_slot(key, limit):
                # Release anything already taken for this attempt so a
                # rejection never leaks a slot.
                self.release()
                await self._reject("Too many concurrent connections")
                return False
            self._held.append(key)
        return True

    async def check_message(self) -> bool:
        """Charge one inbound message; False means the socket was closed.

        Keyed on the user when authenticated for the same reason as
        :meth:`admit` — otherwise everyone behind one NAT shares a single
        message budget.
        """
        if not rl.rate_limiting_enabled():
            return True
        key = (
            f"wsmsg:user:{self.user_id}"
            if self.user_id is not None
            else f"wsmsg:ip:{self.bucket}"
        )
        decision = await rl.check_rate_limit(key, rl.get_policy("ws_message"))
        if not decision.allowed:
            await self._reject("Message rate exceeded")
            return False
        return True

    def release(self) -> None:
        """Give back every slot held. Safe to call more than once."""
        for key in self._held:
            rl.release_slot(key)
        self._held = []

    async def _reject(self, reason: str) -> None:
        logger.warning(
            "WebSocket throttled: %s (client=%s, user=%s)",
            reason,
            self.identity,
            self.user_id,
        )
        try:
            await self.websocket.close(code=WS_CLOSE_RATE_LIMITED, reason=reason)
        except Exception:
            # Already closing or gone; nothing to do.
            pass


async def _buffer_body(receive):
    """Drain the request body and return ``(body, replay_receive)``.

    The route handler still needs to read the body, so the drained messages are
    replayed from a fresh callable. Anything larger than the identifier cap is
    still drained (the stream must be consumed to be replayable) but not
    parsed.
    """
    chunks: List[bytes] = []
    more_body = True
    while more_body:
        message = await receive()
        if message["type"] != "http.request":
            # Client disconnect or similar: stop buffering and replay what we
            # have plus this message.
            chunks_body = b"".join(chunks)
            return chunks_body, _replay(chunks_body, trailing=message)
        chunks.append(message.get("body", b""))
        more_body = message.get("more_body", False)
    body = b"".join(chunks)
    return body, _replay(body)


def _replay(body: bytes, trailing: Optional[dict] = None):
    """Build a receive callable that yields ``body`` once, then blocks/echoes."""
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        if trailing is not None:
            return trailing
        return {"type": "http.disconnect"}

    return receive
