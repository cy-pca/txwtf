# Federated Ecosystem Roadmap

> **Status: potential plan, not committed work.** This captures a direction for
> operating many TX.WTF deployments as a deliberate ecosystem. Individual pieces
> graduate into real, scoped work (their own PRs and design docs) as they are
> picked up; nothing here is scheduled by its presence in this file.
>
> **Related (as-built):** [FEDERATION.md](../FEDERATION.md),
> [FEDERATED_AUTH.md](../FEDERATED_AUTH.md), [OIDC.md](../OIDC.md).

## The idea

Stand up many of our web assets as TX.WTF instances and arrange them into a
small number of **federated rings**. A ring is a set of instances that peer with
each other over the signed web of trust — it represents one *organization* whose
sites trust each other closely. Multiple rings then exist side by side, and
**cross-federation** links rings to each other at lower trust, so the whole thing
becomes a graph of organizations rather than a single flat mesh.

On top of that, external **client sites speak OIDC to any instance** and get a
brokered login across that instance's ring — the canonical case being
`cvcpkg.org` signing users in through the federated identity fabric rather than
maintaining its own accounts.

The point is not the topology for its own sake. It is to (a) exercise federation
at realistic breadth before external partners depend on it, (b) give our own
properties single-sign-on across an organization without a central IdP, and
(c) prove cross-organization identity works before anyone bets on it.

```
        ── ring A (org A) ──                 ── ring B (org B) ──
        tx.wtf ─ site ─ site                 ncviz.com ─ site ─ site
           \______/  peer (high trust)          \______/  peer (high trust)
              \                                     /
               \────────── cross-federation ──────/   (lower trust)

   cvcpkg.org ──OIDC──▶ (any instance) ──brokers──▶ that instance's ring
```

## What already exists

This is not greenfield. The primitives are built and shipping:

- **Federation** — signed S2S propagation, a per-instance web of trust with
  effective-trust scoring, content/value/search/messaging across domains. See
  [FEDERATION.md](../FEDERATION.md).
- **Federated authentication** — an instance brokers logins for its peers, so a
  client integrates with one issuer and honours identities from the whole ring;
  globally-unique subjects, shadow identities, per-peer group policy. See
  [FEDERATED_AUTH.md](../FEDERATED_AUTH.md). This is the mechanism the client-OIDC
  goal rests on, and it is proven end-to-end by an in-process two-instance test.
- **Two live instances** — `tx.wtf` (cfos-00) and `ncviz.com` (cfos-01), each
  with its own deploy path. `ncviz.com` is designated to head its own,
  independent ring rather than join tx.wtf's.
- **Independent promotion** — `ncviz` has its own promotion flow
  (`promote-ncviz.yml`), decoupled from tx.wtf's `prod` cadence.

So the ecosystem work is mostly *operational scaffolding and configuration*
around capabilities that already function, not new protocol.

## The layers

Four layers, roughly in dependency order. Each is independently useful.

### 1. Deploy fabric — from per-site workflows to a site manifest

**Problem.** Every instance today needs a hand-written `deploy-prod-<site>.yml`
plus a `promote-<site>.yml`, each carrying its own container name, host, LXC id,
and secret names. That is fine for two sites and actively bad for twenty: the
config lives in copy-pasted YAML, and standing up site N means remembering to
duplicate and edit both files correctly.

**Direction.** A single, config-driven promote+deploy system. A **site manifest**
(one entry per instance: container/LXC target, host, deploy-key secret, ring
membership) drives one parameterized deploy workflow and one parameterized
promote workflow. Adding a site becomes a manifest entry and a secret, not two
new workflow files. The existing `deploy-prod-ncviz.yml` / `promote-ncviz.yml`
pair is the per-site *shape* to generalize from — including the hard-won details
(force-fetch tags in `auto-deploy.sh`, `continue-on-error` maintenance toggles,
the abort-on-failure DB backup before migrate, the health gate).

**Open questions.** Where the manifest lives (in-repo vs. a secrets-adjacent
store); how per-site secrets are named and scoped; whether promotion stays
branch-triggered (`prod-<site>`) or moves to a pure `workflow_dispatch` matrix.

### 2. Ring configuration — a declarative ring manifest

**Problem.** Peering and federated-auth enablement are *runtime admin-API state*,
not code: `add_peer`, trust levels, `set_federation_enabled`, `set_auth_enabled`,
provisioning policy, per-peer group policy. Configured by hand across N
instances, a ring is unreproducible and drifts.

**Direction.** A declarative **ring manifest** — which instances are in which
ring, the trust each assigns each peer, provisioning mode, group policy — applied
by a small idempotent reconciler that talks to each instance's admin API. A ring
becomes a checked-in description you can re-apply, diff, and audit, rather than a
sequence of remembered curl calls. Everything defaults closed (federation off,
federated auth off, provisioning disabled), so turning a ring *on* is an explicit,
reviewable act.

**Security weight.** Enabling federated auth lets peer instances mint local
accounts. In production this is an operator decision per instance, and the
reconciler must make the blast radius obvious (whose groups grant what, which
peers can broker) rather than hide it behind a config apply.

### 3. Cross-federation — rings peering with rings

Once single rings reconcile cleanly, **cross-federation is not new mechanism** —
it is peering that crosses a ring boundary, with trust deliberately tuned lower
than intra-ring trust. The web-of-trust math (distance-decayed transitive trust,
indirect-trust ceiling, trust gate) already distinguishes "my org's site" from
"a peer org's site." The ring manifest (layer 2) grows an inter-ring section; the
identity broker already resolves `(origin_domain, subject)` regardless of ring,
so cross-ring login is the same code path with a different trust score.

The thing to actually *test* here: that a lower cross-ring trust correctly
degrades what a foreign-ring identity can do (email-verified downgrade, group
policy falling back to `ignore`, provisioning gated), so an org peering with
another org does not accidentally hand it local privilege.

### 4. Client OIDC — cvcpkg.org against any instance

The end goal for external properties: a client site registers an OIDC client
against **one** instance and gets brokered login across that instance's entire
ring, without knowing the ring exists. This is exactly what
[FEDERATED_AUTH.md](../FEDERATED_AUTH.md) delivers; the ecosystem work is turning
it from "passes the in-process test" into "cvcpkg.org logs a real user in through
tx.wtf's ring in production."

`cvcpkg.org` becomes the canonical integration test: the first external relying
party, exercised continuously once ≥2 instances in a ring run the federated-auth
code. Its requirements drive the sharp edges — subject-format choice
(`federated`, so subjects are globally unique across the ring), group→role
mapping policy for a real app, and back-channel logout reaching the client when a
user signs out at their home instance.

## Sequencing

A realistic order, gated on the near-term work landing first:

1. **Land federated auth** (`FEDERATED_AUTH.md`) and deploy it to `tx.wtf` and
   `ncviz.com`. *(In progress.)*
2. **Stand up one more `tx.wtf`-ring site** — the first real exercise of the
   deploy fabric, and the first two-instance ring that can broker a real login.
3. **Layer 1 (deploy fabric)** once a third site makes the per-site-YAML pain
   concrete.
4. **Layer 2 (ring manifest)** once there is a ring worth describing declaratively.
5. **Layer 4 (cvcpkg.org)** as the first external client, against the tx.wtf ring.
6. **Layer 3 (cross-federation)** last, once tx.wtf's ring and ncviz's ring both
   stand on their own.

## Non-goals (for now)

- A central identity provider. The whole point is federated trust, not a single
  IdP everyone depends on.
- OpenID Federation 1.0 entity statements. The signed peer graph already
  bootstraps trust for *these* rings; entity statements matter when instances
  federate identity without federating anything else, which is not this ecosystem.
- Automatic ring formation / discovery. Rings are deliberate organizational
  decisions, configured explicitly, not self-assembling.
