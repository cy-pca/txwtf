# Encrypted attachments for private conversations and shared files

> **Created:** December 6, 2026
> **Status:** Decided (Joe, 2026-12-06).
> - "For txwtf 'attachment' storage we should look at encrypting the storage such that it is
>   decrypted by the client when reading."
> - Then: public attachments are not encrypted ("overkill because they are meant to be publicly
>   available"). Attachments in **encrypted group conversations**, files **granted directly to
>   users**, and **encrypted DMs with media or file attachments** are encrypted.
>
> **Builds on:** the encrypted media store (`docs/ENCRYPTED_MEDIA.md`, M1–M4),
> `docs/roadmap/ENCRYPTED_MEDIA_STORE.md` (M5), and `docs/roadmap/MULTI_DEVICE_E2EE.md`, whose
> decision D4 is that CEKs are sealed to the account box key.
>
> **Related:** sublevels D20 (cy-pca/sublevels `docs/FILES.md`), which uses TX.WTF storage for
> Direct Connect downloads and shares, including end-to-end encrypted folders.

## Scope

| Attachment | Stored as |
|---|---|
| **Public post** (and its media in the feed, link previews, emoji) | Plaintext, as today. It is meant to be public. |
| **DM in an encrypted (locked) conversation**: media and files | **Ciphertext**, decrypted by the client. |
| **Group conversation that is encrypted (locked)**: media and files | **Ciphertext**, decrypted by the client. |
| **A file granted directly to users** (shared with named people) | **Ciphertext**, with a key grant for each user. |
| **A user's own file marked encrypted** (for example sublevels D20's end-to-end encrypted folders and downloads) | **Ciphertext**, readable by the owner only. |
| Plain (unlocked) DMs and other private files | Plaintext behind signed URLs, as today. Users who want them encrypted lock the conversation or mark the file. |

Who can read an encrypted file is decided by who holds its key. A storage operator, a backup or a
leaked bucket reveals nothing about it.

## Where things stand (master 2326110)

- **The encrypted media store** gives per-file CEKs sealed to each grantee's identity X25519 key
  (`MediaKeyGrant`), with rotation and federated grants.
  - The SPA uses it for attachments in **locked** DMs and locked group conversations (the group
    lock is wired in the SPA).
  - It uses single-shot XChaCha20-Poly1305 with a 25 MiB cap, whole-blob downloads and no inline
    preview.
  - It has leaks: the original filename is stored in plaintext, the size isn't padded, the
    client's checksum isn't verified, and it skips the storage quota.
  - It has gaps: grants are per user, not per device; rotation doesn't re-relay federated grants;
    and encrypted DM media isn't linked to its message, so deleting or expiring the message
    leaves the media behind.
  - An older path, "E5 media in transit" (a per-file key inside the ratchet payload), has helpers
    the SPA doesn't call.
- **Direct grants of plaintext files** (`shared_with_group_id`, private files) have no keys.
- **nicotina has no media support.** libcvc's `E2eeStore` verbs seal only text.
- **The storage API** is bytes-in, bytes-out, and the content and encrypted endpoints serve no
  Range requests.
- **An attachment authorization issue is tracked privately.** It is fixed first, separately.

## Design

1. **One encrypted path: the media store, grown up.**
   - Every encrypted attachment (locked DM, locked group, direct grant, encrypted own file) is a
     media-store object with a per-file CEK.
   - The unused E5 path is retired.
   - An encrypted attachment is linked to its message (DM or group) or its grant set, so deletion
     and expiry reach it.
2. **The file format: chunked AEAD.**
   - libsodium `secretstream` (XChaCha20-Poly1305), in 64 KiB chunks, with a header.
   - **Range reads** map to a chunk range. The server serves ciphertext by chunk range, and the
     client decrypts while it streams. In the SPA that is a Service Worker or MediaSource; in
     nicotina it's libcvc.
   - Large files work, so the 25 MiB cap goes away.
   - **Sealed metadata:** the name, MIME type, alt text and dimensions are a small sealed record
     beside the object. The server keeps only the ciphertext size, padded into size buckets (M5),
     so the plaintext filename is no longer stored.
   - The server checks the ciphertext checksum on upload. Encrypted objects count toward the
     storage quota.
3. **The keys.**
   - **Locked DMs and direct grants:** the CEK is sealed to each reader's **account box key**
     (D4), plus the owner's. These are `MediaKeyGrant` rows, per device once multi-device S5 lands.
   - **Locked groups:** a grant for each member, as today. Adding a member grants them the
     conversation's attachments from then on, under the same history rule as messages. Removing a
     member means rotating any attachment that must stay unreadable to them. A per-group sender key
     is a later optimisation for large groups.
   - **The owner's own encrypted files:** sealed to the owner alone.
   - **Services writing for a user** (sublevels' DC proxy): the service generates the CEK, encrypts
     as it writes, and seals the CEK to the user's public key. It can write the file but can never
     read it back.
   - **CEK backup** (M5, in the passphrase bundle) is a prerequisite: losing the identity key must
     not lose your files.
4. **Previews and thumbnails** of encrypted media are made by the client. Each is uploaded as its
   own encrypted object, linked from the sealed metadata. The server makes none for encrypted
   objects, as today.
5. **Federation.** Grants already federate by S2S relay, and remote readers pull ciphertext through
   their server. Two gaps get fixed:
   - re-relay grants on rotation;
   - allow peers to cache ciphertext.
6. **Clients.**
   - **The SPA:** streaming decrypt and inline preview of images, audio and video.
   - **nicotina and libcvc:** media verbs (`e2ee-media-*`: unseal a CEK, decrypt a ranged stream),
     natively and, with libsodium in wasm, in the browser (shared with sublevels D20 X9).

## Generic storage work this needs (also used by sublevels D20)

- A streaming storage backend API: put and get as streams, ranged get.
- Range on `/social/files/{id}/content`, `/media/encrypted/{id}` and the federated blob proxy.
- `UserFile.path`, virtual folders with an indexed prefix list and move (D20 Q3).
- A per-file content-hash table `{algo, value}`, so a client can record a Tiger Tree Hash it
  computed over the plaintext.
- Scoped delegated file access for OIDC clients (`files:read`, `files:write`).

## Phases

0. **The attachment authorization fix (tracked privately),** plus the S3 public-prefix bypass of
   signed URLs. Under way separately.
1. **Storage foundations:**
   - the streaming backend API, Range, `UserFile.path` and the content-hash table;
   - the media store's quota, checksum and filename fixes;
   - linking encrypted DM and group media to their messages for deletion and expiry.
2. **Chunked AEAD and sealed metadata** in the media store. Lift the 25 MiB cap. Client previews.
   CEK backup (M5).
3. **Direct grants and encrypted own files:** share a file with named users encrypted, and mark a
   file or folder encrypted (sublevels D20 uses both). Sealed writes for services.
4. **Clients:** SPA streaming playback; nicotina and libcvc media verbs.
5. **Per-device grants** (with multi-device S5) and re-relay of federated grants on rotation.

## Decided

- Public attachments are not encrypted.
- Locked DMs, locked groups, direct grants and files a user marks encrypted are.
- Locked groups use per-member grants for now; a group sender key comes later if group size calls
  for it.
- Existing plaintext attachments in conversations that are not locked stay as they are. Locking a
  conversation encrypts what is posted after the lock.
