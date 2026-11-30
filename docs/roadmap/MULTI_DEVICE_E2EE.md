# Multi-device end-to-end encrypted DMs

> **Status: design agreed, in progress.** The owner accepted every recommendation (D1-D11) on
> 2026-11-28. W0 (cy-pca/txwtf#19), S1 (cy-pca/txwtf#20) and S2 (cy-pca/txwtf#22) are merged,
> so the browser-store problems listed in section 1 are fixed and accounts have signed device
> lists; S3 is next. The wire details S2 settled are written into sections 2, 3.1, 3.2, 5.4
> and 8.3. The goal is encrypted DMs that can be read and written from every client that
> supports them, all at once: the tx.wtf web app, nicotina, the sublevels app (which mounts nicotina's `dm` component), the browser builds of those, and a phone beside a
> desktop. Today one device per account can read new messages. The nicotina components design
> found this limit (cy-pca/nicotina#46, `docs/COMPONENTS.md` section 4.1, decision CD-8); this
> note is the protocol change it asks txwtf for. The owner's answers are in
> [Decisions](#decisions).
>
> **Related:** [ENCRYPTED_MESSAGING.md](../ENCRYPTED_MESSAGING.md) (the scheme as built),
> [ENCRYPTED_MEDIA_STORE.md](ENCRYPTED_MEDIA_STORE.md) (CEK grants sealed to identity keys),
> [ARIADNE_CLIENT.md](ARIADNE_CLIENT.md) (nicotina), libcvc `docs/E2EE.md` (`cvc::net::E2eeStore`
> and the `e2ee-*` verbs).

## Contents

1. [What exists today](#1-what-exists-today)
2. [The model](#2-the-model)
3. [Server changes](#3-server-changes)
4. [The `dr-v2` message format](#4-the-dr-v2-message-format)
5. [Adding, approving and revoking devices](#5-adding-approving-and-revoking-devices)
6. [History on a new device](#6-history-on-a-new-device)
7. [The backup](#7-the-backup)
8. [Migration from one device per account](#8-migration-from-one-device-per-account)
9. [Clients: e2ee.js, libcvc, nicotina](#9-clients-e2eejs-libcvc-nicotina)
10. [Store sharing: two apps, two tabs, the browser](#10-store-sharing-two-apps-two-tabs-the-browser)
11. [Federation](#11-federation)
12. [Threat model changes](#12-threat-model-changes)
13. [Phases per repository](#13-phases-per-repository)
14. [Tests](#14-tests)
15. [Decisions](#decisions)

## 1. What exists today

Checked by reading cy-pca/txwtf master at b0be65fe, libcvc origin/master at ed2f31727 and
nicotina's `docs/components-design` branch (cy-pca/nicotina#46), on 2026-11-26. Nothing below
was run; the findings marked *new* are from code reading only.

| Piece | Where | Today |
|---|---|---|
| Identity row | `user_identity_key`, `migrations/versions/d0e1f2_add_e2ee_key_tables.py:60` | `UniqueConstraint("user_id")`: one Ed25519 + X25519 identity and one registration id per user |
| Publishing keys | `publish_identity`, `txwtf/core/e2ee_keys.py:162-195` | A different identity key replaces the row and deletes **all** of the user's signed and one-time prekeys. A second device that publishes its own identity makes the first unreachable |
| Prekey bundle | `GET /e2ee/keys/{username}`, `get_prekey_bundle` | One bundle (identity, active SPK, one OPK consumed) |
| Wrapped keys | `encrypted_message_key`, `migrations/versions/e1f2a3_add_encrypted_dm_tables.py:127-151` | Unique on `(encrypted_message_id, recipient_id)`: one wrapped content key per recipient **user** |
| Sender's copy | `_serialize_message`, `txwtf/core/e2ee_dm.py:383` | No key row for the sender. The sending device caches its own plaintext; the sender's other devices get nothing |
| Send (web) | `encryptAndSend`, `txwtf/static/js/messaging-e2ee.js:244-251` | Wraps once, for `peer.userId` |
| Sessions (web) | `messaging-e2ee.js` `_sessionKey` (line 634) and `encryptAndSendGroup` (line 387) | 1:1 sessions keyed by conversation id (`session:<conv>`); group sessions by `<conversation>:<member user id>` |
| X3DH envelope | `EncryptedMessage.envelope` (1:1), inside each key's header (groups) | One per message for 1:1, so it can only ever address one recipient device |
| Browser store | `TxwtfE2EEIndexedDBStore('txwtf-e2ee', 'messaging')` | One `identity` key, plus `session:<ref>` and `pt:<message id>` |
| Backup | `exportSecretBundle`, `PUT /e2ee/backup` | The identity and the SPK, Argon2id + secretbox. No sessions, no OPKs |
| Media grants | `MediaKeyGrant`, `sealCek` | The CEK is sealed to the grantee's published identity X25519 key |
| Federated DMs | `POST /e2ee/dm/federated`, `federated_encrypted_message` | One `wrapped_key` per message, for the remote user |
| libcvc store | `cvc::net::E2eeStore`, `inc/cvc/net/e2ee.h` | The same scheme byte for byte; one identity per *handle*, sessions by conversation; one JSON file, locked to one store object |
| The docs | `docs/ENCRYPTED_MESSAGING.md:281-282` | "Per-device identity" is a known limitation |

What goes wrong with two devices on one account:

- **Two identities.** The second device publishes its own identity and wipes the first one's
  prekeys. The first device can no longer be reached at all.
- **One identity restored twice from the backup.** Both copies have the same identity and SPK, but
  each has its own ratchets. Whichever opens a message first advances its chain; the other copy
  can't open it. libcvc reports this as `no-session` and refuses to start a new session in such a
  conversation, because the peer would ignore it and break.
- **Sent messages.** The sender's other devices have no key for what it sent.

Problems found while checking, which exist today with one device per account (*new*, from code
reading, not reproduced):

- **The browser store isn't scoped by user.** `ensureIdentity` returns whatever `identity` is in
  `txwtf-e2ee` (`messaging-e2ee.js:152`) without comparing it with `GET /e2ee/keys/me`. A second
  account signing in on the same browser profile uses the first account's identity and never
  publishes its own, so nobody can start a session with it.
- **Two tabs fork the ratchet.** Each tab keeps its own in-memory copy of every session
  (`this._sessions`, line 97) and writes it back after each seal or open. Two tabs sending in one
  conversation reuse a chain position, and the peer can open only one of the two messages. There's
  no lock across tabs.
- **The responder doesn't check who started the session.** `x3dhRespond` takes the initiator's
  identity key from the envelope (`e2ee.js:259-261`) and never compares it with the sender's
  published identity. The initiator does verify the responder's SPK signature.
- libcvc's `docs/E2EE.md` lists two more, both in e2ee.js's ratchet: the DH ratchet step runs before
  the AEAD has authenticated the message, and a skipped key is deleted before it is tried. A forged
  header can therefore break a session for good.

## 2. The model

The design follows Signal's Sesame: a session per pair of *devices*, and a sender that encrypts
for every device of every recipient and for its own other devices. Three kinds of key:

| Key | Type | Held by | Purpose |
|---|---|---|---|
| **Account key (AK)** | Ed25519 | The account's devices and the backup ([D2](#decisions)) | Signs the account's device list. Its fingerprint is what people compare |
| **Account box key (ABK)** | X25519 | Every device of the account, and the backup | Non-ratcheted sealing: media CEK grants ([D4](#decisions)), history escrow if chosen ([D3](#decisions)) |
| **Device keys** | Ed25519 + X25519 identity, registration id, SPK, OPKs | One device only, never backed up | X3DH and the Double Ratchet, exactly as today |

- **A device** is one key store: a browser profile's IndexedDB store for an origin, one handle in
  one libcvc store file. It has a server-assigned `device_id`, a small integer that is unique per
  user and never reused.
- **The device list** is a statement signed by the AK:
  `{v: 1, user_id, version, account_box_x25519, devices: [{device_id, identity_key_ed25519,
  identity_key_x25519}], revoked: [device_id, ...]}`. `version` only goes up. A peer seals only
  to devices on the newest list it has verified, and never accepts a lower version than one it
  has seen.
  - The list signs the ABK too, so a server can't swap the key media grants are sealed to.
  - The signature is Ed25519 by the AK over the ASCII prefix `txwtf-e2ee-device-list-v1:`
    followed by the statement's UTF-8 bytes exactly as uploaded. The server stores and serves
    that string verbatim, so clients verify the same bytes and need no canonical JSON. The
    prefix keeps an AK signature (the AK starts out as device 1's identity key, which also signs
    its SPKs) from passing for anything else.
  - `revoked` is cumulative: it names every device that is revoked once the list applies, both
    devices already revoked (signed or not) and devices taken off since the last list. Listed
    devices become `active`. A pending device on neither list stays pending.
- **Continuity with today.** The existing identity key pair becomes the account's AK and ABK
  ([D1](#decisions)): AK is today's `identity_key_ed25519`, ABK today's `identity_key_x25519`. So
  the fingerprint people already compare doesn't change, media grants already sealed to the
  identity X25519 key keep opening, and today's identity row becomes device 1 with its keys
  unchanged.
- **Sessions** are keyed by (conversation, peer user, peer device), on each side
  ([D6](#decisions)). Keeping the conversation in the key keeps today's rule that a conversation's
  messages are opened in order, and keeps a lost session from spreading across conversations.

## 3. Server changes

### 3.1 Schema (one migration)

- **`e2ee_device`** (new): `id`, `user_id`, `device_id` (unique with `user_id`), `name` (set by
  the client, shown in device lists), `identity_key_ed25519`, `identity_key_x25519`,
  `registration_id`, `protocols` (`dr-v1`, `dr-v2`), `status` (`pending`, `active`, `inactive`, `revoked`),
  `created_at`, `last_seen_at`, `revoked_at`. Not unique on `user_id`.
- **`user_identity_key`** stays, as each user's device 1 for old clients. The migration copies
  every row into `e2ee_device` as device 1, `active`, protocols `dr-v1`, and nothing else.
- **`user_account_key`** (new, one row per user): `account_key_ed25519`, `account_box_x25519`,
  `device_list` (the signed statement, the string as uploaded), `device_list_signature`,
  `device_list_version`, and `rotations` (signed AK rotation statements, section 5.4).
- **`user_signed_prekey`, `user_one_time_prekey`**: add `device_id`, default 1 for existing rows.
  The unique keys become `(user_id, device_id, key_id)`.
- **`encrypted_message`**: add `sender_device_id` (null: an old client, read as device 1).
- **`encrypted_message_key`**: add `recipient_device_id` (null: device 1), `algorithm` (the key's
  own format: `dr-v1`, `grp-dr-v1`, `dr-v2`, `rewrap-v2`) and `envelope` (that key's X3DH envelope,
  for a v1 recipient). The unique key becomes `(encrypted_message_id, recipient_id,
  recipient_device_id)`; rows for the sender's own devices have `recipient_id = sender_id`.
- **`user_key_backup`**: unchanged columns; `version` 2 marks the new contents (section 7).
- **`e2ee_device_message`** (new, short-lived): opaque device-to-device blobs for linking a device
  (section 5.2), deleted once fetched or after 24 hours.

### 3.2 Endpoints

Old endpoints keep their shape and act on device 1, so today's clients work unchanged
(section 8). New ones:

| Method | Path | Does |
|---|---|---|
| `POST` | `/e2ee/devices` | Register a device: its public keys, SPK, OPKs, name, protocols. Returns `device_id`, status `pending` |
| `GET` | `/e2ee/devices` | The caller's devices, pending ones included, with `last_seen_at` and OPKs left per device |
| `PUT` | `/e2ee/account` | Set the AK, ABK and a signed device list: the first upload, a list update that changes the ABK, an AK rotation (section 5.4) or a reset (section 8.3). The first time, the AK and ABK must equal device 1's `identity_key_ed25519` and `identity_key_x25519`, unless `reset: true` |
| `PUT` | `/e2ee/account/devices` | Upload a new signed device list. Refused unless its signature verifies against the AK and its version is higher. Devices on it become `active`; devices taken off become `revoked`. The ABK stays as it is; `PUT /e2ee/account` with the same AK can change it |
| `GET` | `/e2ee/account` | The caller's AK, ABK, device list (as uploaded), its signature and version, and the rotations. Consumes nothing |
| `GET` | `/e2ee/account/{username}` | The same for any user. Consumes nothing |
| `DELETE` | `/e2ee/devices/{device_id}` | Revoke without a signature (a lost device, no AK at hand): the server stops serving and delivering to it at once. A signed list should follow (section 5.3) |
| `POST` | `/e2ee/devices/{device_id}/keys` | Rotate that device's SPK, or add OPKs. Never touches another device |
| `GET` | `/e2ee/keys/{username}?devices=all` | Every active device's bundle, plus the AK, ABK and signed device list (null for an account that has none). Consumes one OPK per device returned. `&device_ids=2,5` limits it to the devices the caller has no session with |
| `POST` | `/e2ee/devices/{device_id}/messages` | Leave an opaque blob for one of the caller's own devices (linking, section 5.2) |
| `GET` | `/e2ee/devices/{device_id}/messages` | Fetch and delete them |
| `POST` | `/e2ee/dm/messages/keys` | Add `rewrap-v2` key rows for the caller's own devices on messages the caller can read (sections 6 and 8.2) |

The server checks signatures it can check (the device list against the AK, each SPK against its
device's identity) so that a buggy client fails at upload. Clients verify everything again; the
server's checks add no security.

A device names itself on DM calls with a `device_id` query parameter (or `X-E2EE-Device`
header). The server checks it belongs to the caller and isn't revoked, and records
`last_seen_at`. It isn't a credential: a device can read only what is wrapped for its keys. Binding
a device to the sign-in session (`AuthorizedSession`) is a later hardening.

### 3.3 Sending and listing

`POST /e2ee/dm/conversations/{id}/messages` with `algorithm: "dr-v2"`:

- `recipient_keys` entries gain `device_id` and `algorithm`.
- **Coverage:** the keys must cover every active, `dr-v2`-capable device of every other active
  participant, and every other active `dr-v2` device of the sender. A participant with no `dr-v2`
  device at all must get a `dr-v1` row for device 1 (only device 1 can write one, section 8.2), or
  be named in `unreachable: [user ids]`, which the client sets only after telling the user. A
  `dr-v1` row for a v1-only device of a v2 account is allowed and not required. When the keys
  don't meet this, the server answers **409 `E2EEDeviceMismatch`** with `{missing: [{user_id, device_id}], extra: [...]}` and stores
  nothing. The client fetches bundles for `missing`, drops sessions for `extra`, and sends again,
  as Signal's mismatched-devices response does.
- `dr-v1` and `grp-dr-v1` sends keep today's rule: one key per other participant user, stored for
  device 1.
- Paid content: `released` stays per row, and an unlock releases every row of the payer, all
  devices.
- `delivered_at` and `read_at` become per device; the conversation's unread count stays per user.

`GET /e2ee/dm/conversations/{id}/messages?device_id=N` returns the caller's row for device N.
`_serialize_message` changes so the sender's own other devices get their key row too (today it
returns no key whenever `is_sender`). It adds `sender_device_id`, and `for_other_device: true`
when the message has keys for the caller's other devices but none for this one. Without
`device_id` the server answers as today, for device 1, presenting a row in its own `algorithm`
(so a `dr-v1` row for an old client inside a `dr-v2` message looks like a plain `dr-v1` message,
with that row's `envelope` as the message's).

Notifications over the WebSocket stay per user: every device of the user hears of the message.

### 3.4 Limits

- At most 16 active devices per account (`E2EE_MAX_DEVICES`, [D7](#decisions)).
- A device unseen for 90 days becomes `inactive`: it is left out of bundles and of coverage, and
  comes back when it is seen again. Without this, every sender keeps wrapping for an abandoned
  browser forever.
- Fan-out cost: a group of 20 with 3 devices each is about 60 wraps and 60 rows per message.
  Bodies are stored once; `MAX_CIPHERTEXT_LEN` is unaffected.

## 4. The `dr-v2` message format

One format for 1:1 and groups (today's `dr-v1` and `grp-dr-v1` become one): the body once under a
random content key (CK), and CK wrapped through the pairwise ratchet of every (sender device,
recipient device) pair. What changes from v1:

- **The X3DH envelope moves into each key's header**, as `grp-dr-v1` already does, because each
  device pair has its own session. Header:
  `{v: 2, dh, pn, n, x3dh?: {identity_key_ed25519, identity_key_x25519, ephemeral_key, spk_id,
  opk_id, device_list_version}}`, with `x3dh` present until the peer device has replied.
- **The responder checks the initiator.** The `x3dh` identity must be the sender device's
  identity on the sender's signed device list (fetched by `GET /e2ee/keys/{sender}?devices=all` if
  it isn't cached at `device_list_version` or above). Today nothing checks it.
- **X3DH binds both devices.** The shared key becomes
  `generichash(32, DH1‖DH2‖DH3[‖DH4]‖IK_A‖IK_B, key="txwtf-e2ee-x3dh-v2")`, IK being both
  Ed25519 device identities, as Signal's associated data does. (They go in the message, not the
  key: a BLAKE2b key is at most 64 bytes.)
- **The wrap's associated data names both ends.**
  `AD = "dr-v2" ‖ body ‖ sender user id ‖ sender device id ‖ recipient user id ‖ recipient
  device id ‖ header`. A server that moves a key row to another device, or relabels the sender,
  makes it fail to open.
- **Decrypting is transactional.** The ratchet works on a copy and keeps it only once the AEAD has
  opened; a skipped key is spent only when it worked. libcvc already does this on the v1 wire.
- **The payload** stays `{v, text, attachments}`; v2 adds an optional `client_msg_id` (random, per
  send) so devices can match a sender's own copy with its local echo.

`rewrap-v2` rows (sections 6 and 8.2) aren't ratcheted: CK is boxed with `crypto_box` from the
re-wrapping device's identity X25519 key to the target device's, with the same AD in the boxed
plaintext. Only the account's own devices may add them, and the target checks the box came from a
device on its own account's list.

## 5. Adding, approving and revoking devices

### 5.1 With the passphrase

A new device (a restored backup, a fresh browser) makes its own device keys, registers
(`pending`), and fetches the backup. With the passphrase it gets the AK and ABK (section 7), signs
a device list with itself added, and uploads it. It is `active` from then on. It never takes
another device's keys, so a restore can no longer fork a ratchet.

### 5.2 From another device (linking)

For a device without the passphrase, or a phone:

1. The new device registers (`pending`) and shows a short code: the first 6 digits of a hash of
   its identity keys, and a QR code of the same where it can draw one.
2. An active device lists `pending` devices (`GET /e2ee/devices`), shows the same code for each,
   and the user confirms they match.
3. It signs a new device list with the device added, uploads it, and leaves the AK and ABK for the
   new device (`POST /e2ee/devices/{id}/messages`, `crypto_box` from its identity key to the new
   device's).
4. Optionally, it re-wraps recent history for the new device (section 6).

The code comparison is what stops a server from approving its own device: the server can register
a pending device, but it can't get it signed.

### 5.3 Revoking

From any device holding the AK: sign a list without the device (it goes to `revoked`), upload it.
The server deletes the revoked device's prekeys, stops serving its bundle, deletes its undelivered
key rows, and refuses its key uploads. Senders learn at their next send (409, `extra`) or bundle
fetch, and drop their sessions with it.

Without the AK (every device lost, no passphrase at hand): `DELETE /e2ee/devices/{id}` stops the
server delivering to it. That's enough against a thief who doesn't control the server; a signed
list should follow when the user next restores the AK.

### 5.4 Rotating the account key

If a revoked device held the AK ([D2](#decisions)), the next list is signed by a new AK, with a
rotation statement signed by both the old and the new key:

```
{v: 1, user_id, from: <old AK>, to: <new AK>, account_box_x25519: <new ABK>,
 device_list_version: <the new list's version>}
```

It goes with the upload to `PUT /e2ee/account` as `rotation: {statement, old_signature,
new_signature}`, the statement as a string. Each key signs the ASCII prefix
`txwtf-e2ee-account-key-rotation-v1:` followed by the statement's UTF-8 bytes. The server keeps
the rotations in order and serves them with the account. Peers that trust the old AK follow it
without a warning. A peer seeing two different rotations from one AK shows a safety-number
warning: one of them came from a revoked device colluding with the server.

## 6. History on a new device

A new device can't read anything sent before it was on the list: no key was wrapped for it. Three
ways to change that ([D3](#decisions)):

1. **Nothing (Signal's long-standing default).** The new device starts empty.
2. **Re-wrap from an online device.** An existing device re-wraps the content keys of the last N
   messages per conversation (or all) for the new device, as `rewrap-v2` rows
   (`POST /e2ee/dm/messages/keys`). The server keeps the original bodies, so only the keys move.
   It needs an existing device online once, and costs one `crypto_box` per message.
3. **Escrow to the account box key.** Every device also uploads, for each message it sends or
   opens, CK sealed to the ABK. Any device with the ABK reads all history, even with every old
   device gone. It trades away forward secrecy for history: whoever gets the ABK (from a device, or
   the backup and the passphrase) reads every escrowed message.

Paid messages are re-wrapped or escrowed only once unlocked. Disappearing messages never are.

## 7. The backup

`version: 2` contents (still Argon2id + secretbox, still opaque to the server):

```
{v: 2, account_key: {priv, pub}, account_box_key: {priv, pub}, device_list_version}
```

- No device keys, no SPK, no sessions: restoring makes a **new device** (section 5.1). That's the
  change that ends the ratchet fork.
- A v1 backup (identity + SPK) still restores: its identity is the AK and ABK (section 2), and the
  restoring client registers a new device rather than impersonating device 1.
- The backup changes only when the AK or ABK does (a rotation), not when a device is added.

## 8. Migration from one device per account

### 8.1 Who is still on v1

The tx.wtf web app's e2ee.js is served by the instance, so **deploying v2 upgrades every browser
client of that instance on its next page load**. What stays on v1 for a while is anything shipped
separately:

- libcvc hosts built before the v2 store (nicotina and the sublevels app on an older `ari`);
- other txwtf instances running an older release (federated DMs, section 11);
- the Python `txwtf.client`, which is transport only and passes `algorithm` through.

### 8.2 Rules while both are around

- **Device 1 is dual-stack.** The legacy identity's device keeps its v1 sessions and keeps
  speaking `dr-v1` to peers that have no `dr-v2` device. It speaks `dr-v2` to everyone else.
- **Only device 1 sends `dr-v1`.** A v1 peer keys its session by conversation (and by sender user
  in groups), so it can hold one session per sender account. A second sending device would start
  a session the peer ignores, and break its copy. Other devices of the account show "Bob's app
  can't receive from this device yet" and offer to send from device 1, or hold the message.
- **v1 into a v2 account.** A v1 sender wraps for device 1 only. Device 1 re-wraps each such
  message for the account's other devices (`rewrap-v2`), so they catch up whenever device 1 is
  online.
- **Old clients see v2 messages they can't open** as messages with no key for them
  (`ciphertext` null). Today's e2ee.js returns null for those, and today's libcvc store says
  `locked`. That is the behaviour until they upgrade; the server's `for_other_device` flag lets a
  v2 client say why.

### 8.3 Upgrading a store in place

A v2 client that finds a v1 identity in its own store (e2ee.js on its next load, a libcvc store
after an `ari` upgrade) upgrades it:

1. It claims device 1 (`POST /e2ee/devices` with `claim_legacy: true` and a random claim id it
   keeps).
2. It uploads the AK and ABK (its identity keys) and a first signed list (`PUT /e2ee/account`).
3. It keeps its v1 sessions and plaintext cache.

Two stores restored from one backup both hold device 1's keys and can't be told apart by them.
The claim id decides: the second claim gets **409**, and that store becomes a new device. It keeps
the AK and ABK, makes fresh device keys, registers, and adds itself to the list. Its v1 sessions
were forked already; it keeps them only to show what it had opened.

An account that wants a fresh start (lost every device and the backup) sends
`PUT /e2ee/account` with `reset: true`: a new AK, every old device revoked, and peers see the
safety number change. The list may name only pending devices, and every older device must be in
`revoked`. Earlier rotations are dropped. The version still has to go up.

Device 1 and the legacy endpoints (`GET /e2ee/keys/{username}`, `/e2ee/keys/me`,
`/e2ee/keys/identity/{id}`, `POST /e2ee/keys`, `/e2ee/keys/one-time`):

- **A revoked device 1** ends them for that account. The `GET`s answer 404, and key uploads and
  the legacy claim are refused.
- **A new legacy identity** (`POST /e2ee/keys` with a different identity, from an old client
  that lost its store) on an account with a list puts device 1 back to `pending`. v1 peers reach
  it through the old bundle; v2 peers do again once a list names its new keys.

### 8.4 Turning v1 off

`E2EE_ACCEPT_V1` (default on) gates `dr-v1` and `grp-dr-v1` sends. The server counts v1 sends per
day; when they stay at zero for a set period ([D10](#decisions)), it goes off. Device 1 can then
retire its dual stack: it re-registers as a fresh device and drops its v1 sessions.

## 9. Clients: e2ee.js, libcvc, nicotina

### 9.1 The web app (`e2ee.js`, `messaging-e2ee.js`)

- **The store** keys everything by user: `u:<user id>:device`, `u:<user id>:account`,
  `u:<user id>:session:<conv>:<peer>:<device>`, `u:<user id>:list:<peer>` (the newest verified
  list per peer), `u:<user id>:pt:<message id>`. A v1 `identity` key is upgraded in place for the
  user it belongs to (checked against `GET /e2ee/keys/me`), and left alone for anyone else.
- **One tab holds the store** (Web Locks, `navigator.locks.request('txwtf-e2ee:<user>', ...)`).
  Other tabs send their seal and open calls to it over a `BroadcastChannel`, or, if it goes away,
  take the lock themselves and reload sessions from IndexedDB. No tab writes a session it didn't
  just read under the lock.
- **Sending:** fetch bundles for devices without a session (`?devices=all&device_ids=...`),
  verify the signed list, seal once, wrap per device, retry once on 409.
- **The UI:** a device list beside the lock icon (names, last seen, revoke), pending-device
  approval with the code, and the AK fingerprint as the safety number.

### 9.2 libcvc (`cvc::net::E2eeStore`, the `e2ee-*` verbs)

- **Store file v2** (`"v": 2`): per handle `{account: {ak?, abk}, device: {device_id, identity,
  spk, opks, claim_id}, sessions: {"<conv>:<peer>:<device>": ...}, lists: {<peer>: {...}},
  pt: {...}}`. A v1 file is read and its handles upgraded on first use (section 8.3). The
  test-only `export_state` gains the v2 layout, so the vectors can still compare with e2ee.js.
- **API additions** (`inc/cvc/net/e2ee.h`): `device(handle)`; `register_body(handle)` and
  `set_device_id(handle, id, claim_id)`; `trust(handle, peer, keys_response)` (verifies the signed
  list and returns the devices it now trusts, or why not); `sign_device_list(handle, add, revoke)`;
  `seal_devices(handle, conv, text, targets)` returning one body and a key per (user, device), or
  the devices it needs bundles for; `open_message` taking `sender_device_id`; `rewrap(handle,
  messages, device)`; `link_offer` / `link_accept`; `backup` and `restore` writing and reading
  backup v2.
- **Verbs** (`inc/cvc/ariadne/e2ee_intrinsics.h`): `(e2ee-device H)`, `(e2ee-register H)`,
  `(e2ee-trust H PEER KEYS)`, `(e2ee-seal-devices H CONV TEXT TARGETS)`,
  `(e2ee-devices H)` / `(e2ee-approve H DEVICE)` / `(e2ee-revoke H DEVICE)` (the bodies to send),
  `(e2ee-rewrap H MESSAGES DEVICE)`. `(has? "e2ee-seal-devices")` is how a document tells a v2
  host. `e2ee-open` gains status `other-device` (the message has keys only for this account's
  other devices). Today's verbs keep working on device 1.
- **docs/E2EE.md**: the "Limits that come from TX.WTF's design" section is replaced, and the
  table of wire details gains a v2 column.

### 9.3 nicotina's `dm` component (N7, CD-8)

Seals with `e2ee-seal-devices` where the host has it, and with today's verbs where it doesn't. It
lists the account's devices beside the key controls (approve, revoke, the code), shows
`other-device` messages as such, and offers "restore from backup as a new device" where it offers
restore today. nicotina's handle names (`txwtf.<host>.<user id>`) don't change: a handle is one
device.

## 10. Store sharing: two apps, two tabs, the browser

| Case | Today | With v2 |
|---|---|---|
| Several sites and accounts in one app | One store, a handle each | Unchanged: each handle is one device of its account |
| nicotina and the sublevels app on one machine | They must share one store file (CD-4), and only one app at a time holds its lock; the other's DMs say "in use" | **Each app gets its own store file, so each is its own device** ([D8](#decisions)). The lock stays as it is, one store object per file. No store broker is needed |
| The same app started twice | The second gets "in use" | Unchanged. Two copies of one device must not both write its ratchets |
| Two tx.wtf tabs | Both write the same sessions from separate in-memory copies, which forks them (section 1) | One tab holds a Web Lock; the others go through it (section 9.1) |
| The browser builds of nicotina (arigl-web) | No store: the verbs are absent | An IDBFS store (below). Each origin's store is its own device |
| A phone and a desktop | One device holds the account's DMs | Each is a device |

**libcvc in a browser** (the IDBFS store):

- Mount IDBFS at the store's directory and `FS.syncfs` after every write. The native rule "a
  sealed message never leaves before its ratchet state is on disk" becomes "before the sync has
  finished", so in the browser `e2ee-seal-devices` and `e2ee-open` are async forms, which park
  the program until the sync resolves (as `e2ee-backup` does today).
- The lock across tabs is a Web Lock named after the store path, taken with `ifAvailable`. A tab
  that doesn't get it has no verbs, and `(e2ee-status)` says "in use by another tab". Forwarding to
  the holder over a `BroadcastChannel`, as e2ee.js does, can come later.
- `getentropy()` stays the randomness source on pthreads (libcvc's `docs/E2EE.md`).

## 11. Federation

Federated DMs (`/e2ee/dm/federated`, the S2S `/federation/e2ee/prekeys/{username}` and
`/federation/e2ee/dm`) carry one `wrapped_key` per message today. In v2:

- S2S prekey fetches take `?devices=all` and return what the local endpoint does.
- The `EncryptedDM` envelope gains `sender_device_id` and `keys: [{device_id, algorithm,
  wrapped_key, header}]`; `federated_encrypted_message` gets a key table like
  `encrypted_message_key`. The sender's own devices get local key rows on the outbound record.
- An instance advertises the formats it takes (`e2ee: ["dr-v1", "dr-v2"]`) in its federation
  metadata. To a peer instance without `dr-v2`, only device 1 sends, in `dr-v1`.

This is the last server phase (S5): local DMs come first.

## 12. Threat model changes

- **The server can't add a device.** A device receives only once it is on a list signed by the
  AK, and the AK never reaches the server. Today the server can already swap a bundle (no one
  checks keys out of band); v2 keeps that risk at the AK, where the safety number covers it.
- **The server can delay a revocation** for a peer that hasn't seen the newer list, by serving
  the old one. It can't serve a version lower than one the peer has seen. This is the same
  freshness limit Signal and Matrix have.
- **The server can hide devices** (leave them out of bundles or coverage). That denies service,
  which the server can always do; it reveals nothing.
- **Metadata grows:** the server learns how many devices each account has and which one sent
  each message.
- **A stolen device holding the AK** can add devices, if the server colludes, until the AK is
  rotated (section 5.4). [D2](#decisions) decides how many devices hold the AK.
- **History escrow** ([D3](#decisions), option 3) puts every escrowed message behind the ABK and
  the backup passphrase.

## 13. Phases per repository

Each phase is one PR or a few. Server phases keep old clients working at every step.

| Phase | Repo | What | Needs |
|---|---|---|---|
| **W0** (done, cy-pca/txwtf#19) | txwtf (e2ee.js) | Fixes that don't wait for v2: the store scoped by user, a Web Lock across tabs, transactional decrypt and the skipped-key fix. Wire format unchanged | — |
| **S1** (done, cy-pca/txwtf#20) | txwtf | Schema and migration (3.1); `e2ee_device` with every identity as device 1; per-device prekeys; `POST /e2ee/devices`, `GET /e2ee/devices`, per-device key rotation; publishing a device's keys never touches another's. Old endpoints act on device 1. The legacy claim (8.3) landed here too | — |
| **S2** (done, cy-pca/txwtf#22) | txwtf | `PUT /e2ee/account`, `GET /e2ee/account`, signed device lists, revocation (signed and unsigned), `GET /e2ee/keys/{user}?devices=all`, device messages for linking | S1 |
| **S3** | txwtf | `dr-v2` sends and listing: per-device rows, the sender's own devices, 409 mismatch, `device_id` on list calls, per-device paid unlock and receipts, `rewrap-v2` rows; backup v2 accepted; Python client parameters | S2 |
| **W1** | txwtf (e2ee.js) | v2 store layout and in-place upgrade; device registration; `dr-v2` seal and open with list verification; re-wrapping for own devices; backup v2 | S3, W0 |
| **W2** | txwtf (web UI) | Devices beside the lock icon, linking with the code, revoke, safety number = AK fingerprint, history choice ([D3](#decisions)) | W1 |
| **L1** | libcvc | Store v2 and its API (9.2), reading v1 files; vectors from W1's e2ee.js | W1 |
| **L2** | libcvc | The verbs, `other-device`, ARIADNE.md 10.8 and docs/E2EE.md | L1 |
| **L3** | libcvc | The browser store: IDBFS, async seal and open, the Web Lock | L1 |
| **N7** | nicotina | `dm` on the new verbs where present; devices UI; one store file per app (and the CD-4 text changed to match) | L2 |
| **S4** | txwtf | Inactivity, the device cap, v1 send counts, the `E2EE_ACCEPT_V1` switch | S3 |
| **S5** | txwtf | Federated v2 (section 11) | S3 |
| **S6** | txwtf, libcvc | Turning v1 off; device 1 retires its dual stack | [D10](#decisions) |

W0 and S1 can start at once and in parallel. L1 depends on W1's e2ee.js because libcvc's vectors
are generated by running txwtf's own client.

## 14. Tests

**txwtf, Python** (`tests/test_e2ee_keys.py`, `test_e2ee_dm.py`, `test_e2ee_federation.py`, new
`test_e2ee_devices.py`):

- the migration: every identity becomes device 1 with its prekeys; old endpoints answer exactly as
  before (the existing tests must pass unchanged);
- publishing or rotating one device's keys leaves another's SPK and OPKs alone;
- `?devices=all` consumes one OPK per device; `device_ids` limits it;
- device lists: bad signature, lower version and wrong AK refused; the first AK must equal device
  1's identity unless `reset`;
- the legacy claim: the first wins, the second gets 409;
- coverage: missing and extra devices give 409 with the lists and store nothing; revoked, pending
  and inactive devices aren't required;
- listing by `device_id`: each device sees only its row; the sender's other devices see sent
  messages; `for_other_device`; no `device_id` gives device 1's view in the row's own algorithm;
- paid unlock releases all of the payer's devices; revocation deletes undelivered rows;
- `rewrap-v2` rows only for one's own devices and only on messages one can read;
- federation: v2 envelopes to a v2 peer, v1 from device 1 to a v1 peer.

**txwtf, JS** (`frontend/__tests__/`, the real libsodium sumo build):

- W0: two users on one store don't share an identity; two controllers on one store under the lock
  don't fork; a forged header leaves the session working;
- v2 round trips: 1:1 and group, three devices per side, out of order, across ratchet turns;
- tampering: a key row moved to another device, a relabelled sender, an initiator identity not on
  the sender's list: each fails to open;
- the in-place upgrade from a v1 store, and a v1 backup restored as a new device;
- linking: code, signed list, AK and ABK delivered; revocation drops sessions.

**Interop with today's single-device clients** (the part that must not regress):

| Sender | Recipient account | Expect |
|---|---|---|
| v1 e2ee.js | v1 only | As today |
| v1 e2ee.js | upgraded device 1 + device 2 | Device 1 opens; device 2 opens after device 1 re-wraps |
| upgraded device 1 | v1 only | `dr-v1`, opened by the v1 client |
| device 2 (v2) | v1 only | Refused with the "send from device 1" status; nothing sent |
| v2 | v2, three devices | All three open; the sender's other devices open their copy |
| upgraded device 1 | mixed group (v1 and v2 members) | Each v1 member gets a `dr-v1` row, each v2 device a `dr-v2` row; all open |
| device 2 (v2) | mixed group | v2 devices open; v1 members are named `unreachable` only after the user agrees, and get nothing |
| old libcvc store (v1 file) | v2 account | Reads as device 1, as today; after upgrading the file, it's device 1 dual-stack |

**libcvc** (`src/cvc/tests/e2ee_test.cpp`, `ariadne_e2ee_test`, `tools/e2ee/`):

- `tools/e2ee/txwtf_vectors.js` extended to drive W1's e2ee.js for three users with two devices
  each; `E2eeVectors.*` replays them byte for byte, v1 vectors kept;
- v1 store files open and upgrade; a second store claiming device 1 becomes a new device;
- `tools/e2ee/interop.sh` with two libcvc devices and two e2ee.js devices on one account,
  messaging a third account's two devices, both ways;
- the browser store: a seal returns only after the sync; a second tab gets no verbs.

**nicotina:** the `dm` tests against a stand-in server with two devices per account, on a host
with the v2 verbs and on one without.

## Decisions

**Answered 2026-11-28: the owner took every recommendation below as it stands.** The rest of the
note already assumes these answers.

| # | Question | Decided (as recommended) |
|---|---|---|
| D1 | Per-device identity keys signed by an account key (this note), or Signal's older model: one identity shared by every device, with per-device prekeys and sessions? | **Per-device keys and an account key.** Revoking a device then means something without changing the account's identity, and the AK can later be kept off some devices without a protocol change. Today's identity becomes the AK, so the safety number doesn't change |
| D2 | Which devices hold the account key? | **Every active device, and the backup.** Any device can approve a new one. The cost: revoking a device that held it means rotating the AK (5.4). The stricter choice is AK only in the backup and on devices the user marks, so adding a device needs the passphrase or one of those |
| D3 | History on a new device | **Re-wrap from an online device (option 2), offered at linking, for the last 1000 messages per conversation, with "nothing" as the other choice.** Escrow to the ABK (option 3) gives up forward secrecy for history; leave it out, or add it later as an opt-in per account |
| D4 | Media CEK grants | **Keep sealing to the ABK**, which is today's identity X25519 key, so existing grants keep opening and every device reads them. The alternative is a grant per grantee device, which needs the file owner to re-grant whenever a grantee adds a device |
| D5 | Algorithm naming | **One `dr-v2` for 1:1 and groups**, with the key's format per row. `grp-dr-v1` stays readable |
| D6 | Session key | **(conversation, peer user, peer device)**, as today plus the device. Sessions per device pair across conversations would save X3DH handshakes and OPKs, but would lose the per-conversation ordering rule that history fetching depends on |
| D7 | Limits | **16 active devices per account; a device unseen for 90 days stops being sealed to** until it comes back |
| D8 | Two apps on one machine | **A store file per app, so each app is a device.** A store broker in libcvc (one process holding the store, others asking it) isn't needed then. nicotina's CD-4 ("both point at the same file") changes when N7 lands |
| D9 | W0 (the store scoped by user, a lock across tabs, transactional decrypt) | **Ship it now, on its own.** It fixes today's single-device clients and doesn't change the wire |
| D10 | When to turn v1 off | **When no v1 send has reached the instance for 30 days**, judged by the S4 counter. Federated peers on old releases are the likely long tail |
| D11 | Device approval UI | **A 6-digit code on both screens, plus a QR code where the host can draw one.** The approving device's user compares them |
