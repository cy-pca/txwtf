#!/bin/bash
# backup.sh — dump txwtf's database into $TXWTF_BACKUP_DIR and keep the newest
# few dumps per label.
#
#   backup.sh [<label>]        label: daily (the default), pre-deploy, manual, ...
#
# Run by txwtf-backup.service (daily, from txwtf-backup.timer) and by deploy.sh
# before it runs migrations (label pre-deploy). Writes
# <db>-<label>-<UTC time>.dump in pg_dump's custom format (compressed; restore
# with pg_restore), so a dump of one database never pulls in another's.
#
# A dump is written to a .part file, checked with `pg_restore --list` (a
# truncated archive fails that), and only then renamed into place. A failed run
# leaves the previous dumps alone and exits non-zero.
#
# Credentials: POSTGRES_USER/POSTGRES_PASSWORD/POSTGRES_DB and TXWTF_DB_URL
# (host and port), from the environment when it has them (the unit's
# EnvironmentFile, deploy.sh's in_env), otherwise read from $STATE_DIR/txwtf.env.
# The password goes to pg_dump in PGPASSWORD, never on the command line.
#
# The dumps stay on this host. Copying them somewhere else is the job of
# whatever backs the host up (deploy/systemd/README.md, "Backups").
set -euo pipefail

LABEL="${1:-daily}"
STATE_DIR="${TXWTF_STATE_DIR:-/srv/txwtf}"
BACKUP_DIR="${TXWTF_BACKUP_DIR:-$STATE_DIR/backups}"
KEEP="${TXWTF_BACKUP_KEEP:-7}"
SERVICES_ROOT="${TXWTF_SERVICES_ROOT:-/opt/txwtf/services}"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] backup: $*"; }
die() { log "ERROR: $*" >&2; exit 1; }

[[ "$LABEL" =~ ^[a-z0-9][a-z0-9-]{0,31}$ ]] || die "invalid label: $LABEL"
[[ "$KEEP" =~ ^[1-9][0-9]{0,2}$ ]] || die "invalid TXWTF_BACKUP_KEEP: $KEEP"

# Same reading of txwtf.env as deploy.sh: systemd's EnvironmentFile format,
# KEY=VALUE taken literally, never sourced.
load_env() {
    local line value
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" =~ ^[A-Za-z_][A-Za-z0-9_]*= ]] || continue
        value="${line#*=}"
        if [[ "$value" =~ ^\"(.*)\"$ || "$value" =~ ^\'(.*)\'$ ]]; then
            value="${BASH_REMATCH[1]}"
        fi
        export "${line%%=*}=$value"
    done < "$1"
}
if [[ -z "${TXWTF_DB_URL:-}" ]]; then
    [[ -r "$STATE_DIR/txwtf.env" ]] || die "TXWTF_DB_URL is not set and $STATE_DIR/txwtf.env is not readable"
    load_env "$STATE_DIR/txwtf.env"
fi
[[ -n "${TXWTF_DB_URL:-}" ]] || die "TXWTF_DB_URL is not set"
[[ -n "${POSTGRES_PASSWORD:-}" ]] || die "POSTGRES_PASSWORD is not set"

# host and port from TXWTF_DB_URL (postgresql+asyncpg://user:pw@host:port/db);
# user and database from POSTGRES_USER/POSTGRES_DB, as install-services.sh
# created them.
hostport="${TXWTF_DB_URL#*://}"
hostport="${hostport##*@}"
hostport="${hostport%%/*}"
PG_HOST="${hostport%%:*}"
PG_PORT="5432"
[[ "$hostport" == *:* ]] && PG_PORT="${hostport##*:}"
PG_USER="${POSTGRES_USER:-txwtf}"
PG_DB="${POSTGRES_DB:-txwtf}"
[[ "$PG_HOST" =~ ^[0-9A-Za-z.:_-]+$ && "$PG_PORT" =~ ^[0-9]+$ ]] \
    || die "cannot read host and port from TXWTF_DB_URL"
[[ "$PG_DB" =~ ^[0-9A-Za-z_]+$ ]] || die "unexpected POSTGRES_DB: $PG_DB"

# The client from install-services.sh's PostgreSQL prefix (the newest one, if
# there are several), unless TXWTF_PG_BIN names a bin directory.
PG_BIN="${TXWTF_PG_BIN:-}"
if [[ -z "$PG_BIN" ]]; then
    PG_BIN="$(ls -1d "$SERVICES_ROOT"/postgresql-*/bin 2>/dev/null | sort -V | tail -n 1)"
fi
[[ -x "$PG_BIN/pg_dump" && -x "$PG_BIN/pg_restore" ]] || die "no pg_dump/pg_restore in ${PG_BIN:-$SERVICES_ROOT/postgresql-*/bin}"

[[ -d "$BACKUP_DIR" && -w "$BACKUP_DIR" ]] \
    || die "$BACKUP_DIR is missing or not writable (install-services.sh creates it)"

# A run killed outright (SIGKILL, power loss) skips the trap below and leaves
# its .part behind.
find "$BACKUP_DIR" -maxdepth 1 -name "$PG_DB-$LABEL-*.dump.part" -mmin +1440 -delete 2>/dev/null || true

out="$BACKUP_DIR/$PG_DB-$LABEL-$(date -u +%Y%m%dT%H%M%SZ).dump"
part="$out.part"
trap 'rm -f "$part"' EXIT
umask 077

log "pg_dump $PG_DB@$PG_HOST:$PG_PORT -> $out"
start=$SECONDS
PGPASSWORD="$POSTGRES_PASSWORD" "$PG_BIN/pg_dump" --host="$PG_HOST" --port="$PG_PORT" \
    --username="$PG_USER" --no-password --format=custom --file="$part" "$PG_DB" \
    || die "pg_dump failed; earlier dumps are untouched"
"$PG_BIN/pg_restore" --list "$part" > /dev/null || die "the dump does not read back; earlier dumps are untouched"
mv -f "$part" "$out"
trap - EXIT
log "wrote $out ($(du -h "$out" | cut -f1), $((SECONDS - start)) s)"

# Keep the newest $KEEP of this label; other labels have their own count.
ls -1t "$BACKUP_DIR/$PG_DB-$LABEL-"*.dump 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r old; do
    log "pruning $old"
    rm -f -- "$old"
done
