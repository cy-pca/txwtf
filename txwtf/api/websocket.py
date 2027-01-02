"""
WebSocket API for real-time event streaming.

This module provides WebSocket endpoints for clients to receive real-time
events from the TX.WTF event bus. It handles authentication, authorization,
and channel subscription management.

Example usage:
    WebSocket connection to ws://localhost:8086/ws/events?channels=events.public

    With authentication, from a browser or any client that cannot send
    headers on the handshake: get a single-use ticket over HTTP first, then
    put the ticket (not the session JWT) in the URL::

        POST /ws/ticket            Authorization: Bearer <jwt>
          -> {"ticket": "wst_...", "expires_in": 30}
        ws://localhost:8086/ws/events?channels=events.user.123&ticket=wst_...

    ``?token=<jwt>`` still works, but it puts a long-lived credential in a
    URL; see :mod:`txwtf.core.ws_ticket`.

    Either way the socket stays tied to the session it authenticated with:
    when that session is revoked or expires, or its user is disabled, the
    server closes the socket with 4001 (see :class:`SessionWatcher`).

    A socket whose user holds ``StatsTrafficView`` may also hold the
    ``traffic.live`` channel: it then gets ``{"type": "traffic.live", "data":
    ...}`` every 10 seconds, with the figures of ``GET /admin/traffic/live``
    (docs/STATISTICS.md#live-push).
"""

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Optional, Set, Dict, Any, Iterable, List, FrozenSet, Tuple

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, Field, field_validator
from starlette.websockets import WebSocketState

from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core.events import get_event_bus, TxEvent, SESSION_REVOCATION_CHANNEL
from txwtf.core import (
    decode_jwt,
    authorized_session_verify,
    authorized_sessions_live,
    _get_users_permissions,
)
from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.codes import PermissionCode
from txwtf.core.defaults import DEFAULT_JWT_ALGORITHM
from txwtf.core.errors import TXWTFError, PermissionError as TxPermissionError
from txwtf.core import traffic as traffic_core
from txwtf.core.ws_ticket import WsTicketStore, WsTicketStoreFull, WsTicketGrant
from txwtf.api.ratelimit import WS_CLOSE_RATE_LIMITED, WebSocketGuard

logger = logging.getLogger(__name__)

# Close code for a refused ticket, and for an open socket whose session was
# revoked or expired, after the 4xxx-mirrors-HTTP convention of 4003 (no valid
# channels) and 4029 (rate limited). Either way the client should get a new
# ticket (or log in again) rather than back off.
WS_CLOSE_UNAUTHORIZED = 4001

# How often each process re-checks the sessions behind its open sockets. This
# bounds how long an expired session, a disabled user or a missed revocation
# event keeps a socket open. Revocations are normally seen within moments,
# through SESSION_REVOCATION_CHANNEL.
WS_SESSION_CHECK_SECONDS = 60.0

# The live traffic channel (docs/roadmap/TRAFFIC_ANALYTICS.md, TA3/TA4). It
# is not an event bus channel: each socket holding it has its own task, which
# reads txwtf.core.traffic.live() and sends it every TRAFFIC_LIVE_PUSH_SECONDS
# (the 10 s bucket the figures move by), starting at once.
TRAFFIC_LIVE_CHANNEL = "traffic.live"
TRAFFIC_LIVE_PUSH_SECONDS = 10.0

# The ``kind`` label of the ws.messages series: a message's ``type``, kept to
# the types the protocol has so a client can't make up labels.
WS_MESSAGE_KINDS_IN = frozenset({"ping", "subscribe", "unsubscribe"})
WS_MESSAGE_KINDS_OUT = frozenset(
    {
        "connected",
        "event",
        "pong",
        "subscribed",
        "unsubscribed",
        "error",
        TRAFFIC_LIVE_CHANNEL,
    }
)


def count_ws_message(direction: str, kind: Any) -> None:
    """Count one /ws/events message in ``ws.messages{direction, kind}``.

    ``direction`` is ``in`` (from the client) or ``out``; a ``kind`` outside
    the direction's known types counts as ``other``. Nothing is counted when
    the process has no traffic counters.
    """
    counters = traffic_core.get_traffic_counters()
    if counters is None:
        return
    known = WS_MESSAGE_KINDS_IN if direction == "in" else WS_MESSAGE_KINDS_OUT
    if not isinstance(kind, str) or kind not in known:
        kind = "other"
    counters.observe("ws.messages", {"direction": direction, "kind": kind})


class ConnectionManager:
    """
    Manages WebSocket connections and their subscriptions.

    Thread-safe management of active connections and the channels
    each connection is subscribed to.
    """

    MAX_STATUS_SUBSCRIPTIONS = 100  # Maximum user status subscriptions per connection
    # Maximum channels a single connection may hold. Enforced at connect time
    # as well as on subscribe: the connect path spawns one asyncio task per
    # channel, and the allow-list contains a wildcard (``events.user.*.status``)
    # that matches unboundedly many channels, so an uncapped ``channels`` query
    # parameter lets one connection spawn thousands of tasks.
    MAX_CHANNELS = 100

    def __init__(self):
        self.active_connections: Dict[WebSocket, Dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    async def connect(
        self,
        websocket: WebSocket,
        channels: Set[str],
        user_id: Optional[int] = None,
        session_uuid: Optional[str] = None,
    ) -> None:
        """Accept a WebSocket connection and register it.

        ``session_uuid`` is the ``AuthorizedSession`` the socket authenticated
        with (None for an anonymous socket).
        """
        await websocket.accept()
        async with self._lock:
            self.active_connections[websocket] = {
                "channels": channels,
                "user_id": user_id,
                "session_uuid": session_uuid,
                "status_subscriptions": set(),  # Track status channel subscriptions
            }

    async def disconnect(self, websocket: WebSocket) -> None:
        """Remove a WebSocket connection from the manager."""
        async with self._lock:
            self.active_connections.pop(websocket, None)

    async def send_event(self, websocket: WebSocket, event: TxEvent) -> bool:
        """
        Send an event to a WebSocket connection.

        Returns True if successful, False if failed.
        """
        try:
            if websocket.client_state == WebSocketState.CONNECTED:
                await websocket.send_json(event.to_dict())
                count_ws_message("out", "event")
                return True
        except Exception as e:
            logger.debug(f"Error sending event to websocket: {e}")
        return False

    async def send_json(self, websocket: WebSocket, data: Dict[str, Any]) -> bool:
        """
        Send a JSON message to a WebSocket connection.

        Returns True if successful, False if failed.
        """
        try:
            if websocket.client_state == WebSocketState.CONNECTED:
                await websocket.send_json(data)
                count_ws_message("out", data.get("type"))
                return True
        except Exception as e:
            logger.debug(f"Error sending JSON to websocket: {e}")
        return False

    def get_connection_info(self, websocket: WebSocket) -> Optional[Dict[str, Any]]:
        """Get connection info for a websocket."""
        return self.active_connections.get(websocket)

    def get_channels(self, websocket: WebSocket) -> Set[str]:
        """Get channels for a websocket connection."""
        info = self.active_connections.get(websocket)
        return info["channels"] if info else set()

    def _is_status_channel(self, channel: str) -> bool:
        """Check if a channel is a user status channel.

        The segment pattern must match what ``get_allowed_channels`` actually
        grants — the wildcard ``events.user.*.status``, which
        ``filter_channels`` expands to ``[^.]+``. Matching only ``\\d+`` here
        would let ``events.user.a.status`` through the allow-list while not
        counting against MAX_STATUS_SUBSCRIPTIONS, so a client could hold
        unbounded status subscriptions by using non-numeric segments.
        """
        import re

        return bool(re.match(r"^events\.user\.[^.]+\.status$", channel))

    def get_status_subscription_count(self, websocket: WebSocket) -> int:
        """Get the number of status subscriptions for a connection."""
        info = self.active_connections.get(websocket)
        if info and "status_subscriptions" in info:
            return len(info["status_subscriptions"])
        return 0

    async def add_channel(self, websocket: WebSocket, channel: str) -> bool:
        """
        Add a channel subscription for a connection.

        Returns False when the connection already holds the channel or when a
        subscription limit is reached. Callers spawn a streaming task per True
        result, so returning True for a channel already subscribed would let a
        client spawn unbounded duplicate tasks (and receive duplicate events)
        by re-subscribing to the same channel.
        """
        async with self._lock:
            if websocket in self.active_connections:
                info = self.active_connections[websocket]

                # Already subscribed: not an error, but must not spawn another
                # streaming task for the same channel.
                if channel in info["channels"]:
                    return False

                # Total channel cap. MAX_CHANNELS is checked at connect time
                # too, but that is a one-shot gate — without this check a
                # connection admitted at the cap could grow past it forever
                # via subscribe messages.
                if len(info["channels"]) >= self.MAX_CHANNELS:
                    return False

                # Check status subscription limit
                if self._is_status_channel(channel):
                    if "status_subscriptions" not in info:
                        info["status_subscriptions"] = set()
                    if (
                        len(info["status_subscriptions"])
                        >= self.MAX_STATUS_SUBSCRIPTIONS
                    ):
                        return False
                    info["status_subscriptions"].add(channel)

                info["channels"].add(channel)
                return True
        return False

    async def remove_channel(self, websocket: WebSocket, channel: str) -> None:
        """Remove a channel subscription from a connection."""
        async with self._lock:
            if websocket in self.active_connections:
                info = self.active_connections[websocket]
                info["channels"].discard(channel)
                if self._is_status_channel(channel) and "status_subscriptions" in info:
                    info["status_subscriptions"].discard(channel)

    @property
    def connection_count(self) -> int:
        """Get the number of active connections."""
        return len(self.active_connections)


# Global connection manager instance
manager = ConnectionManager()


class SessionWatcher:
    """
    Closes sockets whose ``AuthorizedSession`` stops being usable.

    A socket is authenticated once, at the handshake. This keeps it tied to
    its session afterwards, in two ways:

    - Every revocation (``authorized_session_deactivate``, a federated
      logout) is announced on ``SESSION_REVOCATION_CHANNEL``. Each process
      listens there and re-checks whichever of those sessions it holds
      sockets on, so the sockets close within moments on every worker the
      bus reaches.
    - Every ``interval`` seconds the sessions behind all of the watched
      sockets are re-checked together, in one query per 500 sessions. That
      catches what announces nothing (expiry, a disabled user, a message the
      bus dropped) and bounds how long it goes unnoticed. The cost scales
      with the number of distinct sessions, not with sockets.

    The database is the authority either way: an announcement only brings a
    check forward, so a stale or forged one cannot close a live session's
    socket. A check that fails leaves the sockets open until the next one,
    rather than dropping every authenticated socket on the process during a
    database outage.

    A doomed socket is not closed from here: its ``revoked`` event is set,
    and the connection's own task stops streaming and closes it with 4001.
    One background task runs per watcher while it has sockets, and stops
    with the last one.
    """

    def __init__(
        self,
        engine: AsyncEngine,
        jwt_secret: str,
        interval: float = WS_SESSION_CHECK_SECONDS,
    ):
        if not interval > 0:
            raise ValueError("session check interval must be positive")
        self._engine = engine
        self._jwt_secret = jwt_secret
        self.interval = interval
        # socket -> (its session uuid, set when that session is no longer live)
        self._sockets: Dict[WebSocket, Tuple[str, asyncio.Event]] = {}
        self._task: Optional[asyncio.Task] = None

    def watch(self, websocket: WebSocket, session_uuid: str) -> asyncio.Event:
        """Start watching a socket. Returns the event set when it must close."""
        revoked = asyncio.Event()
        self._sockets[websocket] = (session_uuid, revoked)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run())
        return revoked

    def unwatch(self, websocket: WebSocket) -> None:
        """Stop watching a socket; the last one stops the background task."""
        self._sockets.pop(websocket, None)
        if not self._sockets and self._task is not None:
            self._task.cancel()
            self._task = None

    def session_uuids(self) -> Set[str]:
        """The sessions behind the watched sockets."""
        return {session_uuid for session_uuid, _ in self._sockets.values()}

    async def check(self, session_uuids: Optional[Iterable[str]] = None) -> int:
        """
        Re-check sessions against the database, and mark the sockets of any
        that are no longer live for closing.

        Args:
            session_uuids: Sessions to re-check; those without a watched
                socket are skipped. Defaults to every watched session.

        Returns:
            How many sockets were marked.
        """
        targets = self.session_uuids()
        if session_uuids is not None:
            targets &= set(session_uuids)
        if not targets:
            return 0
        try:
            async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
                live = await authorized_sessions_live(
                    session, targets, self._jwt_secret
                )
        except Exception as e:
            logger.warning(
                "WebSocket session re-check failed; sockets stay open until "
                "the next one: %s",
                type(e).__name__,
            )
            return 0
        dead = targets - live
        marked = 0
        for session_uuid, revoked in list(self._sockets.values()):
            if session_uuid in dead and not revoked.is_set():
                revoked.set()
                marked += 1
        if marked:
            logger.info(
                "Closing %d WebSocket(s) whose session was revoked or expired",
                marked,
            )
        return marked

    async def _run(self) -> None:
        """Listen for revocations, and re-check everything every interval."""
        listener = asyncio.create_task(self._listen())
        try:
            while True:
                await asyncio.sleep(self.interval)
                await self.check()
        finally:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)

    async def _listen(self) -> None:
        """Re-check the sessions named on SESSION_REVOCATION_CHANNEL."""
        while True:
            try:
                bus = get_event_bus()
                async for event in bus.stream(SESSION_REVOCATION_CHANNEL):
                    named = event.data.get("session_uuids")
                    if isinstance(named, list):
                        await self.check(str(u) for u in named)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug("Session revocation listener stopped: %s", e)
            # No bus, or its stream ended or failed. The periodic check
            # covers the gap; try again after it.
            await asyncio.sleep(self.interval)


async def _session_is_live(
    engine: AsyncEngine, session_uuid: str, jwt_secret: str
) -> bool:
    """Whether an ``AuthorizedSession`` is still usable: known, signed with
    this secret, unexpired, not revoked, and its user still enabled."""
    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            await authorized_session_verify(session, session_uuid, jwt_secret)
        return True
    except TXWTFError as e:
        logger.debug("WebSocket session refused: %s", e.args[-1] if e.args else e)
    except Exception as e:
        logger.warning("WebSocket session check failed: %s", type(e).__name__)
    return False


async def authenticate_websocket(
    websocket: WebSocket,
    engine: AsyncEngine,
    jwt_secret: str,
    token: Optional[str] = None,
    jwt_algorithm: str = DEFAULT_JWT_ALGORITHM,
) -> Optional[Tuple[int, str]]:
    """
    Authenticate a WebSocket connection from a session JWT (``?token=``).

    Returns ``(user_id, session_uuid)`` if authenticated, None otherwise.
    This checks the token exactly as ``JWTBearer`` does for HTTP: the
    signature, then the ``AuthorizedSession`` the token names.
    """
    if not token:
        return None

    try:
        payload = decode_jwt(jwt_secret, jwt_algorithm, token)
    except TXWTFError:
        logger.debug("WebSocket token refused: invalid token")
        return None

    session_uuid = payload.get("uuid")
    user_id = payload.get("user_id")
    if not session_uuid or user_id is None:
        return None
    if not await _session_is_live(engine, session_uuid, jwt_secret):
        return None
    return int(user_id), session_uuid


async def authenticate_ticket(
    engine: AsyncEngine,
    jwt_secret: str,
    store: WsTicketStore,
    ticket: Optional[str],
) -> Optional[WsTicketGrant]:
    """
    Redeem a ``?ticket=`` from ``POST /ws/ticket``.

    The ticket is consumed whether or not the rest succeeds. It is refused
    if it is unknown, already used or expired, or if the session it was
    issued to has since been revoked or expired, or its user disabled.
    """
    grant = await store.consume(ticket)
    if grant is None:
        logger.debug("WebSocket ticket refused: unknown, used or expired")
        return None
    if not await _session_is_live(engine, grant.session_uuid, jwt_secret):
        return None
    return grant


# ``?token=`` and ``?ticket=`` values in log lines. uvicorn logs every
# WebSocket handshake with its full query string ('"WebSocket
# /ws/events?...&token=..." [accepted]'), which would otherwise write session
# JWTs into the server log.
_CREDENTIAL_QUERY = re.compile(r"([?&](?:token|ticket)=)[^&\s\"']*", re.IGNORECASE)


def redact_credential_query(text: str) -> str:
    """Replace the values of ``token=`` and ``ticket=`` query parameters."""
    return _CREDENTIAL_QUERY.sub(r"\1[redacted]", text)


class CredentialQueryRedactor(logging.Filter):
    """Logging filter that applies :func:`redact_credential_query`.

    Only the arguments are rewritten when there are any, since the message is
    then a format string (``"token=%s"`` must keep its ``%s``).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_credential_query(a) if isinstance(a, str) else a
                    for a in record.args
                )
        elif isinstance(record.msg, str):
            record.msg = redact_credential_query(record.msg)
        return True


# uvicorn logs the handshake on ``uvicorn.error`` (all three of its WebSocket
# implementations) and HTTP requests on ``uvicorn.access``. A filter on a
# logger only sees records logged on that logger, so it is attached to each.
_REDACTED_LOGGERS = ("uvicorn.error", "uvicorn.access")


def install_credential_log_redaction() -> None:
    """Attach :class:`CredentialQueryRedactor` to uvicorn's loggers, once.

    Logger filters survive uvicorn's own ``dictConfig``, which replaces
    handlers but adds to, rather than resets, a logger's filters.
    """
    for name in _REDACTED_LOGGERS:
        target = logging.getLogger(name)
        if not any(isinstance(f, CredentialQueryRedactor) for f in target.filters):
            target.addFilter(CredentialQueryRedactor())


# Browser origins already warned about ``?token=``, so a busy page does not
# log on every reconnect. Bounded, because the Origin header is client-chosen.
_token_origins_warned: Set[str] = set()
_MAX_TOKEN_ORIGINS_WARNED = 64


def _note_token_in_url(websocket: WebSocket) -> None:
    """Log, once per browser origin, that a session JWT came in the URL.

    Only handshakes with an ``Origin`` header (browsers) are reported: a
    native client can be pointed at a header or a ticket on its own schedule,
    but a browser has no way to keep the JWT out of the URL except a ticket.
    """
    try:
        origin = websocket.headers.get("origin")
    except Exception:
        return
    if not origin:
        return
    origin = origin[:200]
    if origin in _token_origins_warned:
        return
    if len(_token_origins_warned) >= _MAX_TOKEN_ORIGINS_WARNED:
        return
    _token_origins_warned.add(origin)
    logger.warning(
        "Deprecated: a browser at origin %r authenticated a WebSocket with "
        "?token=, which puts the session JWT in the URL. Get a single-use "
        "ticket from POST /ws/ticket and connect with ?ticket= instead.",
        origin,
    )


@dataclass(frozen=True)
class _WsAuth:
    """Who a handshake authenticated as.

    ``channel_scope`` is set when a channel-bound ticket was used: the
    connection may then hold only those channels (and their sub-channels),
    intersected with what the user may read anyway. ``session_uuid`` is the
    ``AuthorizedSession`` behind the credential, which the socket stays tied
    to (see :class:`SessionWatcher`).
    """

    user_id: Optional[int] = None
    channel_scope: Optional[FrozenSet[str]] = None
    session_uuid: Optional[str] = None


async def _refuse_ticket(websocket: WebSocket) -> None:
    """Close a handshake whose ticket was refused, with code 4001.

    The socket is accepted first so the code reaches the client. Closed
    before ``accept()``, the HTTP handshake just fails (403) and a browser
    sees only 1006, which it cannot tell from a network error. A client
    that sees 4001 knows to fetch a new ticket rather than back off.
    """
    try:
        await websocket.accept()
        await websocket.close(
            code=WS_CLOSE_UNAUTHORIZED, reason="Invalid or expired ticket"
        )
    except Exception:
        pass


async def get_user_permission_names(engine: AsyncEngine, user_id: int) -> Set[str]:
    """Get permission names for a user."""
    try:
        async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
            perms = await _get_users_permissions(session, user_id)
            return {PermissionCode(p).name for p in perms}
    except Exception as e:
        logger.warning(f"Error getting user permissions: {e}")
        return set()


def get_allowed_channels(
    user_id: Optional[int], user_permissions: Set[str]
) -> Set[str]:
    """
    Determine which channels a user can subscribe to.

    Returns a set of channel patterns the user is allowed to access.
    """
    # Public channels available to everyone
    allowed = {
        "events.public",
        "events.market.prices",
        "events.market.orders",
    }

    if user_id is not None:
        # Authenticated users can access their own channels
        allowed.add(f"events.user.{user_id}")
        allowed.add(f"events.bank.{user_id}")
        allowed.add(f"events.loan.{user_id}")
        allowed.add("events.market.trades")
        # Notification channel - user-specific
        allowed.add(f"notifications.user.{user_id}")
        # Status channel - users can subscribe to any user's status
        allowed.add("events.user.*.status")  # Pattern for all user status channels

    # Check for admin permissions
    if "EventsReadAll" in user_permissions:
        allowed.add("events")  # Root channel - receives everything
        allowed.add("notifications")  # All notification channels
    if "EventsReadSystem" in user_permissions:
        allowed.add("events.system")
    if "EventsReadAdmin" in user_permissions:
        allowed.add("events.admin")
    if "EventsReadUser" in user_permissions:
        allowed.add("events.user")  # All user events
    if "EventsReadBank" in user_permissions:
        allowed.add("events.bank")  # All bank events
    if "EventsReadMarket" in user_permissions:
        allowed.add("events.market")  # All market events
    if "EventsReadLoan" in user_permissions:
        allowed.add("events.loan")  # All loan events
    # Admin notification read permission
    if "NotificationRead" in user_permissions:
        allowed.add("notifications")  # All notification channels
    # Live traffic figures, pushed every 10 s (not from the event bus)
    if PermissionCode.StatsTrafficView.name in user_permissions:
        allowed.add(TRAFFIC_LIVE_CHANNEL)

    return allowed


def filter_channels(requested: Set[str], allowed: Set[str]) -> Set[str]:
    """
    Filter requested channels to only those that are allowed.

    A channel is allowed if:
    - It exactly matches an allowed channel
    - It is a sub-channel of an allowed channel (e.g., events.user.123 under events.user)
    - It is a parent channel and user has access to all sub-channels
    - It matches a wildcard pattern (e.g., events.user.*.status)
    """
    import re

    subscribed = set()

    for channel in requested:
        # Direct match
        if channel in allowed:
            subscribed.add(channel)
            continue

        # Check if it's a sub-channel of an allowed channel
        for allowed_ch in allowed:
            # Handle wildcard patterns (e.g., events.user.*.status)
            if "*" in allowed_ch:
                # Convert wildcard pattern to regex
                pattern = allowed_ch.replace(".", r"\.").replace("*", r"[^.]+")
                if re.match(f"^{pattern}$", channel):
                    subscribed.add(channel)
                    break
            elif channel.startswith(allowed_ch + "."):
                subscribed.add(channel)
                break

    return subscribed


_MAX_CHANNEL_NAME_LENGTH = 256


class WsTicketRequest(BaseModel):
    """Optional body of ``POST /ws/ticket``."""

    channels: Optional[List[str]] = Field(
        default=None,
        min_length=1,
        max_length=ConnectionManager.MAX_CHANNELS,
        description=(
            "Bind the ticket to these channels: the socket may then hold only "
            "them (and their sub-channels), and only those the user may read. "
            "Omit for a ticket that grants whatever the user may read."
        ),
    )

    @field_validator("channels")
    @classmethod
    def _check_channels(cls, value):
        if value is None:
            return value
        cleaned = []
        for channel in value:
            channel = channel.strip()
            if not channel or len(channel) > _MAX_CHANNEL_NAME_LENGTH:
                raise ValueError(
                    "each channel must be 1-%d characters" % _MAX_CHANNEL_NAME_LENGTH
                )
            cleaned.append(channel)
        return cleaned


class WsTicketResponse(BaseModel):
    """A single-use ticket for ``/ws/events?ticket=``."""

    ticket: str
    expires_in: int = Field(description="Seconds until the ticket expires unused")


def get_websocket_router(
    engine: AsyncEngine,
    jwt_secret: str,
    jwt_algorithm: str,
    ticket_store: Optional[WsTicketStore] = None,
    session_check_interval: float = WS_SESSION_CHECK_SECONDS,
) -> APIRouter:
    """
    Create and return the WebSocket router.

    Args:
        engine: SQLAlchemy async engine for database access
        jwt_secret: Secret for JWT verification
        jwt_algorithm: Algorithm for JWT verification
        ticket_store: Where ``POST /ws/ticket`` keeps tickets. Defaults to a
            store on the process's shared Redis, or in-process without one.
        session_check_interval: Seconds between re-checks of the sessions
            behind open sockets (see :class:`SessionWatcher`).

    Returns:
        FastAPI APIRouter with WebSocket endpoints
    """
    # Imported here: txwtf.api imports this module from create_app().
    from txwtf.api import JWTBearer
    from txwtf.api.country_policy import apply_to_websocket as apply_country_policy

    store = ticket_store if ticket_store is not None else WsTicketStore()
    install_credential_log_redaction()
    watcher = SessionWatcher(engine, jwt_secret, session_check_interval)

    router = APIRouter(prefix="/ws", tags=["websocket"])
    # For tests and introspection.
    router.session_watcher = watcher

    @router.post(
        "/ticket",
        response_model=WsTicketResponse,
        responses={
            401: {"description": "Invalid or expired session"},
            503: {"description": "Ticket store full; retry shortly"},
        },
    )
    async def issue_websocket_ticket(
        response: Response,
        body: Optional[WsTicketRequest] = None,
        session_payload: dict = Depends(JWTBearer(engine, jwt_secret, jwt_algorithm)),
    ) -> WsTicketResponse:
        """
        Get a single-use ticket for authenticating a WebSocket.

        Browsers cannot send an ``Authorization`` header on a WebSocket
        handshake. Instead of putting the session JWT in the URL, call this
        with the JWT as a Bearer token and connect with
        ``/ws/events?ticket=<ticket>`` within ``expires_in`` seconds.

        The ticket is bound to this session: it is refused once used, once
        expired, or if the session is revoked first. Channel authorization
        happens when the socket connects, as it does for ``?token=``.
        """
        channels = body.channels if body is not None else None
        try:
            ticket = await store.issue(
                session_payload["user_id"], session_payload["uuid"], channels
            )
        except WsTicketStoreFull:
            raise HTTPException(
                status_code=503,
                detail="Too many outstanding WebSocket tickets; retry shortly",
                headers={"Retry-After": "5"},
            )
        # A credential: no cache may keep it.
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return WsTicketResponse(ticket=ticket, expires_in=store.ttl_seconds)

    async def _resolve_auth(
        websocket: WebSocket, token: Optional[str], ticket: Optional[str]
    ) -> Optional[_WsAuth]:
        """Authenticate a handshake from its ticket, else its token.

        Returns None when a ticket was presented and refused; the socket has
        then been closed with 4001. A missing or invalid token gives an
        anonymous connection, as it always has.

        From a country the country policy refuses, the socket goes on only
        for an exempt account; otherwise it is closed and None returned.
        """
        auth = await _authenticate(websocket, token, ticket)
        if auth is not None and not await apply_country_policy(
            engine, websocket, auth.user_id
        ):
            return None
        return auth

    async def _authenticate(
        websocket: WebSocket, token: Optional[str], ticket: Optional[str]
    ) -> Optional[_WsAuth]:
        if ticket is not None:
            # The ticket wins when both are given, and the token is ignored.
            grant = await authenticate_ticket(engine, jwt_secret, store, ticket)
            if grant is None:
                await _refuse_ticket(websocket)
                return None
            return _WsAuth(
                user_id=grant.user_id,
                channel_scope=grant.channels,
                session_uuid=grant.session_uuid,
            )
        if token:
            _note_token_in_url(websocket)
            authenticated = await authenticate_websocket(
                websocket, engine, jwt_secret, token, jwt_algorithm
            )
            if authenticated is None:
                return _WsAuth()
            user_id, session_uuid = authenticated
            return _WsAuth(user_id=user_id, session_uuid=session_uuid)
        return _WsAuth()

    @router.websocket("/events")
    async def websocket_events(
        websocket: WebSocket,
        channels: Optional[str] = Query(default=None),
        token: Optional[str] = Query(default=None),
        ticket: Optional[str] = Query(default=None),
    ):
        """Route wrapper. The implementation is shared with the convenience
        endpoints below, which pass their already-charged guard down."""
        # Rate limiting. WebSockets never reach RateLimitMiddleware (it only
        # handles the http scope), so admission is enforced here. The handshake
        # budget is charged first, before the ticket lookup, JWT decode and
        # permission lookup, so connection churn cannot be used to drive that
        # work.
        guard = WebSocketGuard(websocket)
        if not await guard.check_handshake():
            return
        auth = await _resolve_auth(websocket, token, ticket)
        if auth is None:
            return
        await _events_impl(websocket, channels, auth, guard)

    async def _events_impl(
        websocket: WebSocket,
        channels: Optional[str],
        auth: _WsAuth,
        guard: WebSocketGuard,
    ):
        """
        Main WebSocket endpoint for event streaming.

        Query Parameters:
            channels: Comma-separated list of channels to subscribe to.
                Defaults to the ticket's channels for a channel-bound ticket,
                else ``events.public``.
            ticket: Single-use ticket from ``POST /ws/ticket`` (optional)
            token: Session JWT (optional, deprecated for browsers: it puts a
                long-lived credential in the URL)

        Example:
            ws://localhost:8086/ws/events?channels=events.public,events.market.prices
            ws://localhost:8086/ws/events?channels=events.user.123&ticket=wst_...

        Messages from server:
            - {"type": "connected", "channels": [...], "user_id": ...}
            - {"type": "event", ...event data...}
            - {"type": "traffic.live", "data": {...}} (on traffic.live)
            - {"type": "pong"}
            - {"type": "error", "message": "..."}

        Messages from client:
            - {"type": "ping"}
            - {"type": "subscribe", "channel": "..."}
            - {"type": "unsubscribe", "channel": "..."}

        An authenticated socket is closed with 4001 once its session is
        revoked or expires, or its user is disabled.
        """
        # Every route charges the handshake budget and authenticates before
        # calling this, and hands its guard down, so the budget is spent
        # exactly once per socket and a ticket is consumed exactly once.
        user_id = auth.user_id

        # Get user permissions if authenticated
        user_permissions: Set[str] = set()
        if user_id:
            user_permissions = await get_user_permission_names(engine, user_id)

        # Determine allowed channels
        allowed_channels = get_allowed_channels(user_id, user_permissions)

        # A channel-bound ticket narrows the connection, for the initial
        # channels and for later subscribe messages alike. It never widens
        # it: the scope is filtered through the user's own allow-list.
        if auth.channel_scope is not None:
            allowed_channels = filter_channels(
                set(auth.channel_scope), allowed_channels
            )

        if channels is None:
            channels = (
                ",".join(sorted(auth.channel_scope))
                if auth.channel_scope is not None
                else "events.public"
            )

        # Parse requested channels and filter to allowed ones
        requested = set(c.strip() for c in channels.split(",") if c.strip())
        subscribed = filter_channels(requested, allowed_channels)

        if not subscribed:
            await websocket.close(code=4003, reason="No valid channels")
            return

        # Bound the initial channel set. stream_events() below spawns one task
        # per channel, and the allow-list includes a wildcard pattern matching
        # unboundedly many status channels, so without this a single connection
        # can request thousands of channels in the query string and spawn a
        # task for each — sidestepping MAX_STATUS_SUBSCRIPTIONS, which is only
        # enforced on the subscribe message path.
        if len(subscribed) > manager.MAX_CHANNELS:
            logger.warning(
                "WebSocket requested %d channels (max %d): user_id=%s",
                len(subscribed),
                manager.MAX_CHANNELS,
                user_id,
            )
            await websocket.close(
                code=WS_CLOSE_RATE_LIMITED,
                reason=f"Too many channels (max {manager.MAX_CHANNELS})",
            )
            return

        # Concurrency slots are taken only once the connection is actually
        # going to be held open, and released in the finally below.
        if not await guard.admit(user_id):
            return

        # Declared before the try so the finally can always cancel whatever was
        # spawned, and initialised there so an early failure still finds it.
        channel_tasks: Dict[str, asyncio.Task] = {}
        # Set by the watcher when this socket's session stops being live.
        revoked: Optional[asyncio.Event] = None

        try:
            # accept() lives INSIDE the try: if the client aborts during the
            # authentication phase above, uvicorn raises here, and with the
            # slot already taken an exception outside the try would leak it
            # permanently — ten such aborts and nobody from that address can
            # connect again for the life of the process.
            await manager.connect(websocket, subscribed, user_id, auth.session_uuid)
            if auth.session_uuid is not None:
                revoked = watcher.watch(websocket, auth.session_uuid)

            # Send initial connection message
            await manager.send_json(
                websocket,
                {"type": "connected", "channels": list(subscribed), "user_id": user_id},
            )

            # Get event bus
            bus = get_event_bus()
            if bus is None:
                await manager.send_json(
                    websocket, {"type": "error", "message": "Event bus not available"}
                )
                await websocket.close(code=1011, reason="Event bus unavailable")
                return

            # Every stream_channel task is tracked here so it can be
            # cancelled on unsubscribe and on disconnect. Untracked tasks
            # outlive the connection: they are not children of the gather
            # below, so nothing cancels them, and on a quiet channel
            # stream_channel never returns on its own. That would let a client
            # accumulate tasks (and their bus subscriber queues) across
            # reconnects while the concurrency gauge reads back to zero.
            def spawn_channel_task(channel: str) -> None:
                existing = channel_tasks.get(channel)
                if existing is not None and not existing.done():
                    return
                if channel == TRAFFIC_LIVE_CHANNEL:
                    coro = push_traffic_live()
                else:
                    coro = stream_channel(channel)
                channel_tasks[channel] = asyncio.create_task(coro)

            def cancel_channel_task(channel: str) -> None:
                task = channel_tasks.pop(channel, None)
                if task is not None:
                    task.cancel()

            # Create task to stream events from subscribed channels
            async def stream_events():
                """Stream events from all subscribed channels."""
                for channel in subscribed:
                    spawn_channel_task(channel)
                tasks = list(channel_tasks.values())

                # Wait for all tasks (they run until disconnect)
                try:
                    await asyncio.gather(*tasks)
                except asyncio.CancelledError:
                    pass

            async def stream_channel(channel: str):
                """Stream events from a single channel."""
                try:
                    async for event in bus.stream(channel):
                        # Check target_user_ids authorization
                        if event.target_user_ids:
                            if user_id not in event.target_user_ids:
                                # Check if user has admin permission
                                if "EventsReadAll" not in user_permissions:
                                    continue

                        # Send event to client
                        success = await manager.send_event(websocket, event)
                        if not success:
                            # Connection likely closed
                            return
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    logger.debug(f"Error streaming channel {channel}: {e}")

            async def push_traffic_live():
                """Send the live traffic figures now and every 10 s.

                The permission is checked again on every read, so a socket
                whose user loses StatsTrafficView stops getting them: the
                channel is dropped and the client told so.
                """
                try:
                    while True:
                        try:
                            async with get_session(
                                engine,
                                user_id=user_id,
                                required_perms=[PermissionCode.StatsTrafficView],
                            ) as session:
                                data = await traffic_core.live(session)
                        except TxPermissionError:
                            await manager.remove_channel(
                                websocket, TRAFFIC_LIVE_CHANNEL
                            )
                            channel_tasks.pop(TRAFFIC_LIVE_CHANNEL, None)
                            await manager.send_json(
                                websocket,
                                {
                                    "type": "unsubscribed",
                                    "channel": TRAFFIC_LIVE_CHANNEL,
                                    "reason": "permission",
                                },
                            )
                            return
                        except Exception as e:
                            # A failed read skips one push, not the channel.
                            logger.debug(f"Error reading live traffic: {e}")
                        else:
                            sent = await manager.send_json(
                                websocket,
                                {"type": TRAFFIC_LIVE_CHANNEL, "data": data},
                            )
                            if not sent:
                                return
                        await asyncio.sleep(TRAFFIC_LIVE_PUSH_SECONDS)
                except asyncio.CancelledError:
                    pass

            async def handle_client_messages():
                """Handle incoming messages from client."""
                try:
                    while True:
                        try:
                            data = await websocket.receive_json()
                        except Exception:
                            # Connection closed or invalid JSON
                            return
                        count_ws_message(
                            "in", data.get("type") if isinstance(data, dict) else None
                        )

                        # Charge the message budget before acting on it: the
                        # subscribe branch below spawns an asyncio task per
                        # channel, so an unthrottled loop grows tasks without
                        # bound rather than merely wasting bandwidth.
                        if not await guard.check_message():
                            return

                        if not isinstance(data, dict):
                            # Valid JSON but not a message (a list, a
                            # string): say so rather than fail the handler.
                            await manager.send_json(
                                websocket,
                                {
                                    "type": "error",
                                    "message": "A message must be a JSON object",
                                },
                            )
                            continue

                        msg_type = data.get("type")

                        if msg_type == "ping":
                            await manager.send_json(websocket, {"type": "pong"})

                        elif msg_type == "subscribe":
                            channel = data.get("channel")
                            if channel and not isinstance(channel, str):
                                await manager.send_json(
                                    websocket,
                                    {
                                        "type": "error",
                                        "message": "channel must be a string",
                                    },
                                )
                            elif channel:
                                # Check if channel is allowed
                                if filter_channels({channel}, allowed_channels):
                                    success = await manager.add_channel(
                                        websocket, channel
                                    )
                                    if success:
                                        # Start streaming this new channel
                                        spawn_channel_task(channel)
                                        await manager.send_json(
                                            websocket,
                                            {"type": "subscribed", "channel": channel},
                                        )
                                    else:
                                        await manager.send_json(
                                            websocket,
                                            {
                                                "type": "error",
                                                "message": f"Subscription limit reached for status channels",
                                            },
                                        )
                                else:
                                    await manager.send_json(
                                        websocket,
                                        {
                                            "type": "error",
                                            "message": f"Channel not allowed: {channel}",
                                        },
                                    )

                        elif msg_type == "unsubscribe":
                            channel = data.get("channel")
                            if channel and isinstance(channel, str):
                                await manager.remove_channel(websocket, channel)
                                # Stop streaming it as well; leaving the task
                                # running would keep a bus subscriber alive for
                                # a channel the client no longer holds.
                                cancel_channel_task(channel)
                                await manager.send_json(
                                    websocket,
                                    {"type": "unsubscribed", "channel": channel},
                                )

                except WebSocketDisconnect:
                    pass
                except asyncio.CancelledError:
                    pass

            # Run both streaming and message handling concurrently
            stream_task = asyncio.create_task(stream_events())
            handler_task = asyncio.create_task(handle_client_messages())
            waiting = [stream_task, handler_task]
            if revoked is not None:
                waiting.append(asyncio.create_task(revoked.wait()))

            # Wait for any to complete (usually disconnect)
            done, pending = await asyncio.wait(
                waiting, return_when=asyncio.FIRST_COMPLETED
            )

            # Cancel remaining tasks
            for task in pending:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

            if revoked is not None and revoked.is_set():
                # Stop every stream, subscribe-spawned ones included, before
                # saying why, so nothing more is sent on a dead session.
                for task in list(channel_tasks.values()):
                    task.cancel()
                logger.debug(
                    "Closing WebSocket: session revoked or expired, user_id=%s",
                    user_id,
                )
                try:
                    await websocket.close(
                        code=WS_CLOSE_UNAUTHORIZED,
                        reason="Session revoked or expired",
                    )
                except Exception:
                    pass

        except WebSocketDisconnect:
            logger.debug(f"WebSocket disconnected: user_id={user_id}")
        except Exception as e:
            logger.error(f"WebSocket error: {e}")
        finally:
            # Cancel every streaming task this connection spawned. They are not
            # children of the gather above (subscribe creates them
            # independently) and stream_channel never returns on its own for a
            # quiet channel, so without this they outlive the socket.
            for task in list(channel_tasks.values()):
                task.cancel()
            watcher.unwatch(websocket)
            # Always give the concurrency slots back — a leak here ratchets the
            # cap down until nobody from that address can connect.
            guard.release()
            await manager.disconnect(websocket)

    @router.websocket("/user/{target_user_id}")
    async def websocket_user_events(
        websocket: WebSocket,
        target_user_id: int,
        token: Optional[str] = Query(default=None),
        ticket: Optional[str] = Query(default=None),
    ):
        """
        WebSocket endpoint for user-specific events.

        Convenience endpoint that subscribes to:
        - events.user.{user_id}
        - events.bank.{user_id}
        - events.loan.{user_id}

        Requires authentication as the target user or admin permission.
        """
        # Charge the handshake before ANY authentication work. This endpoint
        # does a JWT decode plus up to two DB round-trips before it can decide
        # to reject, and its rejection path never reaches websocket_events --
        # so without this an attacker holding one valid token could hammer
        # /ws/user/{someone_else} at unlimited rate, entirely unmetered.
        guard = WebSocketGuard(websocket)
        if not await guard.check_handshake():
            return

        auth = await _resolve_auth(websocket, token, ticket)
        if auth is None:
            return
        auth_user_id = auth.user_id

        # User must be authenticated as the requested user or have admin perms
        if auth_user_id != target_user_id:
            user_permissions: Set[str] = set()
            if auth_user_id:
                user_permissions = await get_user_permission_names(engine, auth_user_id)

            if "EventsReadAll" not in user_permissions:
                await websocket.close(code=4003, reason="Unauthorized")
                return

        # Redirect to main events endpoint with user channels
        channels = f"events.user.{target_user_id},events.bank.{target_user_id},events.loan.{target_user_id}"
        await _events_impl(websocket, channels, auth, guard)

    @router.websocket("/market")
    async def websocket_market_events(
        websocket: WebSocket,
        token: Optional[str] = Query(default=None),
        ticket: Optional[str] = Query(default=None),
    ):
        """
        WebSocket endpoint for market events.

        Subscribes to all public market channels:
        - events.market.prices
        - events.market.orders
        - events.market.trades (if authenticated)
        """
        # Charged before the auth work below, which websocket_events would
        # otherwise repeat unmetered on every handshake.
        guard = WebSocketGuard(websocket)
        if not await guard.check_handshake():
            return

        auth = await _resolve_auth(websocket, token, ticket)
        if auth is None:
            return

        channels = "events.market.prices,events.market.orders"
        if auth.user_id:
            channels += ",events.market.trades"

        await _events_impl(websocket, channels, auth, guard)

    return router
