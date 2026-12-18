# TX.WTF on libcvc: the state tree, streams, worlds and apps

> **Status: AGREED (owner, 2026-12-09), nothing built.** Requested by the owner on 2026-12-09:
> TX.WTF should use libcvc, loaded through **pycvc**, so it knows Ariadne's features and can
> integrate tightly with them: holons and the conference, audio and video calls, the state tree and
> its DSL, and user-provided applications with an app-store experience. TX.WTF's settings tree moves
> onto Ariadne's state tree, kept persistent in TX.WTF's database, and TX.WTF's unfinished streams
> give way to libcvc's. The owner's answers to [Open questions](#open-questions) go in
> [Decisions](#decisions).
>
> **Related:** [ARIADNE_CLIENT.md](ARIADNE_CLIENT.md) (nicotina, T2 and T3 app hosting),
> [CALLS_AND_GUESTS.md](CALLS_AND_GUESTS.md) (D21 calls),
> [MODULARIZATION_ROADMAP.md](MODULARIZATION_ROADMAP.md),
> [OSP_INTEGRATION_ANALYSIS.md](OSP_INTEGRATION_ANALYSIS.md), [docs/cfos_dsl.md](../cfos_dsl.md).
> In transfix/libcvc: `docs/ARIADNE.md` §9.8 (arisrvx and its Python Host),
> `docs/roadmap/ARIADNE_SCRIPTING_HOSTS.md` §6.5, `docs/roadmap/STATE_EXEC_PORTING_PLAN.md`,
> `docs/roadmap/ARIADNE_WORLDS.md`, `docs/roadmap/ARIADNE_SHELL.md` §4.12 (signed apps).

## What this is

A plan, in phases, for TX.WTF to load libcvc and build on it, instead of keeping parallel versions
of things libcvc already does:

- **The DSL.** libcvc's state_exec is a C++ port of `txwtf.cfos`. TX.WTF can run the port and
  retire its own copy.
- **The tree.** TX.WTF's settings are a parent-linked tree of strings. They move onto libcvc's
  state tree, with Postgres as the durable store.
- **Live features.** Rooms, the conference, holons and worlds, calls and media streams are
  libcvc's relay's job. TX.WTF hosts that relay, owns identity, permissions and records, and
  persists what must survive a restart.
- **Apps.** libcvc already has signed `.aria` packages, mounted apps, sandboxed `remote:`
  principals and a shell catalog. TX.WTF adds hosting, publishers, listings, installs and payment.

## What already exists

Checked against `master` at e2ae61e (0.7.1), transfix/libcvc `master` at 87b564733 (4.0.15
bumped, not tagged), and cy-pca/sublevels `main` at f3062d3.

| Piece | Where | What it gives | Gap |
|---|---|---|---|
| pycvc | libcvc `bindings/pycvc` (SWIG); cvcpkg `pycvc-cp312` 4.0.15, published for linux-x86_64 | The state tree (`State`, `state_set/get`, `state_observer`, `AsyncStateObserver`, `state_json`), state_exec (`Exec`, `ExecPool`, native functions, chroot and caps), headless Ariadne (`AriApp`), in-process frame streams | No transports, shards or relay client; no `.aria` binding; no mutation journal (a changed path only). Not a wheel: it ships in a cvcpkg prefix |
| arisrvx | libcvc `src/ariadne_python`; cvcpkg `arisrvx` | The relay with CPython 3.12 inside. A FastAPI app runs on its loop (`pycvc.ariadne.serve_asgi`). `@host.authenticate`, `@host.read_scope`, `@export` room-calls, `host.set/get`, chat bridging, `host.clients`, `@host.geolocate` | One room per relay (RM1 isn't built). One process and one loop, so no uvicorn workers. `Host` has no watch and no delete. Nothing persists across a restart |
| TX.WTF inside arisrvx | sublevels `server/src/sublevels/txwtf_service.py` | **In production on thistledown:** `create_app()` served by `serve_asgi` in the hub's arisrvx, from one cvcpkg prefix holding `txwtf-full`, `pycvc-cp312` and `arisrvx` | Hub code verifies sessions over loopback HTTP; TX.WTF's jobs and scrypt share the hub's loop |
| cfos | `txwtf/cfos/` | A sandboxed s-expression DSL for financial workflows | Nothing in `api/` or `core/` uses it. libcvc's state_exec is its port (STATE_EXEC_PORTING_PLAN.md) |
| Settings | `GlobalSettings`, `UserPreference` (core/model.py); `get_setting`/`set_setting` (core) | About 164 paths, 330 call sites, 8 secrets | Every read is a SELECT and a COMMIT per path segment. No cache except two 5 s ones, and no cross-worker invalidation (`SYSTEM_SETTING_CHANGED` is never emitted). Untyped text with booleans written two ways. Flat dotted `_fed_*` rows beside the tree |
| Streams | `txwtf/core/streams.py`, `api/streams.py`; `Stream`, `StreamSubscriber`, `StreamInvitation` | User-created pub/sub channels: create, invite, subscribe, publish (58+12+6 tests) | Messages never reach clients: `/ws/events` doesn't allow `streams.*`. No history. Event names differ from the SPA's. Its 21 permission codes are never checked |
| OSP | `docs/roadmap/OSP_INTEGRATION_ANALYSIS.md`, `osp/` | A live-video plan (RTMP in, HLS out) | Docs and a compose file only. The SPA still loads an unpinned `hls.js@latest` |
| Media in libcvc | arisrv `MediaFrame` relay, `media_router`, rungs, area of interest; cyprty | Room-based A/V in production at cyberpcangel.com/cyprty; MJPEG and Opus | Rooms of about 12-16 measured. No publisher-only role, no recording, no HLS or RTMP |
| App hosting | ARIADNE_CLIENT.md T2 (`/apps/<app>/`), T3 (launcher) | The plan | Not built. `/uploads` can't serve runnable apps (it forces attachment and a sandbox CSP) |
| Apps in libcvc | `.aria` (zip, `aria.manifest`, Ed25519 `aria.sig` over `"cvc-aria-manifest/v1\0"`), `ari pack --sign`, shell `mounts:` and catalog JSON, `remote:<origin>` sandboxing (SH11-SH17), SH19 Apps menu | Signed, pinned and sandboxed apps; a catalog format | Publisher keys can't be fetched from TX.WTF yet (ARIADNE_SHELL §6 items 1-3). No store or registry |
| OIDC | `core/oidc.py` | Public PKCE clients, the device grant; apps can sign users in | Only `txwtf.api` (first-party, full access) carries API rights. No scoped grants for third-party apps |
| SCRIP | `core/scrip.py`, `billing.py`; `unlock_post` and similar | Paid unlocks by `Bank.transfer` | A paid app follows the same pattern |

## Proposal

### 1. How TX.WTF loads libcvc (LC0)

**pycvc is the only way in** (owner, 2026-12-09). TX.WTF runs in one of two ways, and one adapter
module, `txwtf.cvc`, hides which:

- **Plain** (`python -m txwtf backend`, as now): TX.WTF imports pycvc and gets a private,
  in-process state tree, state_exec and headless Ariadne. There is no relay, so nothing is live
  for Ariadne clients. This mode serves tests, development, and any deploy that doesn't want the
  relay.
- **Hosted** (`arisrvx --python share/txwtf/arisrvx_main.py`, a stub that imports
  `txwtf.arisrvx`): TX.WTF's app is served on arisrvx's loop
  through `serve_asgi`, as the sublevels hub already does. The relay's tree, rooms, room-calls,
  read scopes and authentication are TX.WTF's to use. This becomes the standard deploy (§5).

`txwtf.cvc` gives the rest of TX.WTF:
- `tree()`: the state tree. In plain mode it's pycvc's; hosted, it's the Host's, written through
  the Host's queue;
- `run_dsl(src, policy)`: state_exec, off the event loop (`asyncio.to_thread`);
- `relay()`: None in plain mode, or the Host;
- `mode()`, reported by `/health`.

**Packaging.** The `txwtf-cp312` recipe depends on `pycvc-cp312`, and the arisrvx entry point needs
`arisrvx`, so `txwtf-full` adds that too. libcvc, pycvc and arisrvx are pinned to one version
together, or the resolve picks `libcvc-cuda` (sublevels SERVER_SETUP §3). CI installs pycvc from
cvcpkg, as it does the other Python dependencies.

**First, a spike:** confirm that `pycvc-cp312` imports in TX.WTF's own interpreter (the cvcpkg
`python312`, and the Docker image while that remains), and that the cp312 stack TX.WTF needs is all
in cvcpkg. It is in sublevels' prefix already.

### 2. cfos becomes state_exec (LC1)

- `txwtf.cfos` goes. Nothing in TX.WTF used it; the first draft of this plan was wrong to say
  the `terminal` command did. That urwid terminal is itself superseded by nicotina (owner,
  2026-12-09) and was removed in #77.
- `txwtf.cvc.run_dsl` runs a program through `pycvc.Exec`, off the event loop, under a resource
  policy (steps, time, memory) in a fresh, private app tree with no access to server state.
  - libcvc (4.0.14 through 4.0.20; transfix/libcvc#1817) doesn't pass these limits on to processes
    a program spawns or forks, and an `Exec.run` can't be cancelled. So until libcvc does, TX.WTF
    refuses `spawn`, `spawn-isolated` and `fork`, checks a deadline in every native, and caps
    concurrent native calls per run.
  - No route runs user programs yet. One is added only after those limits hold.
- TX.WTF's financial verbs (bank, market) are defined once, in `txwtf.dsl`, over two backends:
  - txwtf.core, in a session as the caller (never the system user);
  - the HTTP client, under the caller's own token.
  A DSL program calls the same core functions the API does, under the caller's permissions.
- `docs/cfos_dsl.md` points at libcvc's state_exec docs and lists TX.WTF's verbs.
- This is the smallest real use of pycvc, and it proves the dependency in CI before anything
  larger leans on it.

### 3. Settings on the state tree, kept in Postgres (LC2)

**Postgres stays the truth; the state tree is the live, typed view of it.** libcvc has no
persistence interface, and its rule is that durable state belongs in the application's database
(ARIADNE_SCRIPTING_HOSTS §6.5.9). TX.WTF's database layer is that database.

**A new table replaces `GlobalSettings` and `UserPreference`:** `state_node`, keyed by path.
- Its columns: `path` (dotted, primary key), `value` (text), `type` (`str`, `int`, `float`,
  `bool`, `decimal`, `datetime`, `json`), `secret` (bool), `owner_id`, `rev` (bigint), and
  `modified_time` and `modified_by`.
- A path is the dotted libcvc path. Segments follow libcvc's rules, and hyphens are allowed, since
  existing keys use them.
- The migration:
  - walks `GlobalSettings` into paths;
  - folds the flat dotted `_fed_*` rows in, since their leaf names don't collide with the
    `federation` tree's;
  - moves per-user data, such as `retention.content.private.u<id>.*` and every `UserPreference`,
    under `users.<id>.`;
  - normalizes booleans to `true`/`false`;
  - types the JSON, CSV, Decimal and datetime values;
  - and flags the 8 secrets.
- The old tables stay, read-only, for one release.

**The settings service** (`txwtf.core.settings`):
- **Reads** come from the tree in memory: no SELECT and no COMMIT. A typed getter parses by the
  node's `type`.
- **Writes** are validated, written to `state_node` in the caller's transaction with `rev + 1`,
  and applied to the tree after commit. Then a `settings.changed {path, rev}` event goes on the bus
  (Redis in a cluster), and every other worker and node applies it. A worker that sees a `rev` gap
  reloads that subtree from the table.
- **At start,** the whole table is loaded into the tree: a few hundred rows.
- **Secrets never enter the tree.** They stay in `state_node` with `secret` set, readable only
  through the service, and are never published. The tree holds a `<path>.set` flag so admin screens
  can say a secret is set.
- **Permissions by path prefix,** not by row owner: a small `state_acl` table of
  `(prefix, read_code, write_code)`. `site.public.*` is readable by anyone, and `users.<id>.*` by
  its user. This matches how libcvc scopes reads by prefix (`@host.read_scope`), so publishing in
  §4 uses the same rules.
- **Compatibility:** `get_setting`, `set_setting`, `get_site_setting`, `get_effective_setting`,
  the preference functions and `_fed_get`/`_fed_set` keep their signatures as shims over the
  service. That covers all 330 call sites with no edits. Every `/site/*` and subsystem settings
  route keeps its shape, and a new admin `GET /settings/tree?prefix=` lists a subtree.
- **What this fixes along the way:**
  - a commit on every read;
  - no cache, and no invalidation across workers (`UserActivityMiddleware` needs a restart to see a
    change);
  - two boolean spellings;
  - duplicate root rows;
  - and the second namespace of the `_fed_*` rows.

**Persisted subtrees in general.** The same table and write-through serve any subtree TX.WTF
registers as persistent: settings now, then app records (§7) and world state (§6). A subtree that
clients or a world write directly, not through TX.WTF's API, needs a mutation hook from libcvc
(L2 below), because pycvc's observer reports a changed path with no ordering.

**Redis's registry** (`docs/REGISTRY.md`, a key-value tree in Redis) overlaps with this. It stays
as it is, and moving it onto the tree is a later question.

### 4. Publishing state to Ariadne clients (LC3, hosted mode)

- Hosted, TX.WTF publishes `site.public.*` through the server document's `server: publish:`:
  title, description, logos, theme, the calls and guests config (CALLS_AND_GUESTS §4). Ariadne
  clients get them live instead of polling `/social/site-info`.
- **Who sees what:** `@host.authenticate` maps a TX.WTF session or OIDC token to a principal, in
  process: a direct call into the session check, not sublevels' loopback `GET /user/`.
  `@host.read_scope` turns that principal's permissions into path prefixes, from the same
  `state_acl` rules.
- **What it's for:** nicotina's site title, admin settings and status come from the tree. A
  settings change reaches every open client at once.

### 5. TX.WTF under arisrvx as the standard deploy (LC4)

- This folds into the hermetic cvcpkg deploy already planned (systemd from a cvcpkg prefix):
  - the unit runs `arisrvx --python share/txwtf/arisrvx_main.py --doc share/txwtf/server.ari`;
  - nginx proxies `/relay` to the relay's WebSocket port;
  - and `/`, `/api` and the rest go to the ASGI app, as now.
- **Calls.** This process is the call relay for D21. "An arisrv beside each TX.WTF"
  (CALLS_AND_GUESTS §5) becomes "TX.WTF's own relay". Call tokens stay, so an external relay or a
  sublevels hub works the same way.
- **The costs of one process and one loop:**
  - **CPU work stays off the loop:** scrypt, image work and DSL runs go through `asyncio.to_thread`.
    TX.WTF's background jobs move to a second unit, `txwtf jobs`, which runs plain (§1), so no job
    can stall the relay.
  - **Cluster mode** (two backends behind a balancer) means two relays, and Ariadne clients on
    different nodes wouldn't share rooms. Until libcvc's state federation is usable from Python,
    one node runs the relay, sticky for `/relay`. Settings still converge on every node through
    §3's bus events.
  - `--script-slow-ms` logs any handler that blocks the loop. The tests run the ASGI app under
    `pycvc.ariadne.testing.ServerHarness`.

### 6. Rooms, the conference, holons and worlds (LC6)

- **Rooms** are TX.WTF records with a live side on the relay: one table (`Room`: slug, title,
  topic, owner, kind, visibility, policy), and IRC-style roles (owner, op, voice) and bans from
  TX.WTF groups. That is D21's §7 (conference rooms, holons, C6), made concrete here.
  - It needs libcvc's RM1 (many rooms on one relay). Until then, one hosted room: the general
    conference (D21 C5).
- **Presence before joining** (D21 C-D8) is a published subtree,
  `rooms.<slug>.{occupancy, members}`, readable under the room's policy.
- **Worlds and holons:** the relay runs a room's world (ARIADNE_WORLDS OW2). TX.WTF persists what
  must survive a restart through §3's persisted subtrees: the room's settings and saved world state
  now, and the snapshot and journal of WD8 when libcvc builds it, with TX.WTF's database as the
  store WD8 asks for.
- **Calls** stay as CALLS_AND_GUESTS describes, on the same relay.

### 7. Streams: retire TX.WTF's, lean on libcvc's (LC5)

TX.WTF's streams are pub/sub chat channels whose delivery was never wired, not video. libcvc's are
rooms with chat, media and scenes on the relay. **Streams become rooms** (owner, 2026-12-09):

- **A stream becomes a room** (§6) with chat, and media or a scene when its owner turns them on:
  - `Stream` maps to `Room`;
  - `StreamSubscriber` becomes room membership, with its read, write, invite and manage flags
    mapped to IRC-style roles;
  - `StreamInvitation` becomes a room invitation;
  - visibility keeps its four values.
  - **Messages** travel as room chat on the relay. They're stored for the room's retention, which
    `message_retention_hours` described and never did.
  - **NMDC** sees a room's chat through a chatroom bot in a sublevels hub (D21 §6).
- **Live video** in a room is libcvc's media: camera, mic and, later, screen sharing
  (libcvc CONFERENCE_SHARING). A one-to-many room needs a publisher-only role on the relay (L3).
  - libcvc has measured about 12-16 participants a room. Larger audiences wait for its broadcast
    plan, an edge-SFU tree.
  - OSP is dropped: `osp/` and CLOUD_INFRASTRUCTURE_PLAN.md Part X are retired, and txwtf-spa stops
    loading `hls.js@latest`. m3u8 attachments play through a pinned copy or not at all.
- **The old routes** (`/streams/*`) answer from rooms for one release, then go. The SPA's Streams
  screen moves to rooms.
- **Notifications** currently use `EventType.STREAM_MESSAGE` with `metadata.event_subtype`. They
  get their own event type first, so retiring streams doesn't break the SPA or nicotina.

### 8. Apps and an app store (LC7, LC8)

**Hosting (LC7, ARIADNE_CLIENT T2 and T3):**
- `/apps/<slug>/<version>/` serves an app's files from the blob store: same origin, with
  COOP/COEP scoped to that path.
- An app is an `.aria` package (an `ari pack` zip with a signed manifest) or a cvcpkg bundle.
  nicotina and the conference are the first two.
- `GET /apps/catalog.json` is in libcvc's shell catalog format, so nicotina's and the shell's Apps
  menu (SH19) list an instance's apps. Admins turn apps on per instance and per group.

**Publishing (LC8):**
- **Publishers.** A publisher is a TX.WTF account with Ed25519 publisher keys registered at
  `/apps/publisher-keys`. This is the publisher-key API that libcvc's ARIADNE_SHELL §6 leaves open,
  and clients fetch keys from it to mark a package "verified".
- **Uploading** an `.aria`: TX.WTF verifies the manifest, the signature and the file hashes with
  pycvc (L1), stores it by content hash, and records an `App` (slug, publisher, title, description,
  icon, visibility, price, `requires:`) and an `AppVersion` (version, hash, signature state,
  review state).
- **Who may publish** (owner, 2026-12-09: open publishing by default, with approved publishers and
  review as an option). An admin setting, `apps.publishing`, decides:
  - `open`, the default: any account with a registered publisher key can publish. A version is
    listed at once, and reports and admin removal handle abuse.
  - `approved`: only publishers an admin has approved can publish, and each version waits in a
    review queue until an admin lists it.
  Either way, users install (`AppInstall`), rate and report, and an admin can unlist a version or
  suspend a publisher.
- **Running.** An app always runs as a sandboxed `remote:<origin>` principal (libcvc SH11-SH17). It
  sees only the verbs it `requires:`, and the user grants them when it opens.
- **API access** comes from the app's own OIDC client with scoped grants. TX.WTF adds scopes
  narrower than `txwtf.api`: `profile.read`, `files.*`, `dm.send`, `rooms.join` and so on.
- **Paid apps** use SCRIP like `unlock_post`: a purchase is a `Bank.transfer`, with the
  publisher's share set by the monetization settings.
- **Server-side app logic** (libcvc's resident guests, planned) and federated catalogs across
  rings come later.

## libcvc asks

- **L1:** pycvc bindings to read and verify `.aria` packages (`aria.h`: manifest, signature
  state, file hashes) without opening them as an app.
- **L2:** a mutation hook for persisted subtrees. Either `Host.watch(prefix, fn)` with each
  mutation's value, revision and origin, in order, or pycvc access to `state_sync_adapter`'s
  `on_local_mutation`. Also `Host.delete`. TX.WTF needs these to persist subtrees that clients or
  worlds write, such as world state and room presence.
- **L3:** a publisher-only role in a room, so viewers receive media without sending it.
- **L4:** RM1, many rooms on one relay. It's already planned, and TX.WTF's rooms and streams need
  it beyond the one general conference.
- **L5:** confirm that pycvc imports in a cvcpkg `python312` outside arisrvx, with numpy 2. This is
  LC0's spike, run with libcvc.
- **L6:** child processes inherit `execute_options` limits, and `Exec.run` gets a deadline or
  cancel, so TX.WTF can lift its refusal of `spawn` and `fork` (§2).

## Milestones

1. **LC0, foundation:** pycvc in the recipes and CI, the `txwtf.cvc` adapter, the
   `txwtf.arisrvx` entry point (sublevels' `txwtf_service.py`, brought upstream without hub code),
   and `/health` reporting the mode.
   - Tests: the adapter in both modes, and the app under `ServerHarness`.
2. **LC1, cfos to state_exec:** `txwtf.cfos` removed, and TX.WTF's verbs defined once as
   native functions over the core and client backends (`txwtf.dsl`).
   - Tests: the cfos test programs run unchanged through state_exec, under limits.
3. **LC2, settings on the tree:** `state_node` and `state_acl`, the migration, the service, the
   shims, bus invalidation.
   - Tests: the migration over a copy of each instance's settings (types, secrets, the `_fed_*`
     merge, per-user moves), reads with no SQL, a change seen by a second worker, and secrets
     absent from every tree dump.
4. **LC3, publishing:** `site.public.*` published hosted; in-process authenticate; read scopes from
   `state_acl`; nicotina reads its site settings from the tree.
5. **LC4, hosted deploy:** the arisrvx unit plus a separate `txwtf jobs` unit in the cvcpkg
   systemd deploy, nginx's `/relay`, and the call relay. Then a fleet rollout, one ring at a time,
   on the owner's word.
6. **LC5, streams to rooms:** the data migration, rooms' chat and retention, the `/streams/*`
   compatibility routes, the notification event split, the SPA move, and OSP retired.
7. **LC6, rooms and worlds:** the general conference hosted, room records and roles, published
   presence, and persisted world state, with RM1 (L4) for more than one room.
8. **LC7, app hosting:** `/apps/<slug>/`, the catalog, nicotina and the conference as the first
   apps.
9. **LC8, the app store:** publisher keys, `.aria` upload and verification (L1), review, installs,
   scoped OIDC for apps, paid apps.

**Order.** LC0 comes first. LC1 and LC2 can run in parallel after it, and LC2 is the larger.
- LC3 and LC4 follow LC2, and LC5 and LC6 need LC4.
- LC7 needs only LC0, and LC8 needs LC7 and L1.
- D21's C1 (calls in TX.WTF) goes on independently, and LC4 makes this process its relay.

## Risks

- **A native dependency.** pycvc is a cvcpkg package, not a wheel. Development and CI need a cvcpkg
  prefix; TX.WTF is linux-x86_64 on cvcpkg today.
- **One loop.** Hosted, a slow handler stalls the relay. That's why LC4 moves jobs to their own
  unit and CPU work off the loop.
- **Cluster mode and the relay.** libcvc's state federation isn't reachable from Python, so a
  multi-node TX.WTF has one relay node until it is.
- **Migration risk in LC2.** Some 330 call sites read settings. The shims keep them unchanged, and
  the old tables stay for a release.
- **Tied releases.** libcvc releases now gate TX.WTF's. Pin libcvc, pycvc and arisrvx together, and
  move them in their own PRs.

## Open questions

None open. The first draft's Q1 to Q4 are answered in [Decisions](#decisions).

## Decisions

The owner's answers of 2026-12-09:
- **TX.WTF loads libcvc through pycvc.**
- **Settings move onto Ariadne's state tree, kept persistent by TX.WTF's database**, in the new
  path-keyed, typed `state_node` table (§3), not the `GlobalSettings` table with a cache in front.
- **TX.WTF's streams give way to libcvc's: streams become rooms** (§7), with chat and optional
  media or a scene, merged with D21's conference rooms.
- **TX.WTF runs under arisrvx everywhere** (§5), as the sublevels hub already does.
- **The app store publishes openly by default,** with an admin setting, `apps.publishing:
  approved`, for approved publishers and review (§8).
