"""
Single-use tickets for authenticating a WebSocket from a browser.

A browser cannot set headers on a WebSocket handshake, so the only way to
authenticate ``/ws/events`` from one used to be ``?token=<session JWT>``. That
puts a long-lived credential in a URL, where it lands in proxy access logs, the
ASGI server's own log line for the handshake, and browser history. Some clients
(libcvc's Ariadne WebSocket client, which nicotina uses) refuse to put a host
credential in a query string at all.

A ticket replaces the JWT in the URL with something that is worthless once
used:

1. The client calls ``POST /ws/ticket`` with its normal ``Authorization:
   Bearer <session JWT>`` header (an ordinary CORS request).
2. The server returns an unguessable ticket that lives ``WS_TICKET_TTL_SECONDS``
   and is bound to the user, the ``AuthorizedSession`` that asked for it, and
   optionally to a set of channels.
3. The client opens ``/ws/events?ticket=<ticket>``. The first handshake that
   presents it consumes it; any later one is refused.

Storage
-------

Tickets live in Redis when the deployment shares one across processes (the
cluster coordinator's client, or the event bus's when the bus runs on Redis),
so a ticket issued by one worker can be redeemed on another. ``SET ... EX``
gives the TTL and ``GETDEL`` makes redemption atomic: of two handshakes racing
on two workers with the same ticket, exactly one gets it.

Without Redis, tickets live in this process. That is correct for a single
process, which is how a standalone instance runs. A Redis error falls back to
the same local map, mirroring the rate limiter: a ticket is still written to
exactly one place and every redemption is atomic, so the fallback can refuse a
ticket that would otherwise have worked, but never accepts one twice.

Only a SHA-256 of the ticket is used as the key, so a Redis dump or ``MONITOR``
session does not yield a usable ticket. Ticket values are never logged.
"""

import hashlib
import json
import logging
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, FrozenSet, Iterable, Optional, Tuple

logger = logging.getLogger(__name__)

# Long enough for a client to fetch the ticket and open the socket, short
# enough that a ticket which leaks before it is used is soon worthless.
WS_TICKET_TTL_SECONDS = 30

# Makes a ticket recognizable in a URL (and to secret scanners), and lets a
# redemption reject garbage without a store lookup.
TICKET_PREFIX = "wst_"

# 32 random bytes, base64url: 256 bits, nothing to escape in a query string.
_TICKET_BYTES = 32
_MAX_TICKET_LENGTH = 128

_KEY_PREFIX = "txwtf:ws:ticket:"

# A bound on the process-local map. Issuing is rate limited per client and a
# ticket lives 30 seconds, so ordinary use stays far below this; past it,
# issuing fails rather than evicting tickets that clients are about to use.
MAX_LOCAL_TICKETS = 50_000


class WsTicketStoreFull(Exception):
    """The process-local ticket map is at :data:`MAX_LOCAL_TICKETS`."""


@dataclass(frozen=True)
class WsTicketGrant:
    """What a redeemed ticket was issued for.

    ``channels`` is ``None`` for a ticket that is not bound to channels; the
    connection then gets whatever the user may subscribe to, as with a token.
    """

    user_id: int
    session_uuid: str
    channels: Optional[FrozenSet[str]]


def _ticket_key(ticket: str) -> str:
    return _KEY_PREFIX + hashlib.sha256(ticket.encode("utf-8")).hexdigest()


def _looks_like_ticket(ticket) -> bool:
    return (
        isinstance(ticket, str)
        and ticket.startswith(TICKET_PREFIX)
        and len(ticket) <= _MAX_TICKET_LENGTH
    )


def shared_redis_client():
    """The Redis client this process shares with the others, or ``None``.

    The cluster coordinator's client when cluster mode is on; otherwise the
    event bus's, when the bus runs on Redis. That is what delivers events to a
    socket on any worker, so it is also what has to carry a ticket from the
    worker that issued it to the one that accepts the socket.
    """
    try:
        from txwtf.core.cluster import get_cluster

        client = get_cluster().redis
        if client is not None:
            return client
    except Exception:
        pass
    try:
        from txwtf.core.events import RedisBackend, get_event_bus

        bus = get_event_bus()
        backend = getattr(bus, "backend", None)
        if isinstance(backend, RedisBackend):
            return backend.client
    except Exception:
        pass
    return None


class WsTicketStore:
    """Issues and redeems WebSocket tickets.

    ``redis`` pins the store to one client (tests use it to give each
    simulated worker its own client on a shared server). Left as ``None``, the
    store looks up :func:`shared_redis_client` on every call, so it follows
    the app's lifespan rather than capturing a client at import time.
    """

    def __init__(
        self,
        redis=None,
        ttl_seconds: int = WS_TICKET_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
    ):
        self._redis_override = redis
        self.ttl_seconds = int(ttl_seconds)
        self._clock = clock
        # key -> (expires_at, payload). Insertion order is expiry order while
        # the TTL is fixed, so sweeping only ever looks at the front.
        self._local: "OrderedDict[str, Tuple[float, str]]" = OrderedDict()

    def _redis(self):
        if self._redis_override is not None:
            return self._redis_override
        return shared_redis_client()

    def _sweep_local(self, now: float) -> None:
        while self._local:
            key, (expires_at, _) = next(iter(self._local.items()))
            if expires_at > now:
                break
            self._local.pop(key, None)

    async def issue(
        self,
        user_id: int,
        session_uuid: str,
        channels: Optional[Iterable[str]] = None,
    ) -> str:
        """Mint a ticket and return it. The caller sends it to the client.

        Raises :class:`WsTicketStoreFull` when Redis is unavailable and the
        local map is full.
        """
        ticket = TICKET_PREFIX + secrets.token_urlsafe(_TICKET_BYTES)
        key = _ticket_key(ticket)
        now = self._clock()
        expires_at = now + self.ttl_seconds
        payload = json.dumps(
            {
                "user_id": int(user_id),
                "session_uuid": str(session_uuid),
                "channels": sorted(set(channels)) if channels is not None else None,
                "expires_at": expires_at,
            }
        )

        client = self._redis()
        if client is not None:
            try:
                await client.set(key, payload, ex=self.ttl_seconds, nx=True)
                return ticket
            except Exception as exc:
                logger.warning(
                    "WebSocket ticket store: Redis write failed (%s); "
                    "keeping the ticket in this process",
                    type(exc).__name__,
                )

        self._sweep_local(now)
        if len(self._local) >= MAX_LOCAL_TICKETS:
            raise WsTicketStoreFull()
        self._local[key] = (expires_at, payload)
        return ticket

    async def consume(self, ticket) -> Optional[WsTicketGrant]:
        """Redeem a ticket. Returns ``None`` if it is unknown, used or expired.

        The ticket is gone after this call whatever the outcome, so a second
        redemption of the same value always fails.
        """
        if not _looks_like_ticket(ticket):
            return None
        key = _ticket_key(ticket)
        now = self._clock()

        # Local first: it is only populated while Redis is unavailable, so in
        # the common case this is a dictionary miss. ``pop`` cannot interleave
        # with another coroutine, which is what makes the local map single-use.
        raw = None
        entry = self._local.pop(key, None)
        if entry is not None:
            raw = entry[1]
        else:
            client = self._redis()
            if client is not None:
                try:
                    raw = await client.getdel(key)
                except Exception as exc:
                    logger.warning(
                        "WebSocket ticket store: Redis read failed (%s); "
                        "refusing the ticket",
                        type(exc).__name__,
                    )
                    return None
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")

        try:
            data = json.loads(raw)
            expires_at = float(data["expires_at"])
            grant = WsTicketGrant(
                user_id=int(data["user_id"]),
                session_uuid=str(data["session_uuid"]),
                channels=(
                    frozenset(data["channels"])
                    if data.get("channels") is not None
                    else None
                ),
            )
        except (ValueError, KeyError, TypeError):
            logger.warning("WebSocket ticket store: unreadable ticket record")
            return None

        # Redis expires the key on its own; this check covers the local map,
        # which is only swept lazily.
        if expires_at <= now:
            return None
        return grant
