# End-to-end encrypted messaging

TX.WTF supports **opt-in, end-to-end encrypted (E2EE) direct messages**. A
conversation starts as an ordinary plaintext DM; either participant can click
the **lock icon** in the conversation header to switch it to encrypted mode.
From that point on, message bodies and attachments are encrypted **in the
client** (browser or app) and the server — including any federated relay a
cross-domain message passes through — only ever stores or forwards opaque
ciphertext.

This document is the **design of record** for the feature. It supersedes the
earlier roadmap note that tracked E2EE as planned work; every phase (E1–E6)
described below is implemented and tested, and the browser UI is wired to it.

## User model — the lock icon

- Every 1:1 conversation shows a lock button in its header. Open padlock =
  plaintext; closed green padlock = encrypted.
- Clicking the open padlock and confirming **forces the conversation to be
  encrypted going forward**. This is a one-way cutover: legacy plaintext history
  is hidden (the server cannot retroactively encrypt what it already read), and
  all subsequent messages are E2EE.
- Encryption is **opt-in, not mandatory** — plaintext DMs keep working until a
  user chooses to lock a conversation. This is a deliberate relaxation of the
  original "mandatory encryption" design so the feature is discoverable and
  incremental.
- Encrypted messages are composed and rendered as **plain text** locally
  (the server can't sanitize ciphertext, so the client never trusts
  server-rendered HTML for encrypted bodies).
- Encryption is currently offered for **1:1 conversations** in the UI. Group
  DMs have a Sender-Keys design (below) but are not yet exposed through the lock
  toggle.

## Threat model & guarantees

- **Server is untrusted for content.** The server (and any federated relay it
  forwards through) stores only public keys, opaque ciphertext, and an opaque
  passphrase-wrapped private-key backup. It never holds a key that decrypts a
  message body or private media.
- **Forward secrecy & post-compromise security.** Encrypted DMs use a
  Signal-style **X3DH** handshake to establish a shared secret, then a
  **Double Ratchet** for per-message key evolution. Compromise of a device's
  current keys does not retroactively expose past messages, and the ratchet
  heals after compromise.
- **Authenticity.** Each user publishes an Ed25519 identity key that signs
  their signed prekey; recipients verify the signature before running X3DH.
- **What we do NOT defend against (v1).** Traffic analysis / metadata (who
  talks to whom and when is visible to the server), a malicious client, or a
  user who voluntarily backs up their key with a weak passphrase. Group-DM
  membership is server-managed metadata.

## Cryptographic design

All primitives are libsodium (`crypto_box` / `crypto_secretbox` /
`crypto_sign`, X25519 + XChaCha20/XSalsa20-Poly1305 + Ed25519). The ratchet
runs **entirely in the client** (the libsodium-sumo build in the browser,
`txwtf/static/js/e2ee.js`).

### Keys per user

| Key | Type | Purpose | Server holds |
| --- | --- | --- | --- |
| Identity key (IK, sign) | Ed25519 | Sign the signed prekey; long-term identity | Public only |
| Identity key (IK, DH) | X25519 | X3DH identity DH | Public only |
| Signed prekey (SPK) | X25519 + Ed25519 sig | Medium-term X3DH prekey, rotated | Public only |
| One-time prekeys (OPK) | X25519 | Single-use X3DH prekeys, replenished | Public only |
| Registration id | int | Detect identity reset → reset ratchet | Yes |
| Private key bundle backup | AEAD ciphertext | Passphrase-wrapped recovery blob | Opaque ciphertext |

### X3DH handshake (session setup)

Initiator Alice fetches Bob's **prekey bundle** (`IK_B`, `SPK_B` + signature,
one `OPK_B`). She verifies the SPK signature with `IK_B`, generates an
ephemeral key `EK_A`, and computes:

```
DH1 = DH(IK_A, SPK_B)
DH2 = DH(EK_A, IK_B)
DH3 = DH(EK_A, SPK_B)
DH4 = DH(EK_A, OPK_B)        # omitted if no OPK available
SK  = KDF(DH1 || DH2 || DH3 || DH4)
```

`SK` seeds the Double Ratchet. The first message carries Alice's `IK_A`,
`EK_A`, and which `SPK` / `OPK` ids were used so Bob can derive the same `SK`.

### Double Ratchet (per-message keys)

Standard Double Ratchet: a Diffie-Hellman ratchet (new ephemeral keypair per
reply turn) combined with symmetric-key sending/receiving chains (a KDF chain
per message). Each message header carries the sender's current ratchet public
key and message counters so out-of-order / skipped messages can be handled.

Decrypting is transactional: the ratchet steps run on a copy of the session,
which replaces it only once the AEAD has opened the message, and a skipped
message key is deleted only after it has opened its message. A forged or
corrupted header throws and leaves the session as it was. libcvc's
`cvc::net::E2eeStore` does the same on the same wire format.

### Group DMs (design)

Group conversations use **Sender Keys**: each member maintains a sender-key
chain for the group and distributes the chain key to every other member over
the pairwise 1:1 Double Ratchet sessions. A message is encrypted once with the
sender's chain and fanned out; membership changes rotate the sender key. This
is designed but not yet surfaced in the lock-toggle UI.

### Private key custody & recovery

Private keys never leave the client in the clear. For multi-device / recovery,
the client derives a symmetric key from a user passphrase (**Argon2id**) and
encrypts the private key bundle, uploading only the ciphertext, KDF salt/params,
and nonce (`PUT /e2ee/backup`). Restoring on a new device fetches the blob and
re-derives the key from the passphrase. The server can never decrypt it.

## Browser UI integration

The opt-in flow is implemented as a thin controller module plus glue in the SPA:

- `txwtf/static/js/messaging-e2ee.js` (`window.TxwtfMessagingE2EE`) is a
  high-level controller over the low-level crypto (`e2ee.js`) and the REST API
  (`api.js`). It manages the identity lifecycle (generate/publish/persist
  private keys on first use), lazy X3DH session setup (initiator on first send;
  responder bootstraps from the incoming message envelope), sealed send,
  open-on-receive, and encrypted-attachment helpers. It keeps a **local
  plaintext cache** so re-opening a conversation never re-runs the one-shot
  ratchet and a sender can still render their own message bodies (the server
  stores no key that would let the sender ratchet-decrypt their own text).
- `txwtf/static/index.html` adds the lock button to the DM header and loads the
  controller module.
- `txwtf/static/js/app.js` wires the lock toggle (`toggleDMEncryption`), routes
  the composer through the controller when a conversation is locked, and loads +
  decrypts messages from the E2EE channel.
- Private key material is persisted client-side via a pluggable store
  (`TxwtfE2EEIndexedDBStore` in the browser, `TxwtfE2EEMemoryStore` under
  tests). This module starts the ongoing modularization of the large `app.js`.

### The browser key store

- **Scoped by user.** `app.js` builds the controller with the signed-in user's
  id, and every entry in the `txwtf-e2ee` IndexedDB database is namespaced by
  it: `u:<user id>:identity`, `u:<user id>:session:<conversation>` (groups:
  `u:<user id>:session:<conversation>:<member id>`), `u:<user id>:pt:<message
  id>`. Two accounts signing in on one browser profile each generate and
  publish their own identity. Signing in as someone else builds a new
  controller.
- **Upgrading an older store.** Clients before this used unscoped keys
  (`identity`, `session:*`, `pt:*`). On first use the controller compares an
  unscoped `identity` with `GET /e2ee/keys/me`. If the user id and both
  identity keys match, it moves the identity and the unscoped sessions and
  plaintexts under that user's namespace without publishing again. Otherwise,
  including a 404 (nothing published), it leaves them alone for the account
  they belong to. A controller built without a user id keeps the unscoped
  layout (tests, and libcvc's interop vectors).
- **One writer across tabs.** Every seal and open (and identity creation) runs
  under a Web Lock per user, `txwtf-e2ee:<user id>`
  (`navigator.locks.request`), and reads its session from the store under that
  lock. There is no per-tab session cache. Two tabs sending in one
  conversation therefore take consecutive chain positions instead of reusing
  one, and a message another tab has just opened is read from the plaintext
  cache instead of being opened again. Where Web Locks is missing, a lock
  within the page stands in, which doesn't reach other tabs.
- **Nothing is kept from a message that didn't open.** The responder's session
  and the use of its one-time prekey are saved only after the first message
  has opened, so a forged X3DH envelope starts no session and spends no
  prekey.
- **The initiator is checked.** Before answering an X3DH envelope (1:1 or in a
  group header), the controller fetches the sender's identity keys by the
  message's `sender_id` (`GET /e2ee/keys/identity/{user_id}`, which returns no
  prekeys and consumes none) and refuses the envelope, with
  `code: 'E2EEInitiatorMismatch'`, unless both identity keys match. Someone
  else can no longer start a session that the recipient takes to be from the
  user the message names. A sender who has published nothing (404) is refused
  too. The check trusts the server's key directory, as the initiator's check of
  the responder's bundle does; comparing fingerprints out of band is what
  covers a dishonest server. A message from before the sender replaced their
  identity, with no session yet on the recipient's side, is refused as well.
  The check runs when the API client provides `getE2EEIdentityKeys`, as
  `api.js` does.

Live updates: an encrypted send emits a **content-free** WebSocket event so
other connected clients reload and locally decrypt, without leaking plaintext
through the pub/sub bus.

## Server API — key directory & backup (Phase E1)

Zero-knowledge key directory. All endpoints require the caller's JWT.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/e2ee/keys` | Publish / rotate identity + signed prekey + OPK pool |
| `POST` | `/e2ee/keys/one-time` | Replenish the one-time prekey pool |
| `GET` | `/e2ee/keys/me` | The caller's own published public keys |
| `GET` | `/e2ee/keys/identity/{user_id}` | A user's identity keys only, by id (no prekeys; consumes nothing) |
| `GET` | `/e2ee/keys/{username}` | Fetch a user's X3DH bundle (consumes one OPK) |
| `PUT` | `/e2ee/backup` | Store the passphrase-wrapped private-key backup |
| `GET` | `/e2ee/backup` | Retrieve the wrapped backup |
| `DELETE` | `/e2ee/backup` | Delete the wrapped backup |

Server-side validation is intentionally shallow: it checks that submitted key
material is well-formed base64 of the expected length (32-byte X25519/Ed25519
public keys, 64-byte Ed25519 signatures). It does **not** verify the SPK
signature — that is the recipient client's job during X3DH, and doing it
server-side would add no security. Rotating the identity key wipes the user's
stale prekeys.

These endpoints act on the account's **device 1** (next section): the bundle is
device 1's, the OPK pool is device 1's, and an identity rotation wipes device
1's prekeys only.

Tables (`migration d0e1f2`): `user_identity_key`, `user_signed_prekey`,
`user_one_time_prekey`, `user_key_backup`.

## Server API — devices (multi-device, phase S1)

The first server phase of `docs/roadmap/MULTI_DEVICE_E2EE.md`. Each device of
an account (one key store: a browser profile, one handle in a libcvc store
file) gets its own identity keys, SPK and OPKs, and a server-assigned
`device_id` that is unique per user and never reused. The account's existing
identity is **device 1**: the endpoints above keep acting on it unchanged, so
today's single-device clients work as before. Account keys, signed device lists
and `?devices=all` are S2 (next section); `dr-v2` sends to other devices are S3
(the section after it).

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/e2ee/devices` | Register a device (status `pending`), or claim device 1 with `claim_legacy` |
| `GET` | `/e2ee/devices` | The caller's devices, with each one's active SPK and OPKs left |
| `POST` | `/e2ee/devices/{device_id}/keys` | Rotate that device's SPK and/or add OPKs; never touches another device |

- **Registering** takes the same key fields as `POST /e2ee/keys`, plus an
  optional `name` (64 characters) and `protocols` (only `dr-v2`; just device
  1 speaks `dr-v1`). The new device gets the next unused id, never 1, and
  starts `pending`. Identity keys another device of the account already uses
  are refused (409 `E2EEIdentityMismatch`). At most 16 devices that aren't
  revoked (409 `E2EEDeviceLimitExceeded`).
- **Claiming device 1** (`{"claim_legacy": true, "claim_id": "<random>",
  "identity_key_ed25519": "<device 1's>", "protocols": ["dr-v1", "dr-v2"]}`) is
  how a store that holds the legacy identity takes it over (design section
  8.3). The first claim records its `claim_id` and wins; the same `claim_id`
  again is a retry and gets the same answer; any other gets **409
  `E2EEDeviceConflict`**, and that store must register as a new device. A claim
  with an identity key that isn't device 1's gets 409 `E2EEIdentityMismatch`;
  an account with no legacy identity gets 404 `E2EEDeviceNotFound`. Publishing
  a different identity through `POST /e2ee/keys` makes a new device 1 and
  clears the claim. `claim_id` is never returned; `claimed` says whether one is
  set.
- **Signatures:** unlike `POST /e2ee/keys`, the device endpoints verify each
  SPK signature against that device's identity key (400
  `E2EEInvalidKeyMaterial`), so a buggy client fails at upload. Clients still
  verify during X3DH.
- A device of another account, an unknown id or a revoked device is 404
  `E2EEDeviceNotFound`.

Migration `c1a0ea` adds `e2ee_device` (one row per device: keys,
`registration_id`, `protocols`, `status` of `pending`/`active`/`inactive`/
`revoked`, `claim_id`, `created_at`/`last_seen_at`/`revoked_at`), copies every
`user_identity_key` row in as device 1 (`active`, `dr-v1`), and adds
`device_id` (default 1) to `user_signed_prekey` and `user_one_time_prekey`,
whose unique keys become `(user_id, device_id, key_id)`.

## Server API — account keys and signed device lists (multi-device, phase S2)

The account key (**AK**, Ed25519) signs the account's list of devices; the
account box key (**ABK**, X25519) is the account's non-ratcheted sealing key.
For an account with a legacy identity they are device 1's identity keys, so the
safety number and media grants don't change. A device is `active` (served to
peers) only once a signed list names it. Messages are sealed for other devices
from S3 on (next section).

| Method | Path | Purpose |
| --- | --- | --- |
| `PUT` | `/e2ee/account` | Set the AK, ABK and a signed device list: the first upload, an AK rotation, or a reset |
| `PUT` | `/e2ee/account/devices` | Upload a newer list signed by the current AK |
| `GET` | `/e2ee/account` | The caller's AK, ABK, list (as sent), signature, version and rotations |
| `GET` | `/e2ee/account/{username}` | The same for any user; consumes nothing |
| `GET` | `/e2ee/keys/{username}?devices=all` | Every active device's bundle plus the account (null if it has none); one OPK per device; `&device_ids=2,5` limits it |
| `DELETE` | `/e2ee/devices/{device_id}` | Revoke a device without the AK |
| `POST` | `/e2ee/devices/{device_id}/messages` | Leave an opaque blob (`body`, optional `from_device_id`) for one of the caller's own devices |
| `GET` | `/e2ee/devices/{device_id}/messages` | Fetch the blobs waiting for that device, which deletes them |

**The device list** is a JSON statement, uploaded as a string:

```json
{"v": 1, "user_id": 7, "version": 3, "account_box_x25519": "<b64>",
 "devices": [{"device_id": 1, "identity_key_ed25519": "<b64>",
              "identity_key_x25519": "<b64>"}],
 "revoked": [4]}
```

- `device_list_signature` is Ed25519 by the AK over the ASCII prefix
  `txwtf-e2ee-device-list-v1:` followed by the statement's UTF-8 bytes exactly
  as uploaded. The server stores and serves that string unchanged, so clients
  verify the same bytes and need no canonical JSON. The prefix keeps an AK
  signature (the AK starts out as device 1's identity key, which also signs its
  SPKs) from passing for anything else.
- The list signs the ABK too (`account_box_x25519`), so a server can't swap the
  key media grants are sealed to.
- `version` must be higher than the stored list's.
- Each listed device must be a registered device of the account, not revoked,
  with the keys it registered.
- `revoked` is cumulative: it must name every device that is revoked once the
  list applies. That means devices already revoked (signed or not) and devices
  taken off since the last list. A pending device on neither stays pending.
- Listed devices become `active`; devices in `revoked` become `revoked`.

**The first upload**: if the account has a device 1, the AK and ABK must be its
`identity_key_ed25519` and `identity_key_x25519` (409 `E2EEIdentityMismatch`
otherwise). An account without a legacy identity picks its own.

**Later uploads** to `PUT /e2ee/account` with the same AK are list updates
that may also change the ABK, since the new list signs it.
`PUT /e2ee/account/devices` keeps the ABK as it is.

**Rotating the AK** (a revoked device held it) needs `rotation`:
`{"statement": "<JSON>", "old_signature", "new_signature"}`, where the
statement is
`{"v": 1, "user_id", "from": "<old AK>", "to": "<new AK>", "account_box_x25519":
"<new ABK>", "device_list_version": <the new list's version>}`. Both keys sign
`txwtf-e2ee-account-key-rotation-v1:` followed by its bytes. Rotations are kept
in order and served with the account.

**`reset: true`** (every device and the backup lost) accepts any new AK. The
list may name only pending devices. Every other device must be in `revoked`,
and is revoked. Earlier rotations are dropped. The version still has to go up.

**Revoking** a device, by a signed list or `DELETE /e2ee/devices/{id}`:

- deletes its signed and one-time prekeys and its waiting device messages;
- deletes its message key rows that were never delivered (S3);
- leaves it out of `?devices=all`;
- refuses its key uploads. Its id is never given to another device.

When the revoked device is device 1, the legacy endpoints stop for the account:
`GET /e2ee/keys/{username}`, `/e2ee/keys/me` and `/e2ee/keys/identity/{id}`
answer 404, and `POST /e2ee/keys`, `/e2ee/keys/one-time` and the legacy claim are
refused.

**A new legacy identity** (`POST /e2ee/keys` with a different identity, from an
old client that lost its store) on an account with a list puts device 1 back to
`pending`: v1 peers still reach it through the old bundle, and v2 peers do again
once a list names its new keys.

**Device messages** are for linking (design section 5.2): blobs of at most 64
KiB, at most 32 waiting per device, deleted when fetched or after 24 hours. The
target and `from_device_id` must be live devices of the caller. Device ids are
per account, so another account's id is 404.

New error codes: `E2EEAccountNotFound` (404), `E2EEDeviceListInvalid` (400),
`E2EEDeviceListStale` (409), `E2EEDeviceMessageLimitExceeded` (409).

Migration `c1a0eb` adds `user_account_key` (one row per user: AK, ABK, the list
string, its signature and version, rotations as JSON) and
`e2ee_device_message`.

## Server API — per-device messages (multi-device, phase S3)

From S3 a message key row is for one device: `recipient_device_id` (null on
rows from before, meaning device 1). A `dr-v2` message also has rows for the
sender's own other devices (`recipient_id` is the sender). `dr-v1` and
`grp-dr-v1` messages work as before, and old clients, which name no device,
see device 1's view of everything.

**Naming the device.** Every `/e2ee/dm/*` call takes `device_id` (query) or the
`X-E2EE-Device` header: the caller's device making the call. It must be one of
the caller's devices and not revoked (404 `E2EEDeviceNotFound`), and its
`last_seen_at` is updated. Both given with different values is 400. It isn't a
credential: a device can open only what is wrapped for its keys. Without it,
the call acts as device 1.

**Sending `dr-v2`** (`POST /e2ee/dm/conversations/{id}/messages` with
`"algorithm": "dr-v2"`): the call names its device, which must be `active` and
speak `dr-v2` (400 otherwise). Each key names a device and its format:

```json
{"recipient": 7, "device_id": 2, "algorithm": "dr-v2",
 "wrapped_key": "<b64>", "header": "<b64>"}
{"recipient": 8, "device_id": 1, "algorithm": "dr-v1",
 "wrapped_key": "<b64>", "header": "<b64>", "envelope": "<b64 X3DH envelope>"}
```

- **Required**: a key for every `active` `dr-v2` device of every other active
  participant, and for every other `active` `dr-v2` device of the sender.
  Pending, inactive and revoked devices aren't required, and keys for them are
  extra.
- A participant with **no `dr-v2` device** needs a `dr-v1` key for device 1,
  or must be named in `"unreachable": [user ids]` (the client sets it only
  after telling the user). A `dr-v1` key for a participant's device 1 that
  speaks `dr-v1` is also allowed beside that participant's `dr-v2` keys. Only
  device 1 writes `dr-v1` keys: from any other device they are extra.
- Keys that don't meet this get **409 `E2EEDeviceMismatch`**, and nothing is
  stored, the conversation's cutover included:

  ```json
  {"detail": "... (E2EEDeviceMismatch)",
   "missing": [{"user_id": 8, "device_id": 3, "algorithm": "dr-v2"}],
   "extra": [{"user_id": 8, "device_id": 2}]}
  ```

  The client fetches bundles for `missing`
  (`GET /e2ee/keys/{user}?devices=all&device_ids=3`), drops its sessions with
  `extra`, and sends again.
- **`dr-v1` and `grp-dr-v1`** sends keep the old rule (one key per other
  participant, stored for device 1). Only device 1 sends them: a call naming
  another device is 400. `sender_device_id` is null when the call names none.
- The sender's own devices' keys are released even on paid messages.

**Listing** (`GET /e2ee/dm/conversations/{id}/messages`) and
`GET /e2ee/dm/messages/{id}/key` return the row for the named device (device 1
without one). Each message adds:

| Field | Meaning |
| --- | --- |
| `sender_device_id` | The sending device (null: an old client, device 1) |
| `key_algorithm`, `key_envelope` | The row's own format and envelope, or null without a row |
| `for_other_device` | The message has keys for the caller's other devices but none for this one (never for the device that sent it) |
| `receipts` | On the sender's messages: `{user_id, device_id, delivered_at, read_at}` per recipient device |

The sending device has no row: it keeps its own plaintext, as before. The
sender's other devices see their own copy. **Without `device_id`** the row is
presented in its own algorithm: an old client's `dr-v1` key inside a `dr-v2`
message reads as a plain `dr-v1` message, with that key's envelope as the
message's. A v2 message with no key for device 1 comes back with `ciphertext`
null, which today's clients show as unreadable. Once device 1 is revoked, the
view without `device_id` serves no rows.

**Paid messages**: `POST /e2ee/dm/messages/{id}/unlock` charges once and
releases every row of the payer, all devices. It returns the named device's
key.

**Receipts** are per row, so per device. A row is marked delivered when its
device receives its key (listing or the key endpoint).
`POST /e2ee/dm/conversations/{id}/read` (optional body `{"up_to_id": <message
id>}`) sets `read_at` on the calling device's released rows. The
conversation's unread count stays per user
(`POST /social/dm/conversations/{id}/read`).

**Re-wrapping** (`POST /e2ee/dm/messages/keys`) gives the caller's other devices
the content key of messages it can already read: history for a new device, and
`dr-v1` messages that reached device 1 only (design sections 6 and 8.2).

```json
{"keys": [{"message_id": 41, "device_id": 3,
           "wrapped_key": "<b64 crypto_box>", "header": "<b64>"}]}
```

- Rows are always the caller's own, `algorithm` `rewrap-v2`, released.
- The target must be an `active` `dr-v2` device of the caller (404 for an
  unknown or revoked one, 400 for a pending or inactive one).
- The caller must be a participant (403) who can read the message: its sender,
  or holding a released key for it. A locked paid message is 402
  `E2EEKeyNotReleased`; a message with no key for the account is 400
  `E2EERecipientKeyMissing`.
- Disappearing messages are never re-wrapped (400).
- At most 1000 keys per call. One bad entry refuses the call, and nothing is
  stored. A device that already has a key for the message keeps it, and the
  entry comes back in `skipped`. The rest are in `added`.

**The backup** takes `version` 1 (identity and SPK) or 2 (account key and box
key, design section 7). Other versions are 400. The server never opens it.

Migration `c1a0ec` adds `encrypted_message.sender_device_id`, and
`recipient_device_id`, `algorithm` and `envelope` to `encrypted_message_key`,
whose unique key becomes `(encrypted_message_id, recipient_id,
recipient_device_id)`. Existing rows keep null in all of them.

## Server API — encrypted DM store & transport (Phase E2)

The server holds only opaque ciphertext plus, per recipient, the content key
wrapped to that recipient's ratchet session and an opaque ratchet header. All
endpoints require the caller's JWT.

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/e2ee/dm/conversations/{id}/encrypt` | Cut a conversation over to encrypted mode (hides legacy plaintext) |
| `POST` | `/e2ee/dm/conversations/{id}/messages` | Send an encrypted DM (ciphertext + per-recipient wrapped keys) |
| `GET` | `/e2ee/dm/conversations/{id}/messages` | List encrypted DMs (caller's wrapped key when released) |
| `GET` | `/e2ee/dm/messages/{id}/key` | The caller's wrapped key + ratchet header (402 if paid & unpaid) |
| `POST` | `/e2ee/dm/messages/{id}/unlock` | Pay to unlock a paid DM, releasing the caller's wrapped key |

Sending validates that `recipient_keys` covers **exactly** the other active
participants. A conversation auto-encrypts on first encrypted send. Paid DMs
store each recipient's wrapped key with `released=False`; the ciphertext is
useless without it, so the server still never reads content until purchase. The
`is_encrypted` flag is exposed on the conversation list/detail responses so the
SPA can render the lock state.

Tables (`migration e1f2a3`): `conversation.is_encrypted`, `encrypted_message`,
`encrypted_message_key`.

## Bridged conversations

A sublevels hub carries TX.WTF conversations to its Direct Connect (NMDC)
users, who read them in plaintext. It posts and reads with an NMDC user's own
TX.WTF session, and signs in its NMDC guests as hub guests
(`POST /guest/login/hub`). Encrypting such a conversation would cut its NMDC
side off, so TX.WTF refuses it (`txwtf/core/dm_bridge.py`).

**What counts as bridged:**
- a participant marked it, with `POST /social/dm/conversations/{id}/bridged`
  (`conversation.bridged_at`, migration `dm3c4a`). Any active participant may
  mark it: they already hold the plaintext and may decline encryption, so
  marking their own conversation reveals nothing and takes away nothing they
  couldn't. A non-participant gets a 403, as on the other conversation routes.
  The mark is set once and never cleared, so it can only keep a conversation
  unencrypted. Or
- an active participant is a hub guest. That needs no mark, so 1:1
  conversations and groups with one are covered from the start.

**What happens:**
- Encrypting a bridged conversation is refused with a 409:
  `E2EEConversationBridged`, "This conversation reaches a Direct Connect hub,
  whose users can't read end-to-end encrypted messages, so it can't be
  encrypted". That covers both the encrypt route and the first encrypted
  send, since both cut over in `mark_conversation_encrypted`.
- A conversation encrypted before it was bridged stays encrypted. The hub
  keeps its own guard for those: it doesn't post into them, and it only
  announces their messages.
- A mark that lands between `mark_conversation_encrypted`'s check and its
  commit leaves a conversation both encrypted and bridged. The hub's guard
  for encrypted conversations covers that case as it covers the others.
- `bridged` is on every conversation response (the list, start, group,
  settings and rename responses), so a client can leave out its lock button
  and say why.

## Encrypted conversations take no plaintext

Once a conversation is encrypted, its members' clients read only the
encrypted channel. A plaintext post into it would sit readable on the server
and go unseen, so TX.WTF refuses one, and keeps guests, who can't encrypt,
out of encrypted conversations.

- **Plaintext is refused.** `POST /social/dm/conversations/{id}/messages`
  into an encrypted conversation gets a 409, `E2EEConversationEncrypted`:
  "This conversation is end-to-end encrypted: send the message encrypted", or
  for a guest "Guests can't send in an end-to-end encrypted conversation".
  Nothing is stored. The check is in `send_direct_message`, the path users
  post through.
- **Group system messages stay as they are.** The server writes them (add,
  remove, role, transfer, leave, rename, the idle-guest sweep), about
  membership changes it made itself, so they reveal nothing it doesn't
  already hold. They go into encrypted groups in plaintext, as before.
- **A conversation with a guest can't be encrypted.** Guests have no `/e2ee`
  routes, so one would be shut out. Encrypting a conversation with an active
  guest (one who hasn't left) is refused with a 409,
  `E2EEConversationHasGuest`: "Guests can't use end-to-end encryption, so a
  conversation with one can't be encrypted". As with bridging, that covers
  the encrypt route and the first encrypted send. A hub guest is a guest too,
  but its conversation answers `E2EEConversationBridged` (above), the more
  specific reason. A conversation encrypted before this rule stays
  encrypted, guests and all; they then get the plaintext refusal above.
- **A guest can't join an encrypted group.** Adding one
  (`POST /social/dm/conversations/{id}/participants`) is refused with the
  same code: "Guests can't use end-to-end encryption, so a guest can't join
  an encrypted group".
- **`can_encrypt`** is on every conversation response (the list, start,
  group, settings and rename responses). It's false once the conversation is
  encrypted, when it's bridged, or with an active guest, so a client shows or
  hides its lock button by it without working out the reasons, and keeps its
  own words for `bridged`.
- **Participants are told at cutover.** When a conversation is encrypted,
  each active participant gets `social.dm_conversation_encrypted` on their
  own `events.user.<id>` (`target_user_ids` them alone), carrying
  `{"conversation_id": …, "is_encrypted": true}` and nothing else. An open
  client then seals its next message instead of sending plaintext. Nobody
  else gets it. It goes on each user's channel because the conversation's
  `social.dm.<id>` is one no client may subscribe to (Known limitations).
  Encrypting again sends nothing.

## Server API — cross-domain federation (Phase E4)

Cross-domain federation of encrypted DMs. Servers forward opaque ciphertext
only; the same RFC-9421-lite detached signatures that protect every other
federation activity protect both the S2S request and the `EncryptedDM`
envelope.

**Peer-authenticated (server-to-server), no JWT:**

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/federation/e2ee/prekeys/{username}` | Serve a local user's X3DH bundle to a peer (consumes one OPK) |
| `POST` | `/federation/e2ee/dm` | Accept an inbound `EncryptedDM` envelope; verify signature, store, notify (idempotent per Object-ID) |

**Caller JWT (client-facing):**

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/e2ee/keys/remote/{user@domain}` | Fetch a remote user's prekey bundle (domain signs + relays the S2S call) |
| `POST` | `/e2ee/dm/federated` | Send an encrypted DM to `user@domain` (records an outbound row, relays ciphertext) |
| `GET` | `/e2ee/dm/federated` | List inbound/outbound federated encrypted DMs (filter by `direction`) |

The relay is refused before any ciphertext moves if federation is disabled, if
the target is local when a remote address is required (or vice-versa), if the
remote bundle is unavailable, or if the peer is unknown / blocked / suspended.

Tables (`migration f2a3b4`): `federated_encrypted_message` (one row per relayed
DM per direction, unique `object_id` for idempotent inbound delivery).

See [docs/FEDERATION.md](FEDERATION.md) for the surrounding
federation transport.

## Server API — media in transit (Phase E5)

Attachments in encrypted conversations are encrypted client-side before upload;
the server stores and serves only the opaque ciphertext and never processes it.

The client wraps the raw attachment bytes with a fresh random file key + nonce
(**XChaCha20-Poly1305**, `encryptAttachment` in `e2ee.js`) and uploads the
ciphertext through the ordinary file API flagged `is_encrypted=true`, with the
**non-secret** `encryption_algorithm` (`xchacha20poly1305`) and
`encryption_nonce` recorded as metadata. The secret **file key is never sent to
the server** — it is delivered client-to-client inside the ratchet-encrypted DM
body, alongside the attachment's returned URL.

When `is_encrypted` is set, the upload path treats the body as an opaque blob:
no downsampling / transcoding / preview generation, no MIME allow-list check
(the upload is accepted as `application/octet-stream`), and the bytes are stored
and served **byte-for-byte**. `GET /social/files/{id}` and the listing surface
the `is_encrypted` flag plus the `encryption_algorithm` / `encryption_nonce`
metadata. API client helpers `uploadEncryptedFile` / `fetchEncryptedFileBytes`
live in `api.js`.

Full encryption of the user's media **store at rest** remains explicitly
deferred; E5 guarantees ciphertext **in transit** (and, as a side effect, at
rest for these specific blobs, since the server only ever receives ciphertext
for them).

Tables (`migration a3b4c5`): `userfile.is_encrypted`,
`userfile.encryption_algorithm`, `userfile.encryption_nonce` (the file **key**
is never stored).

## Python client (Phase E6)

The Python `txwtf.client` (`TxwtfClient`) exposes the full `/e2ee/*` surface
through a `client.e2ee` sub-client: key-directory publish/rotate/replenish,
`get_my_keys` / `get_prekey_bundle`, passphrase-wrapped backup
put/get/delete, local encrypted DMs (`encrypt_conversation` / `send_message` /
`list_messages` / `get_message_key` / `unlock_message`), and cross-domain
federated DMs. The DM calls take `device_id` (S3), `send_message` takes
`unreachable`, and `mark_messages_read` / `add_message_keys` cover receipts and
`rewrap-v2` keys. Encrypted media is driven via
`client.social.upload_encrypted_file` / `fetch_encrypted_file_bytes`. These are
raw transport wrappers only — they carry public keys and opaque ciphertext,
never deriving a private key. Porting the full X3DH / Double Ratchet / Argon2id
crypto into the Python client is future work; E6's goal was API parity.

## Group encrypted conversations

Group DMs support the same opt-in lock as 1:1 conversations. Because the server
stores a single opaque body per message plus one wrapped key **per recipient**
(there is no group-wide session), the browser client encrypts each group
message with a fresh random content key and then **fans that key out** to every
other participant over an individual pairwise Double Ratchet session (X3DH
bootstrap on first contact). This preserves full forward secrecy per member and
requires no re-key when membership changes — a new member simply establishes
their own pairwise session on the next message. Group messages carry the
`algorithm` marker `grp-dr-v1`; each recipient's message header embeds their
per-pair ratchet header (and, until the peer replies, the initiating X3DH
envelope) so they can bootstrap independently. Encrypted media attached to a
group message is granted to every current participant. See
`encryptAndSendGroup` / `decryptIncomingGroup` in
`txwtf/static/js/messaging-e2ee.js`.

## Known limitations

- **Per-recipient fan-out cost.** Group encryption wraps the content key once
  per member, so very large groups incur linear send-side work (acceptable for
  the small/medium groups the product targets).
- **Per-device identity.** There is no automatic multi-device restore in the
  browser UI yet; recovery relies on the Argon2id passphrase-wrapped backup.
  One identity per account means one device can read new messages: a second
  identity wipes the first's prekeys, and two copies restored from one backup
  fork the ratchet. The server registers several devices per account and keeps
  their signed list (phases S1-S2 above), and stores a key per device (S3),
  but today's browser client still seals for device 1 only until phase W1 of
  [roadmap/MULTI_DEVICE_E2EE.md](roadmap/MULTI_DEVICE_E2EE.md).
- **Metadata is not hidden.** The server sees who talks to whom and when.
- **Cutover is one-way.** Encrypting a conversation hides its prior plaintext
  history and cannot be undone.
- **Bridged conversations can't be encrypted** (above). Their NMDC side reads
  them in plaintext through a sublevels hub. Nor can conversations with a
  guest (above).
- **Group system messages aren't shown in encrypted groups.** They stay
  plaintext (above), and encryption-aware clients read only the encrypted
  channel, so they don't show them there. It's a display gap, not a leak.
- **The live DM events reach no client.** The events on `social.dm.<id>`
  (messages sent and read, reactions, group changes, the content-free
  encrypted-send ping) go to a channel the socket doesn't offer, so clients'
  live DM updates come from the DM notification on `notifications.user.<id>`.
  Opening `social.dm.<id>` needs a per-conversation check of who may
  subscribe. `social.dm_conversation_encrypted` goes to each participant's
  own channel instead.

## Testing

- `tests/test_e2ee_keys.py` — Phase E1 key directory: publish/rotate, bundle
  fetch with OPK consumption, empty-pool bundles, the identity lookup by id
  (no prekeys, nothing consumed, 404s, auth), top-up idempotency,
  malformed-key rejection, identity-rotation prekey wipe, auth enforcement,
  backup put/get/delete lifecycle.
- `tests/test_e2ee_devices.py` — multi-device phase S1: migration `c1a0ea` on
  SQLite (every identity becomes device 1 with its prekeys, per-device unique
  keys, rerun and downgrade), registration and listing, per-device SPK/OPK
  rotation leaving other devices alone (the legacy identity-rotation wipe
  included), the device-1 claim (first wins, second 409), the device cap, and
  auth.
- `tests/test_e2ee_account.py` — multi-device phase S2: migration `c1a0eb`;
  the first AK and ABK must be device 1's unless `reset`; bad signature, wrong
  AK, wrong account, mismatched keys and stale versions refused; signed and
  unsigned revocation (prekeys gone, `revoked` cumulative, device 1 ending the
  legacy endpoints); AK rotation with both signatures; reset; a legacy identity
  rotation putting device 1 back to pending; `?devices=all` with one OPK per
  device and `device_ids`; device messages (fetch once, size and count caps,
  expiry); auth.
- `tests/test_e2ee_dm_devices.py` — multi-device phase S3: migration `c1a0ec`
  on SQLite (rows kept as device 1's, the per-device unique key, rerun and
  downgrade); `dr-v2` coverage (missing and extra give 409 with the lists and
  store nothing; revoked, pending and inactive devices not required; the
  sending device named, active and `dr-v2`; `dr-v1` keys only from device 1;
  `unreachable`); listing by device, the sender's other devices,
  `for_other_device` and the view without `device_id`; per-device receipts;
  paid unlock across devices; `rewrap-v2` limits; revocation deleting
  undelivered rows; backup version 2.
- `tests/test_e2ee_dm.py` — Phase E2 send + list, `recipient_keys` coverage,
  non-participant rejection, paid-content gating, legacy plaintext hiding at
  cutover, `is_encrypted` exposure on the conversation list, and group
  fan-out (per-recipient wrapped keys + full-coverage enforcement).
- `frontend/__tests__/e2ee-client.test.js` — Phase E3 client crypto with the
  real libsodium sumo build: X3DH agreement + tamper rejection, Double Ratchet
  round-trips, out-of-order delivery, Argon2id backup wrap/unwrap.
- `frontend/__tests__/messaging-e2ee.test.js` — the opt-in controller:
  enable/send/decrypt round-trip, multi-message ratchet, structured payloads,
  server-never-sees-plaintext, tamper rejection, own-message cache, and group
  fan-out (single-body/per-member key, non-member exclusion, multi-sender
  interleave, attachment payloads).
- `frontend/__tests__/e2ee-ratchet-transactional.test.js` — a forged ratchet
  key, a far-ahead counter and a corrupted key wrap each leave the ratchet
  state unchanged; a skipped key survives a failed try and is spent on success.
- `frontend/__tests__/messaging-e2ee-store.test.js` — the key store and the
  lock: two users on one store get separate identities; an unscoped identity is
  adopted only by its owner; two controllers on one store sending 1:1 and group
  messages at once never fork; a forged first message or header leaves the
  session and the one-time prekeys usable; a 1:1 or group session started by
  someone posing as the sender, or by a sender with no published keys, is
  refused, and the check spends none of the sender's prekeys.
- `tests/test_e2ee_federation.py` — Phase E4 two-domain harness: prekey
  discovery, encrypted-DM relay, idempotent re-delivery, address validation.
- `frontend/__tests__/e2ee-media.test.js` + `tests/test_e2ee_media.py` — Phase
  E5 attachment crypto and server passthrough.
- `tests/test_e2ee_client.py` — Phase E6 Python client wrappers.
