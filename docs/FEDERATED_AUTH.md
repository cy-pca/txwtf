# Federated Authentication (as-built)

TX.WTF federation moves content, value, search and messaging between instances.
**Federated authentication** adds the missing piece: a person whose account
lives on one instance can sign in to a relying party registered on another, and
subjects (`sub`) are globally unique so a relying party can trust more than one
issuer without merging unrelated people.

An instance that does this is a **broker**: an OpenID Provider to its relying
parties (see [OIDC.md](OIDC.md)) and an OpenID *client* of its peers.

> Federated authentication is **disabled by default**, provisioning is
> **disabled by default**, and a peer's group claims **grant nothing** until an
> operator says otherwise. Nothing about this feature is on until you turn it
> on.

The design rationale, the alternatives that were weighed, and what is
deliberately deferred live in
[roadmap/FEDERATED_AUTH.md](roadmap/FEDERATED_AUTH.md).

## Contents

- [What this buys you](#what-this-buys-you)
- [The flow](#the-flow)
- [Enabling it](#enabling-it)
- [Adding an upstream instance](#adding-an-upstream-instance)
- [Subject identifiers](#subject-identifiers)
- [Enabling federated subjects for a ring](#enabling-federated-subjects-for-a-ring-required)
- [Group policy](#group-policy)
- [Shadow accounts and linking](#shadow-accounts-and-linking)
- [Native, terminal and browser apps](#native-terminal-and-browser-apps)
- [Logout and revocation](#logout-and-revocation)
- [Endpoints](#endpoints)
- [Settings & tuning knobs](#settings--tuning-knobs)
- [Security model](#security-model)
- [Gotchas & limitations](#gotchas--limitations)
- [Testing & verification](#testing--verification)

## What this buys you

Point an application — a WordPress site, the OSP video platform, anything that
speaks OIDC — at **one** txwtf instance. That instance can then honour
identities from every peer it brokers for. The application needs:

- one issuer,
- one client registration,
- one discovery document and JWKS,

and it receives `sub` values that are unique across the whole mesh, plus
`home_domain` and `federated` claims naming where each person actually came
from.

Without this, the same result requires the relying party itself to be
multi-issuer aware: N buttons, N registrations, per-issuer discovery, and
account linking keyed on `(iss, sub)` because `sub` alone collides. That work is
re-done in every relying party, and every new instance is an RP-side
deployment.

## The flow

```mermaid
sequenceDiagram
    participant RP as Relying party
    participant A as Broker (alpha)
    participant B as Home instance (beta)
    RP->>A: GET /oauth/authorize
    A-->>RP: login page + instance chooser
    RP->>A: POST /oauth/authorize/federated (domain=beta)
    A->>B: 302 /oauth/authorize (client_id from bootstrap, PKCE, nonce)
    B-->>B: user signs in and consents at their OWN instance
    B->>A: 302 /federation/auth/callback?code&state
    A->>B: POST /oauth/token (code + verifier + client secret)
    B-->>A: id_token
    A->>B: GET /.well-known/jwks.json (cached)
    A-->>A: verify iss/aud/exp/nonce; (beta, sub) -> shadow user; session
    A-->>RP: 302 code; ID token sub=<uuid>@beta, home_domain=beta
```

The user's password is only ever typed into **their own instance**. The broker
never sees it.

## Enabling it

On the **broker** (the instance relying parties point at):

```bash
curl -sS -X PUT https://alpha.example/admin/federation/auth/settings \
  -H "Authorization: Bearer $ADMIN_JWT" -H 'Content-Type: application/json' \
  -d '{"enabled": true, "provisioning": "auto", "subject_format": "federated"}'
```

On each **home instance** (one that will vouch for its own users):

```bash
curl -sS -X PUT https://beta.example/admin/federation/auth/settings \
  -H "Authorization: Bearer $ADMIN_JWT" -H 'Content-Type: application/json' \
  -d '{"enabled": true}'
```

A home instance needs `enabled: true` so it will issue client credentials to a
peer; it does not need a provisioning policy unless it also brokers.

Both require federation itself to be on (`TXWTF_LOCAL_DOMAIN` +
`TXWTF_FEDERATION_ENABLED`, see [FEDERATION.md](FEDERATION.md)).

## Adding an upstream instance

**Bootstrapped over the peer channel (recommended).** The instances must
already be peers, `active`, and at or above `FEDERATION_AUTH_MIN_TRUST`:

```bash
curl -sS -X POST https://alpha.example/admin/federation/auth/providers \
  -H "Authorization: Bearer $ADMIN_JWT" -H 'Content-Type: application/json' \
  -d '{"domain": "beta.example", "display_name": "Beta"}'
```

The broker signs a request to `https://beta.example/federation/auth/client` with
its Ed25519 federation key. Beta verifies the signature, checks the trust gate,
registers a confidential client whose only redirect URI is
`https://alpha.example/federation/auth/callback`, and returns the credentials.
No operator touches beta.

**Configured by hand.** For an instance you do not peer with, register a client
there yourself and supply the credentials:

```bash
curl -sS -X POST https://alpha.example/admin/federation/auth/providers \
  -H "Authorization: Bearer $ADMIN_JWT" -H 'Content-Type: application/json' \
  -d '{"domain": "gamma.example", "issuer": "https://gamma.example",
       "client_id": "...", "client_secret": "..."}'
```

Either way the provider appears in the login page's instance chooser and in
`GET /auth/federated/providers`.

Re-posting a bootstrapped provider is a no-op while the broker still holds a
secret. Re-asking would *rotate* the credential at the peer, which revokes the
broker's grants there and signs every brokered user out; delete the provider
first if that is genuinely what you want.

## Subject identifiers

`sub` is the only durable handle a relying party has on a person, so its shape
is a correctness concern.

| `subject_format` | `sub` | When |
| --- | --- | --- |
| `legacy` | `str(user.id)` | Default. Preserves the account links of relying parties already onboarded. |
| `uuid` | a stable UUID | Opaque and collision-free without naming the domain. |
| `federated` | `<uuid>@<home_domain>` | Globally unique *and* self-describing. **Use this for anything multi-instance.** |

Set it deployment-wide via `subject_format` in the settings call above, or per
relying party:

```bash
curl -X PATCH https://alpha.example/admin/oidc/clients/<client_id> \
  -H "Authorization: Bearer $ADMIN_JWT" -H 'Content-Type: application/json' \
  -d '{"subject_format": "federated"}'
```

> **Changing the format changes `sub`**, which unlinks the accounts of every
> relying party that does not have an explicit override. Move new relying
> parties onto `federated` per-client, and change the deployment default only
> with the RPs' knowledge.

**A brokered identity is always `<uuid>@<home_domain>`**, whatever the setting
says. A shadow account's local row id means nothing to a relying party and
provenance must not be silently discardable.

## Enabling federated subjects for a ring (REQUIRED)

**For any instance that participates in a federation ring, set the subject
format to `federated`.** This is not the default, and leaving it at the default
(`legacy`) is the single most common way to get subject handling subtly wrong
across a ring.

```bash
# On every instance in the ring:
curl -sS -X PUT https://<instance>/admin/federation/auth/settings \
  -H "Authorization: Bearer $ADMIN_JWT" -H 'Content-Type: application/json' \
  -d '{"subject_format": "federated"}'
```

### Why it is required

A ring can hold two different people with the same username on different
instances — `tfx` at `tx.wtf` and `tfx` at `snobunny.com` are **distinct
people**. A relying party keys its accounts on `sub`, so `sub` must never
conflate them. With `subject_format = "federated"`, every subject the instance
issues is `<uuid>@<home_domain>`:

| Person | `sub` (federated) | `preferred_username` |
| --- | --- | --- |
| `tfx` on `tx.wtf` (local) | `<uuidA>@tx.wtf` | `tfx` |
| `tfx` on `snobunny.com` (brokered) | `<uuidB>@snobunny.com` | `tfx@snobunny.com` |

Different `uuid`, different domain, different local account — no collision,
symmetric across the whole ring, and self-describing (a client can see *where*
an identity came from without a lookup).

**Brokered identities are already `<uuid>@<home_domain>` regardless of this
setting** — that path is always safe. What `legacy` gets wrong is *local*
users: it issues them a bare autoincrement row id (`"42"`). That never
*collides* with a brokered `<uuid>@domain` (an integer is not a UUID), so it is
not a security hole — but it is not globally unique, not self-describing, and
asymmetric with the brokered form, which is exactly the ambiguity a ring must
not carry. `federated` removes it.

### Two rules for client integrators

1. **Key accounts on `sub`, never on `preferred_username`.** Per OIDC,
   `preferred_username` is display-only and is not guaranteed stable or unique.
   Here it is deliberately asymmetric (bare for local users, `name@domain` for
   brokered ones). `sub` is the stable, globally-unique handle.
2. **Treat `sub` as opaque.** Do not parse `<uuid>@<domain>` to make trust
   decisions; use the `home_domain` and `federated` claims for provenance
   instead.

> **Changing the format changes `sub`**, unlinking the accounts of any relying
> party without a per-client override (`PATCH /admin/oidc/clients/<id>
> {"subject_format": ...}`). Set `federated` **before** onboarding relying
> parties to a ring, or coordinate the change with every RP already onboarded.

## Group policy

This is the part a single shared shim gets wrong: with one set of mappings
across issuers, `tx.wtf`'s `root` makes every `root` an administrator
everywhere. Here the policy is **per provider** and defaults to granting
nothing.

| Mode | Behaviour |
| --- | --- |
| `ignore` (default) | Remote groups are recorded and grant nothing. The user gets `default_groups` only. |
| `map` | Only groups in an explicit `{remote: local}` map are granted. |
| `mirror` | Remote names applied verbatim. Requires peer trust ≥ `FEDERATION_AUTH_MIRROR_MIN_TRUST` (0.9). For meshes under one operator. |

A `deny` list is applied **last** in every mode, so a mapping or a mirror can
never reintroduce a name you excluded.

**Default groups.** Whatever the mode, a brokered identity also joins the
default groups. Unless you configure them, these are the deployment's own
default user group (`user`, the one every self-registered account joins) and
`federated-users`. So a person signing in through a trusted peer is an ordinary
user here: their session can use the API and the SPA with the permissions a
local account starts with (`PermissionGroups.user`). That includes moving
value: bank transfers, market orders, loans, crypto wallet withdrawals and
billing. The peer's *own* group claims still grant nothing under `ignore`. Who
is provisioned at all is still gated by the provisioning mode and
`FEDERATION_AUTH_MIN_TRUST`.

To keep brokered accounts apart, replace the default: set `default_groups`
deployment-wide (`PUT /admin/federation/auth/settings {"default_groups":
["federated-users"]}`) or per provider in `group_policy_config`, or put the
user group in a provider's `deny` list. A configured list is used exactly as
given, so include `user` in it when you want it. Groups are re-applied
(additively) at every sign-in, so existing shadow accounts pick up the default
at their next one. A group granted earlier is not taken away.

```bash
curl -X PATCH https://alpha.example/admin/federation/auth/providers/beta.example \
  -H "Authorization: Bearer $ADMIN_JWT" -H 'Content-Type: application/json' \
  -d '{"group_policy": "map",
       "group_policy_config": {
         "map": {"moderators": "beta-moderators"},
         "deny": ["root"],
         "default_groups": ["user", "federated-users"]
       }}'
```

The `groups` claim the broker then issues to *its* relying parties is the local
result of this policy — never the upstream's raw list.

## Shadow accounts and linking

A brokered person gets a local `User` row so every existing subsystem (posts,
groups, permissions, wallet) works unchanged:

- `username` is namespaced `bob@beta.example`, so it can never collide with a
  local `bob`;
- `home_domain` is set, which marks the account non-local;
- there is **no usable password**, and a local password login against a shadow
  account is refused outright;
- `email` is a stable placeholder in the reserved `.invalid` TLD — the real
  address belongs to the home instance and is kept on the identity record.

Someone who already has a local account should be **linked** rather than given a
second, shadow one:

```bash
curl -X POST https://alpha.example/admin/federation/auth/identities/link \
  -H "Authorization: Bearer $ADMIN_JWT" -H 'Content-Type: application/json' \
  -d '{"origin_domain": "beta.example", "remote_subject": "<their sub at beta>",
       "user_id": 42}'
```

With `provisioning: "linked_only"` the broker authenticates linked identities
and creates nothing, which is the right setting for a closed user base.

## Native, terminal and browser apps

A first-party app such as nicotina does not only want a brokered person's
identity; it wants to call the broker's **REST API** as them. The REST API
takes only the broker's own session JWT, and a shadow account has no password,
so `POST /user/login` cannot serve them. Instead the app signs in with OIDC
at the broker and exchanges the access token for an API session at
`POST /user/login/oidc` (full detail in
[OIDC.md](OIDC.md#native-terminal-and-browser-apps-signing-in-to-the-api)):

```mermaid
sequenceDiagram
    participant App as App (native, terminal or browser)
    participant A as Broker (alpha)
    participant B as Home instance (beta)
    App->>A: /oauth/authorize (PKCE, loopback or https redirect)<br/>or /oauth/device_authorization
    A-->>App: sign-in page with "sign in with your home instance"
    App->>A: chooser: beta
    A->>B: delegated login (the flow above)
    B-->>A: verified ID token: shadow account, broker session
    A-->>App: consent ("Full access to your account"), then code / device approval
    App->>A: POST /oauth/token -> access token (txwtf.api)
    App->>A: POST /user/login/oidc -> {user, token, session_uuid, ...}
    App->>A: GET /user/ with the session token -> the shadow account
```

The sign-in pages are the same ones `/oauth/authorize` serves, for both the
code flow and the device flow's verification page (`/oauth/device`), so the
instance chooser appears in both. The password is typed only at the home
instance; the broker mints its own session for the shadow account.

**What the session may do is the group policy.** By default a brokered
identity joins the deployment's default user group (`user`) and
`federated-users` (see [Default groups](#group-policy)), so its API session can
use the broker's API like a local account's, `GET /user/` included. No operator
step is needed. If you configured `default_groups` without the user group, or
put it in a provider's `deny` list, the session still authenticates but is
refused by permission-checked endpoints.

Logout and revocation reach these sessions too: the back-channel logout and
peer-suspension paths below end every session the shadow account holds, and
withdrawing the app's grant ends the sessions it minted.

## Logout and revocation

- **Back-channel logout inbound.** The broker registers
  `https://<broker>/federation/auth/logout` as its back-channel logout URI at
  each upstream. When the home instance ends the user's session it POSTs a
  logout token; the broker verifies it against that instance's JWKS, ends the
  shadow session, and propagates onward to its own relying parties.
- **Peer suspension.** Suspending or blocking a peer disables its provider and
  terminates every live session held by identities it brokered. Withdrawing
  trust withdraws access, not merely future logins.
- **Per-identity.** `POST /admin/federation/auth/identities/disable` stops
  honouring one identity and ends its sessions.
- **Provider deletion** ends the sessions of everyone who arrived through it.

## Endpoints

| Method & path | Caller | Purpose |
| --- | --- | --- |
| `GET /federation/auth/metadata` | anyone | Whether this instance brokers, and its issuer. |
| `POST /federation/auth/client` | a peer (signed) | Issue OIDC client credentials to the calling peer. |
| `POST /federation/auth/logout` | an upstream | Back-channel logout for a brokered identity. |
| `POST /oauth/authorize/federated` | browser | Delegate an in-flight authorization to a home instance. |
| `GET /federation/auth/callback` | browser | Return leg; verifies, maps, signs in, resumes. |
| `GET /auth/federated/providers` | browser | The instance chooser. |
| `POST /auth/federated/start` | browser | Delegated sign-in to this deployment's own UI. |
| `GET/PUT /admin/federation/auth/settings` | admin | Feature switch, provisioning, subject format. |
| `GET/POST /admin/federation/auth/providers` | admin | List / bootstrap / configure upstreams. |
| `PATCH/DELETE /admin/federation/auth/providers/{domain}` | admin | Group policy, enable/disable, removal. |
| `GET /admin/federation/auth/identities` | admin | Brokered identities and what each peer claimed. |
| `POST /admin/federation/auth/identities/link` | admin | Bind a remote identity to a local account. |
| `POST /admin/federation/auth/identities/disable` | admin | Stop honouring one identity. |

Admin endpoints require the `FederationAdmin` permission.

The federation descriptor (`GET /.well-known/txwtf`) gains a `federated_auth`
block advertising whether brokering is enabled and where to ask for credentials.

## Settings & tuning knobs

Defaults live in `txwtf/core/defaults.py`; runtime values are stored in the
`federation` settings group.

| Knob | Default | Meaning |
| --- | --- | --- |
| `FEDERATION_AUTH_ENABLED` | `0` | Master switch. |
| `FEDERATION_AUTH_PROVISIONING` | `disabled` | `disabled` / `linked_only` / `auto`. |
| `FEDERATION_AUTH_MIN_TRUST` | `0.5` | Trust required to auto-register or broker. Stricter than the content floor (`0.2`) on purpose. |
| `FEDERATION_AUTH_EMAIL_TRUST_FLOOR` | `0.7` | Below this, a peer's `email_verified: true` is recorded but not honoured. |
| `FEDERATION_AUTH_MIRROR_MIN_TRUST` | `0.9` | Trust required for the `mirror` group policy. |
| `FEDERATION_AUTH_DEFAULT_GROUPS` | `federated-users` | Local groups every brokered identity joins, after the deployment's default user group (`user`). Storing `default_groups` replaces both; see [Group policy](#group-policy). |
| `FEDERATION_AUTH_REQUEST_TTL_SECONDS` | `600` | Lifetime of an in-flight delegated login. |
| `FEDERATION_AUTH_DISCOVERY_TTL_SECONDS` | `3600` | Freshness of cached upstream discovery/JWKS. |
| `FEDERATION_AUTH_HTTP_TIMEOUT_SECONDS` | `10.0` | Budget for one outbound broker call. |
| `FEDERATION_AUTH_ALLOW_DISCOVERY` | `0` | Let the login page accept a free-form `user@domain` and bootstrap on demand. |
| `OIDC_SUBJECT_FORMAT` | `legacy` | Deployment-wide `sub` format. |

## Security model

- **The password never leaves home.** Authentication happens at the user's own
  instance; the broker sees only a signed ID token.
- **Full ID token verification** — RS256 against the upstream JWKS (refetched
  once on an unknown `kid`, so an upstream rotation does not lock users out),
  `iss`, `aud`, `exp`/`iat` within skew, and the `nonce` we sent.
- **PKCE (`S256`) on the upstream leg**, as on the downstream one.
- **Single-use state.** The in-flight request is a database row consumed
  atomically on callback, so a captured callback URL is useless twice.
- **Origin authority.** A peer may assert subjects only inside its own
  namespace; identities are keyed `(origin_domain, remote_subject)`, never on
  the subject alone.
- **Redirect containment.** A peer bootstrapping a client may only be issued
  redirect URIs that are `https` on its own domain.
- **SSRF containment.** Every outbound broker call passes
  `net_guard.assert_safe_url`, so an attacker-influenced issuer cannot be aimed
  at private address space.
- **CSRF.** `/oauth/authorize/federated` is behind the same double-submit token
  and `Sec-Fetch-Site` check as the password form — otherwise a cross-site
  auto-submit could start a delegated login to an attacker's instance and plant
  their session.
- **Open-redirect containment.** `return_to` on the app path must be a
  same-site absolute path; anything else falls back to `/`.
- **Trust gates everything automatic**: auto-registration, mirroring groups, and
  honouring `email_verified` all have their own floors.

## Gotchas & limitations

- **Every issuer must be publicly reachable.** The broker fetches discovery,
  JWKS and tokens over ordinary HTTPS. An issuer behind a VPN-only address takes
  logins down for everyone who resolves it. This is the one hard operational
  rule.
- **Instances do not have to share a federated network** — peering bootstraps
  and gates the relationship, it does not carry the login. A hand-configured
  provider works with no peering at all.
- **Upstream client secrets are stored recoverably** in
  `federated_auth_provider.client_secret`. The broker must present them; a
  sealed store for this class of secret is roadmap work.
- **Subject format changes unlink accounts** for relying parties without an
  explicit override. See [Subject identifiers](#subject-identifiers).
- **`email_verified` on the local `User` row stays false** for shadow accounts.
  The verified address is the home instance's, recorded on the identity record;
  the local column tracks the local (placeholder) address and must not claim
  otherwise.
- **Pairwise subjects are not supported.** `subject_types_supported` is
  `["public"]`.
- **A shadow account's display name is refreshed from the upstream on every
  login.** A *linked* local account is not: it belongs to its owner here, and a
  peer must not be able to rewrite it.

## Testing & verification

[tests/test_federated_auth.py](../tests/test_federated_auth.py) boots two
complete applications in one process — a broker and a home instance — meshes
them as trusted peers, and drives the whole delegated login over in-process
ASGI transport: bootstrap, discovery, the browser leg at the home instance,
token exchange, ID-token verification against the real published JWKS, identity
mapping, and session issue. No Docker, no network.

The same harness drives the native-app path end to end: a user homed on beta
signs in at alpha through the instance chooser with code+PKCE on an ephemeral
loopback port, and again with the device grant, and the access token alpha
issues is exchanged for an alpha API session whose `GET /user/` is the shadow
account.

It covers the bootstrap trust gate and redirect containment, provisioning modes
(`disabled` / `linked_only` / `auto`), callback replay and unknown state,
`return_to` containment, shadow-account password refusal, subject formats
(including the same-row-id-on-two-instances collision this feature exists to
fix), every group-policy mode plus the deny list, email-trust downgrade, and
revocation via peer suspension and identity disable.
