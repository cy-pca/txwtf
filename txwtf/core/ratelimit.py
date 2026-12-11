"""General-purpose request rate limiting.

The API previously had **no** built-in rate limiting (``docs/API_REFERENCE.md``
said "implement at reverse proxy level"), which left every unauthenticated
endpoint open to trivial denial of service: a single client could flood the
login form — where each attempt costs a deliberately expensive scrypt hash —
and starve legitimate users.

This module is the shared limiting primitive. It is deliberately transport
agnostic: :mod:`txwtf.api.ratelimit` maps HTTP routes onto the policies defined
here, and federation reuses the same counters for its per-peer budgets.

Design notes
------------

- **Two backends, one API.** When the cluster coordinator has a live Redis
  connection the counters live there, so every worker and node shares one
  budget. Otherwise an in-process sliding window is used. Production runs a
  single uvicorn process today, where the local window is exactly right, but
  ``docker-compose.cluster.yml`` runs several nodes, and there a purely local
  limiter silently multiplies the effective limit by N.
- **Fail closed to local, never fail open.** A Redis error falls back to the
  in-process window for that call rather than allowing the request: an attacker
  who can knock Redis over must not thereby switch limiting off entirely.
- **Bounded memory.** The local backend is keyed by attacker-controlled values
  (IP, username), so buckets are swept on a schedule; eviction on read alone
  leaves one empty key per distinct key ever seen, which is itself a slow
  memory exhaustion vector.
- **Monotonic clock.** Windows use :func:`time.monotonic` so a wall-clock jump
  (NTP correction) can neither extend nor collapse a window.
"""

import functools
import ipaddress
import logging
import os
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Deque, Dict, Iterable, Optional, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Policies
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RatePolicy:
    """A limit of ``limit`` requests per ``window_seconds``.

    ``burst_limit``/``burst_window_seconds`` optionally add a short-window cap
    on top, so a client may spend a generous hourly budget without being able
    to discharge all of it in one second.
    """

    name: str
    limit: int
    window_seconds: int
    burst_limit: Optional[int] = None
    burst_window_seconds: int = 10

    def windows(self) -> Iterable[Tuple[str, int, int]]:
        """Yield ``(suffix, limit, window)`` for every window to enforce."""
        yield "", self.limit, self.window_seconds
        if self.burst_limit is not None:
            yield "burst", self.burst_limit, self.burst_window_seconds


@dataclass(frozen=True)
class RateDecision:
    """The outcome of a limit check."""

    allowed: bool
    limit: int
    remaining: int
    retry_after: int
    policy: str

    @property
    def headers(self) -> Dict[str, str]:
        """Standard advertisement headers so clients can self-throttle."""
        out = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(max(0, self.remaining)),
            "X-RateLimit-Policy": self.policy,
        }
        if not self.allowed:
            out["Retry-After"] = str(max(1, self.retry_after))
        return out


# Default tiers. Chosen to be generous enough that ordinary use — including the
# SPA's own request pattern — never trips them, while still bounding a flood.
# Every value is overridable per deployment (see ``configure_policies``).
DEFAULT_POLICIES: Dict[str, RatePolicy] = {
    # Password/credential surfaces, per client address. Each attempt costs a
    # scrypt hash, so this is both the anti-credential-stuffing and the
    # anti-CPU-exhaustion budget.
    "auth_strict": RatePolicy("auth_strict", limit=10, window_seconds=60),
    # Device Authorization Grant polling at /oauth/token (RFC 8628 §3.4). A
    # device waiting for its user polls every 5s (12/min) for up to ten
    # minutes, which ``auth_strict`` would answer with 429 inside the first
    # minute -- and a generic RFC 8628 client treats a 429 as a failure, not as
    # "keep waiting". The protocol's own throttle is ``slow_down``, enforced
    # per device code in the handler; this tier only bounds a flood. A poll
    # with an unknown device code is refused before any secret is hashed, so
    # the looser budget is not a looser credential-guessing budget.
    "oauth_device_poll": RatePolicy(
        "oauth_device_poll", limit=60, window_seconds=60, burst_limit=20
    ),
    # Per *targeted account*, charged only on authentication FAILURE. This is
    # what stops a botnet grinding one account when no single address exceeds
    # its own budget. Deliberately well above ``auth_strict`` so that a single
    # address — capped at 10/min — cannot saturate a victim's budget on its
    # own and lock them out; it takes a genuinely distributed attack, which is
    # the case worth blocking.
    "auth_identifier": RatePolicy("auth_identifier", limit=50, window_seconds=60),
    # Endpoints that send mail or create accounts — abuse is someone else's
    # inbox, so these are tighter than the rest.
    "auth_email": RatePolicy("auth_email", limit=5, window_seconds=60),
    # New guest rows per client address (CALLS_AND_GUESTS.md, C1a). Charged
    # by /guest/login only when it is about to make a row, on top of the
    # route's auth_strict: a returning guest costs nothing here, while a
    # client minting device keys gets ten guests an hour.
    "guest_create": RatePolicy("guest_create", limit=10, window_seconds=3600),
    # Starting calls (POST /calls), per USER rather than per address
    # (CALLS_AND_GUESTS.md section 4): ringing is cheap to ask for and costly
    # to receive. On top of the per-address tiers.
    "calls_start": RatePolicy("calls_start", limit=10, window_seconds=60),
    "calls_start_guest": RatePolicy("calls_start_guest", limit=3, window_seconds=60),
    # Interactive search. Debounced typeahead legitimately fires several
    # requests per second while someone types, so this needs a real burst
    # allowance even though each query is comparatively costly.
    "search": RatePolicy("search", limit=120, window_seconds=60, burst_limit=20),
    # Outbound fetches, media processing, external API calls. The burst window
    # exists so a legitimate short loop (uploading a few files, fetching keys
    # for each member of a group) is not a hard stop.
    "expensive": RatePolicy("expensive", limit=60, window_seconds=60, burst_limit=20),
    # Ordinary authenticated mutations.
    "write": RatePolicy("write", limit=120, window_seconds=60, burst_limit=20),
    # Ordinary reads, including the public/unauthenticated ones.
    "read": RatePolicy("read", limit=300, window_seconds=60, burst_limit=60),
    # The public traffic figures (/stats/public): no login, served from a
    # 60 s cache, so a page or app needs about one a minute.
    "public_stats": RatePolicy(
        "public_stats", limit=30, window_seconds=60, burst_limit=10
    ),
    # Static assets and user media. A single feed page pulls one request per
    # post image plus one per avatar, so ordinary browsing legitimately bursts
    # to hundreds of requests in seconds — the ``read`` budget would reject
    # them and the page would render with broken images. These are served
    # straight off disk by StaticFiles and are cacheable, so they are cheap;
    # the budget exists only to bound a scraper.
    "asset": RatePolicy("asset", limit=1800, window_seconds=60, burst_limit=400),
    # Signed server-to-server federation traffic.
    "federation_s2s": RatePolicy("federation_s2s", limit=300, window_seconds=60),
    # WebSocket handshakes. Each one costs a JWT decode, a DB session, and a
    # permission lookup before any connection limit could apply, so the churn
    # itself needs bounding independently of how many end up held open.
    #
    # The burst MUST stay above WS_MAX_CONNECTIONS_PER_CLIENT below, or the
    # handshake window becomes the binding constraint and a legitimate client
    # opening its allowed number of connections (several browser tabs) is
    # rejected before ever reaching the concurrency cap. This limit is aimed at
    # connect/disconnect churn, not at normal fan-out.
    "ws_connect": RatePolicy("ws_connect", limit=90, window_seconds=60, burst_limit=30),
    # Messages on an established connection. The subscribe handler spawns an
    # asyncio task per channel, so an unbounded message loop is a task-growth
    # vector, not merely bandwidth.
    "ws_message": RatePolicy(
        "ws_message", limit=240, window_seconds=60, burst_limit=60
    ),
}

# Concurrent WebSocket connections held open. Anonymous clients are keyed by
# address; authenticated ones additionally by user id, so one account cannot
# open unlimited connections by moving between addresses.
WS_MAX_CONNECTIONS_PER_CLIENT = 10
WS_MAX_CONNECTIONS_PER_USER = 20

_policies: Dict[str, RatePolicy] = dict(DEFAULT_POLICIES)


def get_policy(name: str) -> RatePolicy:
    """Return the policy registered under ``name``."""
    return _policies[name]


def configure_policies(overrides: Dict[str, RatePolicy]) -> None:
    """Replace or add policies (deployment tuning / tests)."""
    _policies.update(overrides)


def reset_policies() -> None:
    """Restore the shipped defaults."""
    global _policies
    _policies = dict(DEFAULT_POLICIES)


# ---------------------------------------------------------------------------
# Enable/disable
# ---------------------------------------------------------------------------


def exempt_identities() -> frozenset:
    """Client identities that bypass rate limiting entirely.

    Read from ``TXWTF_RATE_LIMIT_EXEMPT_IPS`` (comma-separated). Empty by
    default, so this changes nothing unless a deployment opts in.

    The motivating case is a conformance or load run: the OpenID certification
    suite issues far more than ``auth_strict``'s 10 requests a minute against
    ``/oauth/token``, and raising that limit globally to accommodate it would
    permanently widen the credential-stuffing budget for everyone. Exempting
    the one address running the suite does not.

    Matched against the *resolved* client identity -- the same value the
    bucket key is derived from -- so an entry means the same thing whether or
    not the deployment sits behind a proxy. An entry is an address, matched
    exactly, or a network in CIDR form (``2001:db8:1:2::/64``), matched by
    containment; :func:`is_exempt` does the matching.
    """
    raw = os.environ.get("TXWTF_RATE_LIMIT_EXEMPT_IPS", "")
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


#: The widest network an exemption entry may name, per IP version. A shorter
#: prefix is almost certainly a typo (``203.0.113.7/0``) and would switch
#: limiting off for a large part of the internet, so it is ignored.
EXEMPT_MIN_PREFIX = {4: 16, 6: 32}


@functools.lru_cache(maxsize=8)
def _exempt_rules(raw: str):
    """``TXWTF_RATE_LIMIT_EXEMPT_IPS`` parsed: (plain strings, addresses,
    networks). Cached by the raw value, so each ignored entry is logged once.
    """
    strings, addresses, networks = set(), set(), []
    for entry in (part.strip() for part in raw.split(",")):
        if not entry:
            continue
        if "/" in entry:
            try:
                net = ipaddress.ip_network(entry, strict=True)
            except ValueError:
                logger.warning(
                    "Ignoring rate-limit exemption %r: not a network address "
                    "(host bits set, or not a CIDR)",
                    entry,
                )
                continue
            if net.prefixlen < EXEMPT_MIN_PREFIX[net.version]:
                logger.warning(
                    "Ignoring rate-limit exemption %r: wider than /%d",
                    entry,
                    EXEMPT_MIN_PREFIX[net.version],
                )
                continue
            networks.append(net)
            continue
        try:
            addresses.add(_unmapped(ipaddress.ip_address(entry)))
        except ValueError:
            strings.add(entry)
    return frozenset(strings), frozenset(addresses), tuple(networks)


def is_exempt(identity: str) -> bool:
    """Whether ``identity`` is covered by ``TXWTF_RATE_LIMIT_EXEMPT_IPS``.

    An address entry matches only that address (in any spelling of it, so
    ``2001:DB8::1`` matches ``2001:db8::1``); it never matches a neighbour by
    prefix. A CIDR entry matches every address inside it, which is how an
    IPv6 client, whose address changes within its /64, is exempted. A CIDR
    entry must have no host bits set and be at least a /16 (IPv4) or a /32
    (IPv6); any other is ignored and logged. Entries that parse as neither
    are compared as plain strings.
    """
    raw = os.environ.get("TXWTF_RATE_LIMIT_EXEMPT_IPS", "")
    if not raw.strip():
        return False
    strings, addresses, networks = _exempt_rules(raw)
    if identity in strings:
        return True
    try:
        ip = _unmapped(ipaddress.ip_address(identity))
    except ValueError:
        return False
    return ip in addresses or any(ip in net for net in networks)
    if identity in entries:
        return True
    try:
        ip = _unmapped(ipaddress.ip_address(identity))
    except ValueError:
        return False
    for entry in entries:
        try:
            if "/" in entry:
                if ip in ipaddress.ip_network(entry, strict=False):
                    return True
            elif ip == _unmapped(ipaddress.ip_address(entry)):
                return True
        except (ValueError, TypeError):
            continue
    return False


def rate_limiting_enabled() -> bool:
    """Whether limiting is active for this process.

    Enabled by default. ``TXWTF_RATE_LIMIT_ENABLED`` force-toggles it either
    way; without that override it is switched off under the test suite, where
    repeated logins would otherwise start returning 429 and make unrelated
    tests flaky. Tests that exercise the limiter set the variable explicitly.
    """
    flag = os.environ.get("TXWTF_RATE_LIMIT_ENABLED")
    if flag is not None:
        return flag.strip().lower() in ("1", "true", "yes", "on")
    if os.environ.get("TXWTF_TEST_MODE", "0") == "1":
        return False
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    return True


# ---------------------------------------------------------------------------
# Client identity — trusted-proxy aware
# ---------------------------------------------------------------------------

# Networks whose ``X-Forwarded-For`` we believe when no explicit list is
# configured: loopback and RFC1918/unique-local. A reverse proxy or sidecar
# reaches the app from one of these; a client on the public internet does not,
# so its forged header is ignored and its real peer address is used instead.
# (An IPv4-mapped peer, ``::ffff:10.0.0.5`` from a dual-stack socket, is
# checked as its IPv4 address.) IPv6 link-local (fe80::/10) is deliberately
# not a default: any neighbour on the proxy's segment has such an address
# without routing, so trusting it would let that neighbour name any client.
# A deployment whose proxy reaches the app over link-local lists it in
# ``TXWTF_TRUSTED_PROXIES``.
_DEFAULT_TRUSTED_PROXY_NETS = (
    "127.0.0.0/8",
    "::1/128",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "fc00::/7",
)

#: IPv6 clients are charged by this prefix rather than by address. An IPv6
#: host normally holds a whole /64 (SLAAC and privacy addresses rotate within
#: it), so per-address buckets would give one client 2^64 of them.
IPV6_CLIENT_PREFIX = 64


def _unmapped(ip):
    """``ip`` itself, or the IPv4 address an IPv4-mapped IPv6 address holds."""
    mapped = getattr(ip, "ipv4_mapped", None)
    return mapped if mapped is not None else ip


def _normalized(addr: str) -> str:
    """``addr`` with an IPv4-mapped IPv6 address written as its IPv4 address.

    A dual-stack listener reports IPv4 peers as ``::ffff:a.b.c.d``; writing
    them as ``a.b.c.d`` keeps one client one identity on either kind of
    socket. Anything that isn't an IP address comes back unchanged.
    """
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return addr
    mapped = getattr(ip, "ipv4_mapped", None)
    return str(mapped) if mapped is not None else addr


def client_bucket(identity: str) -> str:
    """The address group a client's budgets and counts are keyed on.

    IPv4 addresses are their own group. An IPv6 address is grouped by its
    :data:`IPV6_CLIENT_PREFIX` (``2001:db8:1:2::/64``), because a single host
    can use any address in its /64 and per-address keys would let it reset
    every limit by changing address. IPv4-mapped addresses count as IPv4.
    Values that aren't addresses (``unknown``) come back unchanged.
    """
    try:
        ip = _unmapped(ipaddress.ip_address(identity))
    except ValueError:
        return identity
    if ip.version == 4:
        return str(ip)
    return str(
        ipaddress.IPv6Network(
            (
                int(ip) >> (128 - IPV6_CLIENT_PREFIX) << (128 - IPV6_CLIENT_PREFIX),
                IPV6_CLIENT_PREFIX,
            )
        )
    )


def truncated_address(addr: str, v4_prefix: int = 24, v6_prefix: int = 48) -> str:
    """``addr`` cut to its network (``203.0.113.0/24``, ``2001:db8:1::/48``).

    For records kept for a while where the full address isn't needed. Values
    that aren't addresses come back unchanged.
    """
    try:
        ip = _unmapped(ipaddress.ip_address(addr))
    except ValueError:
        return addr
    bits = ip.max_prefixlen
    prefix = v4_prefix if ip.version == 4 else v6_prefix
    net = int(ip) >> (bits - prefix) << (bits - prefix)
    return str(ipaddress.ip_network((net, prefix)))


def _parse_networks(raw: str) -> Tuple[ipaddress._BaseNetwork, ...]:
    nets = []
    for chunk in raw.split(","):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            nets.append(ipaddress.ip_network(chunk, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid trusted-proxy network %r", chunk)
    return tuple(nets)


def _trusted_networks() -> Tuple[ipaddress._BaseNetwork, ...]:
    raw = os.environ.get("TXWTF_TRUSTED_PROXIES")
    if raw is not None:
        return _parse_networks(raw)
    return _parse_networks(",".join(_DEFAULT_TRUSTED_PROXY_NETS))


def _is_trusted(addr: str, nets: Tuple[ipaddress._BaseNetwork, ...]) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    unmapped = _unmapped(ip)
    return any(ip in net or unmapped in net for net in nets)


def _unbracketed(entry: str) -> str:
    """``[v6]`` or ``[v6]:port`` as ``v6``; anything else unchanged."""
    if entry.startswith("["):
        end = entry.find("]")
        if end > 0 and (end == len(entry) - 1 or entry[end + 1] == ":"):
            return entry[1:end]
    return entry


def client_identity(peer: Optional[str], forwarded_for: Optional[str]) -> str:
    """Resolve the address to charge a request to.

    Every consumer of a client address uses this rule: the rate limiter, the
    request log, the country policy, and :func:`txwtf.core.remote_addr` (login
    and session records, system logs). The left-most ``X-Forwarded-For`` entry
    is whatever the client sent, and the nginx configs in this repo use
    ``$proxy_add_x_forwarded_for``, which *appends* the observed peer to
    whatever the client supplied, so the real client address is the right-most
    entry, not the first.

    The rule here: only consider ``X-Forwarded-For`` at all when the immediate
    peer is a trusted proxy, then walk the chain right-to-left and take the
    first address that is not itself a trusted proxy. That yields the real
    client for any number of chained proxies and is unspoofable from outside.

    The address comes back as written, except that an IPv4-mapped IPv6
    address (``::ffff:203.0.113.7``, how a dual-stack socket reports an IPv4
    peer) is written as its IPv4 address, and a bracketed IPv6 entry in the
    header (``[2001:db8::1]`` or ``[2001:db8::1]:443``) loses its brackets
    and port. Budgets group IPv6 clients by /64 on top of this; see
    :func:`client_bucket`.
    """
    peer = _normalized((peer or "").strip())
    nets = _trusted_networks()
    if not peer or not _is_trusted(peer, nets):
        # Direct connection (or an untrusted peer): only the socket address is
        # trustworthy. Ignore any forwarded header entirely.
        return peer or "unknown"

    for candidate in reversed([p.strip() for p in (forwarded_for or "").split(",")]):
        if not candidate:
            continue
        candidate = _normalized(_unbracketed(candidate))
        if _is_trusted(candidate, nets):
            continue  # another hop in our own infrastructure
        try:
            ipaddress.ip_address(candidate)
        except ValueError:
            continue  # junk entry, keep walking
        return candidate

    # Everything in the chain was trusted infrastructure (or the header was
    # absent/garbage): charge the proxy itself.
    return peer


# ---------------------------------------------------------------------------
# Local (in-process) sliding-window backend
# ---------------------------------------------------------------------------

_local_buckets: Dict[str, Deque[float]] = defaultdict(deque)
_last_sweep = 0.0
_SWEEP_INTERVAL_SECONDS = 60.0


def _sweep_locals(now: float, horizon: float) -> None:
    """Drop fully-aged buckets so the key space stays bounded."""
    for key, bucket in list(_local_buckets.items()):
        cutoff = now - horizon
        while bucket and bucket[0] <= cutoff:
            bucket.popleft()
        if not bucket:
            _local_buckets.pop(key, None)


def _check_local(
    key: str, limit: int, window: int, now: float
) -> Tuple[bool, int, int]:
    """Sliding window over timestamps. Returns (allowed, used, retry_after)."""
    global _last_sweep
    if now - _last_sweep >= _SWEEP_INTERVAL_SECONDS:
        _last_sweep = now
        _sweep_locals(now, horizon=max(window, _SWEEP_INTERVAL_SECONDS))

    bucket = _local_buckets[key]
    cutoff = now - window
    while bucket and bucket[0] <= cutoff:
        bucket.popleft()

    if len(bucket) >= limit:
        retry_after = int(max(1, window - (now - bucket[0])))
        return False, len(bucket), retry_after

    bucket.append(now)
    return True, len(bucket), 0


def reset_state() -> None:
    """Clear all local counters and gauges (tests)."""
    global _last_sweep
    _local_buckets.clear()
    _gauges.clear()
    _last_sweep = 0.0


# ---------------------------------------------------------------------------
# Concurrency gauges (long-lived resources, e.g. WebSocket connections)
# ---------------------------------------------------------------------------

# Rate windows answer "how many requests recently"; a long-lived connection
# needs "how many are open right now", which is a gauge that goes up and down.
#
# Deliberately process-local even when Redis is available. A shared counter
# would be incremented on connect and decremented on disconnect, so any process
# that dies with connections open leaks its slots permanently — the limit
# ratchets down until nobody can connect, converting a crash into an outage.
# Per-process state cannot leak across a restart. In a multi-node deployment
# each node enforces its own cap, so the effective total is nodes × limit,
# which is a safe direction to be wrong in.
_gauges: Dict[str, int] = defaultdict(int)


def acquire_slot(key: str, limit: int) -> bool:
    """Take one concurrency slot for ``key``; False when already at ``limit``.

    Callers MUST pair a True result with :func:`release_slot` in a ``finally``,
    or the slot leaks for the lifetime of the process.
    """
    if not rate_limiting_enabled():
        return True
    if _gauges[key] >= limit:
        return False
    _gauges[key] += 1
    return True


def release_slot(key: str) -> None:
    """Return a slot taken by :func:`acquire_slot`."""
    current = _gauges.get(key)
    if current is None:
        return
    if current <= 1:
        # Drop the key entirely rather than leaving a zero behind: these are
        # keyed by client address, so keeping every address ever seen is an
        # unbounded memory vector.
        _gauges.pop(key, None)
    else:
        _gauges[key] = current - 1


def gauge_value(key: str) -> int:
    """Current number of held slots (diagnostics and tests)."""
    return _gauges.get(key, 0)


# ---------------------------------------------------------------------------
# Redis backend
# ---------------------------------------------------------------------------

# Atomic increment-and-expire. Setting the TTL only when the counter is created
# keeps it a true fixed window; refreshing it on every hit would mean a client
# that keeps knocking never sees the window roll over.
_INCR_SCRIPT = """
local current = redis.call('INCR', KEYS[1])
if current == 1 then
  redis.call('PEXPIRE', KEYS[1], ARGV[1])
end
return {current, redis.call('PTTL', KEYS[1])}
"""


def _redis_client():
    """Return the shared Redis client, or None when unavailable."""
    try:
        from txwtf.core.cluster import get_cluster

        cluster = get_cluster()
    except Exception:
        return None
    return getattr(cluster, "redis", None)


async def _check_redis(
    client, key: str, limit: int, window: int
) -> Optional[Tuple[bool, int, int]]:
    """Fixed-window counter in Redis. None means "backend unusable"."""
    try:
        current, pttl = await client.eval(_INCR_SCRIPT, 1, key, str(window * 1000))
    except Exception as exc:
        logger.warning("Rate-limit Redis backend failed (%s); using local window", exc)
        return None
    retry_after = int(max(1, (pttl or 0) / 1000.0))
    if current > limit:
        return False, int(current), retry_after
    return True, int(current), 0


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

_KEY_PREFIX = "txwtf:rl"


async def check_rate_limit(
    key: str, policy: RatePolicy, *, cost: int = 1
) -> RateDecision:
    """Charge ``key`` one request against ``policy`` and return the decision.

    ``key`` should already encode everything that scopes the budget — the
    policy name is added here, so callers pass e.g. the client address or
    ``"user:42"``. Every window in the policy is checked; the first one that
    rejects wins, and its ``Retry-After`` is reported.
    """
    if not rate_limiting_enabled():
        return RateDecision(True, policy.limit, policy.limit, 0, policy.name)

    now = time.monotonic()
    client = _redis_client()
    worst_remaining = policy.limit

    for suffix, limit, window in policy.windows():
        scoped = (
            f"{_KEY_PREFIX}:{policy.name}:{suffix}:{key}"
            if suffix
            else (f"{_KEY_PREFIX}:{policy.name}:{key}")
        )
        result = None
        if client is not None:
            result = await _check_redis(client, scoped, limit, window)
        if result is None:
            # No Redis, or Redis just failed: fall back to the local window.
            # Never fall open — an attacker who can break Redis would otherwise
            # be turning the limiter off.
            result = _check_local(scoped, limit, window, now)

        allowed, used, retry_after = result
        if not allowed:
            return RateDecision(False, limit, 0, retry_after, policy.name)
        worst_remaining = min(worst_remaining, max(0, limit - used))

    return RateDecision(True, policy.limit, worst_remaining, 0, policy.name)


async def peek_rate_limit(key: str, policy: RatePolicy) -> int:
    """Return how many requests ``key`` has used in the main window.

    Read-only: unlike :func:`check_rate_limit` this does not charge a request.
    Used where a budget must be *enforced* before the work happens but only
    *charged* afterwards depending on the outcome (see the failure-only
    accounting on auth identifiers in :mod:`txwtf.api.ratelimit`).

    Falls back to the local counters when Redis is absent or errors, matching
    where :func:`check_rate_limit` would have recorded the request.
    """
    scoped = f"{_KEY_PREFIX}:{policy.name}:{key}"
    client = _redis_client()
    if client is not None:
        try:
            value = await client.get(scoped)
            return int(value) if value else 0
        except Exception:
            # Redis unusable: check_rate_limit would have counted this key
            # locally, so read the local bucket rather than reporting zero.
            pass
    bucket = _local_buckets.get(scoped)
    if not bucket:
        return 0
    cutoff = time.monotonic() - policy.window_seconds
    return sum(1 for stamp in bucket if stamp > cutoff)


async def over_limit(key: str, policy: RatePolicy) -> bool:
    """Whether ``key`` has already exhausted ``policy``'s main window."""
    if not rate_limiting_enabled():
        return False
    return (await peek_rate_limit(key, policy)) >= policy.limit
