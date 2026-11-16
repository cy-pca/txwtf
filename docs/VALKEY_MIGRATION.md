# Redis → Valkey migration

txwtf's key-value store moves from Redis to [Valkey](https://valkey.io/).

**Why:** Redis 7.4 and later are licensed under RSALv2/SSPLv1, and Redis 8
adds AGPLv3 as a third option. None of these are acceptable under the
project's license policy. Valkey is the Linux Foundation fork of Redis 7.2.4.
It is BSD-3-Clause and speaks the same protocol. redis-py, `TXWTF_REDIS_URL`
and the registry's Lua scripts all work unchanged.

**What changed:**

- Every compose file, test helper and CI job now uses
  `valkey/valkey:9.1.2-alpine`, run with `valkey-server` and health-checked
  with `valkey-cli ping`. The image also ships `redis-cli` and `redis-server`
  as symlinks.
- Names did not change. The production service is still `redis`, the
  container is still `txwtf-prod-redis`, the volume is still
  `txwtf-prod-redis-data`, and the URL is still `redis://redis:6379/0`.
- `--rdb-version-check relaxed` is added on every service that persists data
  (production, cluster, integration and osp). This flag is explained below.

## Why the data needs a cutover

Production runs with `--appendonly yes`. Redis 7.x keeps a multi-part AOF in
`/data/appendonlydir`, made of three parts:

- a *base* file, `appendonly.aof.N.base.rdb`, which is an RDB snapshot;
- *incr* files with the commands written since the base;
- a manifest.

Redis 7.4 writes RDB **format 12**, and Valkey cannot read it:

| Server | Loads Redis 7.4 data? |
|---|---|
| Valkey 8.1.10 | No. Fails with `Can't handle RDB format version 12`, with or without `rdb-version-check relaxed`. |
| Valkey 9.1.2, default | No. Same error. |
| Valkey 9.1.2, `--rdb-version-check relaxed` | Yes. All keys, TTLs and incr-file writes load (verified). |

The clean fix is to make Redis rewrite its AOF as plain commands first
(`aof-use-rdb-preamble no`). Any Valkey or Redis version can replay those
commands. `scripts/valkey-cutover.sh` does this rewrite.

`relaxed` only skips the RDB *version-number* check. Valkey still aborts the
load on any record type it does not understand. It is there as a safety net
for any path that recreates the service without the cutover script (see
"First deploy" below).

## The cutover script

`scripts/valkey-cutover.sh` acts on the compose service named `redis`
(override with `SERVICE`). By default the compose command is
`docker compose -f docker-compose.production.yml --env-file .env.production`
(override with `COMPOSE`).

The script does nothing, and exits 0, in each of these cases:

- there is no container yet (a fresh install);
- the container already runs a non-Redis image;
- the compose file still points the service at Redis.

Otherwise it does the following, while the old Redis is still serving:

1. It pulls the Valkey image. A pull failure aborts, and Redis is untouched.
2. It starts the old container if it is stopped (Redis can always reload its
   own files), waits for `PONG`, and requires `appendonly yes`.
3. It waits for any in-flight `BGSAVE` or `BGREWRITEAOF` to finish.
4. It runs `CONFIG SET aof-use-rdb-preamble no` (runtime only) and then
   `BGREWRITEAOF`.
5. It waits until `aof_rewrite_in_progress:0`, `aof_rewrite_scheduled:0` and
   `aof_rewrites` has gone up. It then requires
   `aof_last_bgrewrite_status:ok`, and that the manifest's base file is a
   `.base.aof` that does not start with `REDIS`. A failed or timed-out
   rewrite (`REWRITE_TIMEOUT`, default 900 s) aborts, and Redis is left
   running.
6. It records the key count and stops Redis with `docker stop -t 120`. A
   clean shutdown flushes the AOF.
7. It copies the data directory to `backups/redis/pre-valkey-<UTC timestamp>/`.
   Redis 7.4 can still read this copy. If the copy fails, the script restarts
   Redis and aborts.
8. It runs `compose up -d --no-deps redis`, so the service comes up on Valkey
   on the same volume.
9. It waits for `PONG`. It aborts early if the container exits or restarts.
   It then checks that `INFO server` reports a `valkey_version`, compares key
   counts, and fails if a non-empty Redis became an empty Valkey.

`scripts/auto-deploy.sh` runs the script after the build and before
`up -d postgres redis`. It runs the target sha's copy, and stops the deploy
if the script fails. Log lines are prefixed `valkey-cutover:` in
`/var/log/txwtf-deploy.log`.

## First deploy: the old auto-deploy.sh runs

`auto-deploy.sh` runs from the checkout that was live *before* the deploy
(see PRODUCTION_DEPLOYMENT.md, "the script that runs is the one already
checked out"). So the deploy that lands this change still runs the old
script, which does not have the cutover step. That script checks out the new
compose file, and its `up -d postgres redis` recreates the service on Valkey
directly from Redis 7.4's files. This applies to both cfos-00 (prod) and
cfos-01 (ncviz).

That deploy succeeds because of `--rdb-version-check relaxed`. A test using
the real service definition reloaded every key, every TTL, and the writes
from after the last rewrite. But this path skips the text rewrite and the
rollback copy. Pick one of these options.

**Option A: just promote, after taking a copy of the volume.** Inside the
LXC:

```bash
cd /root/txwtf
docker exec txwtf-prod-redis redis-cli BGREWRITEAOF   # optional: compact first
mkdir -p backups/redis
docker cp txwtf-prod-redis:/data backups/redis/pre-valkey-manual-$(date -u +%Y%m%dT%H%M%SZ)
```

This copy is live, not quiesced. Writes landing during the copy can make the
incr file's tail inconsistent. `redis-check-aof --fix` (Redis or Valkey)
repairs a truncated tail.

**Option B (recommended): run the cutover by hand before promoting.** This
uses the master copy of the script and compose file:

```bash
cd /root/txwtf
git fetch origin
git show origin/master:docker-compose.production.yml > /tmp/dc-valkey.yml
git show origin/master:scripts/valkey-cutover.sh > /tmp/valkey-cutover.sh
COMPOSE="docker compose -p txwtf --project-directory /root/txwtf -f /tmp/dc-valkey.yml --env-file .env.production" \
    bash /tmp/valkey-cutover.sh
```

`-p txwtf --project-directory /root/txwtf` makes compose address the
existing project, which is named after the clone directory. Check that
`docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}}' txwtf-prod-redis`
prints `txwtf` first. Afterwards the service already runs Valkey with the
same definition, so the promote's deploy finds nothing to migrate and does
not recreate it again.

From the second deploy on, the cutover step in `auto-deploy.sh` covers any
environment still on Redis.

## Checking the result

```bash
docker inspect -f '{{.Config.Image}} {{.State.Health.Status}}' txwtf-prod-redis
docker exec txwtf-prod-redis valkey-cli INFO server | grep -E 'valkey_version|redis_version'
docker exec txwtf-prod-redis valkey-cli INFO keyspace
docker exec txwtf-prod-redis valkey-cli INFO persistence | grep -E 'aof_enabled|aof_last_bgrewrite_status|loading:'
curl -fsS http://127.0.0.1:8086/health
```

`redis_version:7.2.4` in Valkey's `INFO` is expected. Valkey reports the
Redis version it is compatible with.

## Rollback

Keep the old image and the copy until you are satisfied:

- Do not remove `redis:7-alpine` from the host. The cutover log prints its
  digest. `auto-deploy.sh` only prunes dangling images, so the tag survives.
- Keep `backups/redis/pre-valkey-*`.

**You cannot just flip the image back.** Valkey 9 writes RDB format 80, whose
files start with `VALKEY080`. It writes that format in `dump.rdb` on every
save, and in the AOF base file from its first AOF rewrite onwards, because
`aof-use-rdb-preamble` defaults to `yes`. Redis 7.4 refuses both formats with
`Bad file format reading the append only file` (verified with 7.4.11). Until
Valkey's first rewrite, the base file is still the text file the cutover
wrote, but do not rely on timing. Valkey 8 is no different here: it cannot be
swapped back for Redis 7.4 safely either.

**Rollback that keeps writes made on Valkey (preferred).** This is the
cutover in reverse:

```bash
docker exec txwtf-prod-redis valkey-cli CONFIG SET aof-use-rdb-preamble no
docker exec txwtf-prod-redis valkey-cli BGREWRITEAOF
# wait for: aof_rewrite_in_progress:0 and aof_last_bgrewrite_status:ok
docker exec txwtf-prod-redis valkey-cli INFO persistence | grep -E 'aof_rewrite_in_progress|aof_last_bgrewrite_status'
docker exec txwtf-prod-redis sh -c 'cat /data/appendonlydir/*.manifest'   # base must be *.base.aof
docker stop -t 120 txwtf-prod-redis
```

Then point the `redis` service back at `redis:7-alpine` with
`command: redis-server ...`. Drop `--rdb-version-check`, which Redis does not
know. Then run
`docker compose -f docker-compose.production.yml --env-file .env.production up -d --no-deps redis`.
Redis 7.4.11 loads Valkey 9.1.2's text AOF, including TTLs and keys written
on Valkey (verified).

**Rollback to the pre-cutover copy (loses writes since the cutover):**

```bash
docker compose -f docker-compose.production.yml --env-file .env.production stop redis
docker run --rm -v txwtf-prod-redis-data:/data -v "$PWD/backups/redis/pre-valkey-<ts>":/src:ro \
    alpine sh -c 'rm -rf /data/* && cp -a /src/. /data/ && chown -R 999:1000 /data'
# then point the service back at redis:7-alpine as above and `up -d --no-deps redis`
```

**Old shas.** After the cutover, deploying a sha from before this change
makes compose recreate the service on `redis:7-alpine` over Valkey's files.
That fails as soon as Valkey has rewritten them, and the deploy then fails
its health check. Two guards prevent this:

- `rollback-prod.sh` now passes `--no-deps`, so rolling back the app no
  longer touches the `redis` service.
- `auto-deploy.sh` refuses to deploy a sha that predates
  `scripts/valkey-cutover.sh` while the service runs Valkey. It puts the
  checkout back on the running sha and exits with an error.

To really go back to such a sha, do the preferred rollback above first.

## Not covered

- **Redis 7.4-only data types.** These are hash-field TTLs (`HEXPIRE` and
  related commands). txwtf does not use them. A dataset that contains them
  fails to load (loudly) under `relaxed`, and needs the text rewrite plus a
  Valkey version that implements those commands.
- **`requirepass`/ACLs.** Production has none. With auth, `redis-cli` in the
  script needs `REDISCLI_AUTH` set in the container.
