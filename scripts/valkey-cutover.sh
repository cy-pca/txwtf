#!/bin/bash
#
# One-time cutover of the compose `redis` service from Redis to Valkey.
#
# Redis 7.4 is RSALv2/SSPL (Redis 8 adds AGPLv3); Valkey is BSD-3 and speaks
# the same protocol, so only the server changes. The data does not carry over
# by itself: Redis 7.4 writes RDB format 12, which Valkey 8 cannot read at all
# and Valkey 9 reads only with `rdb-version-check relaxed`, and production's
# AOF is multi-part with an RDB base file. So while the old Redis container is
# still running this script:
#
#   1. pulls the Valkey image first, so a registry problem cannot strand the
#      service halfway
#   2. runs CONFIG SET aof-use-rdb-preamble no + BGREWRITEAOF, waits for it to
#      finish, and checks the new AOF base is plain commands that any Valkey
#      (or Redis) version can replay
#   3. stops Redis cleanly and copies its data directory to $BACKUP_DIR so a
#      rollback to Redis has an untouched copy
#   4. recreates the service on Valkey and checks it loaded the keyspace
#
# It does nothing when there is no container yet, when the container already
# runs a non-Redis image, or when the compose file still points at Redis, so
# auto-deploy.sh calls it on every deploy. A failure before step 3 leaves Redis
# running and untouched (CONFIG SET is runtime-only); a failure in step 3
# restarts Redis. Exit status is non-zero on any failure.
#
# See docs/VALKEY_MIGRATION.md.
#
# Usage:
#   scripts/valkey-cutover.sh
#
# Environment:
#   COMPOSE          compose command
#                    (default: docker compose -f docker-compose.production.yml --env-file .env.production)
#   SERVICE          compose service to migrate (default: redis)
#   BACKUP_DIR       where the pre-cutover copy of the data dir goes (default: ./backups/redis)
#   REWRITE_TIMEOUT  seconds to wait for BGREWRITEAOF (default: 900)
#   START_TIMEOUT    seconds to wait for a server to load and answer (default: 600)

set -euo pipefail

COMPOSE="${COMPOSE:-docker compose -f docker-compose.production.yml --env-file .env.production}"
SERVICE="${SERVICE:-redis}"
BACKUP_DIR="${BACKUP_DIR:-./backups/redis}"
REWRITE_TIMEOUT="${REWRITE_TIMEOUT:-900}"
START_TIMEOUT="${START_TIMEOUT:-600}"

ts() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }
log() { echo "[$(ts)] valkey-cutover: $*"; }
die() {
    echo "[$(ts)] valkey-cutover: ERROR: $*" >&2
    exit 1
}

# redis:7-alpine, docker.io/library/redis:7.4, bitnami/redis:7, redis@sha256:...
is_redis_image() { [[ "$1" =~ (^|/)redis(:|@|$) ]]; }

# --- 0. Is there anything to do? ---------------------------------------------

cid="$($COMPOSE ps -a -q "$SERVICE")" || die "'$COMPOSE ps $SERVICE' failed"
cid="$(head -n1 <<<"$cid")"
if [[ -z "$cid" ]]; then
    log "no existing '$SERVICE' container; nothing to migrate"
    exit 0
fi

cur_image="$(docker inspect -f '{{.Config.Image}}' "$cid")"
if ! is_redis_image "$cur_image"; then
    log "'$SERVICE' already runs $cur_image; nothing to migrate"
    exit 0
fi

target_image="$($COMPOSE config --images "$SERVICE")" || die "'$COMPOSE config --images $SERVICE' failed"
target_image="$(head -n1 <<<"$target_image")"
if [[ -z "$target_image" ]] || is_redis_image "$target_image"; then
    log "compose still points '$SERVICE' at '${target_image:-?}'; nothing to migrate"
    exit 0
fi

cur_digest="$(docker image inspect -f '{{index .RepoDigests 0}}' "$cur_image" 2>/dev/null || echo "$cur_image")"
log "migrating '$SERVICE' (container ${cid:0:12}) from $cur_image to $target_image"

# --- 1. Pull first ------------------------------------------------------------

log "pulling $target_image before touching Redis..."
$COMPOSE pull "$SERVICE" || die "could not pull $target_image; Redis left running and untouched"

# --- helpers against the old container ----------------------------------------

rcli() { docker exec "$cid" redis-cli "$@" | tr -d '\r'; }
# info_field <section> <field>
info_field() { rcli INFO "$1" | awk -F: -v k="$2" '$1 == k { print $2 }'; }
# Sum of keys over all databases, from INFO keyspace ("db0:keys=12,expires=...").
key_count() { sed -n 's/^db[0-9]*:keys=\([0-9]*\),.*/\1/p' | awk '{ s += $1 } END { print s + 0 }'; }

wait_for_pong() { # wait_for_pong <cli command...>
    local deadline=$((SECONDS + START_TIMEOUT))
    until [[ "$("$@" PING 2>/dev/null | tr -d '\r')" == "PONG" ]]; do
        ((SECONDS < deadline)) || return 1
        sleep 1
    done
}

if [[ "$(docker inspect -f '{{.State.Running}}' "$cid")" != "true" ]]; then
    # A previous run may have stopped it and then failed; Redis can always
    # reload its own data, and the rewrite below needs it running.
    log "Redis container is stopped; starting it so its AOF can be rewritten"
    docker start "$cid" >/dev/null
fi
wait_for_pong docker exec "$cid" redis-cli ||
    die "Redis did not answer PING within ${START_TIMEOUT}s"

[[ "$(rcli CONFIG GET appendonly | sed -n 2p)" == "yes" ]] ||
    die "appendonly is off on the running Redis: its data lives only in an RDB-v12 dump.rdb, which this script does not convert. Nothing was changed; see docs/VALKEY_MIGRATION.md"

data_dir="$(rcli CONFIG GET dir | sed -n 2p)"
aof_dir="$(rcli CONFIG GET appenddirname | sed -n 2p)"
[[ -n "$data_dir" && -n "$aof_dir" ]] || die "could not read dir/appenddirname from Redis"

# --- 2. Rewrite the AOF without the RDB preamble --------------------------------

# Let an in-flight rewrite or RDB save finish so the rewrite we start is the
# one we wait for.
deadline=$((SECONDS + REWRITE_TIMEOUT))
while [[ "$(info_field persistence aof_rewrite_in_progress)" != "0" ||
    "$(info_field persistence rdb_bgsave_in_progress)" != "0" ]]; do
    ((SECONDS < deadline)) || die "a background save/rewrite was still running after ${REWRITE_TIMEOUT}s; Redis untouched"
    sleep 1
done

rewrites_before="$(info_field persistence aof_rewrites)"
failures_before="$(info_field persistence aof_rewrites_consecutive_failures)"
[[ "$rewrites_before" =~ ^[0-9]+$ && "$failures_before" =~ ^[0-9]+$ ]] ||
    die "INFO persistence lacks aof_rewrites counters; is this Redis >= 7.0? Redis untouched"

log "CONFIG SET aof-use-rdb-preamble no (runtime only) + BGREWRITEAOF"
[[ "$(rcli CONFIG SET aof-use-rdb-preamble no)" == "OK" ]] || die "CONFIG SET aof-use-rdb-preamble no failed"
reply="$(rcli BGREWRITEAOF)"
log "BGREWRITEAOF: $reply"
[[ "$reply" == *"rewriting started"* || "$reply" == *"rewriting scheduled"* ]] ||
    die "BGREWRITEAOF was refused ($reply); Redis left running"

deadline=$((SECONDS + REWRITE_TIMEOUT))
while :; do
    in_progress="$(info_field persistence aof_rewrite_in_progress)"
    scheduled="$(info_field persistence aof_rewrite_scheduled)"
    rewrites="$(info_field persistence aof_rewrites)"
    failures="$(info_field persistence aof_rewrites_consecutive_failures)"
    if [[ "$in_progress" == "0" && "$scheduled" == "0" ]] && ((rewrites > rewrites_before)); then
        break
    fi
    ((failures <= failures_before)) ||
        die "AOF rewrite failed (aof_rewrites_consecutive_failures=$failures); Redis left running. Check 'docker logs ${cid:0:12}'"
    ((SECONDS < deadline)) || die "AOF rewrite did not finish within ${REWRITE_TIMEOUT}s; Redis left running"
    sleep 1
done

status="$(info_field persistence aof_last_bgrewrite_status)"
[[ "$status" == "ok" ]] ||
    die "AOF rewrite failed (aof_last_bgrewrite_status=$status); Redis left running. Check 'docker logs ${cid:0:12}'"

# The manifest names the base file: "file appendonly.aof.3.base.aof seq 3 type b".
# With the preamble off it must be a .aof of commands, not REDIS0012 binary.
manifest="$(docker exec "$cid" sh -c "cat \"$data_dir/$aof_dir\"/*.manifest")"
base_file="$(awk '$1 == "file" && $5 == "type" && $6 == "b" { print $2 }' <<<"$manifest" | tail -n1)"
[[ "$base_file" == *.base.aof ]] ||
    die "after the rewrite the AOF base is '${base_file:-?}', not a .base.aof; Redis left running"
magic="$(docker exec "$cid" head -c 5 "$data_dir/$aof_dir/$base_file" || true)"
[[ "$magic" != "REDIS" ]] || die "AOF base $base_file still starts with an RDB header; Redis left running"
log "AOF rewritten; base file $base_file is plain commands"

# --- 3. Stop Redis and keep a copy --------------------------------------------

keys_before="$(rcli INFO keyspace | key_count)"
log "keys before cutover: $keys_before"

log "stopping Redis (a clean shutdown flushes the AOF)..."
docker stop -t 120 "$cid" >/dev/null

restart_redis() {
    log "restarting the old Redis container so the service is not left down"
    docker start "$cid" >/dev/null || true
}

backup="$BACKUP_DIR/pre-valkey-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$BACKUP_DIR"
if ! docker cp "$cid:$data_dir" "$backup"; then
    restart_redis
    die "could not copy $data_dir to $backup; Redis restarted, nothing migrated"
fi
log "copied Redis data dir to $backup (rollback copy, Redis-readable)"

# --- 4. Recreate on Valkey and check ------------------------------------------

log "recreating '$SERVICE' on $target_image..."
if ! $COMPOSE up -d --no-deps "$SERVICE"; then
    die "compose could not recreate '$SERVICE' on $target_image. Rollback: docs/VALKEY_MIGRATION.md (copy: $backup, old image: $cur_digest)"
fi

new_cid="$($COMPOSE ps -q "$SERVICE" | head -n1)"
[[ -n "$new_cid" ]] || die "no '$SERVICE' container after compose up. Rollback: docs/VALKEY_MIGRATION.md (copy: $backup)"

# Wait for the load to finish; give up early if the container exits or restarts
# (e.g. a load error) instead of sitting out the whole timeout.
deadline=$((SECONDS + START_TIMEOUT))
until [[ "$(docker exec "$new_cid" valkey-cli PING 2>/dev/null | tr -d '\r')" == "PONG" ]]; do
    state="$(docker inspect -f '{{.State.Status}} {{.RestartCount}}' "$new_cid" 2>/dev/null || echo "gone 0")"
    if [[ "$state" != "running 0" && "$state" != "created 0" ]] || ((SECONDS >= deadline)); then
        docker logs --tail 40 "$new_cid" >&2 || true
        die "Valkey did not come up (state: $state). Rollback: docs/VALKEY_MIGRATION.md (copy: $backup, old image: $cur_digest)"
    fi
    sleep 1
done

vcli() { docker exec "$new_cid" valkey-cli "$@" | tr -d '\r'; }
version="$(vcli INFO server | awk -F: '$1 == "valkey_version" { print $2 }')"
[[ -n "$version" ]] || die "'$SERVICE' answers PING but is not Valkey (no valkey_version in INFO server)"

keys_after="$(vcli INFO keyspace | key_count)"
log "Valkey $version is up; keys after cutover: $keys_after (before: $keys_before)"
if ((keys_before > 0 && keys_after == 0)); then
    die "Valkey loaded an empty keyspace from a non-empty Redis. Stop it and roll back: docs/VALKEY_MIGRATION.md (copy: $backup, old image: $cur_digest)"
fi
if ((keys_after != keys_before)); then
    log "note: key count differs by $((keys_after - keys_before)); expiries and writes during the stop account for small differences"
fi

log "cutover complete: '$SERVICE' runs $target_image; Redis copy kept at $backup"
