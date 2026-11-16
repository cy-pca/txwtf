#!/bin/bash
#
# TX.WTF production rollback (runs inside the cfos-00 production LXC).
#
# Each successful auto-deploy.sh run leaves a tagged image
# txwtf-backend:prod-<short-sha>. The currently-serving one is also tagged
# as txwtf-backend:prod. To roll back:
#
#   ./scripts/rollback-prod.sh                 # list candidates
#   ./scripts/rollback-prod.sh <short-sha>     # roll to prod-<short-sha>
#   ./scripts/rollback-prod.sh prod-<sha>      # also accepted
#
# The script:
#   1. confirms the target image exists locally
#   2. re-tags it as :prod
#   3. checks out the matching git sha (so on-disk source == running image)
#   4. recreates the backend container
#   5. waits for /health
#
# It does NOT run migrations or backups — rollback is meant to be the
# fastest way back to a known-good image. If the new commit ran a
# destructive migration, you must restore from the backup that
# auto-deploy.sh took.

set -euo pipefail

REPO_DIR="${REPO_DIR:-/root/txwtf}"
LOG_FILE="${LOG_FILE:-/var/log/txwtf-deploy.log}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:8086/health}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-120}"
IMAGE_REPO="txwtf-backend"
COMPOSE_FILE="docker-compose.production.yml"
ENV_FILE=".env.production"

cd "$REPO_DIR"

mkdir -p "$(dirname "$LOG_FILE")"
exec > >(tee -a "$LOG_FILE") 2>&1
ts() { date -u +"%Y-%m-%dT%H:%M:%SZ"; }
log() { echo "[$(ts)] $*"; }

list_candidates() {
    echo "available rollback targets (txwtf-backend:prod-*):"
    docker images "${IMAGE_REPO}" --format '  {{.Tag}}\t{{.CreatedSince}}\t{{.ID}}' \
        | awk '$1 ~ /^prod-/' \
        | sort
    echo
    echo "currently tagged as :prod ->"
    docker image inspect "${IMAGE_REPO}:prod" --format '  {{.Id}}' 2>/dev/null \
        || echo "  (no :prod tag set)"
}

if [[ $# -eq 0 ]]; then
    list_candidates
    exit 0
fi

TARGET="$1"
# Accept "abc1234" or "prod-abc1234"
if [[ "$TARGET" =~ ^prod- ]]; then
    TAG="$TARGET"
    SHORT_SHA="${TARGET#prod-}"
else
    SHORT_SHA="$TARGET"
    TAG="prod-${SHORT_SHA}"
fi

if ! [[ "$SHORT_SHA" =~ ^[0-9a-f]{7,40}$ ]]; then
    log "ERROR: invalid sha: $SHORT_SHA"
    exit 2
fi

if docker compose version &>/dev/null; then
    DC="docker compose"
else
    DC="docker-compose"
fi

log "===================================================================="
log "rollback starting: target=$TAG"
log "===================================================================="

if ! docker image inspect "${IMAGE_REPO}:${TAG}" >/dev/null 2>&1; then
    log "ERROR: image ${IMAGE_REPO}:${TAG} not found locally"
    list_candidates
    exit 1
fi

# Re-tag as :prod
log "retagging ${IMAGE_REPO}:prod -> ${IMAGE_REPO}:${TAG}"
docker tag "${IMAGE_REPO}:${TAG}" "${IMAGE_REPO}:prod"

# Try to also check out the matching sha so source on disk matches the
# running image. We won't fail rollback if the sha isn't in the local repo
# (e.g. force-pushed prod), just warn.
if FULL_SHA=$(git rev-parse --verify "${SHORT_SHA}^{commit}" 2>/dev/null); then
    if ! git diff --quiet || ! git diff --cached --quiet; then
        log "WARN: working tree dirty; not checking out $FULL_SHA"
    else
        log "checking out $FULL_SHA..."
        git -c advice.detachedHead=false checkout --quiet "$FULL_SHA"
    fi
else
    log "WARN: sha $SHORT_SHA not in local repo; image rolled back but source tree unchanged"
fi

export TXWTF_RELEASE="$TAG"
COMPOSE="$DC -f $COMPOSE_FILE --env-file $ENV_FILE"

log "recreating backend on ${IMAGE_REPO}:${TAG}..."
# --no-deps: rolling back the app must not also roll back infra. Without it,
# checking out a sha from before the Valkey switch would recreate the redis
# service on redis:7-alpine over Valkey's data (docs/VALKEY_MIGRATION.md).
$COMPOSE up -d --no-deps --force-recreate backend

log "waiting for health (timeout ${HEALTH_TIMEOUT}s)..."
deadline=$(( $(date +%s) + HEALTH_TIMEOUT ))
while (( $(date +%s) < deadline )); do
    if curl -fsS --max-time 3 "$HEALTH_URL" 2>/dev/null | grep -q '"healthy"'; then
        log "backend healthy after rollback"
        log "===================================================================="
        log "rollback SUCCESS: tag=$TAG"
        log "===================================================================="
        exit 0
    fi
    sleep 3
done

log "ERROR: backend failed to report healthy within ${HEALTH_TIMEOUT}s after rollback"
$COMPOSE logs --tail=80 backend || true
exit 1
