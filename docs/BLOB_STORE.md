# Durable Blob Store (as-built)

The file/blob API (`/social/files`) doubles as a **durable, portable,
organizable blob backend** for bot memory and general use. On top of the raw
byte storage it provides a stable id/url per artifact, id-addressed byte
reads, in-place updates, arbitrary blob types for private storage, and a layer
of structured, searchable metadata (owner, purpose, tags, content-type,
created/updated, and an open key/value bag).

This is the **large-blob** path. Small structured key/value state belongs in the
registry (`/registry`, see [REGISTRY.md](REGISTRY.md)); encrypted, per-recipient
media belongs in the [encrypted media store](ENCRYPTED_MEDIA.md). Everything
here is **owner-scoped**: a bot/user only discovers and manages its own blobs.

## Contents

- [Concepts](#concepts)
- [Data model](#data-model)
- [HTTP API](#http-api)
- [Python client](#python-client)
- [Scoping & permissions](#scoping--permissions)
- [Backward compatibility](#backward-compatibility)
- [Future: path/folder hierarchy](#future-pathfolder-hierarchy)

## Concepts

- **Stable id / url.** Every blob has a numeric `id`. Its bytes are always
  reachable at the id-addressed `content_url` (`GET /social/files/{id}/content`)
  regardless of the underlying storage key. Updating the bytes in place keeps
  the id (and, on writable backends, the storage key and public `url`) stable —
  so a stored artifact such as a bot's memory snapshot keeps one durable
  address across revisions.
- **Arbitrary blob types.** The MIME allow-list (`GET /site/storage/config` →
  `allowed_mime_types`) gates only shared/global web-renderable media. A
  user/bot may store **arbitrary** blob types (`application/json`,
  `application/octet-stream`, …) in their **own private storage** by uploading
  with `is_private=true`.
- **Organizable metadata.** Every blob carries: `owner` (`owner_id`), `purpose`
  (a coarse category), `tags` (free-form list), `mime_type` (content-type),
  `created_at` / `updated_at`, and `metadata` (an open JSON key/value bag).
  Blobs are discoverable by tag/purpose via search — not opaque ids.

## Data model

`UserFile` ([txwtf/core/model.py](../txwtf/core/model.py)) gains:

| Field | Type | Notes |
| --- | --- | --- |
| `purpose` | `varchar(128)`, indexed | Coarse organizational category. |
| `blob_metadata` | `text` (JSON) | Open key/value bag (≤ 16 KiB serialized). |
| `updated_at` | `timestamptz` | Bumped on in-place byte/metadata updates. |

Tags live in a normalized `UserFileTag` table (`user_file_id`,
`owner_user_id`, `tag`) so filtering is efficient and portable across
SQLite/Postgres/MySQL without DB-specific JSON operators. Tags are normalized
(trimmed, lower-cased, de-duplicated); `owner_user_id` is denormalized from the
file's owner for single-lookup owner-scoped search.

Migration: [`b9c0d1_add_userfile_blob_metadata`](../migrations/versions/b9c0d1_add_userfile_blob_metadata.py).
Core helpers (no HTTP/storage concerns): [txwtf/core/blob_store.py](../txwtf/core/blob_store.py).

## HTTP API

All routes require authentication. `{id}` is a `UserFile` id.

### Upload — `POST /social/files`

Multipart form. Existing fields (`file`, `description`, `alt_text`,
`is_global`, `shared_with_group_id`, `downsample`, `is_encrypted`, …) are
unchanged. New fields:

| Field | Meaning |
| --- | --- |
| `is_private` | Durable owner-only storage: hidden from public media grids and exempt from the MIME allow-list (arbitrary types allowed). |
| `purpose` | Organizational category. |
| `tags` | Comma-separated tags or a JSON array. |
| `metadata` | Open key/value bag as a JSON object string. |

Returns a `FileUploadResponse` including `id`, `url`, `content_url`, `owner_id`,
`is_private`, `purpose`, `tags`, `metadata`, `created_at`, `updated_at`.

### Read bytes by id — `GET /social/files/{id}/content`

Returns the raw bytes (`Content-Type` = the blob's `mime_type`; add
`?download=true` for an attachment disposition). Access mirrors read access:
owner always; a non-private blob if global or shared with the caller's group;
private blobs are owner-only; an admin with `SocialFileRead` may read any. For
encrypted blobs this returns the opaque ciphertext.

The bytes stream from the storage backend (never read whole), and the endpoint
speaks HTTP's range and conditional requests (RFC 9110), after the same access
check:

- `HEAD` answers the headers, with the whole size in `Content-Length`.
- `Range: bytes=first-last`, `first-` or `-suffix` gets `206 Partial Content`
  with `Content-Range`. A range starting at or past the end gets `416` with
  `Content-Range: bytes */<size>`. Several ranges, or a malformed header, are
  ignored: `200` and the whole blob. Every answer has `Accept-Ranges: bytes`.
- The `ETag` is the blob's SHA-256. `If-None-Match` naming it gets `304`;
  `If-Range` naming it lets a `Range` through, and anything else (another tag,
  a date) gets the whole blob.
- `Cache-Control` is `public, max-age=86400` for a public global blob and
  `private, max-age=0, must-revalidate` otherwise.

### Replace bytes in place — `PUT /social/files/{id}/content`

Multipart form (`file`, optional `mime_type`). Owner-only. Replaces the bytes
without delete+reupload; the `id` (and, on writable backends, the storage key
and public `url`) stays stable. Size, quota, and — for shared web media — the
MIME allow-list are re-enforced. Encrypted media objects are rejected here
(rotate them through the encrypted media-store API).

### Update metadata — `PATCH /social/files/{id}/metadata`

JSON body; owner-only. Only fields present in the body are changed. To clear a
field send it explicitly: `tags: []`, `metadata: {}`, or `""` for
`purpose`/`description`/`alt_text`. `tags` and `metadata` are full
replacements, not merges.

```json
{ "purpose": "memory_snapshot", "tags": ["clippy", "v2"], "metadata": {"turn": 42} }
```

### List — `GET /social/files`

Adds `purpose`, `tags`, and `tag_match` (`all` (default, AND) or `any` (OR))
filters. Each item now includes `content_url`, `updated_at`, `is_private`,
`purpose`, `tags`, and `metadata` (organizable metadata is included only for
the caller's own files). Still returns global/group-shared files as before.

### Search — `GET /social/files/search`

Owner-scoped discovery over a user's **own** blobs by `tags`, `tag_match`,
`purpose`, `mime_type_prefix`, and `search` (filename). Never surfaces another
user's blobs (even global/group-shared ones — use the broader list for those).
Searching another user requires admin `SocialFileRead` via `user_id`.

## Python client

[`txwtf.client`](../txwtf/client/txwtf_client.py) `client.social`:

```python
# Store a memory snapshot straight from memory (arbitrary type, private).
info = await client.social.upload_blob(
    json.dumps(snapshot).encode(),
    filename="snapshot.json",
    mime_type="application/json",
    is_private=True,
    purpose="memory_snapshot",
    tags=["clippy", "snapshot"],
    metadata={"turn": turn_no},
)
fid = info["id"]                                   # stable id
raw = await client.social.get_file_bytes(fid)      # bytes-by-id

# Update in place — same id/url.
await client.social.update_file_content(fid, new_bytes, filename="snapshot.json")

# Re-tag / re-categorize.
await client.social.update_file_metadata(fid, tags=["clippy", "snapshot", "v2"])

# Discover later.
res = await client.social.search_files(tags=["clippy"], purpose="memory_snapshot")
```

`upload_file(path, …)` gains the same `is_private` / `purpose` / `tags` /
`metadata` arguments; `list_user_files(…)` gains `purpose` / `tags` /
`tag_match`.

## Scoping & permissions

- Upload/update require `SocialFileUploadAsUser`; read requires
  `SocialFileReadAsUser` (both in every user's default permission set).
- In-place content updates and metadata updates are **owner-only**.
- Search and the metadata surfaced in listings are strictly **per-account**:
  one bot/user never discovers another's blobs or organizable metadata through
  tags/purpose. Admin `SocialFileRead` is required to read another user's blobs.

## Backward compatibility

`upload_file` / `get_file_info` / `list_user_files` / `delete_file` and the
existing web-media flows are unchanged; the new response fields are additive
(defaulted), and the MIME allow-list still gates shared/global media exactly as
before. Tests build the schema from the models, so the new columns/table appear
automatically; the migration keeps production in parity.

## Future: path/folder hierarchy

A filesystem-like path/folder hierarchy over blobs (e.g. `memory/2026/…`) is
intentionally **not** built yet. It would layer on top of this metadata layer
(paths as a first-class indexed attribute plus folder listing/rename
semantics), reusing the same owner-scoping and stable-id guarantees. Tracked as
future work.
