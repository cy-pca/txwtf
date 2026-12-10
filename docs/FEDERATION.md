# Federation (as-built)

TX.WTF federation lets independent TX.WTF deployments ("domains") discover each
other, exchange signed content, maintain a web of trust, and move value across
domain boundaries. This is the **operator-facing** guide to the federation
features that are implemented today. Federation shipped in full; the roadmap
item is [retired to a stub](roadmap/FEDERATION.md) and the original phased
design plan, threat model, and gap analysis are preserved in git history.

> Federation is **disabled by default**. Nothing federates until an operator
> sets the local domain and enables it.

## Contents

- [Concepts](#concepts)
- [Enabling federation](#enabling-federation)
- [Identity & discovery](#identity--discovery)
- [Peers & the web of trust](#peers--the-web-of-trust)
- [Content propagation & caching](#content-propagation--caching)
- [Subscriptions and the federated timeline](#subscriptions-and-the-federated-timeline)
- [Cross-domain value transfer](#cross-domain-value-transfer)
- [Currency swaps](#currency-swaps)
- [Reserve (correspondent) accounts](#reserve-correspondent-accounts)
- [Network messaging & notifications](#network-messaging--notifications)
- [Federated search](#federated-search)
- [Federated authentication](#federated-authentication)
- [Admin API reference](#admin-api-reference)
- [Server-to-server (S2S) endpoints](#server-to-server-s2s-endpoints)
- [Settings & tuning knobs](#settings--tuning-knobs)
- [Security model](#security-model)
- [Testing & verification](#testing--verification)

## Concepts

| Term | Meaning |
| --- | --- |
| **Domain** | A single TX.WTF deployment identified by its home domain (e.g. `tx.wtf`). |
| **Peer** | Another domain this instance has registered and assigned a trust level. |
| **Object-ID** | Globally-unique, immutable id of a federated object: `<origin-domain>/<type>/<uuid>`. |
| **Envelope** | A signed JSON message carrying an activity (`Create`/`Update`/`Delete`/`Transfer`/…) plus Usenet-style routing headers (`path`, `hops`, `ttl`) and an integrity `digest`. |
| **Effective trust** | A `0..1` score per peer combining observed behavior (uptime, latency, signature failures, abuse, rate violations) and transitive peer-of-peer assertions. |
| **Reserve account** | A correspondent (nostro/vostro) bank account per `(peer, currency)` used to settle cross-domain value. |

All envelopes are signed with the origin domain's **Ed25519** key. Authenticated
server-to-server requests carry a detached request signature (RFC 9421-lite)
over the HTTP method, path, timestamp, and body digest.

## Enabling federation

Federation state is stored in the `federation.*` settings (`state_node`) and can be driven by environment
variables or the admin API.

Environment (bootstrap):

```bash
TXWTF_LOCAL_DOMAIN=tx.wtf
TXWTF_FEDERATION_ENABLED=1
```

Or via the admin API (requires the `FederationAdmin` permission):

```bash
# Set the home domain and turn federation on.
curl -sS -X PUT https://tx.wtf/admin/federation/settings \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"local_domain":"tx.wtf","enabled":true,"peering_policy":"allowlist"}'
```

`peering_policy` is one of `open`, `allowlist`, or `closed`. It is advertised
in the descriptor; it does not register peers by itself. Under every policy a
domain exchanges content only with peers an admin has registered and made
`active` (see [Subscriptions and the federated timeline](#subscriptions-and-the-federated-timeline)).

## Identity & discovery

Public, unauthenticated endpoints other domains use to find and authenticate
this deployment:

- `GET /.well-known/txwtf` — federation descriptor (software, API base, signing
  key, supported types, peering policy).
- `GET /.well-known/webfinger?resource=acct:user@domain` — WebFinger (RFC 7033)
  account resolution.
- `GET /federation/keys/{fingerprint}` — the published Ed25519 public signing
  key for envelope verification and key rotation.

The signing keypair is generated on first use and never exposed as private
material. Its fingerprint and `key_id` are visible in the admin settings
response.

## Peers & the web of trust

A **peer** is another domain you have registered. Each peer has:

- a `status`: `pending`, `active`, `suspended`, or `blocked`;
- a `base_trust` (`0..1`) you assign;
- an `effective_trust` (`0..1`) the system computes from observed behavior and
  transitive assertions;
- behavior signals: `uptime_ratio`, `avg_latency_ms`, `signature_failures`,
  `abuse_reports`, `rate_violations`.

Effective trust is recomputed whenever a behavior signal is recorded:

- **Availability probes** (`record_probe`) update an EWMA uptime ratio and
  average latency and stamp `last_seen_at`.
- **Signature failures** (`record_signature_failure`) are counted whenever an
  inbound envelope or signed request fails verification, demoting trust.
- **Abuse reports** and **rate violations** each apply a capped penalty.

**Transitive trust:** you may record advisory *peer-of-peer* trust edges
(`PeerTrustEdge`). When resolving trust in a domain you have no direct peering
with, the system walks edges asserted by your `active` direct peers, combines
them via a distance-decayed formula, and caps the result at the indirect-trust
ceiling. Unknown, evidence-free domains resolve to `0`.

The **trust gate** (a floor on effective trust) is enforced on every
accept/cache/propagate/value decision: content and value from peers below the
floor are rejected.

Manage peers and trust through `/admin/federation/*` (see
[Admin API reference](#admin-api-reference)).

## Content propagation & caching

Signed activities propagate Usenet-style: `offer`/`sendme`, push to `inbox`,
pull by Object-ID, thread fetch, and anti-entropy gossip. Loop control uses the
envelope `path`/`hops`/`ttl`. Remote objects are lazily cached with a
trust-scaled TTL, served stale within a grace window if the origin is
unreachable, and evicted when cold. `Update`/`Delete` activities from an
object's origin invalidate or refresh the cache (with an origin-authority
guard). See the roadmap for details.

## Subscriptions and the federated timeline

Public posts made on one domain show up in the **federated timeline** of every
peer that has it as an active peer. Three mechanisms carry them
([txwtf/core/fed_feed.py](../txwtf/core/fed_feed.py)):

1. **Push to subscribers.** A domain pushes a public post (and its edits and
   deletes) through the durable outbox to each peer that holds a **feed
   subscription** with it. Peers subscribe to each other automatically:
   - when an admin registers a peer as `active` (or activates one, or changes
     its `subscribed_categories`), this domain signs and sends
     `POST /federation/subscribe` to the peer at once;
   - the **sync job** resends it every tick until the peer accepts it, and
     refreshes it once a day. The first attempt usually fails, because the
     other side has not registered this domain yet (the peer answers 404); it
     succeeds on the first tick after both sides have registered each other.
   - suspending or blocking a peer withdraws the subscription
     (`active: false`).

   The sync job runs on the cluster leader every 300 seconds
   (`TXWTF_FEDERATION_SYNC_JOB_INTERVAL`); the outbox drains every 30
   (`TXWTF_FEDERATION_OUTBOX_JOB_INTERVAL`). The subscription asks for the
   peer's `subscribed_categories` (all categories when empty). Only `push+pull` peers are subscribed to;
   `pull-only` peers are only pulled from.
2. **Pull (anti-entropy).** Each tick, the sync job also asks every active
   peer above the trust floor for the post and reply Object-IDs it has
   received since the last watermark (`GET /federation/anti-entropy?types=post,reply`),
   fetches the ones this domain lacks (`GET /federation/object/{id}`), and
   applies them through the normal inbound pipeline (signature, trust gate,
   origin authority). That backfills a new peer and repairs pushes lost to an
   outage. The watermark is the peer's own; each pull re-reads the 10 seconds
   before it, because some databases store the timestamp to whole seconds.
3. **Edits and deletes.** Editing a federated post sends an `Update`, and
   deleting it sends a `Delete`, each naming the original `Create` by its
   Object-ID (`ref`). The Object-ID of a post's `Create` is derived from the
   post's id and creation time, so it can be named later without a lookup
   table. A delete also stops this domain serving the post's body to peers.
   A receiver applies them only when they come from the post's origin.

What federates: **public** posts and replies that are not paid, not
ephemeral and not reposts. Followers-only, group, private, unlisted, paid
and disappearing posts stay home.

**The federated timeline** (`GET /social/timeline/federated`, or
`/social/timeline/federated/feed` without authentication) lists the public
posts this domain has received from its peers, newest first by the origin's
creation time (a future date is clamped to the time of receipt). It shows
only posts from peers that are currently `active` and not `suspended`, so
suspending, blocking or removing a peer hides its posts at once; deleted posts
are dropped and edited posts show their latest text. Each item carries its
origin domain, the author's `user@domain` address, `content`, a
`content_html` rendered and sanitized **by this server** from the plain text
(the peer's own HTML is never served, and `@mentions` link to the origin),
and a `url` to the post on its home server. Page with `limit` and the
response's `next_cursor`; `include_replies=true` adds replies and
`origin=<domain>` limits it to one peer. In the SPA it is the feed's
**Network** tab. Remote posts take no local reactions or replies.

Checking a peering by hand:

```bash
# Subscribe now and pull what is missing (what the sync job does each tick).
curl -sS -X POST https://tx.wtf/admin/federation/peers/peer.example/sync \
  -H "Authorization: Bearer $TOKEN"
```

The peer's row (`GET /admin/federation/peers/{domain}`) shows
`subscribed_at`, `last_pulled_at`, `pull_watermark` and `last_sync_error`
(for example `subscribe: HTTP 404: Unknown peer: tx.wtf` until the other side
registers this domain).

**Registering a peer** needs only its domain: when `federation_base_url` or
`public_key` is left out of `POST /admin/federation/peers`, they are read
from the peer's descriptor (`https://<domain>/.well-known/txwtf`) and its
published key (`https://<domain>/federation/keys/<fingerprint>`, checked
against the fingerprint). A descriptor for another domain, or one whose API
base is on another host, is refused; the peer is still registered, with the
reason in `last_sync_error`.

## Cross-domain value transfer

Value moves between domains in **two local legs** joined by a signed `Transfer`
activity and an idempotent Object-ID. **No domain ever writes another domain's
ledger.**

```mermaid
sequenceDiagram
    participant A as Sender domain (alice@A)
    participant B as Recipient domain (bob@B)
    A->>A: escrow amount into __fed_reserve__:B:<cur> (nostro)
    A->>B: POST /federation/transfer (signed Transfer envelope)
    B->>B: verify sig + trust + cap; credit bob from vostro reserve (idempotent)
    B-->>A: signed receipt (Object-ID of the Transfer)
    A->>A: mark transfer settled (or refund escrow on failure)
```

Properties:

- **Idempotent:** a replayed `Transfer` (same Object-ID) returns the original
  receipt without double-crediting.
- **Escrow + refund:** the sender escrows into the peer reserve before delivery;
  if the peer does not accept, the escrow is refunded and the transfer marked
  `failed`/`refunded`.
- **Trust-scaled limits:** the per-transfer ceiling and the maximum a peer's
  reserve may accumulate both scale linearly with resolved trust.
- **Trust floor:** transfers are refused if the counterparty domain is below the
  configurable value-transfer trust floor.

Every transfer is recorded as a `FederatedTransfer` (direction `out`/`in`,
status, currencies/amounts, swap rate used, receipt id, timestamps) for audit
and reconciliation.

### User-facing wallet endpoints

A logged-in user initiates and inspects their own cross-domain transfers via two
JWT-authenticated endpoints (the sender actor is derived from the caller's
username + local domain, so a user can only spend from their own wallet):

- `POST /wallet/federation/transfer` — body `{ "to_actor": "user@remote.domain",
  "amount": "10", "currency": "SCRIP", "memo": "…" }`. Escrows, signs, delivers
  to the peer, and settles (or refunds) synchronously; returns the resulting
  `FederatedTransfer` summary.
- `GET /wallet/federation/transfers?limit=50` — lists the caller's own outbound
  transfers, most-recent first.

The SPA calls these through `api.js` (`sendFederatedTransfer` /
`getFederatedTransfers`). The core send/receive engine lives in
`txwtf/core/fed_value.py`; background reconciliation runs under the cluster
`singleton-jobs` leader lease so it fires exactly once across nodes.

## Currency swaps

When a sender's currency is not one the recipient credits directly, a **swap
leg** converts it on receipt using a published rate:

```
credited_amount = (amount * rate) - (amount * rate * spread)
```

The `spread` fraction is captured to the platform `__treasury__` account. Rates
are directed per currency pair and published by the domain that honors them:

- `GET /federation/swap-rates` — the enabled rates this domain honors.
- Admin `PUT /admin/federation/value/swap-rates` — publish/update a rate.

A domain restricts which currencies it credits directly via the
**supported-currency policy** (`supported_currencies`, empty = accept any). If a
currency is unsupported and no swap route into a supported currency exists, the
transfer is rejected with `FederationCurrencyUnsupported`.

## Reserve (correspondent) accounts

Reserve balances are a **naming convention** over the existing bank ledger — no
separate table:

```
__fed_reserve__:<peer-domain>:<currency>
```

- On the **sender** domain the account holds escrowed value owed to the peer
  (nostro).
- On the **recipient** domain the account is drawn down (allowed to go negative
  up to a trust-scaled ceiling — the correspondent overdraft) as local users are
  credited (vostro).

All reserve operations run under the privileged scrip root context, so callers
do not need bank-create permissions. Inspect reserves and drift via
`GET /admin/federation/value/reserves` and
`GET /admin/federation/value/reconcile`.

## Network messaging & notifications

When an inbound activity is **accepted** (it passed structure/signature/trust
checks, isn't a loop, and isn't a duplicate), the inbound pipeline turns it into
local **notifications** for any of *this* domain's users it targets — and
governs the cross-domain flood so a noisy or hostile peer can't drown the node.

**Who gets notified.** A user is a recipient when their address
`@user@<local-domain>` appears in the envelope `audience`, or in the payload's
`recipient` field or `mentions` list. Only local-domain addresses count; remote
addresses are ignored. Each matched, existing local user gets a typed
`Notification` (delivered over their WebSocket notification channel like any
other notification):

| Activity | Notification type | Priority |
| --- | --- | --- |
| `Transfer` | `federated_transfer_received` | 8 (highest) |
| `DirectMessage` / `Message` / `DM` | `federated_direct_message` | 7 |
| `Mention` | `federated_mention` | 5 |
| `Reply` | `federated_reply` | 5 |
| `Follow` | `federated_follow` | 4 |
| `Announce` / `Repost` / *(unknown)* | `federated_activity` | 3 |
| `Like` / `React` / `Reaction` | `federated_reaction` | 2 (lowest) |

These `NotificationType` values are string-backed, so adding them required **no
database migration**.

**Coalescing (high-frequency events).** Price ticks, swap-rate updates and
market updates (`PriceUpdate`, `PriceTick`, `SwapRateUpdate`, `MarketUpdate`,
`Ticker`) are *coalesced*: the first from a peer passes and any repeat within
`msg_coalesce_window_seconds` is collapsed (latest-wins). High-frequency events
never raise per-user notifications.

**Rate limiting (per peer, trust-scaled).** Each peer may deliver up to
`ceil(msg_rate_max_per_window × max(trust, 0.1))` activities per sliding
`msg_rate_window_seconds`. More-trusted peers get a proportionally larger
allowance; a barely-trusted peer keeps a small floor rather than zero.

**Backpressure & shedding.** Once a peer saturates its window, low-value traffic
is dropped first: an activity is **shed** when its priority is at or below
`msg_shed_priority_max` **and** the peer's trust is below
`msg_shed_trust_threshold`. Higher-priority (transfers, DMs) or higher-trust
traffic is still admitted best-effort, so important events survive a flood while
reaction/price spam is discarded.

Notification-raising is **best-effort**: a failure here never voids an
otherwise-accepted activity (the object is still stored and relayed).

> **Single-node scope.** Rate/coalesce counters live **in-process**. In a
> multi-node deployment each node enforces these limits locally, which is safe
> (a peer can never exceed `nodes × limit` globally, and each node under-counts
> rather than over-admits). Cluster-wide shared counters and true multi-node
> fan-out land with the Part I Redis event bus (Phase 1).

Tune every threshold at runtime via `GET`/`PUT
/admin/federation/messaging/settings` (see below).

## Federated search

The peer registry, per-peer signed auth and trust model double as the substrate
for **federated search**. There are two planes, and a query uses both:

**Cached plane (instant).** Every remote object this node has cached (from feeds,
lazy pulls, or gossip) is locally searchable *immediately* with no network
round-trip. `search_cached_objects` scans the cached `FederatedObject` store —
**public audience only**, excluding deleted and local objects — matching the
query against the object payload and actor, and ranks hits by
`(origin trust, recency)`. Because it is a pure local read, it is always cheap
and always available even if every peer is offline.

**Live fan-out plane (trust-ranked, timeout-bounded).** For fresh results the
node fans out to peers in parallel over the signed S2S endpoint
`GET /federation/search`. Only **`active`** peers that have a federation base
URL, a public key, and `effective_trust ≥ search_min_trust` are queried; each is
asked for at most `search_max_results_per_peer` hits. The whole fan-out is
bounded by `search_fanout_timeout_seconds` (via `asyncio.wait`), so a slow or
unreachable peer is simply **dropped** from the merge rather than stalling the
response. Returned rows are:

- **deduplicated** by `object_id` — against the cached results and across peers
  (first responder wins);
- **stamped with *this* node's own trust** for the origin domain (a peer cannot
  inflate its own ranking); and
- **trust-ranked** `(trust, recency)` before being returned.

**What a peer serves.** The S2S handler answers only with **local public**
content this domain authored (`search_local_public`, scored `trust = 1.0` from
its own perspective). It never exposes private, targeted, deleted, or cached
third-party objects. Each requesting peer is **rate-limited** to
`search_rate_max_per_window` queries per sliding `search_rate_window_seconds`;
an over-quota peer gets `429 FederationRateLimited`.

> **Single-node scope.** The per-peer search rate-limit counters live
> **in-process**, like the messaging limiter. In a multi-node deployment each
> node enforces the limit locally (safe: a peer can never exceed `nodes × limit`
> globally). Cluster-wide shared counters arrive with the Part I Redis event bus
> (Phase 1).

Tune every threshold at runtime via `GET`/`PUT
/admin/federation/search/settings` (see below).

## Federated authentication

Federation moves content, value, search and messaging. It also brokers
**logins**: an instance can act as an OpenID Provider to its relying parties
while delegating authentication to a peer, so an application integrates with
one issuer and still honours identities from every instance in the mesh.

The peer graph is what makes this practical — a peer obtains OIDC client
credentials over the signed S2S channel instead of an operator hand-registering
a client on every instance — but the login leg itself is ordinary OIDC over
public HTTPS, so peered instances need not share a network.

Disabled by default. See [FEDERATED_AUTH.md](FEDERATED_AUTH.md) for the
operator guide and [roadmap/FEDERATED_AUTH.md](roadmap/FEDERATED_AUTH.md) for
the design.

## Admin API reference

All endpoints below are mounted under `/admin/federation` and require the
`FederationAdmin` permission (auto-granted to the admin group).

**Settings & peers (Phase 8):**

| Method & path | Purpose |
| --- | --- |
| `GET /settings` | Federation settings + signing-key fingerprint. |
| `PUT /settings` | Enable/disable, set local domain, set peering policy. |
| `GET /peers` | List peers. |
| `POST /peers` | Register a peer. |
| `GET /peers/{domain}` | Peer detail + trust breakdown + behavior. |
| `PATCH /peers/{domain}` | Update status / base trust / URL. |
| `DELETE /peers/{domain}` | Remove a peer. |
| `POST /peers/{domain}/probe` | Run an availability probe (fetches the peer's `/.well-known/txwtf`). |
| `POST /peers/{domain}/subscribe` | Send (or refresh) this domain's feed subscription to the peer now. |
| `POST /peers/{domain}/sync` | Subscribe, then pull the posts, edits and deletes this domain lacks. |
| `POST /peers/{domain}/abuse` | Record an abuse report (lowers trust). |
| `POST /peers/{domain}/rate-violation` | Record a rate violation. |
| `GET`/`PUT /trust/edges` | List / upsert advisory peer-of-peer trust edges. |
| `GET /trust/{domain}` | Resolve (direct or transitive) trust for a domain. |
| `GET /dashboard` | Aggregate trust dashboard. |

**Value, reserves & swaps (Phase 9):**

| Method & path | Purpose |
| --- | --- |
| `GET /value/settings` | Per-tx cap, reserve ceiling, swap spread, trust floor, supported currencies. |
| `PUT /value/settings` | Update any of the above. |
| `GET /value/reserves` | List reserve accounts and balances. |
| `GET /value/swap-rates` | List published swap rates (enabled + disabled). |
| `PUT /value/swap-rates` | Publish/update a directed swap rate. |
| `GET /value/transfers` | Audit cross-domain transfers (filter by direction/status). |
| `GET /value/reconcile` | Reserve balance vs. settled transfers, per peer/currency. |

**Network messaging (Phase 10):**

| Method & path | Purpose |
| --- | --- |
| `GET /messaging/settings` | Rate window/allowance, coalesce window, shed trust/priority thresholds. |
| `PUT /messaging/settings` | Update any of the above. |

**Federated search (Phase 11):**

| Method & path | Purpose |
| --- | --- |
| `GET /search/settings` | Fan-out timeout, per-peer/cached result caps, per-peer rate window/allowance, min-trust floor. |
| `PUT /search/settings` | Update any of the above. |

Example — tighten the flood controls (smaller allowance, shed more aggressively):

```bash
curl -sS -X PUT https://tx.wtf/admin/federation/messaging/settings \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"rate_max_per_window":"300","shed_trust_threshold":"0.5","shed_priority_max":"4"}'
```

Example — publish a swap rate:

```bash
curl -sS -X PUT https://tx.wtf/admin/federation/value/swap-rates \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"from_currency":"GOLD","to_currency":"SCRIP","rate":"2.5","spread":"0.02"}'
```

Example — restrict supported currencies and lower the per-transfer cap:

```bash
curl -sS -X PUT https://tx.wtf/admin/federation/value/settings \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"transfer_max_per_tx":"5000","supported_currencies":["SCRIP","GOLD"]}'
```

## Server-to-server (S2S) endpoints

Authenticated peer-to-peer endpoints. All require a valid detached request
signature from a registered, `active`, above-floor peer.

| Method & path | Purpose |
| --- | --- |
| `POST /federation/inbox` | Receive a pushed signed activity. |
| `POST /federation/offer` | Usenet `IHAVE`: peer offers Object-IDs. |
| `POST /federation/subscribe` | Establish/refresh a feed subscription. |
| `GET /federation/object/{id}` | Fetch a single object (pull / lazy cache). |
| `GET /federation/thread/{id}` | Fetch a thread (root + replies). |
| `GET /federation/anti-entropy` | Gossip sync since a watermark (`since`, `limit`, optional `types`). |
| `POST /federation/transfer` | Receive a signed cross-domain value transfer. |
| `GET /federation/swap-rates` | List enabled published swap rates. |
| `GET /federation/search` | Search this domain's local public content (rate-limited per peer). |
| `POST /federation/auth/client` | Issue OIDC client credentials to the calling peer (federated login). |

`POST /federation/transfer` verifies both the detached **request** signature
(over the raw body) and the **envelope** signature against the peer's key before
crediting the recipient.

## Settings & tuning knobs

Defaults live in `txwtf/core/defaults.py`; every value is overridable at runtime
via the `federation` settings group (admin `PUT /value/settings` for the value
knobs).

| Knob | Default | Meaning |
| --- | --- | --- |
| `FEDERATION_UPTIME_EWMA_ALPHA` | `0.2` | EWMA factor for the rolling uptime ratio. |
| `FEDERATION_LATENCY_EWMA_ALPHA` | `0.3` | EWMA factor for average peer latency. |
| `FEDERATION_TRANSFER_MAX_PER_TX` | `10000` | Per-transfer ceiling at full trust (scales with trust). |
| `FEDERATION_RESERVE_MAX` | `100000` | Reserve ceiling per peer at full trust (scales with trust). |
| `FEDERATION_SWAP_DEFAULT_SPREAD` | `0.03` | Default treasury spread on a swap leg. |
| `FEDERATION_TRANSFER_MIN_TRUST` | `0.25` | Minimum resolved trust to accept value transfers. |
| `FEDERATION_MSG_RATE_WINDOW_SECONDS` | `60` | Sliding window for per-peer message rate limiting. |
| `FEDERATION_MSG_RATE_MAX_PER_WINDOW` | `600` | Full-trust per-window allowance (scales with trust). |
| `FEDERATION_MSG_COALESCE_WINDOW_SECONDS` | `5` | Window in which high-frequency events collapse (latest-wins). |
| `FEDERATION_MSG_SHED_TRUST_THRESHOLD` | `0.4` | Peers below this trust are shed first under backpressure. |
| `FEDERATION_MSG_SHED_PRIORITY_MAX` | `3` | Activities at/below this priority are shed first under backpressure. |
| `FEDERATION_SEARCH_FANOUT_TIMEOUT_SECONDS` | `2.0` | Wall-clock budget for the live peer fan-out; slower peers are dropped. |
| `FEDERATION_SEARCH_MAX_RESULTS_PER_PEER` | `10` | Max hits requested from (and returned by) each peer. |
| `FEDERATION_SEARCH_MAX_CACHED_RESULTS` | `50` | Max hits returned from the instant cached-object search. |
| `FEDERATION_SEARCH_RATE_MAX_PER_WINDOW` | `10` | Per-peer query allowance served by the S2S search endpoint. |
| `FEDERATION_SEARCH_RATE_WINDOW_SECONDS` | `60` | Sliding window for the per-peer search rate limit. |
| `FEDERATION_SEARCH_MIN_TRUST` | `0.25` | Minimum resolved trust for a peer to be included in the fan-out. |

The messaging knobs are settable at runtime via admin `PUT
/messaging/settings` (they map to the `msg_*` keys in the `federation`
settings group). Cache-related knobs (`FEDERATION_CACHE_*`) are documented in
the roadmap.

## Security model

- **Signatures everywhere.** Every envelope is Ed25519-signed by its origin;
  every authenticated S2S request carries a detached signature bound to method,
  path, timestamp, and body digest, with clock-skew replay protection.
- **Trust gate.** Content and value from peers below the trust floor are
  rejected; signature failures and abuse demote trust automatically.
- **Authority.** A domain is authoritative only for objects it originated;
  remote rows are a read-model/cache and are never mutated except by
  `Update`/`Delete` from their origin. Value legs only ever touch the local
  ledger.
- **Idempotency.** Cross-domain transfers are keyed by Object-ID so replays and
  retries never double-spend.
- **Pull endpoints serve public objects only.** `GET /federation/anti-entropy`,
  `/federation/object/{id}` and `/federation/thread/{id}` answer only for
  objects whose type is `post`, `reply` or `reaction` (with their
  `Update`/`Delete` activities) and whose audience is unset or `["public"]`
  (`propagation.PULL_OBJECT_TYPES`). Everything else in the object store stays
  with the peers it was addressed to: the opaque E2EE DM envelopes a domain
  keeps when it relays or receives them, objects with a targeted audience, and
  any other type a peer delivered. Such objects are left out of the listing and
  of thread replies, and a fetch gets the same 404 as an unknown or deleted
  object, so a peer cannot learn that they exist. A new public type has to be
  added to that list before peers can pull it.
- **Private key material** is never exposed by any endpoint.

## Testing & verification

Federation is exercised end-to-end by an **in-process multi-domain harness**,
[tests/test_federation_multidomain.py](../tests/test_federation_multidomain.py).
Instead of requiring a docker-compose bring-up, it boots two (and three) complete
ASGI application instances in a single test process — each with its own database,
Ed25519 signing key, and HTTP client — and cross-registers them into a trusted
mesh. Domains talk to each other over real, signature-authenticated S2S requests,
so the whole flow runs in CI with no external services.

What it verifies:

- **Cross-domain notifications & lazy cache.** Mentions, replies, reactions, and
  direct messages delivered from one domain surface as notifications on the other
  and populate its remote-object cache (`is_local = False`).
- **Privacy.** Private/targeted content never appears in a peer's federated
  search results.
- **Value transfer.** Cross-domain scrip transfers settle with balanced
  nostro/vostro reserves and are idempotent under HTTP re-delivery; transfers are
  rejected when the peer is below the trust gate.
- **Trust decay.** A run of failed reachability probes decays a peer's effective
  trust below the query gate, after which it is no longer fanned out to.
- **Loop/flood safety.** In a meshed triangle, an object floods to every domain
  but each receiver caches it exactly once, the origin is never re-delivered, and
  relaying always terminates.
- **Authority.** A non-origin domain cannot mutate another domain's authoritative
  object — a foreign `Delete` is rejected with `403 FederationAuthorityViolation`
  while the object's own origin `Delete` tombstones it normally.

[tests/test_federation_feed.py](../tests/test_federation_feed.py) boots two
domains the same way but registers them as an admin would, with **no**
pre-made subscriptions: they must subscribe to each other over signed HTTP
(under both the `allowlist` and `open` policies, and after a first refusal
while only one side knows the other), a public post made through one
domain's API must reach the other's federated timeline, an edit must replace
it and a delete must remove it, both by push and by pull (`pull-only`
peering), and non-public posts and posts from suspended or blocked peers must
not show.

The search-plane and propagation primitives also have focused unit suites in
[tests/test_federation_search.py](../tests/test_federation_search.py) and
[tests/test_federation_propagation.py](../tests/test_federation_propagation.py).
