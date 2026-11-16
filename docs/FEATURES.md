# Features

The full tour of what TX.WTF does. The [README](../README.md) has the short
version; each section here links to the document that covers that area in depth.

- [Philosophy](#philosophy)
- [Banking System](#banking-system) · [Market Exchange](#market-exchange) ·
  [Cryptocurrency Integration](#cryptocurrency-integration) · [Loan System](#loan-system)
- [Social Platform](#social-platform) · [Global Search](#global-search) ·
  [Invite Codes](#invite-codes)
- [Real-Time Messaging](#real-time-messaging) ·
  [End-to-End Encryption](#end-to-end-encryption) · [Email & Webmail](#email--webmail)
- [Federation](#federation)
- [Registry](#registry) · [Bot Memory](#bot-memory) ·
  [Durable Blob Store](#durable-blob-store) · [Background Jobs](#background-jobs)
- [Simulation & Testing](#simulation--testing)

---

## Philosophy

We live in an age where financial institutions wield unchecked power over the means by which value flows through society. They gatekeep, they extract rent, they decide who participates. We reject this.

TX.WTF represents a Nietzschean—perhaps even quixotic—pursuit to forge something new. Not reform. Not regulation. *Creation*. We build our own system because we refuse to beg for permission from those who would gladly watch us fail. The windmills we tilt at are real, and we intend to bring them down.

This is infrastructure for federated financial entities—autonomous, interconnected, answerable to their communities rather than distant shareholders. The code is the territory. The network is the empire. What we build here, we control.

If you're looking for a polished fintech startup pitching incremental improvements to broken systems, you're in the wrong place. If you're ready to architect an alternative from first principles, read on.

---

## Banking System

A complete double-entry accounting engine with multi-currency support.

- **Accounts & Currencies**: Users can hold multiple accounts with multiple currencies each
- **Transfers**: Atomic double-entry transactions between any accounts
- **Central Banking**: Special accounts can issue currency, enabling custom tokens
- **Overdraft Control**: Per-account negative balance limits
- **Named Accounts**: Human-readable account identifiers

📖 [Full Banking Documentation](BANKING.md)

## Market Exchange

A limit order book exchange for trading between any two currencies.

- **Limit Orders**: Place bids and asks with specific prices
- **Automatic Matching**: Orders execute when prices cross
- **Escrow**: Funds are held securely until orders fill or cancel
- **Trading Fees**: Configurable fee percentage per trade
- **Full Audit Trail**: Every trade logged for transparency

📖 [Full Market Documentation](MARKETS.md)

## Cryptocurrency Integration

Bridge between internal banking and external blockchains.

- **BTC, LTC, DOGE Support**: Direct RPC communication with wallet daemons
- **Deposits**: Generate addresses, receive confirmations, credit accounts
- **Withdrawals**: Request withdrawals with optional 2FA via email
- **Hot Wallet Management**: Automatic sweep thresholds and fee estimation
- **Configurable Approvals**: Admin approval for large withdrawals

📖 [Full Wallet Integration Documentation](WALLET_INTEGRATION.md)
🔧 [Wallet Setup Checklist](WALLET_SETUP.md)

## Loan System

Peer-to-peer lending with collateral support.

- **Loan Offers**: Create offers with principal, interest rate, term
- **Simple & Compound Interest**: Choose calculation method
- **Collateralized Loans**: Require BTC collateral for USD loans
- **Payment Processing**: Payments applied to interest first, then principal
- **Default Handling**: Automatic collateral liquidation on default
- **Loan Forgiveness**: Admin can forgive loans when appropriate

📖 [Full Loan Documentation](LOANS.md)

## Social Platform

Twitter-style social media built into the platform.

- **Posts & Replies**: Hierarchical posts up to 4096 characters
- **Reactions**: Emoji-based reactions on any post
- **Hashtags**: Tag content, own hashtags, pin posts to tags
- **Mentions**: @username notifications
- **Attachments**: Images, video, audio, documents
- **Direct Messages**: Private messaging to users or groups
- **Visibility Controls**: Public, followers-only, group, or private
- **Real-Time Feed**: WebSocket-powered live updates
- **Monetization**: Tipping, paid/locked posts, disappearing posts, ranked feed, paid promotions, and account revenue sharing
- **Browser-Native Navigation**: Full History API integration — back/forward buttons, bookmarkable URLs, scroll/tab restoration for every screen
- **Invite Codes**: Invite-only registration with referral tracking

📖 [Full Social Media Documentation](SOCIAL_MEDIA_DESIGN.md) · [Posts, Feed & Monetization](POSTS_AND_FEED.md) · [Frontend & SPA Routing](FRONTEND.md#spa-url-routing)

## Global Search

One search bar that finds everything you have access to — **locally and across
the federation**.

- **Unified Endpoint**: A single `GET /search` fans out across posts, users,
  profiles, hashtags, currencies, groups, custom emoji, links, files, and
  direct messages
- **Access-Aware**: Public content is searchable by everyone; private posts,
  DMs, and your own files are filtered to you at the query level — search never
  widens access
- **Scope & Filters**: Narrow by `scope` (`mine`, a user, or a group),
  category, visibility, and date range — narrowing filters can never broaden
  access
- **Federated Results**: Opt in to fan out to trusted peer instances; remote
  hits are tagged with their origin `instance` and trust score and kept in a
  separate envelope (public-only, never merged with your private local results)
- **Encryption-Safe**: Encrypted DMs and encrypted media are structurally
  excluded — only non-secret metadata is ever indexed

📖 [Global Search Plan](roadmap/GLOBAL_SEARCH.md) · [Federated Search](FEDERATION.md#federated-search)

## Invite Codes

Control user registration with an invite-only system.

- **Invite-Only Mode**: Site-wide toggle to require invites for registration
- **Invite Code Generation**: Users create unique invite codes with optional limits
- **Usage Limits**: Set maximum uses per code or unlimited
- **Expiration**: Optional expiration dates on invite codes
- **Usage Tracking**: See who used each invite code
- **Invite Chain**: Track referral chains (who invited whom)
- **Reactivation**: Deactivate and reactivate codes as needed
- **Statistics**: Dashboard showing invite code metrics

## Real-Time Messaging

Event-driven architecture for live updates everywhere.

- **Internal Pub/Sub**: In-memory event bus for application events
- **WebSocket Bridge**: Push updates to connected clients
- **User Streams**: Create custom channels for user-to-user messaging
- **Cross-Process**: Redis and Kafka backends for distributed deployments
- **Permission-Based Access**: Secure channel subscriptions
- **Group & Direct Messages**: 1:1 and group conversations, reactions, disappearing messages, paid/locked messages

📖 [Full Messaging Documentation](MESSAGING.md)

## End-to-End Encryption

Opt-in, zero-knowledge encryption for the most sensitive content — the server
stores only ciphertext it cannot read.

- **Encrypted DMs**: Per-conversation lock using **X3DH + Double Ratchet**, with
  all crypto performed client-side
- **Key Directory**: Publish/fetch identity keys, signed prekeys, and one-time
  prekeys for asynchronous session setup
- **Encrypted Media Store**: Per-file content-encryption keys, multi-recipient
  sealed grants, and revocation/rotation — media the server never sees in the
  clear
- **Federated Grants**: Encrypted media and keys can be shared to recipients on
  other instances without exposing plaintext
- **Search-Safe**: Encrypted conversations and media are structurally excluded
  from indexing — only non-secret metadata is ever searchable

📖 [Encrypted Messaging](ENCRYPTED_MESSAGING.md) · [Encrypted Media Store](ENCRYPTED_MEDIA.md)

## Email & Webmail

Per-user mailboxes backed by [Mail-in-a-Box](https://mailinabox.email/),
with a full SPA webmail UI and admin tooling.

- **Per-User Mailboxes**: Full IMAP/SMTP with encrypted credentials at rest
- **Webmail SPA**: Folder pane, reading pane, rich-text compose, drag-and-drop attachments
- **Inline Images**: `cid:` references in HTML bodies rewritten to inline `data:` URIs
- **Recipient Autocomplete**: Recents cache + live user search
- **Attach From / Save To User Files**: Two-way bridge between mailbox and user storage
- **Aliases & Quotas**: Per-mailbox alias manager, paid quota tiers
- **Admin Tooling**: Domain stats, bulk provisioning, MiaB ⇄ TX.WTF dry-run + apply sync
- **Mailbox Marketplace**: SCRIP-priced vanity addresses with auto-execute (see [Markets](MARKETS.md))

📖 [Full Email & Webmail Documentation](EMAIL.md)

## Federation

TX.WTF instances aren't islands. Any domain can peer with any other over a
signed, trust-gated server-to-server protocol, so content and value flow across
the network while each instance stays sovereign.

- **Signed S2S Protocol**: Ed25519-signed envelopes with replay protection;
  every inbound request is authenticated and loop-checked
- **Web of Trust**: Per-peer trust scores gate what propagates and who may be
  queried; admins configure trusted peers (no open relay)
- **Content Propagation**: Public posts and profiles federate to peers; a lazy
  local cache gives instant cross-domain reads
- **Federated Search**: Global search fans out to trusted peers in parallel
  (public-only, trust-ranked, 2s fan-out budget) and merges results with your
  local instant cache
- **Cross-Domain Value**: Federated value transfer and currency swaps let peered
  domains exchange assets, not just messages
- **Encrypted Federation**: Encrypted media grants and E2EE key material can
  target recipients on other instances without exposing plaintext
- **Discovery**: `.well-known/txwtf` descriptor + WebFinger account resolution
  + published signing keys for verification and rotation
- **Federated Login**: An instance can broker logins for its peers, so an
  application integrates with one issuer and still honours identities from
  every instance in the mesh

> **Federation vs. clustering.** *Federation* peers **independent domains**
> together. To scale a **single domain** across multiple machines for high
> availability and throughput, see
> [Horizontal Scaling & High Availability](PRODUCTION_DEPLOYMENT.md#horizontal-scaling--high-availability-clustering).

📖 [Full Federation Documentation](FEDERATION.md) · [Federated Authentication](FEDERATED_AUTH.md)

## Registry

Redis-backed hierarchical key-value store for configuration and state.

- **Path-Based Keys**: Address values like `/core/databases/main`
- **Nested Structures**: Store dicts, lists, and scalars
- **Atomic Operations**: Lua scripts ensure consistency
- **Native Lists**: Convert objects to Redis lists for efficient operations
- **Search/Find**: Query patterns at any depth
- **TTL Support**: Optional expiration on values

📖 [Full Registry Documentation](REGISTRY.md)

## Bot Memory

Durable, queryable, **per-account** semantic memory so bot accounts keep
long-term "remembers you / remembers the thread" memory on the server.

- **Per-account isolation**: every row owned by the caller; an account reads/writes only its own memory
- **Audience scoping**: `public` / `user:<id>` / `group:<convo>` — a fact learned in a DM is never recalled in public
- **Queryable recall**: filter by subject + audience + kind, ranked by salience × recency or embedding cosine similarity
- **Upsert & TTL**: `summary` slot replaces, `fact:<hash>` dedups; optional expiry
- **API**: `POST /memory/remember | recall | forget` (`client.memory`)

📖 [Full Bot Memory Documentation](BOT_MEMORY.md)

## Durable Blob Store

Organizable large-blob backend for bot memory and general use, layered on the
`/social/files` API (the registry above covers small structured KV; this is the
large-blob path).

- **Stable id/url**: In-place byte updates keep a durable id-addressed URL
- **Bytes by id**: `GET /social/files/{id}/content` returns raw bytes
- **Arbitrary types**: Private own-storage bypasses the web-media MIME allow-list
- **Organizable metadata**: Owner, purpose, tags, content-type, timestamps, and an open key/value bag
- **Searchable & scoped**: Per-account tag/purpose search and filtering

📖 [Full Blob Store Documentation](BLOB_STORE.md)

## Simulation & Testing

Generate realistic test data and stress-test the platform.

- **User Generation**: Create test users with realistic profiles
- **Market Simulation**: Spawn trading agents with configurable strategies
- **CCXT Integration**: Fetch real market data from Coinbase, Binance, etc.
- **Backfill Mode**: Generate historical trade data with natural timestamps
- **Load Testing**: Docker scripts for multi-agent stress tests

📖 [Full Simulation Documentation](SIMULATION.md)

## Background Jobs

Production-grade background job system for financial applications.

- **BaseJobManager**: Abstract base class with robust lifecycle management
- **State Machine**: Well-defined states (STOPPED, STARTING, RUNNING, EXECUTING, STOPPING)
- **Graceful Shutdown**: 30-second timeout ensures jobs complete cleanly
- **Audit Logging**: Every job execution logged for compliance
- **Stats Job**: Computes exchange, transfer, API, and user statistics
- **Retention Job**: Cleans up old logs based on configurable policies
- **Thread Safety**: Asyncio locks prevent race conditions

📖 [Full Background Jobs Documentation](JOBS.md)
