# Federated Authentication Design

> **Document Version:** 1.0
> **Created:** September 8, 2026
> **Status:** Phases 1–6 implemented; see [Phase plan](#phase-plan) for what is
> deferred.
> **Related:** [FEDERATION.md](../FEDERATION.md), [OIDC.md](../OIDC.md),
> [OIDC_PROVIDER_DESIGN.md](OIDC_PROVIDER_DESIGN.md)

## The gap

TX.WTF federation federates **content, value, search, and messaging** over a
signed Ed25519 web of trust. It does **not** federate *authentication*:

- There is no cross-domain login delegation. A user who exists only on
  `instance-B` cannot sign in to a relying party registered on `instance-A`.
- Identity is strictly per-domain. The OIDC `sub` claim is `str(user.id)` — a
  local autoincrement integer — so `sub=42` means a different person on every
  instance. Any relying party that keys accounts on `sub` alone **silently
  merges unrelated users** the moment it trusts more than one issuer.
- Consequently you cannot point `cyberpcangel.com` at one instance and have it
  honour peer-instance identities.

Downstream, this forces every relying party to become multi-issuer aware: N
"Sign in with ⟨instance⟩" buttons, N discovery/JWKS/PKCE configurations, N sets
of client credentials, and account linking keyed on `(iss, sub)` rather than
`sub`. It also leaves group→role mapping undefined across issuers — with a
single shared shim, `tx.wtf`'s `root` group would make every `root` an admin
everywhere.

## The fix: txwtf instances broker each other

Rather than push the problem onto every relying party (a per-RP multi-issuer
shim) or bolt on a separate component (a Keycloak broker), **make a txwtf
instance an identity broker for its peers**. The instance already has the two
things a broker needs and Keycloak would have to be told about by hand:

- a **conformant OIDC Provider** (`docs/OIDC.md`) — so it can face relying
  parties; and
- a **signed peer trust graph** with published keys and authenticated S2S
  transport (`docs/FEDERATION.md`) — so it can *bootstrap* upstream provider
  relationships automatically instead of an operator hand-registering N
  clients on N instances.

```mermaid
sequenceDiagram
    participant RP as Relying party (cyberpcangel.com)
    participant A as Broker instance A
    participant B as Home instance B
    RP->>A: GET /oauth/authorize (one issuer, one client)
    A->>A: login page + "sign in with another instance" chooser
    A->>B: GET /oauth/authorize (A is an RP of B; PKCE)
    B->>B: user authenticates + consents at their HOME instance
    B-->>A: 302 /federation/auth/callback?code
    A->>B: POST /oauth/token, verify ID token vs B's JWKS
    A->>A: map (iss, sub) -> FederatedIdentity -> shadow User; mint session
    A-->>RP: 302 with code; ID token sub = <uuid>@B, home_domain = B
```

The relying party integrates with **exactly one issuer** and never learns the
mesh exists. `sub` values it receives are globally unique, so the `(iss, sub)`
composite-key requirement disappears; provenance travels in `home_domain`.

### Why not the alternatives

| Route | Verdict |
| --- | --- |
| Multi-issuer RP shim (extend `txwtf-sso.php`, key on `(iss, sub)`) | Works, but re-implemented per relying party, and every new instance is an RP-side deployment. Still needs a per-issuer group policy defined by hand. Fine as a stopgap; not a fix to txwtf. |
| Keycloak (or similar) broker | Correct shape, wrong location: a new stateful component to operate, with each txwtf instance hand-registered as an upstream provider. It cannot use the peer trust graph, so it duplicates it. |
| **Broker inside txwtf (this design)** | Reuses the OP that already exists, bootstraps upstream providers over the S2S signed channel, and lands the trust/group policy next to the trust model that already governs peers. |

Crucially the two are **not exclusive**: brokered instances are ordinary OIDC
providers, so an RP that wants to talk to several brokers still can.

### Network scope

Brokering is an ordinary OIDC leg over public HTTPS. Instances **do not need to
share a federated network** for it to work — the broker only needs to reach each
upstream issuer's discovery, JWKS, and token endpoints. Peering is used to
*bootstrap and gate* the relationship (auto-registration, trust floor), not to
carry the login. A manually configured provider works with no peering at all.

> **Operational rule:** every issuer must be publicly reachable. An issuer
> behind a VPN-only address takes logins down for everyone who resolves it.

## Design

### Identity model

Three concepts, kept deliberately separate:

| Concept | Table | Meaning |
| --- | --- | --- |
| **Upstream provider** | `federated_auth_provider` | A peer instance this deployment will delegate authentication to, plus the client credentials it holds *at* that peer and the policy applied to identities from it. |
| **Federated identity** | `federated_identity` | The immutable link `(origin_domain, remote_subject) → local user`. Never reassigned. |
| **Shadow user** | `user` (with `home_domain` set) | A local `User` row representing a remote person, so every existing subsystem (posts, groups, permissions, wallet) works unchanged. Has no usable password. |

A shadow user's `username` is namespaced `bob@instance-b`, so it can never
collide with a local `bob`, and `home_domain` marks it non-local. Password
authentication against a shadow user is refused outright — a shadow account is
reachable only through its home instance.

### Globally-unique subjects

`sub` becomes configurable, with a per-client override so existing relying
parties are not broken by a deployment-wide change:

| Format | `sub` value | Use |
| --- | --- | --- |
| `legacy` | `str(user.id)` | Default. What ships today; preserves existing RP account links. |
| `uuid` | `User.subject_uuid` | Opaque, stable, collision-free without exposing the domain. |
| `federated` | `<subject_uuid>@<home_domain>` | Globally unique *and* self-describing. Recommended for anything multi-instance. |

Every user gains a `subject_uuid` (UUID4, assigned on demand and never
reassigned) regardless of the configured format, so switching formats later
requires no backfill.

**Brokered identities always use the domain-qualified form**, whatever the
global setting says: a shadow user's local row id carries no meaning to a
relying party, and provenance must not be silently discardable. There is no
back-compat cost because brokered identities do not exist today.

### Trust, provisioning, and group policy

Every knob defaults to the safe end.

- **Trust gate.** A peer must be `active` and at or above `FEDERATION_AUTH_MIN_TRUST`
  (default `0.5` — deliberately stricter than the content floor of `0.2`;
  asserting *who someone is* deserves more trust than relaying a post) before it
  may be auto-provisioned or may broker a login.
- **Provisioning policy** (`auth_provisioning`): `disabled` (default) rejects
  everything; `linked_only` authenticates identities an operator or user has
  already linked but creates nothing; `auto` creates a shadow user on first
  successful login.
- **Group policy**, per provider — this is the piece a naive shared shim gets
  wrong:

  | Mode | Behaviour |
  | --- | --- |
  | `ignore` (default) | Remote group claims are recorded but grant nothing. The user receives `default_groups` only (by default the deployment's `user` group plus `federated-users`). `root` on a peer grants nothing here. |
  | `map` | Only groups named in an explicit `{remote: local}` map are granted. Everything else is dropped. |
  | `mirror` | Remote group names are applied verbatim. Requires trust ≥ `mirror_min_trust`; intended only for meshes under one operator. A `deny` list still applies and is enforced last. |

- **Email trust.** `email_verified` from a peer is downgraded to `false` unless
  the peer's effective trust is at or above `FEDERATION_AUTH_EMAIL_TRUST_FLOOR`.
  An unverified-but-asserted address must never be usable for account recovery.

### Security properties

- **Origin authority.** A peer may assert identities **only in its own
  namespace**. `iss` on the upstream ID token must match the provider's issuer,
  which must correspond to the provider's domain; a `FederatedIdentity` is keyed
  by that domain. Peer B can never speak for `alice@C`.
- **Redirect containment.** When a peer auto-registers as a client, every
  requested `redirect_uri` must live under that peer's own domain over HTTPS.
  Otherwise a low-trust peer could register a redirect it does not control and
  harvest authorization codes.
- **PKCE on the upstream leg**, mandatory `S256`, exactly as on the downstream
  leg. Plus a single-use `state` bound to a server-side request row, and a
  `nonce` checked against the returned ID token.
- **Single-use, expiring auth requests.** The `FederatedAuthRequest` row is
  consumed atomically on callback; a replayed callback finds nothing.
- **Full ID token verification**: RS256 signature against the upstream JWKS
  (fetched by `kid`, cached, refreshed on miss), `iss`, `aud` contains our
  client id, `exp`/`iat` within skew, and `nonce`.
- **SSRF containment.** Every outbound broker call (discovery, JWKS, token,
  userinfo) goes through `net_guard.assert_safe_url`, so an attacker-influenced
  issuer cannot be pointed at link-local or private address space.
- **Revocation follows trust.** Suspending or blocking a peer disables its
  provider and terminates live sessions held by its identities.
- **Back-channel logout both ways.** The broker registers a back-channel logout
  URI at the upstream; a logout at the home instance kills the shadow session
  and propagates onward to the broker's own relying parties.

## Phase plan

| Phase | Content | Status |
| --- | --- | --- |
| **1** | Globally-unique subjects: `User.subject_uuid`, `oidc_subject_format` setting, per-client override, domain-qualified subjects for remote identities. | ✅ |
| **2** | Identity model: `FederatedIdentity`, shadow users (`User.home_domain`), provisioning policy, password login refused for shadow accounts. | ✅ |
| **3** | Upstream provider registry + peer auto-registration over the signed S2S channel (`/federation/auth/client`, `/federation/auth/metadata`), descriptor advertisement. | ✅ |
| **4** | The broker flow: instance chooser on the login page, `/oauth/authorize/federated`, `/federation/auth/callback`, upstream discovery/JWKS/token, resume of the downstream flow. | ✅ |
| **5** | Claim and group mapping policy, `home_domain`/`federated` claims, default groups, email-trust downgrade. | ✅ |
| **6** | Session lifecycle: back-channel logout inbound from the upstream and onward to local RPs; peer suspension kills sessions. | ✅ |
| **7** | Admin surface for providers (`/admin/federation/auth/providers`) and the direct app-login path (`/auth/federated/*`) for the txwtf SPA itself. | ✅ |
| **8** | Deferred: pairwise/sectoral subject identifiers; OpenID Federation 1.0 (entity statements / trust chains) as an alternative to peer-graph bootstrap; automated re-registration on upstream secret rotation; provider secrets in sealed storage rather than a database column. | ⏳ |

## Deferred, with reasons

- **Pairwise subjects.** `sub` is `public` today. Pairwise would prevent RP
  correlation, but interacts with brokering (the broker would need to be
  pairwise to its RPs while public to its upstreams) and is orthogonal to
  closing the collision bug.
- **OpenID Federation 1.0.** The right long-term answer for meshes with no
  pre-existing peering. The peer graph already carries signed keys and trust
  scores, so it is a better bootstrap for *this* mesh today; entity statements
  become worthwhile when instances federate identity without federating
  anything else.
- **Sealed provider secrets.** The broker must hold upstream client secrets in
  recoverable form. They live in a database column today, like every other
  recoverable secret in the deployment; moving the class of them to a sealed
  store is its own piece of work.
