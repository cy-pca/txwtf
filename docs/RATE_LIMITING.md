# Rate Limiting

TX.WTF enforces per-client request budgets in the application itself. Before
this existed the API had no limiting at all and the guidance was "do it at the
reverse proxy" — which meant every unauthenticated endpoint was one script away
from denying service to real users, and the login form was the cheapest lever
of all (each attempt costs a deliberately expensive scrypt hash).

> Limiting is **on by default** with deliberately generous limits. Ordinary
> use — including the SPA's own traffic — should never see a `429`.

## Contents

- [How it works](#how-it-works)
- [Tiers](#tiers)
- [What each route gets](#what-each-route-gets)
- [WebSockets](#websockets)
- [Responses and headers](#responses-and-headers)
- [Client identity and proxies](#client-identity-and-proxies)
- [Configuration](#configuration)
- [Operating it](#operating-it)
- [Extending it](#extending-it)
- [Gotchas](#gotchas)

## How it works

One ASGI middleware (`txwtf.api.ratelimit.RateLimitMiddleware`) runs in front of
every request. It resolves the request to a **tier**, charges the request
against that tier's budget, and either passes it through or returns `429`.

It is registered **last**, which in Starlette means it runs **first** on the way
in — a flood is rejected before it costs a request-log write, a session lookup,
or a password hash.

Counting happens in `txwtf.core.ratelimit`, which has two interchangeable
backends:

| Backend | When | Semantics |
| --- | --- | --- |
| **Redis** | The cluster coordinator has a live connection (`TXWTF_CLUSTER_MODE=1`) | Fixed window, atomic `INCR` + `PEXPIRE` in one Lua call. Shared across every worker and node. |
| **In-process** | Otherwise (the default single-process deployment) | Sliding window over request timestamps. Accurate, but per-process. |

If Redis errors mid-request the limiter **falls back to the local window**, not
to allowing the request: someone who can knock Redis over must not thereby turn
limiting off.

## Tiers

| Tier | Limit | Burst | Applies to |
| --- | --- | --- | --- |
| `auth_strict` | 10/min | — | Password and token surfaces, **per client address** |
| `oauth_device_poll` | 60/min | 20/10s | Device-code polls at `/oauth/token` (RFC 8628) |
| `auth_identifier` | 50/min | — | Password surfaces, **per targeted account**, failures only |
| `auth_email` | 5/min | — | Endpoints that send mail or create accounts |
| `guest_create` | 10/hour | — | New guest rows, **per client address**, charged by `/guest/login` only when it makes one (not by `/guest/login/hub`, whose caller is a hub's service account) |
| `calls_start` | 10/min | — | Starting calls (`POST /calls`), **per account** |
| `calls_start_guest` | 3/min | — | Starting calls, **per guest** |
| `search` | 120/min | 20/10s | Interactive search (debounced typeahead) |
| `expensive` | 60/min | 20/10s | Outbound fetches, media processing, external APIs |
| `write` | 120/min | 20/10s | Authenticated mutations (default for non-GET) |
| `read` | 300/min | 60/10s | Reads (default for GET/HEAD/OPTIONS) |
| `asset` | 1800/min | 400/10s | Static files, user media, image/blob GETs |
| `federation_s2s` | 300/min | — | Signed server-to-server traffic |

The burst window is a second, shorter cap layered on the main one, so a client
can hold a generous per-minute budget without discharging it all at once.

### Why `auth_identifier` works the way it does

Two properties matter, and they pull against each other:

- **It must stop distributed stuffing.** A botnet defeats any per-address
  limit, but every request still targets one account — so the per-account
  budget is the only thing that catches it.
- **It must not become an account-lockout weapon.** If an attacker could spend
  a victim's budget, ~10 requests a minute from a single host would deny that
  victim (or an admin) login indefinitely.

Both hold because the budget is **charged only on authentication failure**, and
is **well above the per-address budget**. A legitimate owner's correct password
costs them nothing, and a single address — itself capped at 10/min — cannot
saturate a victim's 50/min account budget on its own. Doing so takes a
genuinely distributed attack, which is exactly the case worth blocking.

Requests whose body cannot be parsed for an identifier (unknown content type,
oversized, malformed) are charged to a shared penalty bucket rather than
skipped — otherwise "send it as `application/JSON`" or "pad the JSON with
whitespace" would be a free lane around the whole mechanism.

The second step of an email-2FA login (`/user/login/2fa`, `/oauth/authorize/2fa`)
carries no username, only the opaque `challenge` handle from the password
step. That handle is bound to exactly one user and one password-verified
attempt, so it is charged as the identifier: wrong-code guesses against one
challenge from many addresses still land on a single budget, without the
middleware having to look the challenge up in the database. (The core also
burns a challenge after 5 wrong codes and 5 minutes.) Note that the
identifier budget is only charged on a failure status: `POST /user/login/2fa`
answers `400` to a wrong code and is charged, whereas the server-rendered
`/oauth/authorize/2fa` re-renders the code form with `200` (like
`/oauth/authorize/login` does for a wrong password) and so only draws on the
per-address `auth_strict` budget plus the core's 5-attempt burn.

## What each route gets

Rather than decorating ~559 route handlers, one table in
[`txwtf/api/ratelimit.py`](../txwtf/api/ratelimit.py) maps paths to tiers. That
makes "what is unprotected?" answerable by reading one file, and — importantly —
**anything not listed still gets a default tier by HTTP method**, so a newly
added endpoint is protected even if whoever added it never read this document.

Highlights:

- `auth_strict`: `/user/login`, `/user/login/2fa`, `/user/login/oidc`,
  `/oauth/authorize/login`, `/oauth/authorize/2fa`, `/oauth/token`,
  `/oauth/device_authorization`, `POST /oauth/device` (the user-code entry,
  which is what makes an 8-character code safe), `/user/password/reset/confirm`,
  `/email/verify`, `/invite/validate/*`, and guest sign-in: `/guest/challenge`,
  `/guest/login` and `/guest/merge`. `/guest/login/hub` stays on `write`: it
  takes no credential, its caller is a hub's signed-in service account, and a
  hub signs all its NMDC clients in from one address
- `oauth_device_poll`: `POST /oauth/token` whose form body is a
  `grant_type=urn:ietf:params:oauth:grant-type:device_code` poll. The only
  rule chosen by body rather than path: a device polls every 5 seconds for up
  to ten minutes, which `auth_strict` would turn into a 429 a generic RFC 8628
  client treats as failure. The handler's `slow_down` paces each device code,
  and an unknown device code is refused before any client secret is hashed,
  so the looser budget buys no extra credential guessing.
- `auth_email`: `/user/register`, `/user/password/reset/request`,
  `/email/verify/send`, `/email/test/*`
- `search`: `/search*`
- `expensive`: `/social/posts` (POST), `/social/links*`, uploads,
  `/mail/*` **writes**, `/webhooks/*`, `/billing/*`
- `read`: `/mail/*` **reads** and `/e2ee/keys/*` reads — these are ordinary
  browsing, and the cost driver is the write side
- `asset`: `/static/*`, `/assets/*`, the configured media mount, and public
  image/blob GETs (`/social/emojis/{id}/image`, `/site/logo*/file`,
  `/media/encrypted/*`, `/federation/media/blob/*`)
- **Exempt entirely**: `/health`, `/healthz`, `/readyz`, `/favicon.ico`

A test drives every rule pattern against the app's real route table, so a rule
that matches no live route fails CI. That matters: a typo'd pattern is not a
harmless no-op, it silently leaves an endpoint on the generic default (a
mail-sending route sat at 120/min that way).

WebSocket connections do not pass through this middleware (it only handles the
`http` scope) — they are limited separately, see
[WebSockets](#websockets).

## WebSockets

`/ws/*` connections never reach the HTTP middleware, so they are admitted by
`WebSocketGuard` instead. Three limits, bounding three different resources:

| Limit | Default | Why |
| --- | --- | --- |
| Handshake rate | 90/min, burst 30 | Connecting costs a JWT decode, a DB session and a permission lookup — even if the socket is dropped immediately |
| Concurrent connections | 20 per authenticated user; 10 per address when anonymous | The resource actually being exhausted; each connection runs an asyncio task per subscribed channel |
| Message rate | 240/min, burst 60 | An open connection is otherwise an unbounded loop, and `subscribe` spawns a task per channel |
| Channels per connection | 100 | One asyncio task is spawned per subscribed channel |

The channel cap is enforced at **connect** as well as on `subscribe`. That
matters because the allow-list contains a wildcard (`events.user.*.status`)
which matches unboundedly many channels, so an uncapped `channels` query
parameter would let one connection spawn thousands of tasks — bypassing the
subscribe-path cap entirely.

A throttled socket is closed with application code **4029** and a reason
string, matching the 4xxx convention already used here (4003 = no valid
channels).

**Authenticated connections are keyed on the user, not the address.** Keying
on the address alone would give an office, a university, or a carrier-grade NAT
— thousands of mobile subscribers behind one IPv4 address — a single
10-connection budget between them, which denies service to ordinary users
rather than defending against anyone. A logged-in user is a far better
identity, and creating accounts to multiply the budget is itself rate limited.
Anonymous connections keep the per-address cap because nothing better exists.

The handshake burst is deliberately kept *above* the concurrency cap — if it
were lower it would become the binding constraint and a legitimate multi-tab
user would be rejected before reaching the number of connections they are
allowed to hold.

**Concurrency is counted per process, on purpose.** A shared counter would be
incremented on connect and decremented on disconnect, so a process that dies
with connections open leaks those slots permanently — the cap ratchets down
until nobody can connect, turning a crash into an outage. Process-local state
cannot survive a restart. Across multiple nodes the effective total is
`nodes × limit`, which is the safe direction to be wrong in.

## Responses and headers

Every limited response advertises the budget:

```
X-RateLimit-Limit: 300
X-RateLimit-Remaining: 297
X-RateLimit-Policy: read
```

A rejection is `429` with `Retry-After` (seconds) so well-behaved clients back
off instead of hammering:

```json
{
  "detail": "Too many requests. Please slow down and try again in a moment.",
  "retry_after": 42
}
```

## Client identity and proxies

**This is the part that decides whether the limiter works at all.**

Requests are charged to an address resolved by
`txwtf.core.ratelimit.client_identity`. The same function resolves the address
in the request log, the country policy, and `txwtf.core.remote_addr` (session
and last-login records, system logs). It never takes the *left-most*
`X-Forwarded-For` entry: that entry is whatever the client sent, so a caller
could rotate a forged header per request. It is also wrong for this repo's nginx
configs, which use `$proxy_add_x_forwarded_for` — that **appends** the observed
peer, making the real client the *right-most* entry.

The rule:

1. If the immediate peer is **not** a trusted proxy, ignore `X-Forwarded-For`
   entirely and use the socket address. A client on the internet cannot forge
   its own TCP source address, so this is unspoofable.
2. If the peer **is** trusted, walk the forwarded chain right-to-left and take
   the first address that is not itself a trusted proxy.

Trusted proxies default to loopback and RFC1918/unique-local ranges — a
sidecar or reverse proxy reaches the app from one of those; a public client
does not. Override with `TXWTF_TRUSTED_PROXIES`. IPv6 link-local (`fe80::/10`)
is not a default: any neighbour on the proxy's network segment has such an
address without routing, so trusting it would let that neighbour name any
client. A proxy that reaches the app over link-local is listed explicitly. A peer
that a dual-stack socket reports as an IPv4-mapped address (`::ffff:10.0.0.5`)
is checked, and recorded, as its IPv4 address (`10.0.0.5`). A bracketed IPv6
entry in the header (`[2001:db8::1]`, with or without a port) is read as the
address inside the brackets.

### IPv6 clients are grouped by /64

Budgets are keyed by `txwtf.core.ratelimit.client_bucket`, not by the bare
address. An IPv4 address is its own bucket. An IPv6 address shares a bucket
with the rest of its /64 (`ip:2001:db8:1:2::/64`): a single host can use any
address in its /64, and privacy addresses rotate within it, so per-address
buckets would let one client reset every limit by changing address. This
applies to the HTTP tiers, guest creation and the WebSocket handshake,
connection and message budgets. The request log and session records still
hold the full address.

The same grouping counts distinct clients for the public statistics.

Auth endpoints are additionally charged **per targeted account** on the
`auth_identifier` tier — see [why it works the way it
does](#why-auth_identifier-works-the-way-it-does). Every identifier-looking
field in the body is charged, not just the first one found: route handlers bind
different field names (the reset models take `email` and ignore extras), so
first-match precedence would let an injected junk `username` shadow the real
target.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `TXWTF_RATE_LIMIT_ENABLED` | *(on)* | `0`/`false` disables limiting; `1`/`true` force-enables it (including under tests) |
| `TXWTF_TRUSTED_PROXIES` | loopback + RFC1918 + ULA | Comma-separated CIDRs whose `X-Forwarded-For` is believed |
| `TXWTF_RATE_LIMIT_EXEMPT_IPS` | *(empty)* | Comma-separated addresses (matched exactly) or CIDRs (matched by containment, e.g. a client's IPv6 `/64`) that bypass limiting. A CIDR must have no host bits set and be at least a /16 (IPv4) or a /32 (IPv6); any other is ignored, with a warning in the log |
| `TXWTF_STORAGE_URL` | `/uploads` | Media mount; also determines which prefix gets the `asset` tier |
| `TXWTF_CLUSTER_MODE` | *(off)* | When on (with `TXWTF_REDIS_URL`), counters are shared via Redis |

Limits themselves are tuned in code via `configure_policies()`:

```python
from txwtf.core.ratelimit import RatePolicy, configure_policies

configure_policies({
    "auth_strict": RatePolicy("auth_strict", limit=20, window_seconds=60),
})
```

Limiting is automatically **disabled under pytest** unless
`TXWTF_RATE_LIMIT_ENABLED=1`, so repeated logins in unrelated tests cannot
start returning `429` and make the suite flaky.

## Operating it

Rejections are logged at `WARNING` with the method, path, policy, and resolved
client address:

```
Rate limit exceeded: POST /user/login (policy=auth_strict, client=203.0.113.7)
```

A sudden run of these against `auth_strict` from many addresses but one
username is credential stuffing; the same from one address across many
usernames is enumeration. Both are worth alerting on.

If legitimate users report `429`s, check in this order:

1. **Is the client identity resolving correctly?** If every request is being
   charged to your proxy's address, all users share one bucket and the site
   locks itself. Confirm the proxy sets `X-Forwarded-For` and that its address
   is inside `TXWTF_TRUSTED_PROXIES`.
2. **Which tier?** The `X-RateLimit-Policy` header on the response names it.
3. **Raise that tier** with `configure_policies`, or set
   `TXWTF_RATE_LIMIT_ENABLED=0` as an emergency stop.

## Extending it

To limit a new route more strictly than its method default, add one row to
`_RULES` in `txwtf/api/ratelimit.py`:

```python
_rule(r"^/my/expensive/thing", "expensive", ("POST",)),
```

Rules are matched in order, most specific first. To charge something on a
dimension other than the client address, call the core directly:

```python
from txwtf.core.ratelimit import check_rate_limit, get_policy

decision = await check_rate_limit(f"peer:{domain}", get_policy("federation_s2s"))
if not decision.allowed:
    raise SomeError(retry_after=decision.retry_after)
```

## Gotchas

**The two backends have slightly different window semantics.** Redis uses a
fixed window, so a client can send a full budget at the end of one window and
another at the start of the next — a 2× burst across the boundary. The local
backend is a true sliding window and has no such edge. Both enforce the same
count within a window.

**Redis runs with `allkeys-lru` in the shipped compose file**, so counters can
be evicted under memory pressure. A missing key reads as "no history", which
means limiting degrades toward permissive rather than locking anyone out.

**Per-process by default.** With `TXWTF_CLUSTER_MODE` off, each process has its
own counters. Production runs a single uvicorn process today, so this is
exactly right — but if you scale to multiple workers or nodes without enabling
cluster mode, the effective limit multiplies by the number of processes.

**A rejected request still consumes its main-window budget** when the burst
window is what rejected it. This makes a sustained flood back off harder, but
it means `X-RateLimit-Remaining` can drain during a burst rejection.

**A sufficiently distributed attacker can still throttle one account.** The
per-account budget is charged on failures only and sized so no single address
can exhaust it (see [above](#why-auth_identifier-works-the-way-it-does)), but
an attacker with enough distinct addresses can still burn a victim's 50/min.
That is inherent to per-account limiting; the account is never disabled or
locked, so it clears when the window rolls. Watch the logs for many addresses
failing against one username, and prefer raising `auth_identifier` over
removing it — dropping the per-account key hands credential stuffing a free
pass.
