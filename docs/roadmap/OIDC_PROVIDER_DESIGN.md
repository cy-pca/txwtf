# OIDC Identity-Provider Design

> **Document Version:** 1.0
> **Created:** July 14, 2026
> **Status:** Phases 1-4 implemented. See the phased plan below for what
> remains (an external relying party and a conformance run).
> **Related:** FEDERATION.md, CLOUD_INFRASTRUCTURE_PLAN.md, OSP_INTEGRATION_ANALYSIS.md

## Overview

This document describes turning **tx.wtf into an OpenID Connect (OIDC) Provider**
so other applications — the OSP video platform, the cloud/colocation console,
and any third-party relying party — can delegate login to tx.wtf ("Sign in with
tx.wtf") instead of maintaining their own credential stores. tx.wtf already owns
the user directory, group/permission model, and (via the federation module) a
per-domain asymmetric signing key with a published `.well-known` discovery
surface. An OIDC provider is a thin, standards-shaped layer over assets that
already exist.

### Goal

- A conformant OIDC Provider with:
  - Discovery (`/.well-known/openid-configuration`) and a JWKS endpoint.
  - Authorization Code flow with PKCE.
  - Signed ID Tokens (RS256) and a UserInfo endpoint.
  - Claims derived from the existing `User` + `Group` model.
- Compose cleanly with the planned **FreeIPA** integration so the identity
  *source* (local, FreeIPA, or hybrid) sits behind one stable OIDC surface.

## Why this is a small lift

`txwtf/core/federation.py` already implements, and has test coverage for, almost
every primitive an OIDC provider needs — just with Ed25519 for inter-domain
envelopes instead of RSA for ID Tokens:

- **Persisted asymmetric signing key** — `get_or_create_signing_key()` /
  `_load_private_key()` generate a keypair once and store the PKCS8 PEM in
  `GlobalSettings`, reused idempotently thereafter.
- **Anonymous settings access** — `_fed_get()` / `_fed_set()` read and write
  `GlobalSettings` (`parent_id IS NULL`) *bypassing the permissioned settings
  layer*, which is exactly what unauthenticated discovery endpoints need.
- **Public key export** — `get_public_key_pem()` / `_public_pem()`.
- **Stable key id** — `key_fingerprint()` / `build_key_id()` / `get_key_id()`.
- **Issuer/domain resolution** — `get_local_domain()` resolves the deployment's
  home domain (setting → env → default), reused directly as the OIDC issuer.
- **Root-mounted `.well-known` discovery** — the federation router declares
  `GET /.well-known/txwtf` and is mounted with no prefix in `create_app()`, so
  the pattern for serving OIDC discovery at the site root already exists.

Phase 1 reuses this pattern verbatim: a new `oidc.py` core module imports
federation's `_fed_get`/`_fed_set`/`get_local_domain` and mirrors its key
lifecycle, differing only in algorithm (RSA-2048 / RS256) and output format
(JWK instead of PEM).

## OIDC requirements vs. what already exists

| OIDC requirement | Already in the codebase | Gap (this design closes) |
|---|---|---|
| Signing keypair, persisted, idempotent | `federation.get_or_create_signing_key` (Ed25519) | RSA-2048 variant → `oidc.get_or_create_oidc_signing_key` |
| Anonymous read/write of key material | `federation._fed_get` / `_fed_set` | Reused as-is (imported) |
| `kid` derivation | `federation.key_fingerprint` / `build_key_id` | JWK `kid` = base64url(SHA-256(DER SPKI)) |
| Issuer identifier | `federation.get_local_domain` | `oidc.oidc_issuer` → `https://<domain>` |
| JWKS document | — | `oidc.oidc_public_jwk` / `oidc_jwks` (RFC 7517) |
| Discovery document | `federation.build_descriptor` (analogous) | `oidc.openid_configuration` (OIDC Discovery) |
| Root `.well-known` routes | `api/federation` mounted prefix-less | `api/oidc.get_oidc_router` |
| `/authorize` + `/token` + PKCE | — | ✅ Phase 3 (hand-rolled — see the note on authlib) |
| `/userinfo` + claims mapping | `User`, `Group`, `GroupAssociation` | ✅ Phase 3 |
| Client registry | — | ✅ Phase 2 (`OIDCClient` table) |
| Revocation / introspection / logout | — | ✅ Phase 4 |
| Key rotation | — | ✅ Phase 4 (`oidc_signing_key` table) |
| Persisted consent | — | ✅ Phase 4 (`OIDCConsent` table) |

## Architecture

### Phase 1 (this PR)

- **`txwtf/core/oidc.py`** — key management + document builders:
  - `get_or_create_oidc_signing_key(session)` — RSA-2048, PKCS8 PEM stored under
    `GlobalSettings` var `oidc.signing_private_pem`, idempotent.
  - `oidc_public_jwk(session)` / `oidc_jwks(session)` — RSA public key as a JWK /
    JWK Set. `n` and `e` are big-endian minimal-length base64url without padding
    (RFC 7518); `kid` is base64url(SHA-256(DER SPKI)) — stable in the key
    material and restart-safe.
  - `oidc_issuer(session)` — `https://<domain>` via `get_local_domain`.
  - `openid_configuration(session)` — the OIDC Discovery metadata document.
- **`txwtf/api/oidc.py`** — `get_oidc_router(engine)` factory returning an
  `APIRouter` with two anonymous GET routes at the site root:
  - `GET /.well-known/openid-configuration`
  - `GET /.well-known/jwks.json`
  Both open a DB session the same way federation's discovery routes do and
  return JSON with a permissive `Cache-Control`. Registered in `create_app()`
  with no prefix (mirroring the federation router) so paths resolve at root.

### Future tables (Phase 2+)

| Table | Purpose |
|---|---|
| `OIDCClient` | Registered relying parties: `client_id`, hashed `client_secret`, `redirect_uris`, allowed scopes/grant types, PKCE requirement, name/logo. |
| `OIDCAuthCode` | Short-lived authorization codes bound to `client_id`, `user_id`, redirect URI, scope, `code_challenge`/`method`, nonce; single-use. |
| `OIDCToken` | Issued access/refresh tokens (or their hashes) for introspection, refresh, and revocation. |

### Endpoints (full surface)

| Endpoint | Phase | Notes |
|---|---|---|
| `/.well-known/openid-configuration` | 1 ✅ | Provider metadata |
| `/.well-known/jwks.json` | 1 ✅ | RSA public JWK Set |
| `/oauth/authorize` | 3 ✅ | Auth Code + PKCE, interactive login + consent, `prompt`/`max_age`/`login_hint` |
| `/oauth/token` | 3 ✅ | Code→token and refresh grants |
| `/oauth/userinfo` | 3 ✅ | Claims from `User`/`Group` |
| `/oauth/revoke` | 4 ✅ | RFC 7009 |
| `/oauth/introspect` | 4 ✅ | RFC 7662 |
| `/oauth/logout` | 4 ✅ | RP-Initiated Logout 1.0 |

The discovery document already advertises `/oauth/authorize`, `/oauth/token`,
and `/oauth/userinfo` so relying parties can be configured against the final
URLs before those endpoints ship.

## Claims mapping

Standard OIDC claims map directly onto the existing `User` row and group
membership (no schema change required for Phase 3):

| Claim | Source |
|---|---|
| `sub` | `User.id` (stable, never reused) |
| `email` | `User.email` |
| `email_verified` | `User.email_verified` |
| `name` | `User.name` |
| `preferred_username` | `User.username` |
| `picture` | `User.avatar_url` |
| `zoneinfo` | `User.timezone` (IANA identifier) |
| `groups` | `GroupAssociation` → `Group.name` for the user |

The `groups` claim is populated from `GroupAssociation` join rows resolved to
`Group.name`. Whether relying parties should instead receive fine-grained
permissions (from `GroupPermission`) is an open question below.

## Composition with FreeIPA

> **Redesigned in [FREEIPA_INTEGRATION.md](FREEIPA_INTEGRATION.md) (December 2026).** FreeIPA now sits
> *downstream* of txwtf: txwtf pushes users, mapped groups and SSH keys into it, and can be its
> external identity provider over the device grant (D9). FreeIPA as an identity *source* behind this
> OIDC surface, described below, is deferred (D8).

`CLOUD_INFRASTRUCTURE_PLAN.md` plans FreeIPA as an identity backend with
local/FreeIPA/**hybrid** modes and bidirectional group sync. OIDC composes with
this cleanly by treating FreeIPA as an identity *source behind* the OIDC surface,
not a replacement for it:

- The OIDC provider always issues tx.wtf-signed ID Tokens; relying parties only
  ever trust one issuer and one JWKS, regardless of where the account lives.
- In hybrid mode the `/authorize` login step authenticates against whichever
  backend owns the account (local password vs. FreeIPA LDAP/Kerberos), then the
  same claim mapping applies. The `groups` claim can be sourced from synced
  `Group` rows (already kept in sync with FreeIPA groups per the cloud plan).
- SSO (SPNEGO/Kerberos) can later feed the `/authorize` endpoint so a Kerberos
  ticket yields an OIDC session without a password prompt.

This keeps OSP and other downstreams integrated against *one* OIDC provider even
as the identity source evolves.

## Signing algorithm choice

- **RS256 is the Phase 1 default** — it is the most widely supported ID Token
  algorithm across relying-party libraries and is mandatory-to-implement in the
  OIDC core spec. The provider advertises
  `id_token_signing_alg_values_supported: ["RS256"]`.
- The federation module already uses **Ed25519**; a later phase may additionally
  publish an **EdDSA** JWK (multiple keys in the JWK Set, selected by `kid`) for
  clients that prefer it, without dropping RS256.

## Phased plan

| Phase | Scope | Status |
|---|---|---|
| **1** | RSA signing key + `/.well-known/openid-configuration` + `/.well-known/jwks.json` | **Implemented** (PR #187) |
| **2** | `OIDCClient` / `OIDCAuthorizationCode` / `OIDCToken` tables + client registration | **Tables + `register_oidc_client()` shipped** (PR #188); `txwtf register-oidc-client` CLI shipped (Phase 3B); admin CRUD UI **TODO** |
| **3A** | Interactive `/oauth/authorize` (session cookie, login + consent forms) | **Implemented** (PR #197) |
| **3B** | Public (PKCE-only) clients, rotating refresh tokens (`offline_access`), atomic code burn, onboarding CLI, token/userinfo hardening | **Implemented** (this PR) |
| **4** | Revocation/introspection, RP-initiated logout, key rotation, `OIDCConsent` persistence, audit logging | **Implemented** (this PR). FreeIPA claims deferred — see below |
| **5** | Org SSO rollout: onboard first RPs, conformance, deprecate per-app logins | Rate limiting + audit logging **done**; remaining items need a real RP and the conformance suite |

### Definition of done — "tx.wtf is the org IdP"

The provider is only the **authoritative org SSO** once *all* of these hold:

- [x] interactive IdP login + session (no forwarded first-party bearer) — Phase 3A
- [x] a consent screen — Phase 3A, **persisted** in Phase 4
- [x] refresh tokens — Phase 3B
- [x] revocation + RP-initiated logout — Phase 4
- [x] key rotation with multiple published `kid`s — Phase 4
- [x] rate-limiting on the OAuth endpoints — [docs/RATE_LIMITING.md](../RATE_LIMITING.md)
- [x] audit logging on the OAuth endpoints — Phase 4
- [x] **at least one real relying party logging in end-to-end** —
      [`examples/oidc_rp/`](../../examples/oidc_rp/) is a complete external
      relying party, run as its own process against a TLS-served provider. Its
      `verify_flow.py` drives discovery → PKCE → interactive login → consent →
      code exchange → ID token verification against the published JWKS →
      UserInfo → refresh rotation → RP-initiated logout, and asserts each step.
      Confirmed against a live deployment: every check passed, the audit trail
      recorded the events, and logout deactivated the session and revoked the
      grant's tokens.

      What this does **not** cover is a production deployment at a real
      hostname with a publicly-trusted certificate. That is a deployment task,
      not an implementation one — the same script is the acceptance check to
      run against it.

Everything a third party interacts with is in place and has been exercised by
an external application. Remaining before declaring GA: onboard the first
production relying party, and run the conformance profile below.

### Phase 3 — make `/authorize` a real IdP flow (highest priority)

The endpoints exist but the current model is API-first (the RP forwards the
user's full first-party bearer, auto-consent) — fine for first-party apps, wrong
for third parties (design-note #5). Concrete tasks:

- [x] **IdP browser session** (PR #197): `/oauth/authorize` authenticates the
  end user via an interactive, signed session cookie (login form), *not* a
  forwarded API bearer.
- [x] **Consent screen** (PR #197): server-rendered consent form on every
  authorization. Persisted consent landed in Phase 4 (#200): an `OIDCConsent`
  row skips the prompt when the granted scopes already cover the request, and
  `prompt=consent|none|login` is honoured.
- [x] **Protocol completeness**: `state` + `nonce` + `at_hash` in the ID
  token; `max_age`/`auth_time`; `login_hint` (all Phase 4); `response_mode`
  (#210 — `query`, `fragment` and `form_post`, advertised as
  `response_modes_supported` and dispatched by `_authz_response`); exact-match
  `redirect_uri` and mandatory PKCE S256.
- [x] **Client auth methods** (Phase 3B): `client_secret_basic`/`_post` + `none`
  (public client + mandatory PKCE) for SPAs/native — `register_oidc_client(...,
  is_confidential=False)` issues no secret and the token endpoint accepts
  `client_id` alone for such clients. `private_key_jwt` remains optional/TODO.
- [x] **Client onboarding CLI** (Phase 3B): `txwtf register-oidc-client --name
  ... --redirect-uri ... [--scopes ...] [--public]` prints the `client_id` and
  the one-time `client_secret`.

### Phase 4 — token lifecycle + federation directory

- [x] **Refresh tokens** (shipped early, in Phase 3B): `offline_access` scope,
  rotating refresh tokens with family-wide reuse-detection revocation,
  `refresh_token` grant (with RFC 6749 §6 scope narrowing).
- [x] **Revocation & introspection**: `/oauth/revoke` (RFC 7009),
  `/oauth/introspect` (RFC 7662), and RP-initiated logout `/oauth/logout`
  (`end_session_endpoint`, `id_token_hint`, validated
  `post_logout_redirect_uri`).
- [x] **Key rotation**: several active `kid`s in the JWKS, `txwtf
  rotate-oidc-key`, and a grace window during which the retired key keeps
  being published so tokens it signed still verify. EdDSA remains open
  question #1; RS256 rotation is implemented.
- [x] **Consent persistence + `prompt`**: `OIDCConsent` records what was
  approved, subsets are honoured silently, and `prompt=none|login|consent` is
  implemented.
- [x] **Audit logging**: OIDC events land in the system log, including
  refresh-reuse and code-replay theft detection.
- [ ] **FreeIPA as a claim source** (deferred: FREEIPA_INTEGRATION.md D8 makes FreeIPA a
  downstream of txwtf instead): pluggable identity backend resolving
  `sub`/`email`/`groups` from FreeIPA (LDAP/Kerberos) for staff/infra, hybrid
  local+IPA users, IPA-group → `groups`-claim mapping. Depends on the FreeIPA
  track in `docs/roadmap/CLOUD_INFRASTRUCTURE_PLAN.md`. *(Ties to Open Q #3.)*

### Phase 5 — org SSO rollout & hardening

- [ ] **Onboard the first RPs**: `pkg.tx.wtf`, cvcpkg, internal dashboards —
  then migrate them off per-app login. The integration is proven and the
  procedure is written down: register with
  `txwtf register-oidc-client`, follow
  [`examples/oidc_rp/README.md`](../../examples/oidc_rp/README.md), and gate
  the cutover on `verify_flow.py` passing against the real deployment.
- [x] **Client onboarding** (#210): both. An admin UI over
  `/admin/oidc/clients` (permission `OIDCClientAdmin`) for register, rotate and
  delete, and RFC 7591 dynamic registration at `/oauth/register`, which stays
  off — and unadvertised in discovery — unless
  `TXWTF_OIDC_REGISTRATION_TOKEN` is set.
- [x] **Hardening — rate limiting**: every OAuth endpoint is covered by the
  general limiter; see [docs/RATE_LIMITING.md](../RATE_LIMITING.md).
- [x] **Hardening — audit logging**: Phase 4, above.
- [ ] **Conformance**: run the OpenID Connect **conformance suite** (Basic OP
  profile) before declaring GA. Needs the external tooling pointed at a
  deployed instance; nothing in the implementation is known to block it.

### Security note

The hardening review flagged the current OIDC flow's minor issues (atomic
auth-code burn, `no-store` headers, client-id timing) — those fixes landed on
master in Phase 3B, and Phase 4 added the remaining lifecycle surface. Keep the
anti-regression tests in `tests/test_oidc*.py` green across any future change
to this code.

## Decision: keep the in-house implementation (authlib dropped)

Earlier revisions of this document planned to replace the hand-rolled OAuth2
state machine with **authlib**. That is no longer the plan.

The original argument was that the state machine — code issuance, PKCE
verification, token exchange, refresh, error responses — is where correctness
risk concentrates, and hand-rolling it is error-prone. That was a fair
assessment of a fresh implementation. It no longer describes this one: the flow
has been through four adversarial review passes, the edge cases the argument
worried about (authorization-code double-spend, PKCE charset handling, refresh
reuse detection, revocation semantics, error-response shapes) have each been
found and fixed, and roughly ninety tests in `tests/test_oidc*.py` pin the
resulting behaviour.

Migrating now would rewrite exactly that hardened surface and discard the
review history attached to it, in exchange for edge-case handling the code
already has. The dependency-free implementation also keeps the provider
reviewable in one place, which is what made those reviews productive.

Revisit only if a concrete requirement appears that the in-house
implementation cannot meet — for example a grant type or a conformance
profile that would be substantially cheaper to adopt than to write.

## Open questions

1. **Signing algorithm** — RS256 only, or also publish EdDSA to align with
   federation's Ed25519 key? (Rotation now supports several published keys, so
   adding a second algorithm is no longer blocked on key management.)
2. **`groups` claim source** — expose coarse `Group.name` membership, or
   fine-grained `GroupPermission` entries (and under which scope)?

*(The former question 2, "adopt authlib?", is settled — see the decision above.)*

---

## Configuring an OIDC IdP

Two directions to keep distinct, because tx.wtf sits on both sides of them:

**A. Integrating a relying party *with an* IdP** (what an app does to delegate
login — this is what a third-party app does to use **tx.wtf as its IdP** once
this provider ships):

1. **Register the application** with the IdP to obtain a **Client ID** and
   **Client Secret** (in tx.wtf: an `OIDCClient` row — see *Future tables*).
2. **Specify redirect / callback URLs** where the IdP returns the authorization
   response after login (exact-match allow-list; no wildcards).
3. **Choose a grant type** for the app type. Prefer the **Authorization Code
   flow with PKCE** for everything; avoid the legacy Implicit flow (tokens in
   the URL fragment). SPAs and native apps use Authorization Code + PKCE; a
   confidential server app adds the client secret.
4. **Use the discovery endpoint** — `GET /.well-known/openid-configuration` — to
   auto-retrieve IdP metadata (authorization/token/userinfo endpoints, the
   `jwks_uri` for signature-verification keys, supported scopes/claims). tx.wtf
   already serves this in Phase 1, so RPs can autoconfigure.

**B. Registering an *external* IdP with a platform** (how a cloud service trusts
an IdP): e.g. AWS IAM lets you create an OIDC identity provider so the IdP can
request temporary credentials, then IAM roles define what those identities may
do. Google Cloud Identity Platform, GitHub Enterprise, Keycloak, and Auth0
offer the mirror-image: register an external OIDC IdP to drive SSO and
conditional-access policies. If tx.wtf is our IdP, this is the pattern **other
platforms** use to trust *us*; if we adopted an external IdP, it's what *we'd*
configure.

## Do we need our own IdP?

**Yes — and this provider work is that IdP.** The organisation already runs
several services that each authenticate independently (tx.wtf social/federation,
`pkg.tx.wtf`, cvcpkg, internal tooling/dashboards, mailbox, wallet). Without a
central IdP, every new service re-implements login, users juggle separate
credentials, and there is no single place to enforce MFA, session revocation,
or policy. An IdP fixes that with **SSO across all org services from one
identity + one policy point**.

There are two ways to *get* an IdP:

- **Be our own IdP** — tx.wtf becomes the OpenID Provider (the work in this
  doc). This is the right fit for a **federation-first, self-sovereign** project:
  we own identity end-to-end, depend on no external vendor (Auth0/Google), reuse
  the federation Ed25519 signing/discovery machinery, and it composes cleanly
  with the planned **FreeIPA** integration (FreeIPA as the internal directory for
  staff/infra identities; tx.wtf as the OIDC front that apps integrate with — see
  *Composition with FreeIPA*).
- **Adopt an external IdP** (Auth0, Keycloak, Google, GitHub Enterprise) and make
  tx.wtf + the other services relying parties. Faster to stand up and less to
  maintain, but it cedes control of identity, adds cost/vendor lock-in, and is an
  awkward fit for a decentralised project that is itself becoming an identity
  authority.

**Recommendation:** build tx.wtf as the org IdP (already underway), backed by
FreeIPA for internal identities, and document the RP-integration steps above so
third-party apps can onboard. **Status:** Phases 1–4 are implemented — discovery, keys with rotation, the
full `/authorize`+`/token`+`/userinfo` flow with an IdP-side browser session
and consent screen, refresh tokens, revocation, introspection, and
RP-initiated logout. Third-party RPs never need the user's first-party bearer.
The remaining prerequisite before declaring it the authoritative org SSO is
operational rather than functional: onboard a real relying party end to end and
run the conformance profile. A stopgap **Keycloak** is no longer worth
standing up, since it would be throwaway; weigh
that against just prioritising Phases 3–4 here.
