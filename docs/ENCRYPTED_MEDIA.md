# Encrypted Media Store (as-built)

TX.WTF's encrypted media store lets a user upload media (images, video, audio,
arbitrary files) so that **neither the host nor any federated peer that caches
the blob can read the contents**, and lets the owner **authorize specific other
users — local or remote — to decrypt** individual files. It extends the
opt-in encrypted-DM attachment path (see
[ENCRYPTED_MESSAGING.md](ENCRYPTED_MESSAGING.md)) from a one-off per-message
wrap into a durable, multi-recipient, revocable store.

This document describes **what exists and how to use it**. The original phased
design plan lives in
[docs/roadmap/ENCRYPTED_MEDIA_STORE.md](roadmap/ENCRYPTED_MEDIA_STORE.md) (now
tracking only the remaining M5 hardening work).

> The server is **zero-knowledge**: it stores only opaque ciphertext plus
> per-recipient *sealed* content-encryption keys (CEKs) and non-secret
> metadata. Plaintext and unsealed CEKs never leave the client.

## Contents

- [Concepts](#concepts)
- [Envelope-encryption model](#envelope-encryption-model)
- [Data model](#data-model)
- [Client crypto flow](#client-crypto-flow)
- [HTTP API](#http-api)
- [Python client](#python-client)
- [Browser SPA](#browser-spa)
- [Federation](#federation)
- [Permissions & limits](#permissions--limits)
- [Security model](#security-model)
- [Testing & verification](#testing--verification)
- [Remaining work (M5)](#remaining-work-m5)

## Concepts

- **Content-encryption key (CEK).** A per-object random 256-bit key. The blob is
  encrypted client-side under its CEK with an AEAD (XChaCha20-Poly1305). The CEK
  is never sent to the server in the clear.
- **Grant.** A CEK *sealed* to one authorized viewer's public identity key. A
  grant is an opaque blob the server stores but cannot open. Authorizing a
  viewer means creating a grant; revoking means deleting it and rotating the
  CEK.
- **CEK version.** Every object carries a `cek_version`, bumped on every
  rotation. Grants are scoped to a version, so a revoked viewer's old grant
  never authorizes the new ciphertext.
- **Actor.** A grantee is identified as a local `user:<id>` or a federated
  `@user@domain`.

## Envelope-encryption model

1. **Per-file content key.** Each object is encrypted client-side under its own
   random CEK. The server stores only the opaque ciphertext plus non-secret
   metadata (algorithm, nonce, ciphertext size, ciphertext SHA-256).
2. **Per-recipient key wrapping.** The CEK is sealed once per authorized viewer
   to that viewer's **public** X25519 identity key (reusing the X3DH identity
   keys already published for E2EE DMs — see
   [ENCRYPTED_MESSAGING.md](ENCRYPTED_MESSAGING.md)). Each wrap is opaque to the
   server.
3. **Authorization = distributing a wrap.** Granting access creates a
   `MediaKeyGrant` (a sealed CEK for that viewer). Revoking deletes the grant
   **and rotates the CEK** (re-encrypt the blob under a new CEK, re-wrap for the
   remaining viewers) so a revoked viewer who cached the old blob cannot read
   future versions.

## Data model

- **`UserFile`** carries the lightweight `is_encrypted` / `encryption_algorithm`
  / `encryption_nonce` columns (migration `a3b4c5`) plus a `cek_version` for the
  media store.
- **`MediaKeyGrant`** (migration `d5e6f7`) — one sealed CEK per
  `(media_object_id, cek_version, grantee)`:
  - `grantee` — local `user:<id>` or federated `@user@domain`.
  - `grantee_identity_key_id` — which recipient public key the CEK was sealed to
    (so recipient-side key rotation is detectable).
  - `wrapped_cek` — the opaque sealed blob; `wrap_algorithm` (e.g.
    `crypto_box_seal`).
  - `grantee_domain` — set for federated grantees.
- **`FederatedMediaGrant`** (migration `f7a8b9`) — the symmetric inbound/outbound
  record of a grant relayed across domains (see [Federation](#federation)).

Core logic: [txwtf/core/media_store.py](../txwtf/core/media_store.py) and
[txwtf/core/media_federation.py](../txwtf/core/media_federation.py).

## Client crypto flow

**Upload (owner):**
1. `cek = random(32)`, `nonce = random(24)`.
2. `ciphertext = XChaCha20Poly1305_encrypt(plaintext, nonce, cek)`.
3. Upload the ciphertext with `encryption_algorithm`, `encryption_nonce`, and
   the ciphertext SHA-256, plus the owner's own `self_wrapped_cek` (the CEK
   sealed to the owner's identity key).
4. Discard the CEK from memory.

**Grant a new viewer:** the owner fetches the grantee's published identity key
(local, or a remote bundle via federation), seals the **current** CEK to it, and
posts a new grant. No re-encryption of the blob is needed.

**Revoke a viewer:** delete the viewer's grant, then **rotate** — generate a new
CEK, re-encrypt the blob (bumping `cek_version`), and re-wrap for every remaining
grantee (including the owner's self-grant).

**Download (authorized viewer):** fetch the caller's sealed CEK for the current
version, `unseal` it with the caller's identity private key, verify the
ciphertext SHA-256, then `XChaCha20Poly1305_decrypt`.

## HTTP API

Mounted from [txwtf/api/media_store.py](../txwtf/api/media_store.py). All
endpoints enforce **coarse** authorization (is the caller the owner or a current
grantee?) and never touch plaintext or unsealed CEKs.

| Method | Path | Description |
|--------|------|-------------|
| `POST` | `/media/encrypted` | Upload ciphertext + owner self-grant; returns object metadata. |
| `GET` | `/media/encrypted/{id}/meta` | Non-secret metadata (owner or any grantee). |
| `GET` | `/media/encrypted/{id}/grant` | The caller's own sealed CEK for the current version. |
| `GET` | `/media/encrypted/{id}` | Download the ciphertext (owner or current-version grantee). Streamed; `HEAD` and a single `Range` (206) work, with no ETag. |
| `POST` | `/media/encrypted/{id}/grants` | Add sealed CEK(s) for one or more grantees. |
| `GET` | `/media/encrypted/{id}/grants` | List grants at the current version (owner). |
| `DELETE` | `/media/encrypted/{id}/grants/{grantee}` | Revoke a grantee (owner); follow with a rotate. |
| `POST` | `/media/encrypted/{id}/rotate` | Register a new `cek_version`: re-upload ciphertext + re-issue all grants. |
| `DELETE` | `/media/encrypted/{id}` | Delete the object and all its grants (owner). |

**Federated inbound** (grants a remote owner shared with the caller):

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/media/encrypted/federated` | List objects a remote owner has shared with me. |
| `GET` | `/media/encrypted/federated/{grant_id}` | An inbound grant's metadata + sealed CEK. |
| `GET` | `/media/encrypted/federated/{grant_id}/blob` | Pull the ciphertext from the origin domain. Streamed through; `HEAD`, and `Range`/`If-Range` forwarded to the origin, whose 206 or 416 comes back. |

## Python client

The `MediaStoreAPI` sub-client is reachable as `client.media_store` on
[TxwtfClient](../txwtf/client/txwtf_client.py). It transports only opaque
values — the caller performs the envelope crypto.

```python
# Owner: upload already-encrypted ciphertext with a self-grant.
obj = await client.media_store.upload(
    ciphertext=ct,
    original_name="secret.png",
    checksum_sha256=sha256_hex,
    encryption_algorithm="xchacha20poly1305",
    encryption_nonce=nonce_b64,
    self_wrapped_cek=owner_sealed_cek,
    grantee_identity_key_id="owner-key-1",
)

# Grant a local viewer + a federated viewer.
await client.media_store.add_grants(obj["id"], grants=[
    {"grantee": "user:8", "wrapped_cek": sealed_for_bob,
     "grantee_identity_key_id": "bob-key-1"},
    {"grantee": "carol@peer.example", "wrapped_cek": sealed_for_carol,
     "grantee_identity_key_id": "carol-key-1",
     "grantee_domain": "peer.example"},
])

# Viewer: recover the CEK and download.
grant = await client.media_store.get_my_grant(obj["id"])
ct = await client.media_store.download(obj["id"])

# Revoke + rotate.
await client.media_store.revoke_grant(obj["id"], "user:8")
await client.media_store.rotate(
    obj["id"], ciphertext=new_ct, checksum_sha256=new_sha,
    encryption_algorithm="xchacha20poly1305", encryption_nonce=new_nonce,
    grants=remaining_grants,  # MUST include the owner self-grant
)
```

Inbound federated grants: `list_federated_grants()`,
`get_federated_grant(grant_id)`, `download_federated_blob(grant_id)`.

## Browser SPA

The SPA controller `window.TxwtfMediaStore`
([txwtf/static/js/media-store.js](../txwtf/static/js/media-store.js)) drives the
"Send Encrypted Media" composer: it encrypts the file, seals the CEK to each
selected recipient via `sealCek` / `unsealCek`
([txwtf/static/js/e2ee.js](../txwtf/static/js/e2ee.js)), and calls the API above.
It enforces the size cap up front (the server remains authoritative and returns
`413`).

## Federation

A local owner can grant access to a remote `@user@domain`:

- The sealed CEK grant is relayed to the grantee's home domain over the signed
  server-to-server (S2S) transport (`POST /federation/media/grant`), recorded
  symmetrically as a `FederatedMediaGrant`, and surfaced to the recipient as a
  `FEDERATED_MEDIA_GRANT` notification. The recipient's domain stores only the
  opaque wrap — never the CEK, plaintext, or (initially) the ciphertext blob.
- The recipient **lazily pulls** the ciphertext from the origin with an
  authenticated `GET /federation/media/blob/{object_id}` (identifying the
  grantee + CEK version). The origin authorizes strictly against the real
  `MediaKeyGrant` for the requesting peer domain and version, then streams the
  ciphertext byte-for-byte.
- **Streaming and ranges.** Neither hop holds the whole ciphertext. The
  origin's endpoint answers `HEAD` (signed as `HEAD`) and one byte range like
  `/media/encrypted/{id}`: `206` with `Content-Range`, `416` for a range past
  the end, other `Range` headers ignored, no ETag (so `If-Range` never holds).
  The recipient's `/media/encrypted/federated/{grant_id}/blob` forwards the
  client's `Range` and `If-Range` on its signed request (with
  `Accept-Encoding: identity`) and passes the origin's status,
  `Content-Length`, `Content-Range`, `Accept-Ranges` (and an `ETag`, if it
  sent one) back with the grant's `X-Cek-Version`, `X-Encryption-*` and
  `Content-Disposition` headers. Every authorization check runs before a range
  is looked at, on both hops; an origin refusal is still a `404` to the
  recipient.
- **Multi-hop:** a transit/relay domain only ever moves opaque ciphertext and
  opaque wraps — it never needs the CEK — consistent with the multi-hop DM and
  value transit design in [FEDERATION.md](FEDERATION.md).

Cross-domain code: [txwtf/core/media_federation.py](../txwtf/core/media_federation.py)
and the S2S routes in [txwtf/api/federation.py](../txwtf/api/federation.py).

## Permissions & limits

- **`MediaStoreUploadAsUser`** — upload / rotate encrypted media as the current
  user.
- **`MediaStoreReadAsUser`** — fetch ciphertext and the caller's own wrapped key
  for objects granted to the current user.
- **Size cap** — `media_store/max_encrypted_bytes` (default **25 MiB**). The
  client checks it up front; the server is authoritative and returns `413` for
  oversized uploads.

## Security model

- **Honest-but-curious host / peer.** Serves ciphertext and wraps; learns no
  plaintext or CEK.
- **Stolen database + object store.** Yields only ciphertext and wraps; no CEK
  is recoverable without a recipient's private key.
- **Revoked viewer.** Cannot read *future* versions (CEK rotation gives forward
  secrecy). A viewer who already decrypted a specific version inherently retains
  that plaintext — the same limitation as any share.
- **Not in scope:** hiding file existence, exact size (padding is a future M5
  option), transfer timing, or the social graph of who shared with whom.

## Testing & verification

- Backend units: [tests/test_media_store.py](../tests/test_media_store.py) —
  encrypt→wrap→unwrap→decrypt round trip, wrong-key / tampered-blob rejection,
  rotation invalidates old grants, and assertions that no plaintext or CEK is
  ever persisted.
- Federation: [tests/test_media_federation.py](../tests/test_media_federation.py)
  — grant relay, lazy ciphertext pull, origin-side grantee/domain/version
  authorization, CEK-version conflict after rotation, and transport / malformed
  response handling on the pull path.
- Frontend: `frontend/__tests__/e2ee-media.test.js` (seal/unseal round trip) and
  `frontend/__tests__/media-store-ui.test.js` (composer UI).

## Remaining work (M5)

M1–M4 (storage + owner-only, multi-recipient grants, revocation + rotation, and
federation) are shipped and tested. The remaining **M5 hardening** items are
tracked in
[docs/roadmap/ENCRYPTED_MEDIA_STORE.md](roadmap/ENCRYPTED_MEDIA_STORE.md):
size-bucket padding, a grant audit log, and backing up CEKs into the existing
passphrase-wrapped private bundle so a user re-gains access to their own store
after device loss.
