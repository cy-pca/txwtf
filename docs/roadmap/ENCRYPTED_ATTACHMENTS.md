# Attachments stored encrypted, decrypted by the client

> **Created:** December 6, 2026
> **Status:** Proposed, scoping (Joe, 2026-12-06: "for txwtf 'attachment' storage we should look at
> encrypting the storage such that it is decrypted by the client when reading").
> **Builds on:** the encrypted media store (`docs/ENCRYPTED_MEDIA.md`, M1–M4),
> `docs/roadmap/ENCRYPTED_MEDIA_STORE.md` (M5), and `docs/roadmap/MULTI_DEVICE_E2EE.md`, whose
> D4 decision is that CEKs are sealed to the account box key.
> **Related:** sublevels D20 (cy-pca/sublevels `docs/FILES.md`), which uses TX.WTF storage for
> Direct Connect downloads and shares.

## Where things stand (master 2326110)

- **Plaintext files** are stored as-is on the filesystem, S3/SeaweedFS or SFTP. There is no
  encryption at rest. Private files are protected only by HMAC-signed `/uploads` URLs, which only
  cover relative URLs, so an S3 public prefix bypasses them.
- **The encrypted media store** gives per-file CEKs sealed to each grantee's identity X25519 key,
  with rotation and federated grants.
  - It is used only for attachments in **locked** DMs.
  - It uses single-shot XChaCha20-Poly1305 with a 25 MiB cap, whole-blob downloads and no previews.
  - It has leaks: the original filename is stored in plaintext, the size isn't padded, the client's
    checksum isn't verified, and it skips the storage quota.
- **Public post attachments don't federate at all.**
- **The storage API** is bytes-in, bytes-out, and `/files/{id}/content` and the encrypted
  endpoints serve no Range requests.
- **An attachment authorization issue is tracked privately.** It is to be fixed before anything
  here.

## The goal

Every attachment (post, DM, group, user files) is stored as **ciphertext**, and the reading client
decrypts it. A storage operator, a backup or a leaked bucket reveals nothing. Who can read a file
is decided by who holds its key, not by URL signing.

## Design

1. **The file format: chunked AEAD.**
   - libsodium `secretstream` (XChaCha20-Poly1305), in 64 KiB chunks, with a header.
   - **Range reads** map to a chunk range. The server serves ciphertext by chunk range, and the
     client decrypts while it streams. In the SPA that is a Service Worker or MediaSource; in
     nicotina it's libcvc.
   - Files can be large, so the 25 MiB cap goes away.
   - Encrypted metadata (name, MIME, alt text, dimensions) is a separate small sealed record. The
     server keeps only the ciphertext size, padded into size buckets (M5).
2. **The keys.** Each file has a random **CEK**.

   | Kind of file | Who gets the CEK |
   |---|---|
   | Private user file, DM, locked DM | Sealed to each reader's **account box key** (D4), plus the owner: `MediaKeyGrant`, per device after S5. |
   | Group-shared | A per-group key (a sender key, rotated when membership changes), or a grant for each member. |
   | **Public post** | Carried in the signed post payload, so every reader gets it. This protects against storage operators and leaked buckets, not against readers. |
   | Paid post | The released-wrapped-key pattern from paid E2EE DMs. |

   CEK backup is M5, in the passphrase bundle. It's a prerequisite: losing the identity key must
   not lose your files.
3. **Previews and thumbnails** are made by the client and uploaded as their own encrypted objects,
   linked from the file's sealed metadata. Server-side resizing and the over-1 MB filesystem
   thumbnails stop.
4. **Federation.** A post carries ciphertext references `{origin, object_id, digest, size}`, and
   the keys go in the signed payload for public posts or as grants for private ones. Peers fetch
   ciphertext from the origin, with caching allowed because it's ciphertext. Rotation re-relays
   grants, which today it doesn't.
5. **What is given up, and the replacements:**
   - Server-side OG images become client-made link previews, or stay server-made and are labelled
     as public plaintext.
   - Filename search moves to a client-side index.
   - Server-side transcoding goes; encrypted HLS needs client segmenting.
6. **Server-readable at rest, for files the server must read** (Direct Connect share roots, sublevels
   D20 Q2): server-side encryption with a key the server holds (envelope encryption, with the key in
   config/KMS, not beside the blobs). That covers storage leaks, not the server itself. A file
   records which of the two it uses.
7. **Writes by a service on the user's behalf** (sublevels' DC proxy): the service makes a CEK,
   encrypts as it writes, and seals the CEK to the user's public key. It can write but can never
   read back.

## Generic storage work this needs (also used by sublevels D20)

- A streaming storage backend API: put and get as streams, ranged get.
- Range on `/social/files/{id}/content`, `/media/encrypted/{id}` and the federated blob proxy.
- `UserFile.path`, virtual folders with an indexed prefix list and move.
- A per-file content-hash table `{algo, value}`, so a client can record a Tiger Tree Hash it
  computed over the plaintext.
- Scoped delegated file access for OIDC clients (`files:read`, `files:write`).

## Phases

0. **The attachment authorization fix (tracked privately),** plus the S3 public-prefix bypass of
   signed URLs. **Now, separately.**
1. **Storage foundations:** the streaming backend API, Range, `UserFile.path`, the content-hash
   table, and fixing the media store's quota, checksum and filename leaks.
2. **Chunked AEAD and sealed metadata** in the media store. Lift the 25 MiB cap. Client previews.
   CEK backup (M5).
3. **Encrypt every private attachment:** DMs, private files and group files (group key). Plaintext
   uploads of private files end.
4. **Public post attachments with the key in the post,** and federation of attachments by
   ciphertext reference.
5. **Migration:** existing plaintext files are re-encrypted in the background, private ones to
   their owners' keys when they next sign in. Public ones are done server-side, with the key
   published in the post.
6. **Server-readable-at-rest envelope encryption** for files the server must read (share roots),
   and the delegated-write sealing for services.

## Open questions

- Should public attachments be encrypted at all (phase 4), given readers get the key? It protects
  storage, backups and federation caches, at the cost of complexity.
- Group keys or per-member grants?
- How long is the migration window for existing plaintext files, and what happens to files whose
  owners never sign in again?
