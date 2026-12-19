# Guest accounts, calls and call policy

> **Status: AGREED (Joe, 2026-12-09), nothing built; C1 is starting.** This is TX.WTF's half of
> phase C0 of [cy-pca/sublevels](https://github.com/cy-pca/sublevels) D21 (its `docs/CALLS.md`), and
> the plan for phase C1. The owner asked on 2026-12-09 for audio and video calls between users, rung
> the way a DM is sent, in nicotina alone or in a sublevels hub, end-to-end encrypted from the
> start, with guests by the client's hash id and per-user call blocking. The owner's decisions are
> in [Decisions](#decisions).
>
> **Related:** transfix/libcvc `docs/roadmap/ARIADNE_CALLS.md` (CR1-CR4: call rooms on an arisrv
> relay, token admission, encrypted media, the call components),
> [ARIADNE_CLIENT.md](ARIADNE_CLIENT.md) (nicotina), [MULTI_DEVICE_E2EE.md](MULTI_DEVICE_E2EE.md),
> [TRAFFIC_ANALYTICS.md](TRAFFIC_ANALYTICS.md) (the country policy this reuses).

## What this is

TX.WTF's part in calls is everything but the media:

- **who someone is:** an account, or an ephemeral guest keyed by a device key;
- **ringing:** a call belongs to a conversation, is rung to its members' devices over `/ws/events`,
  and is accepted, declined or left there;
- **policy:** the admin's switches and each user's rules, checked before anyone rings;
- **call tokens:** for each member who accepts, a short-lived Ed25519-signed token that admits it to
  a call room on the arisrv relay beside this instance.

The relay routes the media among a call's members, and the clients encrypt it end to end
(libcvc ARIADNE_CALLS.md). TX.WTF never sees call audio, video or keys.

## What already exists

Checked against `master` at 8365026 (0.7.1).

| Piece | Where | What it gives | Gap |
|---|---|---|---|
| Sessions | `sign_jwt`, `authorized_session_launch` (core); `JWTBearer` (api) | An HS256 JWT bound to an `AuthorizedSession` row, revocable, closing sockets with 4001 | Only for accounts with a password, two-step or OIDC login |
| Shadow accounts | `core/fed_auth.py` | `User` rows made without `register_user`: unusable password, a placeholder `.invalid` email | The pattern for guest rows |
| Anonymous reads | `/social/timeline/public/feed`, `/social/posts/{id}/public` and the other public routes | Public posts with no login at all | Nothing to add for browsing; a guest is needed only to DM, call or block |
| Conversations | `Conversation`, `ConversationParticipant` (model); `/social/dm/conversations`, `/dm/conversations/group` | 1:1 and group DMs (up to 50), roles, opt-in E2EE | None for calls: a call hangs off a conversation id |
| Blocks | `UserBlock`; `/social/block/{id}` | A block list per user | It filters feeds only. Its docstring's "B cannot DM A" isn't enforced |
| Events | `/ws/events`, `emit_user_event`, `events.user.<id>` with `target_user_ids` | Delivery to every socket of a user | No call events. `EventType` must grow (the Redis path parses it) |
| Presence | `User.status`, `compute_user_status`, `events.user.<id>.status` | online, away, busy and so on | No "in a call" |
| Site settings | `GlobalSettings` tree; the country-policy pattern (`core/country_policy.py`, `/admin/traffic/country-policy`) | A JSON value under a two-segment path, cached, with Get/Set permission codes | No `calls.*` or `guests.*` |
| User settings | `UserPreference` | key/value per user | Values are at most 512 characters, too small for a country list |
| Geo | `geo.country_code(rl.client_identity(...))` | A request's country, trusting `X-Forwarded-For` only from trusted proxies | — |
| Rate limits | `core/ratelimit.py`, `api/ratelimit.py` `_RULES` | Per-IP tiers, `auth_strict` | No per-user HTTP limit |
| Signing keys | `OIDCSigningKey`, `core/oidc.py`, `txwtf rotate-oidc-key`, `/.well-known/jwks.json` | Keys with a `kid`, rotation with a published grace period | RS256 only. Ariadne clients verify Ed25519 (libsodium) and not RSA |
| Device keys | `E2EEDevice` | Per-device Ed25519 and X25519 identity keys for E2EE | The server never checks possession of a device key, and nothing signs in with one |

## Proposal

### 1. Guest accounts (C1a)

**Signing in as a guest.** A client proves it holds an Ed25519 device key:

1. `POST /guest/challenge` returns `{challenge, expires_in: 60}`: 32 random bytes, base64url,
   single-use, kept as `/ws/ticket`'s tickets are (Redis `SET EX` and `GETDEL`, else in-process).
2. `POST /guest/login {device_key, challenge, signature}`. The signature is Ed25519 over
   `"txwtf-guest-v1\0"`, the instance's base URL, a NUL, and the challenge. A valid one returns a
   session exactly like `POST /user/login`'s.

- **The guest id** is `g` and the first 16 bytes, in hex, of BLAKE2b keyed with the instance's guest
  salt (person `txwtf-guests`) over the device key. The salt is a secret site setting,
  `guests.salt`, made on first use. The same device key always gets the same guest on this
  instance, and the id says nothing about the key to another instance.
- **Which device key.** In nicotina it is the host's device key for this instance's URL
  (`CVC_DEVICE_KEY` in a browser), not the key it uses with the relay. Calls carry the relay's key
  separately (§5). libcvc's `device-sign-challenge` makes the signature, and builds the signed bytes
  itself, so a document can't use the device key to sign anything else (ARIADNE_CALLS.md §3.1).
- **The guest's row** is a `User` made as shadow accounts are:
  - username `guest-<first 12 hex of the id>`, which passes `valid_identifier`;
  - display name `guest-<first 4 hex>`;
  - password `!guest` (unusable), and email `<username>@guest.invalid`;
  - new columns `is_guest` (bool), `guest_key` (the device key, unique) and `guest_seen` (last use).
- **What a guest can do** comes from a new `guests` group, made at startup like the default group
  from a new `PermissionGroups.guest`: read public posts; read and write the DMs it is in; start a
  1:1 DM or a call where the other side's policy allows (§4); block; set its own call policy.
  - It can't post publicly, create a group DM, join permission groups, or use storage, files or the
    wallet. An account's routes refuse a guest session with `GuestNotAllowed`.
- **Its session** lasts at most 24 hours. The client signs a new challenge to renew it.
- **Rate limits:** both routes go under `auth_strict`. Making a guest row is limited per IP as well
  (`guest_create`, 10 an hour).
- **Lifetime.** A guest unused for `guests.idle_days` (default 30) is removed by a job:
  - its 1:1 conversations and its messages are deleted;
  - it leaves its group conversations, and its messages there are deleted;
  - its blocks and call policy go, and then its row.
  - Only rows with `is_guest` can be removed this way; there is still no delete for accounts.

**A guest from a sublevels hub.** An NMDC guest has no device key, and the hub's relay registry
already names every client (libcvc ARISRV_IDENTITY ID1).
- `POST /guest/login/hub {client_id}` makes or finds the guest keyed by `hub:<client_id>`.
- Only a principal with the new `GuestLoginAsHub` code may call it: the hub's own service account
  on its embedded TX.WTF.
- A sublevels app that has a device key uses the challenge instead, so it is the same guest the app
  would be under nicotina on that instance.

**Signing in to an account at any time.** The client signs in as usual, sending its guest session's
token as `guest_token` in the login body.
- If `guests.offer_merge_on_signin` is on (the default), the login response carries
  `guest_merge: {guest, conversations, blocks}`. The client asks the user.
- On yes, `POST /guest/merge {guest_token}`, under the account's new session, moves to the account:
  - the guest's 1:1 conversations (merged into the account's own conversation with the same person,
    where there is one);
  - its group conversations;
  - its blocks and its call policy.
  Then it removes the guest. Both sessions must be live, so only someone holding both can merge.
- On no, or with the setting off, the guest stays as it is and expires after `guests.idle_days`.

### 2. DMs and blocks (C1b)

- **Calls hang off conversations.** Group DMs exist, so there is nothing new to build for them.
- **Blocks apply to DMs and calls.** A block stops the blocked user from starting a conversation
  with, sending a DM to, or calling the user who blocked them, as `UserBlock`'s docstring always
  meant. Existing conversations stay, read-only for the blocked side. Guests are `User` rows, so
  they can be blocked the same way.
- **A guest starts only 1:1 conversations,** and only with someone whose policy takes them (§4,
  `dms.guests`). An account can add a guest to a group DM, but a guest can't create one (Joe,
  2026-12-09).
- **NMDC.** In a sublevels hub, the hub bridges NMDC private messages to the TX.WTF conversation
  between the same two identities (sublevels CALLS.md §4). That needs nothing new here beyond
  `GuestLoginAsHub`.

### 3. Calls (C1c)

**The model.**
- `Call`: `id` (22 URL-safe random characters), `conversation_id`, `creator_id`, `video`, `state`
  (`ringing`, `active`, `ended`), `end_reason`, and `created_at`, `answered_at`, `ended_at`.
- `CallMember`: `call_id`, `user_id`, `state` (`ringing`, `accepted`, `declined`, `missed`, `left`,
  `busy`, `refused`), the session that accepted, and `joined_at`, `left_at`.

**The routes** (prefix `/calls`):

| Route | Does |
|---|---|
| `POST /calls {conversation_id, video}` | Starts a call and rings the conversation's other members (§4 decides who). If the conversation already has a live call, it returns that call. Refused as a whole: 403 `CallUnavailable`, with no reason given. |
| `GET /calls/{id}`, `GET /calls?live=1` | A call the caller is a member of; the caller's live calls. |
| `POST /calls/{id}/accept {device_key, media}` | Accepts on this device and returns `{token, relay_url, expires}` (§5). `device_key` is this device's key for the relay, from libcvc's `relay-device-key`. `media` is `audio` or `video`. 409 `CallFull` past `calls.max_members`. |
| `POST /calls/{id}/decline` | Declines on every device. |
| `POST /calls/{id}/leave` | Leaves. The call ends when fewer than two members are left and nobody is still ringing. |
| `POST /calls/{id}/token {device_key}` | A new token for a member still in the call who lost its link. |
| `GET /calls/keys` | The call-signing public keys, a JWK Set. No login needed. |
| `GET /calls/config` | `{enabled, allow_anonymous, relay_url, max_members}`. No login needed; `/social/site-info` carries the same. |

**The events**, in a new `EventCategory.CALL`, are sent on `events.user.<id>` with
`target_user_ids`, so they reach every device of each member:
- `call.ringing`: `{call, conversation, from: {id, name, username, guest}, video, group, members,
  expires_in, blocked_present}`. `blocked_present` is true when the member being rung has blocked
  someone already in the call, or rung for it. It goes to that member only, and their client warns
  them before they accept (Joe, 2026-12-09). `username` is there because `name`, the display name,
  may be `null`;
- `call.updated`: `{call, state, members: [{id, name, username, guest, state}]}`. One that adds a
  member (a late join) carries each recipient's own `blocked_present` too, so the newcomer and
  anyone who blocked them are warned, never refused (sublevels' C3/C4 note, decided 2026-12-18);
- `call.answered_elsewhere`: to a member's other devices once one device has accepted or declined;
- `call.ended`: `{call, reason}`, with reason `hangup`, `no_answer`, `declined` or `failed`.

`tests/fixtures/events.json` is regenerated and copied to cy-pca/txwtf-spa, as for any new event.

**Ringing and ending.**
- A member who hasn't answered after `calls.ring_seconds` (default 45) is `missed`.
- A call nobody accepted is ended `no_answer`.
- A sweep on the jobs manager every 5 s ends both. The rows are the truth, so any worker may run it.
- A member already in another live call is `busy` and isn't rung.
- In a group larger than `calls.max_members` (default 8), everyone allowed is rung, and the first to
  accept fill the call. A later accept gets `CallFull`.
- **Joining late** (decided in review, 2026-12-09):
  - A member who missed, declined or left can join an active group call later, by accepting it or by
    `POST /calls` on its conversation.
  - They're admitted if the policy check passes against the call's creator and the call isn't full.
  - They get a token like anyone who accepts, and the others get `call.updated`.
- **The call's lifetime:**
  - A call stays active while one member who accepted waits for others who are still ringing.
  - It ends when fewer than two members are left and nobody is still ringing.
- **One live call per conversation.** A partial unique index enforces it, and starting a call where
  one is live returns that call.
- **Concurrent changes:** accept, decline, leave and the sweep lock the call's row, so the member
  cap and the ended state hold under concurrency.

**"In a call"** (Joe, 2026-12-09: "mutual follows by default but users should be able to hide the
fact that they are in calls and just show busy"). The user's `in_call` setting (§4) decides:
- `mutuals`, the default: their mutual follows (`are_friends`) see "in a call":
  - as a `user.in_call` event on each mutual's `events.user.<id>`;
  - in `GET /user/{username}/status` when a mutual asks.
  - It isn't on the open `events.user.*.status` channel, which any account can read.
- `busy`: nobody sees "in a call". While the call lasts, their status reads `busy` wherever their
  status is shown now, unless they have set `invisible` or `dnd` themselves.
- Either way, a caller who rings them during a call gets `busy` (above).

### 4. Policy (C1d)

**Admin settings**, under `calls.*` and `guests.*` in `GlobalSettings`, are read and written
together through `GET/PUT /admin/calls/settings`, with new `CallSettingsGet` and `CallSettingsSet`
codes, as the country policy is.

| Setting | Default | |
|---|---|---|
| `calls.enabled` | true | Calls at all. |
| `calls.allow_anonymous` | true | Guests may start calls and be rung. |
| `calls.max_members` | 8 | At most 8 (libcvc's limit). |
| `calls.ring_seconds` | 45 | |
| `calls.relay_url` | none | The arisrv beside this instance, e.g. `wss://<host>/relay`. With none set, calls are off. |
| `calls.history_days` | 90 | `Call` and `CallMember` rows older than this are deleted by the retention job. |
| `guests.enabled` | true | Guest sign-in at all. |
| `guests.offer_merge_on_signin` | true | The merge offer of §1. |
| `guests.idle_days` | 30 | |

**Each user's rules** live in a new `CallPolicy` row, since a country list doesn't fit in a
`UserPreference`. They are read and set through `GET/PUT /calls/policy`.

| Field | Values (default first) |
|---|---|
| `from` | `everyone`, `accounts`, `contacts`: who may ring me. Contacts are mutual follows, and anyone in a 1:1 conversation with me where I have sent a message, plain or encrypted. Sharing a group doesn't make someone a contact. |
| `anonymous` | `allow`, `block`: guests may ring me. |
| `countries_mode` | `off`, `deny`, `allow`. |
| `countries` | ISO 3166 codes, at most 250. |
| `in_call` | `mutuals`, `busy`: mutual follows see "in a call", or nobody does and the status shows busy (§3). |
| `dms.guests` | `allow`, `block`: guests may start a DM with me. |

**The check**, at `POST /calls`, for each member the caller would ring, in order:
1. `calls.enabled`, and a `calls.relay_url` set;
2. a caller who is a guest needs `calls.allow_anonymous`, and the member's `anonymous` set to
   `allow`;
3. no block either way between caller and member;
4. the member's `from`;
5. the member's countries, against the caller's country at that request
   (`geo.country_code(client_identity(...))`):
   - under `deny`, a listed country is refused;
   - under `allow`, anything unlisted is refused, unknown (`ZZ`) included.

Then:
- A member who fails is `refused` and never rung.
- In a 1:1 call that means 403 `CallUnavailable`. The caller isn't told why, or whether the other
  side exists.
- In a group, the refused are skipped, and the call goes ahead if anyone is left to ring.
- Blocks among the other members don't stop a member being rung. A member who has blocked someone
  in the call is rung with `blocked_present` (§3) and warned first.

**Limits.** A new `calls_start` rule: 10 calls a minute per account and 3 per guest. It is keyed by
user, which is new (today's HTTP limits are per IP only), and applies on top of the per-IP tiers.

### 5. Call tokens and keys (C1e)

**The key.** Call tokens are signed with an Ed25519 key of their own, not the OIDC RS256 keys:
every Ariadne client verifies Ed25519 with libsodium, browsers included, and clients check one
another's tokens.
- `oidc_signing_key` gains a `purpose` column (`oidc`, `calls`), and the key functions in
  `core/oidc.py` take a purpose. A calls key has `algorithm` `EdDSA` and a `not_before`.
- `txwtf rotate-call-key [--grace-hours N] [--prune]` makes a new key whose `not_before` is an hour
  ahead. The new key is in `/calls/keys` from the start, but it signs nothing until `not_before`
  passes, so a relay's key file catches up first. A retired key stays published for 24 hours.

**The token** is the one libcvc ARIADNE_CALLS.md §2.1 defines: a JWT with `alg: EdDSA`,
`typ: cvc-call+jwt` and the key's `kid`.

| Claim | Value here |
|---|---|
| `iss` | This instance's base URL |
| `aud` | `calls.relay_url` |
| `call` | `Call.id` |
| `sub` | The user id, or `guest:<id>` |
| `name`, `guest` | The member's display name; whether it is a guest |
| `dk` | The `device_key` sent with accept |
| `max` | `calls.max_members` |
| `media` | The `media` sent with accept; `audio` if the call isn't a video call |
| `iat`, `exp` | Now, and now + 120 s |
| `jti` | 16 random bytes, base64url |

- TX.WTF doesn't check that the client holds `dk`'s private key. The relay does, through the
  client's device proof, before it admits the token.
- Tokens aren't stored. A member who reconnects asks for a new one.

**The relay beside each instance** (Q2 of sublevels CALLS.md) is a deploy matter, in txwtf-fleet
and provisioning:
- a stock arisrv on a local port, reached through the instance's nginx at `/relay`;
- `--call-keys` pointing at a file a timer refreshes every 10 minutes from
  `txwtf call-keys` (the same set as `GET /calls/keys`);
- `--call-issuer` set to the instance's URL, and `--call-audience` to `calls.relay_url`.

A sublevels hub uses its own relay, and its embedded TX.WTF writes the key file directly.

## Privacy

- **TX.WTF stores** who called whom in which conversation, when, and for how long, for
  `calls.history_days`. It also stores each guest's device public key and salted id while the guest
  lives.
- **It never sees** call media, the sender keys or the safety code. The relay sees who is in which
  call room and the size and timing of frames (libcvc ARIADNE_CALLS.md §4.6).
- **A refused call** never tells the caller why.
- **The caller's country** is computed at the request, used for the check, and not stored with the
  call.

## Milestones

1. **C1a, guest accounts:** the challenge and login, the `guests` group, the hub route, merge on
   sign-in, the idle job, the migration and the SDK's `GuestAPI`.
   - Tests: a signature over another instance's URL, or a reused challenge, is refused. The same key
     gives the same guest. A guest is refused on account-only routes. Merge moves conversations,
     blocks and policy, and needs both sessions. The idle job removes only guests.
2. **C1b, blocks on DMs and calls:** blocks enforced on conversation creation and on sending, and
   `dms.guests`.
3. **C1c, call signalling:** `Call` and `CallMember`, the routes, the events, the sweep, busy and
   `in_call`, and the SDK's `CallsAPI`.
   - Tests: ring, accept on one device and `answered_elsewhere` on the other, decline, the 45 s
     miss, `no_answer`, busy, `CallFull` in a group of 10, leaving down to one member,
     `blocked_present`, and `in_call` seen by a mutual but not by others, or as busy.
4. **C1d, policy:** the admin settings and route, `CallPolicy` and its route, the check, and
   `calls_start`.
   - Tests: each rule refuses on its own; a group goes ahead without the refused; a 1:1 refusal is
     the same 403 whatever the reason.
5. **C1e, tokens:** the calls key, rotation, `/calls/keys`, `txwtf call-keys`, and tokens on accept
   and on `/token`.
   - Tests: a token verifies against `/calls/keys` with PyNaCl, and against libcvc's verifier in
     its CR1 tests; no token is signed with a key before its `not_before`.

C1a, C1b and C1e don't depend on one another. C1c needs C1a for guests, and C1d needs C1c.

## Decisions

The owner's answers of 2026-12-09, from sublevels CALLS.md §1 and §8:
- Private calls first; the general conference comes later.
- End-to-end encrypted from the start.
- Any app or cyprty user can call, guests included.
- Calls work in nicotina alone, with no sublevels.
- Guests are ephemeral accounts keyed by the client's hash id, and they can sign in at any time.
- Admins can block anonymous calls; they are allowed by default for now.
- Users can block anonymous calls, specific users, or callers by country.
- An arisrv runs beside each TX.WTF.
- Merging a guest into an account on sign-in is offered, behind the admin setting
  `guests.offer_merge_on_signin`.
- Calls have up to 8 members at first.

Answers of 2026-12-09 to this document's first draft:
- **Blocks inside a group call:** ring the member, and warn them first when someone they blocked is
  in the call (`blocked_present`).
- **Guests and group DMs:** an account can add a guest to one; a guest can't create one.
- **"In a call":** mutual follows see it by default, and a user can hide it and show busy instead
  (`in_call`: `mutuals`, `busy`).
- **Building:** C1 starts now, alongside libcvc's CR1.

## Open questions

- **Q1, Q2 and Q3** of the first draft are decided (see [Decisions](#decisions)).
- **Q4: guests across instances.** A guest on one instance is a stranger on another, since the id is
  salted per instance. Federated calls are out of scope until the call relay can admit another
  instance's tokens.
