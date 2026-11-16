# Bot Memory

A durable, queryable, **per-account** semantic-memory store so bot accounts
(and any account) can keep long-term "remembers you / remembers the thread"
memory on the server. It backs the [atxcf-catx] bot's account-portable memory:
a `TxwtfSemanticStore` drops in behind that project's `MemoryStore` seam and
mirrors this API's `remember`/`recall`/`forget` contract, so any bot with a
tx.wtf account gets durable, queryable, audience-scoped memory.

## Why a dedicated store (not the registry)

The hierarchical [registry](REGISTRY.md) is a Redis-backed key/value tree with
opaque marshalled values. It can't serve the queries semantic recall needs —
filter by **audience**, order by **salience × recency**, rank by embedding
**cosine similarity** — and the production Postgres image has no `pgvector`.
So memory is a first-class relational model (`Memory` in `txwtf/core/model.py`)
fronted by a dedicated, account-scoped API, rather than a retrofit of the
registry.

## Scoping and isolation

Every memory row is owned by a `user_id`, and **every operation is filtered to
the caller's own `user_id`** (from the JWT). An account can therefore only ever
read or write **its own** memory — this is the per-account isolation boundary,
and it needs no admin rights (a bot manages its own memory).

**Audience** scopes visibility within an account's memory:

| audience | meaning | recalled when |
|---|---|---|
| `public` | learned in public | any context |
| `user:<id>` | learned in a 1:1 DM with `<id>` | only a DM with `<id>` |
| `group:<convo>` | learned in a group DM | only inside that group |

Recall filters by the audiences the caller declares for its *current* context
(e.g. `["public"]` for a public reply, `["public","user:7"]` inside a DM with
user 7). Because the filter is applied in the query, a fact learned in a DM is
**never** returned in a public context — enforced server-side, not by prompt
wording.

## Data model

`Memory` (`txwtf/core/model.py`), table `memory`, unique on
`(user_id, subject_type, subject_id, slot)`:

| field | notes |
|---|---|
| `user_id` | owning account (FK `user.id`, indexed) |
| `subject_type` | `user` \| `thread` \| `global` — who/what the memory is about |
| `subject_id` | e.g. a user id (remembers you) or a thread/convo id (remembers the thread) |
| `slot` | upsert key: `summary` replaces; `fact:<hash>` dedups identical facts |
| `kind` | `fact` \| `summary` \| `preference` \| `event` |
| `content` | the memory text |
| `audience` | `public` \| `user:<id>` \| `group:<convo>` |
| `salience` | 0–1 importance weight (ranking / eviction) |
| `source_ref` | provenance (post/DM id it was learned from) |
| `embedding` | optional JSON array of floats for cosine recall |
| `expires_at` | optional TTL |
| `created_at` / `updated_at` | timestamps |

Ranking: with a `query_embedding` and stored embeddings, results are ordered by
cosine similarity to the query (rows without a vector fall behind, by salience);
otherwise by salience then recency. Cosine is computed in Python over the small
candidate set for a subject (no `pgvector` needed), portable across SQLite
(dev/tests) and Postgres (prod).

## API

All endpoints require a bearer JWT and operate only on the caller's own memory.

### `POST /memory/remember`

Upsert one memory (by `user_id + subject_type + subject_id + slot`).

```json
{
  "subject_type": "user", "subject_id": "42",
  "slot": "fact:ab12", "kind": "fact",
  "content": "prefers rust", "audience": "public",
  "salience": 0.5, "source_ref": "post:1001",
  "ttl": 15552000, "embedding": [0.1, 0.2, 0.3]
}
```
`ttl` is seconds (omit/`null` = no expiry); `embedding` optional. Returns the
stored row's `id`, `subject_type`, `subject_id`, `slot`, `audience`.

### `POST /memory/recall`

```json
{
  "subject_type": "user", "subject_id": "42",
  "audiences": ["public"], "kinds": ["fact", "preference"],
  "limit": 6, "query_embedding": [0.1, 0.2, 0.3]
}
```
Returns `{"memories": [{"kind", "content", "audience"}, ...]}` — the caller's
memories about the subject whose audience is in `audiences`, ranked as above.
`kinds` and `query_embedding` are optional.

### `POST /memory/forget`

```json
{ "subject_type": "user", "subject_id": "42" }
```
Deletes all of the caller's memories about the subject. Returns
`{"deleted": <count>}`. Supports a user's "forget me" request.

## Client

`client.memory` (`txwtf/client/txwtf_client.py`, `MemoryAPI`):

```python
await client.memory.remember(
    subject_type="user", subject_id="42", slot="fact:ab12",
    kind="fact", content="prefers rust", audience="public")

hits = await client.memory.recall(
    subject_type="user", subject_id="42", audiences=["public"])

await client.memory.forget(subject_type="user", subject_id="42")
```

## Migration

`migrations/versions/g8h9i0_add_memory.py` creates the `memory` table and its
indexes (inspect-guarded, idempotent — matches the repo migration style).

[atxcf-catx]: the atx-crypto-club/atxcf-catx repo (see its README, "Microslop Clippy" → "Memory")
