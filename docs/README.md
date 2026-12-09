# TX.WTF Documentation

## Start here

| Document | Description |
|----------|-------------|
| [Features](FEATURES.md) | The full feature tour, and the project's philosophy |
| [Development](DEVELOPMENT.md) | Setting up a checkout, running locally, tests, formatting, CI |
| [Packaging & Releases (cvcpkg)](CVCPKG.md) | How txwtf is packaged and released with cvcpkg, how the lock follows cvcpkg's versions, and adding a dependency |
| [Architecture](ARCHITECTURE.md) | System overview, component diagram, layers |
| [CLI Reference](CLI.md) | Command-line tools, options, extras, integrations |
| [API Reference](API_REFERENCE.md) | REST endpoints, request/response schemas |
| [Python client](../clients/python/README.md) | `txwtf-client`, the async API client |

## Running it

| Document | Description |
|----------|-------------|
| [systemd from cvcpkg](../deploy/systemd/README.md) | The planned production layout: backend, PostgreSQL and Valkey as systemd units from cvcpkg packages, and the migration from Compose |
| [Production Deployment](PRODUCTION_DEPLOYMENT.md) | The current Docker Compose production stack, Apache reverse proxy, backups, clustering |
| [Docker](DOCKER.md) | Containers, compose files, the test and load-test runners, the cluster topology |
| [Integration Testing](INTEGRATION_TESTING.md) | PostgreSQL/Valkey/regtest/GreenMail test stack, frontend smoke tests, hands-on QA |
| [Rate Limiting](RATE_LIMITING.md) | Per-tier request budgets, trusted-proxy client identity, 429 handling |
| [Background Jobs](JOBS.md) | Job lifecycle, stats job, retention job |
| [Data Retention](DATA_RETENTION.md) | Retention periods and purging of logs and statistics |
| [Statistics](STATISTICS.md) | Market stats, account metrics |
| [Wallet Setup](WALLET_SETUP.md) | Operational checklist for coin daemons and hot wallets |
| [Square Setup](SQUARE_SETUP.md) | SCRIP top-ups, webhooks, catalog sync |
| [WordPress SSO onboarding](OIDC-WORDPRESS.md) | Putting "Sign in with tx.wtf" on WordPress sites |
| [Redis → Valkey](VALKEY_MIGRATION.md) | Why and how the key-value store moved to Valkey |
| [Garage → SeaweedFS](SEAWEEDFS_MIGRATION.md) | The S3 object-storage move to SeaweedFS |

## Features in depth

| Document | Description |
|----------|-------------|
| [Banking](BANKING.md) | Double-entry accounting, currencies, transfers |
| [Markets](MARKETS.md) | Order book exchange, matching engine, fees |
| [Wallet Integration](WALLET_INTEGRATION.md) | Crypto deposits, withdrawals, RPC integration |
| [Loans](LOANS.md) | Peer-to-peer lending, collateral, interest |
| [Social Media](SOCIAL_MEDIA_DESIGN.md) | Posts, reactions, hashtags, DMs |
| [Posts, Feed & Monetization](POSTS_AND_FEED.md) | Tipping, paid/disappearing posts, ranked feed, promotions, treasury, revenue sharing |
| [Messaging](MESSAGING.md) | Events, WebSockets, streams, pub/sub |
| [Encrypted Messaging](ENCRYPTED_MESSAGING.md) | Opt-in E2EE DMs: X3DH + Double Ratchet, key directory, federation |
| [Encrypted Media Store](ENCRYPTED_MEDIA.md) | Zero-knowledge media: per-file CEKs, multi-recipient sealed grants, revocation/rotation, federated grants |
| [Federation](FEDERATION.md) | Clustering + inter-domain peering: signed S2S propagation, web of trust, cross-domain value transfer, federated search |
| [OIDC Provider](OIDC.md) | "Sign in with tx.wtf": authorization code + PKCE, refresh tokens, registering relying parties |
| [Federated Authentication](FEDERATED_AUTH.md) | Cross-instance login brokering: globally unique subjects, shadow identities, per-peer group policy |
| [Email & Webmail](EMAIL.md) | Mail-in-a-Box integration, webmail SPA, marketplace |
| [Registry](REGISTRY.md) | Redis-protocol key-value store, Lua scripts |
| [Bot Memory](BOT_MEMORY.md) | Per-account, audience-scoped, queryable semantic memory |
| [Durable Blob Store](BLOB_STORE.md) | Large-blob backend: stable id/url, bytes-by-id, in-place update, arbitrary private types, tags/purpose search |
| [Permissions](PERMISSIONS.md) | Groups, roles, hierarchical access control |
| [Simulation](SIMULATION.md) | Test data, trading agents, CCXT |
| [Frontend](FRONTEND.md) | Web UI, SPA routing, JavaScript client |
| [The DSL: state_exec](cfos_dsl.md) | libcvc's state_exec (formerly `txwtf.cfos`) and TX.WTF's verbs |

## Roadmap and design

Plans and design records live in [`roadmap/`](roadmap). A document there that
says "retired from the roadmap" describes shipped work.

| Document | Description |
|----------|-------------|
| [Global Search](roadmap/GLOBAL_SEARCH.md) | Unified, access-aware search across content types |
| [nicotina (Ariadne client)](roadmap/ARIADNE_CLIENT.md) | The nicotina client and Ariadne apps on TX.WTF |
| [SCRIP Commerce & LLM Chat](roadmap/SCRIP_COMMERCE_AND_LLM_CHAT.md) | SCRIP purchases and metered LLM chat |
| [Modularization](roadmap/MODULARIZATION_ROADMAP.md) | Splitting the `txwtf` package into layered distributions |
| [Analytics & Permissions](roadmap/ANALYTICS_AND_PERMISSIONS_ROADMAP.md) | Analytics and permission-family roadmap |
| [Traffic Analytics](roadmap/TRAFFIC_ANALYTICS.md) | Operator traffic analytics: live connections, requests, bytes, refusals, countries, downsampled history |
| [Multi-device E2EE](roadmap/MULTI_DEVICE_E2EE.md) | Encrypted DMs on every device of an account: device keys, signed device lists, `dr-v2` |
| [Guest accounts, calls and call policy](roadmap/CALLS_AND_GUESTS.md) | Ephemeral guests by device key, call ringing over `/ws/events`, call policy, and the Ed25519 call tokens an arisrv relay admits (agreed) |
| [TX.WTF on libcvc](roadmap/LIBCVC_INTEGRATION.md) | pycvc in TX.WTF: cfos to state_exec, settings on the state tree kept in Postgres, TX.WTF under arisrvx, streams as rooms, worlds, and an app store (agreed) |
| [Cloud Infrastructure](roadmap/CLOUD_INFRASTRUCTURE_PLAN.md) | Cloud infrastructure platform plan |
| [Federated Ecosystem](roadmap/FEDERATED_ECOSYSTEM.md) | Running many deployments as one ecosystem (proposal) |
| [Encrypted Media Store](roadmap/ENCRYPTED_MEDIA_STORE.md) | M5 hardening |
| [OIDC Provider design](roadmap/OIDC_PROVIDER_DESIGN.md) · [Federated Auth design](roadmap/FEDERATED_AUTH.md) | Identity design records |
| [OSP Integration](roadmap/OSP_INTEGRATION_ANALYSIS.md) | Open Streaming Platform integration analysis |
| [E2EE](roadmap/E2EE.md) · [Federation](roadmap/FEDERATION.md) | Retired: shipped |
