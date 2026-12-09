SITE_LOGO = "/static/img/atxcf_logo_small.jpg"
SITE_LOGO_SMALL = "/static/img/cropped-atxcf_logo_small-32x32.jpg"
AVATAR = "/static/img/atxcf_logo_small.jpg"
CARD_IMAGE = "/static/img/20200126_atxcf_bg_sq-1.png"
HEADER_IMAGE = "/static/img/20200126_atxcf_bg_sq-1.png"
PASSWORD_SPECIAL_SYMBOLS = "$@#%"
PASSWORD_MINIMUM_LENGTH = 8
PASSWORD_MAXIMUM_LENGTH = 64
PASSWORD_SPECIAL_SYMBOLS_ENABLED = 1
PASSWORD_MINIMUM_LENGTH_ENABLED = 1
PASSWORD_MAXIMUM_LENGTH_ENABLED = 1
PASSWORD_DIGIT_ENABLED = 1
PASSWORD_UPPER_ENABLED = 1
PASSWORD_LOWER_ENABLED = 1
EMAIL_VALIDATE_DELIVERABILITY_ENABLED = 1
DEFAULT_USER_GROUP = "user"
DEFAULT_USER_GROUP_DESCRIPTION = "default user group"
DEFAULT_ADMIN_GROUP = "root"
DEFAULT_ADMIN_GROUP_DESCRIPTION = "default admin group"
SYSTEM_TIMEZONE = "UTC"

# Background settings
BACKGROUND_MODE = "theme"  # 'webgl', 'attachment', 'videos', or 'theme'
BACKGROUND_WEBGL_TYPE = "earth"  # WebGL background type
BACKGROUND_ATTACHMENT_FIT = "cover"  # 'fill', 'cover', 'contain', 'tile'
BACKGROUND_VIDEOS_FIT = "cover"  # 'fill', 'cover', 'contain', 'tile'
BACKGROUND_VIDEOS_CYCLE = 0  # 0/1: cycle through videos in-session (off by default)

# Valid values for background settings
VALID_BACKGROUND_MODES = ("webgl", "attachment", "videos", "theme")
VALID_BACKGROUND_WEBGL_TYPES = ("earth",)  # Add more as they're implemented
VALID_BACKGROUND_ATTACHMENT_FITS = ("fill", "cover", "contain", "tile")

# User status settings
USER_AWAY_TIMEOUT_MINUTES = 60  # Minutes of inactivity before AWAY status
USER_STATUS_CHECK_INTERVAL_SECONDS = 30  # How often to check for AWAY transitions
ACTIVITY_EXCLUDED_ENDPOINTS = "/api/health,/api/version,/api/ticker,/api/notifications/poll,/ws/"  # Endpoints that don't count as activity

DEFAULT_JWT_ALGORITHM = "HS256"

CORS_ORIGINS = ["http://localhost", "http://localhost:8086"]

# Federation (see docs/roadmap/FEDERATION.md)
# Default local domain when neither TXWTF_LOCAL_DOMAIN nor the
# ("federation", "local_domain") setting is configured.
FEDERATION_LOCAL_DOMAIN = "localhost"
# Federation is opt-in; v1 is allowlist-based (admins approve peers).
FEDERATION_ENABLED = 0
# Software name advertised in the federation descriptor.
FEDERATION_SOFTWARE = "txwtf"
# Default peering policy advertised to discovering peers:
# "open" | "allowlist" | "closed". v1 ships allowlist.
FEDERATION_PEERING_POLICY = "allowlist"
# Inbound-acceptance trust floor: peers below this effective trust are rejected.
FEDERATION_TRUST_FLOOR = "0.2"
# Ceiling applied to transitive (peers-of-peers) trust.
FEDERATION_INDIRECT_TRUST_CEILING = "0.5"
# Per-hop decay applied to transitive trust.
FEDERATION_TRUST_DISTANCE_DECAY = "0.5"
# Default TTL (max remaining relay hops) stamped on locally-originated
# envelopes; decremented at each relay and dropped at 0.
FEDERATION_DEFAULT_TTL = 6
# Hard ceiling on the TTL we will accept on an inbound envelope; anything
# higher is clamped to bound worst-case fan-out across the network.
FEDERATION_MAX_TTL = 8
# Maximum size (bytes) of an envelope payload we accept inbound.
FEDERATION_MAX_PAYLOAD_BYTES = 1048576  # 1 MiB
# Maximum number of peers a single activity is relayed to (fan-out cap).
FEDERATION_MAX_FANOUT = 64
# Maximum number of Object-IDs returned by the anti-entropy gossip endpoint.
FEDERATION_ANTI_ENTROPY_LIMIT = 500
# Allowed clock skew (seconds) for signed pull-request freshness / replay
# protection.
FEDERATION_REQUEST_MAX_SKEW_SECONDS = 300
# Phase 7 lazy caching: base time-to-live (seconds) for a remote object cached
# on pull/push before it is considered expired and eligible for refresh.
FEDERATION_CACHE_TTL_SECONDS = 3600  # 1 hour
# Trust bonus multiplier on cache TTL: a remote object's retention is
# base_ttl * (1 + effective_trust * bonus), so highly-trusted peers' content is
# cached longer (up to base_ttl * (1 + bonus) at trust 1.0).
FEDERATION_CACHE_TTL_TRUST_BONUS = 5
# Grace window (seconds) past expiry during which an expired cache entry may
# still be served *stale* when the origin is unreachable.
FEDERATION_CACHE_STALE_GRACE_SECONDS = 86400  # 24 hours
# Eviction job: remote cache entries expired longer than this (seconds) and not
# recently accessed are dropped to bound the cache footprint.
FEDERATION_CACHE_EVICT_AFTER_SECONDS = 604800  # 7 days
# Phase 8 web-of-trust behavior collectors. EWMA smoothing factor (0..1) for the
# rolling uptime ratio updated by availability probes: higher reacts faster.
FEDERATION_UPTIME_EWMA_ALPHA = "0.2"
# EWMA smoothing factor (0..1) for the rolling average peer latency.
FEDERATION_LATENCY_EWMA_ALPHA = "0.3"

# Phase 9 cross-domain value transfer & currency swaps. Values are strings and
# parsed to Decimal at use so operators can tune them via settings.
# Maximum value (in the sending currency) a single cross-domain transfer may
# move at full trust (effective_trust == 1.0). The effective per-transfer cap
# scales linearly with resolved trust: cap * effective_trust.
FEDERATION_TRANSFER_MAX_PER_TX = "10000"
# Maximum net outbound value a peer relationship may accumulate in a peer's
# reserve (nostro) account at full trust. Scales with resolved trust.
FEDERATION_RESERVE_MAX = "100000"
# Default treasury spread taken on a swap leg when a SwapRate row does not
# specify its own spread (fractional, e.g. 0.03 = 3%).
FEDERATION_SWAP_DEFAULT_SPREAD = "0.03"
# Minimum resolved trust a peer must have before value transfers are accepted
# from/to it (independent of the general propagation trust gate).
FEDERATION_TRANSFER_MIN_TRUST = "0.25"

# Phase 10 network messaging. Inbound federated activities that target local
# users raise notifications; high-frequency, low-value events are coalesced and
# rate-limited, and traffic is shed by trust/priority under backpressure.
# Sliding-window length (seconds) for per-peer inbound rate accounting.
FEDERATION_MSG_RATE_WINDOW_SECONDS = 60
# Maximum inbound federated activities accepted from a single peer within one
# rate window at full trust. The effective allowance scales with resolved
# trust: ceil(limit * max(trust, 0.1)).
FEDERATION_MSG_RATE_MAX_PER_WINDOW = 600
# Coalescing window (seconds) for high-frequency network events (price and
# swap-rate updates): repeats from the same peer for the same activity within
# this window collapse into a single delivered event.
FEDERATION_MSG_COALESCE_WINDOW_SECONDS = 5
# Under backpressure (rate window saturated) events at or below this priority
# from peers below the shed trust threshold are dropped first.
FEDERATION_MSG_SHED_TRUST_THRESHOLD = "0.4"
# Priority (0=lowest..9=highest) at or below which events are eligible for
# shedding when a low-trust peer saturates its rate window.
FEDERATION_MSG_SHED_PRIORITY_MAX = 3

# Phase 11 federated search. Locally-cached remote content is searchable
# immediately; a live fan-out queries trusted peers with a bounded timeout and
# merges results ranked by peer trust.
# Wall-clock budget (seconds) for the whole live peer fan-out. Local + cached
# results return regardless; slower peers are simply dropped from the merge.
FEDERATION_SEARCH_FANOUT_TIMEOUT_SECONDS = "2.0"
# Maximum results a single remote peer may contribute to a federated search.
FEDERATION_SEARCH_MAX_RESULTS_PER_PEER = 10
# Maximum locally-cached remote objects returned for a query.
FEDERATION_SEARCH_MAX_CACHED_RESULTS = 50
# Per-peer inbound search rate limit: maximum federated-search requests a single
# peer may make within the window below (abuse protection on the S2S endpoint).
FEDERATION_SEARCH_RATE_MAX_PER_WINDOW = 10
FEDERATION_SEARCH_RATE_WINDOW_SECONDS = 60
# Minimum resolved trust a peer must have before this domain will include it in
# a live search fan-out (independent of the general propagation trust gate).
FEDERATION_SEARCH_MIN_TRUST = "0.25"

# ---------------------------------------------------------------------------
# Federated authentication / identity brokering
# (docs/roadmap/FEDERATED_AUTH.md)
# ---------------------------------------------------------------------------
# Master switch. Off by default: until an operator turns this on, no peer can
# broker a login here and this deployment delegates nothing.
FEDERATION_AUTH_ENABLED = 0
# What happens the first time an identity from a peer authenticates:
#   "disabled"    -- reject outright
#   "linked_only" -- authenticate identities already linked, create nothing
#   "auto"        -- create a shadow account on first successful login
FEDERATION_AUTH_PROVISIONING = "disabled"
# Minimum effective trust a peer needs before it may auto-register as a client
# here or broker a login. Deliberately stricter than FEDERATION_TRUST_FLOOR:
# asserting *who someone is* warrants more trust than relaying a post.
FEDERATION_AUTH_MIN_TRUST = "0.5"
# Minimum peer trust before a peer's `email_verified: true` is honoured. Below
# this the address is recorded but marked unverified, so it can never be used
# for account recovery on the strength of a peer's say-so.
FEDERATION_AUTH_EMAIL_TRUST_FLOOR = "0.7"
# Minimum peer trust before the "mirror" group policy (remote group names
# applied verbatim) is permitted. Intended for single-operator meshes.
FEDERATION_AUTH_MIRROR_MIN_TRUST = "0.9"
# Comma-separated local groups every brokered identity is placed in, ON TOP OF
# the deployment's default user group (the one every self-registered account
# joins; see fed_auth.get_default_groups). Without that group a brokered user's
# session authenticates but can use almost nothing here, not even GET /user/.
# Storing an explicit default_groups list (admin settings, or a provider's
# group_policy_config) replaces the whole default, so an operator who wants
# brokered accounts kept apart lists only these.
FEDERATION_AUTH_DEFAULT_GROUPS = "federated-users"
# Lifetime of an in-flight delegated authentication (state/nonce/PKCE row).
FEDERATION_AUTH_REQUEST_TTL_SECONDS = 600
# How long cached upstream discovery/JWKS documents stay fresh.
FEDERATION_AUTH_DISCOVERY_TTL_SECONDS = 3600
# Wall-clock budget for a single outbound broker call (discovery, JWKS, token,
# userinfo).
FEDERATION_AUTH_HTTP_TIMEOUT_SECONDS = "10.0"
# Allow the login page to accept a free-form `user@domain` address and resolve
# the instance on demand, rather than only offering configured providers.
FEDERATION_AUTH_ALLOW_DISCOVERY = 0

# ---------------------------------------------------------------------------
# OIDC subject identifiers (docs/roadmap/FEDERATED_AUTH.md)
# ---------------------------------------------------------------------------
# Deployment-wide `sub` format, overridable per relying party via
# OIDCClient.subject_format:
#   "legacy"    -- str(user.id); what shipped first, preserves existing links
#   "uuid"      -- User.subject_uuid; opaque and collision-free
#   "federated" -- "<subject_uuid>@<home_domain>"; globally unique and
#                  self-describing. Recommended for anything multi-instance.
# Brokered (remote) identities always use the domain-qualified form regardless.
OIDC_SUBJECT_FORMAT = "legacy"

# ---------------------------------------------------------------------------
# Encrypted media store (docs/roadmap/ENCRYPTED_MEDIA_STORE.md)
# ---------------------------------------------------------------------------
# Settings group holding admin-tunable encrypted-media-store knobs.
MEDIA_STORE_SETTINGS_GROUP = "media_store"
# Maximum size (bytes) of a single encrypted-media ciphertext the server will
# accept and serve. Encrypted media is downloaded whole and decrypted in one
# shot on the client (AEAD over the entire buffer), so this is deliberately far
# smaller than the general 1 GiB upload cap: large blobs would force clients to
# buffer and decrypt hundreds of MiB in memory. Admin-overridable.
MEDIA_STORE_MAX_ENCRYPTED_BYTES = 26214400  # 25 MiB
# Maximum number of key grants that may be attached to a single encrypted media
# object at one CEK version (bounds fan-out / re-wrap cost on rotation).
MEDIA_STORE_MAX_GRANTS_PER_OBJECT = 256

# ---------------------------------------------------------------------------
# Data retention (docs/DATA_RETENTION.md)
# ---------------------------------------------------------------------------
# Settings group holding admin-tunable local + per-peer retention policy.
RETENTION_SETTINGS_GROUP = "retention"
# How often (seconds) the retention sweeper runs to expire local public posts,
# local media and cached federated objects past their retention horizon.
RETENTION_SWEEP_INTERVAL_SECONDS = 3600  # 1 hour
# Local retention horizon (days) for PUBLIC posts. 0 disables age-based expiry
# (posts kept indefinitely unless a user/ephemeral TTL applies). Admins set this
# for the local instance; private posts remain user-managed.
RETENTION_LOCAL_PUBLIC_POST_DAYS = 0
# Local retention horizon (days) for PUBLIC media/attachments. 0 disables.
RETENTION_LOCAL_PUBLIC_MEDIA_DAYS = 0
# Default retention horizon (days) for objects broadcast from peer domains when
# a per-peer override is not set: messages, media and generic objects. These
# bound how long usenet-style federated flows are cached locally. 0 disables.
RETENTION_PEER_MESSAGE_DAYS = 30
RETENTION_PEER_MEDIA_DAYS = 14
RETENTION_PEER_OBJECT_DAYS = 30

# ---------------------------------------------------------------------------
# Guest accounts (docs/roadmap/CALLS_AND_GUESTS.md, C1a)
# ---------------------------------------------------------------------------
# Settings group holding the guest switches (guests.enabled and so on) and the
# secret guest salt.
GUESTS_SETTINGS_GROUP = "guests"
# Guest sign-in at all.
GUESTS_ENABLED = True
# Offer to merge a guest into the account it signs in to (the login response's
# guest_merge, then POST /guest/merge).
GUESTS_OFFER_MERGE_ON_SIGNIN = True
# A guest unused for this many days is removed by the idle job.
GUESTS_IDLE_DAYS = 30
# Name and description of the group every guest is in.
GUESTS_GROUP_NAME = "guests"
GUESTS_GROUP_DESCRIPTION = "Guest accounts: signed in with a device key"
# The longest a guest session lasts; the client signs a new challenge to renew.
GUESTS_SESSION_HOURS = 24
# How often the idle-removal job runs.
GUESTS_IDLE_JOB_INTERVAL_SECONDS = 3600
