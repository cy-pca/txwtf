#!/bin/bash
# deploy.sh — deploy a txwtf-full release as the txwtf-backend systemd unit.
#
# txwtf-full is the backend (txwtf-cp312) and its web app (txwtf-spa) in one
# prefix; the unit serves the web app from it (TXWTF_WEB_DIR). One prefix holds
# both, so switching `current` deploys and rolls back both together
# (docs/roadmap/SPA_SPLIT.md).
#
# Runs on the host as the deploy account, from the live release's
# share/txwtf/deploy/ (an operator's deploy job runs
# /opt/txwtf/current/share/txwtf/deploy/deploy.sh <version>, for example over
# SSH behind a forced command), so the host keeps no source checkout: the
# backend, its interpreter and every dependency come from the cvcpkg bundle.
#   1. Installs cy-pca/txwtf-full==<version> into a fresh prefix under
#      $PREFIX_ROOT/releases/.
#   2. Imports txwtf with the bundle's interpreter, so a missing native
#      dependency fails before anything changes. Then hands over to the new
#      release's own deploy.sh, so a change to this script takes effect in the
#      release that ships it rather than one deploy later.
#   3. Dumps the database (backup.sh, label pre-deploy, newest 5 kept in
#      $STATE_DIR/backups), then runs the release's alembic migrations
#      (share/txwtf/alembic.ini) against the live database, as the compose
#      deploy does before its restart. A failed dump stops the deploy.
#   4. Renders the unit from the release's share/txwtf/deploy/, points
#      $PREFIX_ROOT/current at the release, restarts txwtf-backend and waits for
#      /health. On failure it points `current` back and restarts the old release.
#      (Migrations are not rolled back; they are written to be additive. The
#      step 3 dump is the way back from one that is not.)
#
# Host prerequisites: deploy/systemd/README.md (state directory, txwtf.env,
# install-services.sh, cvcpkg CLI, sudoers).
#
# Usage: deploy.sh <version> [<label>]
#   <version> is a txwtf-full version (a txwtf-cp312 one with
#   TXWTF_DEPLOY_COMPONENT=cy-pca/txwtf-cp312).
#   TXWTF_DEPLOY_SKIP_BACKUP=1   migrate without the step 3 dump (only when a
#                                fresh dump exists elsewhere, e.g. a cutover)
#   TXWTF_DEPLOY_COMPONENT=cy-pca/txwtf-cp312
#                                deploy the backend alone, without the web app
#                                (/app answers 404; the web app is served
#                                elsewhere, pointed here by its config.json)
#   TXWTF_DEPLOY_STAMP=<revision>
#                                for a database with tables but no
#                                alembic_version: the revision its schema
#                                matches, stamped before `upgrade head`. Such a
#                                database is refused without it (README.md,
#                                "An unstamped database")
#
# Moving a host to txwtf-full: a live release older than this script installs
# txwtf-cp312 and hands over too late, so run this release's deploy.sh itself
# once (deploy/systemd/README.md, "Moving to txwtf-full").
set -euo pipefail

VERSION="${1:?Usage: deploy.sh <version> [<label>]}"
LABEL="${2:-manual}"

STATE_DIR="${TXWTF_STATE_DIR:-/srv/txwtf}"
SERVICE_USER="${TXWTF_USER:-txwtf}"
PREFIX_ROOT="${TXWTF_PREFIX_ROOT:-/opt/txwtf}"
RELEASES="$PREFIX_ROOT/releases"
CURRENT="$PREFIX_ROOT/current"
KEEP_RELEASES=3
COMPONENT="${TXWTF_DEPLOY_COMPONENT:-cy-pca/txwtf-full}"
CVCPKG="${CVCPKG:-$HOME/.local/bin/cvcpkg}"
TOKEN_FILE="${TXWTF_TOKEN_FILE:-$HOME/.config/txwtf/cvcpkg-token}"
UNIT_DST="/etc/systemd/system/txwtf-backend.service"
DEPLOY_LOG="${TXWTF_DEPLOY_LOG:-$HOME/logs/txwtf-deploy.log}"

mkdir -p "$(dirname "$DEPLOY_LOG")" "$RELEASES"
log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$DEPLOY_LOG"; }
die() { log "ERROR: $*"; exit 1; }

log "=== Deploy started: $COMPONENT $VERSION ($LABEL) ==="
[[ "$VERSION" =~ ^[0-9][0-9A-Za-z.+-]*$ ]] || die "invalid version: $VERSION"
[[ "$LABEL" =~ ^[0-9A-Za-z._-]{1,40}$ ]] || die "invalid label: $LABEL"
[[ "$COMPONENT" == cy-pca/txwtf-full || "$COMPONENT" == cy-pca/txwtf-cp312 ]] \
    || die "invalid TXWTF_DEPLOY_COMPONENT: $COMPONENT"
[[ -x "$CVCPKG" ]] || die "cvcpkg CLI not found at $CVCPKG"
[[ -r "$STATE_DIR/txwtf.env" ]] || die "$STATE_DIR/txwtf.env missing"
PORT="$(sed -n 's/^TXWTF_BACKEND_PORT=//p' "$STATE_DIR/txwtf.env" | tail -n 1)"
PORT="${PORT:-8086}"

PREV_TARGET=""
if [[ -L "$CURRENT" ]]; then
    PREV_TARGET="$(readlink "$CURRENT")"
    [[ "$PREV_TARGET" == "$RELEASES"/* && -d "$PREV_TARGET" ]] || PREV_TARGET=""
fi
log "Previous release: ${PREV_TARGET:-none}"

# The unit templates come from the release itself; TXWTF_DEPLOY_TEMPLATES
# overrides that (the CI rehearsal, and the first deploy of a release built
# before share/txwtf/deploy existed).
templates_of() { echo "${TXWTF_DEPLOY_TEMPLATES:-$1/share/txwtf/deploy}"; }
# This script's own path, absolute (in_env runs commands from /); empty when
# it was read from stdin.
SELF=""
[[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]] && SELF="$(readlink -f "${BASH_SOURCE[0]}")"

if [[ -n "${TXWTF_DEPLOY_REEXEC:-}" ]]; then
    # Steps 1 and 2 ran in the deploy.sh that handed over (below).
    NEW="$TXWTF_DEPLOY_REEXEC"
    [[ "$NEW" == "$RELEASES"/* && -d "$NEW" && "$NEW" != "$(readlink -f "$CURRENT")" ]] \
        || die "TXWTF_DEPLOY_REEXEC is not a new release under $RELEASES: $NEW"
    log "continuing in $NEW's deploy.sh"
else
    # --- 1. Install ---
    NEW="$RELEASES/$VERSION-${LABEL:0:12}-$(date +%Y%m%d%H%M%S)"
    log "Installing $COMPONENT==$VERSION into $NEW"
    # cy-pca reads anonymously; a token file, if present, is still passed (for
    # a server that asks for one).
    token=""
    [[ -r "$TOKEN_FILE" ]] && token="$(cat "$TOKEN_FILE")"
    if ! CVCPKG_TOKEN="$token" "$CVCPKG" install "$COMPONENT==$VERSION" \
            --org cy-pca --prefix "$NEW" 2>&1 | tail -15 | tee -a "$DEPLOY_LOG"; then
        rm -rf "$NEW"
        die "cvcpkg install failed; nothing changed"
    fi
fi
# A txwtf-full release has the web app beside the backend. One handed over by
# an older deploy.sh (which installed txwtf-cp312 alone) does not: refuse it
# rather than deploy a backend with no web app.
if [[ "$COMPONENT" == cy-pca/txwtf-full ]] \
        && [[ ! -f "$NEW/share/txwtf-full/BUNDLE" || ! -f "$NEW/share/txwtf-spa/web/index.html" ]]; then
    rm -rf "$NEW"
    die "$NEW is not a txwtf-full release (no share/txwtf-full or share/txwtf-spa/web); nothing changed. Moving a host to txwtf-full: deploy/systemd/README.md"
fi
# What this release holds, for the deploy log and the caller (deploy-release.yml
# in cy-pca/ops puts this line in its job summary).
installed_version() {  # <package>: its version in $NEW, or "-"
    sed -n 's/^  version: //p' "$NEW/share/libcvc-deps/$1/manifest.yaml" 2>/dev/null | head -n 1 | grep . || echo -
}
log "versions: txwtf-full=$(installed_version txwtf-full) txwtf-cp312=$(installed_version txwtf-cp312) txwtf-spa=$(installed_version txwtf-spa)"
TEMPLATE="$(templates_of "$NEW")/txwtf-backend.service.in"
[[ -f "$TEMPLATE" ]] || { rm -rf "$NEW"; die "$NEW ships no share/txwtf/deploy (needs a release built with deploy/systemd)"; }
RUN_PATH="$NEW/bin:/usr/local/bin:/usr/bin:/bin"

if [[ -z "${TXWTF_DEPLOY_REEXEC:-}" ]]; then
    # --- 2. Import check, the way the unit runs it ---
    if ! (cd / && env -i PATH="$RUN_PATH" "$NEW/bin/python3.12" -I -c \
            'import txwtf, txwtf.api, txwtf.__main__; print("txwtf from", txwtf.__file__)' \
            2>&1 | tail -5 | tee -a "$DEPLOY_LOG"); then
        rm -rf "$NEW"
        die "import check failed; nothing changed"
    fi

    # The rest is the new release's business: hand over to its deploy.sh when
    # it has one that knows how to continue and it differs from this one. Not
    # when TXWTF_DEPLOY_TEMPLATES is set: that run tests these scripts (the CI
    # rehearsal) against whatever release it installs.
    target_sh="$NEW/share/txwtf/deploy/deploy.sh"
    if [[ -z "${TXWTF_DEPLOY_TEMPLATES:-}" && -f "$target_sh" ]] \
            && grep -q 'TXWTF_DEPLOY_REEXEC' "$target_sh" \
            && ! { [[ -n "$SELF" && -f "$SELF" ]] && cmp -s "$SELF" "$target_sh"; }; then
        log "handing over to $target_sh"
        exec env TXWTF_DEPLOY_REEXEC="$NEW" bash "$target_sh" "$VERSION" "$LABEL"
    fi
fi

# --- 3. Migrations ---
# txwtf.env is systemd's EnvironmentFile format: KEY=VALUE taken literally
# (no expansion), a value wrapped in matching quotes losing them. So it is read
# line by line here the same way, never sourced: a password with `$` or a space
# would not survive the shell.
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
in_env() {  # run a command the way the unit would: its defaults, txwtf.env, its PATH
    (cd / \
        && export TXWTF_STORAGE_PATH="$STATE_DIR/data/uploads" \
                  GEOIP_DATABASE_PATH="$STATE_DIR/data/geoip/GeoLite2-City.mmdb" \
        && load_env "$STATE_DIR/txwtf.env" && PATH="$RUN_PATH" "$@")
}
alembic() { in_env "$NEW/bin/python3.12" -I -m alembic -c "$NEW/share/txwtf/alembic.ini" "$@"; }
fail_migrations() { rm -rf "$NEW"; die "migrations failed; still on ${PREV_TARGET:-the previous release}"; }

# The migrations start from an existing schema, so a database is classified
# first (scripts/run-production.sh and docs/PRODUCTION_DEPLOYMENT.md do the
# same): an empty one is created at this release's schema by `txwtf init-db`
# and stamped `head`; tables without alembic_version are stamped
# $TXWTF_DEPLOY_STAMP; then `upgrade head` either way.
#
# Tables without alembic_version may predate the migrations (initial_baseline),
# or may have come from `txwtf init-db` (create_all) at any later version, which
# never stamps. Stamping initial_baseline on the second kind re-runs migrations
# whose changes are already there: dev.tx.wtf's database (create_all at k4l5m6)
# got through t9u0v3 that way, committing each, then failed at a1b2c3
# ("ownershipledger" already exists), half-migrated. So the operator names the
# revision, and without one such a database is refused before anything runs.
DB_STATE="$(in_env "$NEW/bin/python3.12" -I - <<'PY' 2>>"$DEPLOY_LOG"
import asyncio, os
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import create_async_engine
async def main():
    engine = create_async_engine(os.environ["TXWTF_DB_URL"])
    async with engine.connect() as conn:
        names = await conn.run_sync(lambda c: inspect(c).get_table_names())
    await engine.dispose()
    print("versioned" if "alembic_version" in names else "legacy" if "user" in names else "empty")
asyncio.run(main())
PY
)" || fail_migrations
log "database: $DB_STATE"
STAMP="${TXWTF_DEPLOY_STAMP:-}"
if [[ "$DB_STATE" == legacy ]]; then
    if [[ -z "$STAMP" ]]; then
        rm -rf "$NEW"
        die "the database has tables but no alembic_version; nothing changed. Find the revision its schema matches and run again with TXWTF_DEPLOY_STAMP=<revision> (initial_baseline only for a schema from before the migrations; deploy/systemd/README.md, \"An unstamped database\")"
    fi
    [[ "$STAMP" =~ ^[0-9A-Za-z_]{1,64}$ ]] || { rm -rf "$NEW"; die "invalid TXWTF_DEPLOY_STAMP: $STAMP"; }
elif [[ -n "$STAMP" ]]; then
    log "TXWTF_DEPLOY_STAMP ignored: the database is $DB_STATE"
fi

# The dump before migrating (an empty database has nothing to keep). backup.sh
# comes from the release's templates, or from beside this script when the
# release is older than backup.sh.
backup_script() {
    local c
    for c in "$(templates_of "$NEW")/backup.sh" "${SELF:+$(dirname "$SELF")/backup.sh}"; do
        [[ -n "$c" && -f "$c" ]] && { echo "$c"; return 0; }
    done
    return 1
}
if [[ "$DB_STATE" != empty ]]; then
    if [[ "${TXWTF_DEPLOY_SKIP_BACKUP:-}" == 1 ]]; then
        log "WARNING: TXWTF_DEPLOY_SKIP_BACKUP=1: migrating without a pre-deploy dump"
    else
        BACKUP_SH="$(backup_script)" || { rm -rf "$NEW"; die "no backup.sh to dump the database with; nothing changed"; }
        if ! in_env env TXWTF_STATE_DIR="$STATE_DIR" TXWTF_SERVICES_ROOT="$PREFIX_ROOT/services" \
                TXWTF_BACKUP_KEEP=5 bash "$BACKUP_SH" pre-deploy 2>&1 | tail -5 | tee -a "$DEPLOY_LOG"; then
            rm -rf "$NEW"
            die "pre-deploy dump failed; nothing changed"
        fi
    fi
fi

case "$DB_STATE" in
    empty)
        # init-db also writes the default avatar into TXWTF_STORAGE_PATH, which
        # belongs to the service user, so it runs as that user. This happens
        # once, on a new host's first deploy (a migrated database is never
        # empty), and needs `sudo -u <service user>` with the environment kept.
        # From $STATE_DIR/data: init-db writes the avatar to <cwd>/uploads/global
        # (txwtf.core.create_default_global_avatar ignores TXWTF_STORAGE_PATH),
        # and <cwd>/uploads is TXWTF_STORAGE_PATH there.
        log "txwtf init-db as $SERVICE_USER (fresh database), then alembic stamp head"
        if ! { in_env sudo --preserve-env=PATH,TXWTF_DB_URL,TXWTF_ROOT_PASSWORD,TXWTF_STORAGE_PATH,GEOIP_DATABASE_PATH \
                    -u "$SERVICE_USER" env --chdir="$STATE_DIR/data" \
                    "$NEW/bin/python3.12" -I -m txwtf init-db \
                && alembic stamp head; } 2>&1 | tail -20 | tee -a "$DEPLOY_LOG"; then
            fail_migrations
        fi ;;
    legacy)
        log "alembic stamp $STAMP (tables without migration tracking; TXWTF_DEPLOY_STAMP)"
        if ! alembic stamp "$STAMP" 2>&1 | tail -5 | tee -a "$DEPLOY_LOG"; then
            fail_migrations
        fi ;;
    versioned) ;;
    *) fail_migrations ;;
esac
log "alembic upgrade head"
if ! alembic upgrade head 2>&1 | tail -20 | tee -a "$DEPLOY_LOG"; then
    fail_migrations
fi

# --- 4. Switch, restart, verify ---
render_unit() {  # release whose template to render; the unit runs `current`
    # Rendered to one fixed path, so the sudoers rule for `install` can name it.
    local t
    t="$(templates_of "$1")/txwtf-backend.service.in"
    local out="$PREFIX_ROOT/units/txwtf-backend.service"
    [[ -f "$t" ]] || return 1
    mkdir -p "$PREFIX_ROOT/units"
    sed -e "s#@PREFIX@#$CURRENT#g" -e "s#@STATE_DIR@#$STATE_DIR#g" \
        -e "s#@USER@#$SERVICE_USER#g" "$t" > "$out.new"
    if grep -q '@[A-Z_]*@' "$out.new"; then return 1; fi
    mv -f "$out.new" "$out"
    sudo install -m 0644 "$out" "$UNIT_DST"
    sudo systemctl daemon-reload
}
switch_to() {
    ln -sfn "$1" "$CURRENT.next"
    mv -Tf "$CURRENT.next" "$CURRENT"
}
healthy() {
    for _ in $(seq 1 24); do
        sleep 5
        systemctl is-active --quiet txwtf-backend || continue
        curl -sf -m 5 -o /dev/null "http://127.0.0.1:$PORT/health" && return 0
    done
    return 1
}

render_unit "$NEW" || { rm -rf "$NEW"; die "could not render the backend unit"; }
switch_to "$NEW"
log "current -> $NEW"
sudo systemctl enable txwtf-backend >/dev/null 2>&1 || true
sudo systemctl restart txwtf-backend

if healthy; then
    log "=== Deploy SUCCESS: $COMPONENT $VERSION ($LABEL) ==="
else
    log "WARNING: txwtf-backend unhealthy; rolling back"
    if [[ -n "$PREV_TARGET" ]]; then
        switch_to "$PREV_TARGET"
        render_unit "$PREV_TARGET" || log "WARNING: $PREV_TARGET has no unit template; keeping the new unit"
        log "current -> $PREV_TARGET"
    fi
    sudo systemctl restart txwtf-backend || true
    log "=== Deploy FAILED: rolled back to ${PREV_TARGET:-no previous release} ==="
    exit 1
fi

# --- 5. Keep the newest $KEEP_RELEASES releases (never the live one) ---
live="$(readlink -f "$CURRENT")"
ls -1dt "$RELEASES"/*/ 2>/dev/null | sed 's#/$##' | tail -n +$((KEEP_RELEASES + 1)) | while read -r old; do
    [[ "$old" == "$live" ]] && continue
    log "pruning $old"
    rm -rf "$old"
done
