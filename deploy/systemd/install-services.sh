#!/bin/bash
# install-services.sh — one-time setup of txwtf's PostgreSQL and Valkey from
# cvcpkg packages, run as systemd units (deploy/systemd/README.md).
#
#   1. Installs postgresql-server + postgresql-client and valkey from cvcpkg.org
#      into their own prefixes under $SERVICES_ROOT (no distro packages, no
#      containers).
#   2. Creates the state directory layout and, when $STATE_DIR/postgres is
#      empty, initializes the cluster with $POSTGRES_USER / $POSTGRES_PASSWORD
#      from $STATE_DIR/txwtf.env.
#   3. Renders txwtf-postgres.service and txwtf-valkey.service, installs and
#      starts them, and creates the $POSTGRES_DB database if it is missing.
#   4. Installs txwtf-backup.service and enables txwtf-backup.timer (a daily
#      pg_dump into $STATE_DIR/backups; README.md, "Backups").
#
# Re-running is safe: installed prefixes and an initialized cluster are kept.
# Moving the data of an existing compose deployment over is a separate,
# deliberate step (README.md, "Migrating from docker compose").
#
# Usage: install-services.sh            (run as the deploy user; uses sudo)
set -euo pipefail

STATE_DIR="${TXWTF_STATE_DIR:-/srv/txwtf}"
SERVICE_USER="${TXWTF_USER:-txwtf}"
PREFIX_ROOT="${TXWTF_PREFIX_ROOT:-/opt/txwtf}"
SERVICES_ROOT="${TXWTF_SERVICES_ROOT:-$PREFIX_ROOT/services}"
CVCPKG="${CVCPKG:-$HOME/.local/bin/cvcpkg}"
PG_VERSION="${PG_VERSION:-18.4}"
VALKEY_VERSION="${VALKEY_VERSION:-9.1.2}"
PG_PORT="${PG_PORT:-5432}"
VALKEY_PORT="${VALKEY_PORT:-6379}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_DIR="/etc/systemd/system"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*"; }
die() { log "ERROR: $*"; exit 1; }

[[ -x "$CVCPKG" ]] || die "cvcpkg CLI not found at $CVCPKG"
[[ -r "$STATE_DIR/txwtf.env" ]] || die "$STATE_DIR/txwtf.env missing (see README.md)"
id "$SERVICE_USER" >/dev/null 2>&1 || die "service user $SERVICE_USER does not exist"
env_get() { sed -n "s/^$1=//p" "$STATE_DIR/txwtf.env" | tail -n 1; }
PG_USER="$(env_get POSTGRES_USER)"; PG_USER="${PG_USER:-txwtf}"
PG_DB="$(env_get POSTGRES_DB)"; PG_DB="${PG_DB:-txwtf}"
PG_PASSWORD="$(env_get POSTGRES_PASSWORD)"
[[ -n "$PG_PASSWORD" ]] || die "POSTGRES_PASSWORD is not set in $STATE_DIR/txwtf.env"

PG_PREFIX="$SERVICES_ROOT/postgresql-$PG_VERSION"
VALKEY_PREFIX="$SERVICES_ROOT/valkey-$VALKEY_VERSION"

# --- 1. Service packages ---
install_pkg() {  # prefix, then package specs
    local prefix="$1"; shift
    if [[ -f "$prefix/.txwtf-installed" ]]; then
        log "kept $prefix"
        return
    fi
    log "installing $* into $prefix"
    "$CVCPKG" install "$@" --prefix "$prefix"
    touch "$prefix/.txwtf-installed"
}
install_pkg "$PG_PREFIX" "postgresql-server==$PG_VERSION" "postgresql-client==$PG_VERSION"
install_pkg "$VALKEY_PREFIX" "valkey==$VALKEY_VERSION"
[[ -x "$PG_PREFIX/bin/postgres" && -x "$PG_PREFIX/bin/initdb" ]] || die "$PG_PREFIX has no postgres/initdb"
[[ -x "$VALKEY_PREFIX/bin/valkey-server" ]] || die "$VALKEY_PREFIX has no valkey-server"

# --- 2. State layout and the cluster ---
# Group: the deploy account, which reads txwtf.env (its own file, mode 0600) to
# run migrations; the data directories below stay the service user's.
sudo install -d -o "$SERVICE_USER" -g "$(id -gn)" -m 0750 "$STATE_DIR"
for d in postgres valkey run data data/uploads data/geoip logs; do
    sudo install -d -o "$SERVICE_USER" -m 0750 "$STATE_DIR/$d"
done
sudo chmod 0700 "$STATE_DIR/postgres"
# Dumps: the daily ones are written by the service user, deploy.sh's pre-deploy
# ones by the deploy account, so the directory is shared through the deploy
# account's group (setgid). Each dump file itself is mode 0600.
sudo install -d -o "$SERVICE_USER" -g "$(id -gn)" -m 2770 "$STATE_DIR/backups"
if [[ -z "$(sudo ls -A "$STATE_DIR/postgres")" ]]; then
    log "initializing the cluster in $STATE_DIR/postgres (superuser $PG_USER)"
    # The file goes to the service user for initdb, and /tmp's sticky bit then
    # keeps us from deleting it, so it is removed with sudo.
    pwfile="$(mktemp)"; trap 'sudo rm -f "$pwfile"' EXIT
    printf '%s\n' "$PG_PASSWORD" > "$pwfile"
    sudo chown "$SERVICE_USER" "$pwfile"
    sudo -u "$SERVICE_USER" "$PG_PREFIX/bin/initdb" -D "$STATE_DIR/postgres" \
        -U "$PG_USER" --pwfile="$pwfile" --auth-host=scram-sha-256 --auth-local=peer \
        --encoding=UTF8 --locale=C.UTF-8
    sudo rm -f "$pwfile"
else
    log "kept the existing cluster in $STATE_DIR/postgres"
fi

# --- 3. Units ---
render() {  # template -> unit
    sed -e "s#@PG_PREFIX@#$PG_PREFIX#g" -e "s#@VALKEY_PREFIX@#$VALKEY_PREFIX#g" \
        -e "s#@STATE_DIR@#$STATE_DIR#g" -e "s#@USER@#$SERVICE_USER#g" \
        -e "s#@PREFIX_ROOT@#$PREFIX_ROOT#g" \
        -e "s#@PG_PORT@#$PG_PORT#g" -e "s#@VALKEY_PORT@#$VALKEY_PORT#g" "$1" > "$2"
    ! grep -q '@[A-Z_]*@' "$2" || die "$2 still has placeholders"
}
tmp="$(mktemp -d)"
for unit in txwtf-postgres.service txwtf-valkey.service txwtf-backup.service txwtf-backup.timer; do
    render "$HERE/$unit.in" "$tmp/$unit"
    sudo install -m 0644 "$tmp/$unit" "$UNIT_DIR/$unit"
done
rm -rf "$tmp"
sudo systemctl daemon-reload
sudo systemctl enable --now txwtf-postgres txwtf-valkey

for _ in $(seq 1 30); do
    "$PG_PREFIX/bin/pg_isready" -h 127.0.0.1 -p "$PG_PORT" -q && break
    sleep 2
done
"$PG_PREFIX/bin/pg_isready" -h 127.0.0.1 -p "$PG_PORT" || die "PostgreSQL did not come up"
export PGPASSWORD="$PG_PASSWORD"
if ! "$PG_PREFIX/bin/psql" -h 127.0.0.1 -p "$PG_PORT" -U "$PG_USER" -d postgres -tAc \
        "SELECT 1 FROM pg_database WHERE datname = '$PG_DB'" | grep -q 1; then
    log "creating database $PG_DB"
    "$PG_PREFIX/bin/createdb" -h 127.0.0.1 -p "$PG_PORT" -U "$PG_USER" "$PG_DB"
fi
"$VALKEY_PREFIX/bin/valkey-cli" -p "$VALKEY_PORT" ping | grep -q PONG || die "Valkey does not answer"
log "PostgreSQL $PG_VERSION on 127.0.0.1:$PG_PORT and Valkey $VALKEY_VERSION on 127.0.0.1:$VALKEY_PORT are up"

# --- 4. Daily dump ---
# txwtf-backup.service runs the `current` release's backup.sh, so its runs fail
# (and say so in the journal) until the first deploy.sh.
sudo systemctl enable --now txwtf-backup.timer
log "daily dumps: txwtf-backup.timer -> $STATE_DIR/backups"
