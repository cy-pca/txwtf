# Roadmap: Encrypted Media Store — M5 hardening

> **M1–M4 are shipped and tested.** The zero-knowledge encrypted media store
> (per-file CEKs, multi-recipient sealed grants, revocation + CEK rotation, and
> cross-domain federated grants) is implemented. The **as-built design of
> record** now lives at [../ENCRYPTED_MEDIA.md](../ENCRYPTED_MEDIA.md) (linked
> from the main [README](../../README.md)).
>
> This file remains to (a) keep existing in-code `see
> docs/roadmap/ENCRYPTED_MEDIA_STORE.md` references resolving, and (b) track the
> only remaining phase — **M5 hardening**. The full historical design plan is
> preserved in git history.

## Shipped (M1–M4)

- **M1 — storage + owner-only.** Ciphertext upload, owner self-grant,
  download+decrypt round trip. `txwtf/core/media_store.py`,
  `txwtf/api/media_store.py`, `tests/test_media_store.py`.
- **M2 — multi-recipient grants.** `MediaKeyGrant`, grant/list/download-my-grant
  endpoints, `sealCek`/`unsealCek` and the SPA composer
  (`txwtf/static/js/media-store.js` → `window.TxwtfMediaStore`).
- **M3 — revocation + rotation.** CEK rotation, version-scoped grants,
  GC of old versions.
- **M4 — federation.** Wrapped grants + ciphertext over the signed S2S
  transport; remote decrypt. `txwtf/core/media_federation.py`,
  `txwtf/api/federation.py`, `tests/test_media_federation.py`.

See [../ENCRYPTED_MEDIA.md](../ENCRYPTED_MEDIA.md) for the full as-built
description of the above.

## Remaining: M5 — hardening

- **Size-bucket padding (option).** Pad ciphertext to fixed size buckets so the
  stored blob size no longer leaks the plaintext size. Opt-in per upload.
- **Grant audit log.** A durable, append-only record of grant/revoke/rotate
  events per object (who granted what to whom, and when) for owner review and
  incident response.
- **CEK backup into the passphrase-wrapped private bundle.** Back up an owner's
  own self-grant CEKs into the existing passphrase-wrapped private-key bundle so
  a user re-gains access to their own store after device loss (today, losing the
  identity private key loses access to previously-uploaded objects).

### M5 testing strategy

- Padding: assert the stored ciphertext size is quantized to the configured
  bucket and that decrypt still round-trips; assert the padding is stripped
  client-side.
- Audit log: grant/revoke/rotate each append exactly one event with the correct
  actor, grantee, and version; owner-only read authorization.
- CEK backup: after a simulated device loss (fresh identity key), restoring the
  passphrase-wrapped bundle re-derives access to a previously-uploaded object.
