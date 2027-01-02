#!/bin/bash
#
# TX.WTF Production Deployment Script
#
# This script deploys TX.WTF in a production configuration with:
# - PostgreSQL 16 with persistence and optimized settings
# - Valkey 9 (Redis-compatible) with AOF persistence
# - TX.WTF backend with health checks and auto-restart
#
# Usage:
#   ./scripts/deploy-production.sh                 # Start production stack
#   ./scripts/deploy-production.sh --build        # Rebuild and start
#   ./scripts/deploy-production.sh --down         # Stop all services
#   ./scripts/deploy-production.sh --logs         # View logs
#   ./scripts/deploy-production.sh --status       # Show service status
#   ./scripts/deploy-production.sh --backup       # Create database backup
#   ./scripts/deploy-production.sh --migrate      # Run database migrations
#   ./scripts/deploy-production.sh --shell        # Shell into backend container
#

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
COMPOSE_FILE="$PROJECT_DIR/docker-compose.production.yml"
COMPOSE_SEAWEEDFS_FILE="$PROJECT_DIR/docker-compose.production-seaweedfs.yml"
ENV_FILE="$PROJECT_DIR/.env.production"
ENV_EXAMPLE="$PROJECT_DIR/.env.production.example"
BACKUP_DIR="$PROJECT_DIR/backups"

# How many of the most recent postgres backups to keep. Older ones are pruned
# after each new backup so the build context / disk doesn't fill up over time.
# Override with BACKUP_RETENTION in the environment.
BACKUP_RETENTION="${BACKUP_RETENTION:-14}"

# Release tag to pin this deployment to. Override with --release TAG or by
# setting TXWTF_RELEASE in the environment / .env.production.
TXWTF_RELEASE="${TXWTF_RELEASE:-v0.3.0}"
SKIP_CHECKOUT=false

# SeaweedFS S3 support (docker-compose.production-seaweedfs.yml)
USE_SEAWEEDFS=false
SEAWEEDFS_S3_CONFIG_FILE="${SEAWEEDFS_S3_CONFIG:-$PROJECT_DIR/seaweedfs/s3.production.json}"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
MAGENTA='\033[0;35m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color
BOLD='\033[1m'

# Logging functions
log_info() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

log_success() {
    echo -e "${GREEN}[SUCCESS]${NC} $1"
}

log_warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

log_prod() {
    echo -e "${MAGENTA}[PRODUCTION]${NC} $1"
}

# Print banner
print_banner() {
    echo -e "${CYAN}${BOLD}"
    cat << 'EOF'
  _______ __   __ __          _______ ______ 
 |__   __|\ \ / / \ \        / /_   _|  ____|
    | | _  \ V /   \ \  /\  / /  | | | |__   
    | || |  > <     \ \/  \/ /   | | |  __|  
    | || |_/ . \     \  /\  /   _| |_| |     
    |_||__/_/ \_\     \/  \/   |_____|_|     
                                              
    Production Deployment
EOF
    echo -e "${NC}"
}

# Check for required dependencies
check_dependencies() {
    log_info "Checking dependencies..."
    
    if ! command -v docker &> /dev/null; then
        log_error "Docker is not installed or not in PATH"
        exit 1
    fi
    
    if docker compose version &> /dev/null; then
        DOCKER_COMPOSE="docker compose"
    elif command -v docker-compose &> /dev/null; then
        DOCKER_COMPOSE="docker-compose"
    else
        log_error "Docker Compose is not installed"
        exit 1
    fi
    
    log_info "Using: $DOCKER_COMPOSE"
}

# Check if environment file exists
check_env_file() {
    if [ ! -f "$ENV_FILE" ]; then
        log_error "Production environment file not found: $ENV_FILE"
        echo ""
        log_info "Create it from the example:"
        echo "  cp $ENV_EXAMPLE $ENV_FILE"
        echo ""
        log_info "Then update the following values:"
        echo "  - POSTGRES_PASSWORD (generate with: openssl rand -hex 32)"
        echo "  - TXWTF_JWT_SECRET (generate with: openssl rand -hex 32)"
        echo ""
        exit 1
    fi
    
    # Check for placeholder values on uncommented lines only (so commented
    # examples like ``# FOO=CHANGE_ME_...`` don't trip us up).
    if grep -qE '^[[:space:]]*[^#[:space:]].*CHANGE_ME' "$ENV_FILE"; then
        log_error "Environment file contains placeholder values!"
        log_warn "Please update POSTGRES_PASSWORD and TXWTF_JWT_SECRET in $ENV_FILE"
        echo ""
        log_info "Generate secure values with:"
        echo "  openssl rand -hex 32"
        echo ""
        exit 1
    fi
    
    log_success "Environment file validated"
}

# Get the compose command with appropriate files
get_compose_cmd() {
    # Export TXWTF_RELEASE so docker compose can interpolate it for image tag + build args
    export TXWTF_RELEASE
    if [ "$USE_SEAWEEDFS" = true ]; then
        echo "$DOCKER_COMPOSE -f $COMPOSE_FILE -f $COMPOSE_SEAWEEDFS_FILE --env-file $ENV_FILE"
    else
        echo "$DOCKER_COMPOSE -f $COMPOSE_FILE --env-file $ENV_FILE"
    fi
}

# Create required directories
create_directories() {
    mkdir -p "$BACKUP_DIR/postgres"
    mkdir -p "$BACKUP_DIR/redis"
    mkdir -p "$BACKUP_DIR/uploads"
    log_info "Created backup directories"
}

# Build the backend image
build_backend() {
    log_info "Building production backend image (release: ${TXWTF_RELEASE})..."
    local compose_cmd=$(get_compose_cmd)
    TXWTF_RELEASE="$TXWTF_RELEASE" $compose_cmd build --no-cache \
        --build-arg "TXWTF_RELEASE=${TXWTF_RELEASE}" backend
    log_success "Backend image built successfully (tagged txwtf-backend:${TXWTF_RELEASE})"
}

# Check out the release tag from git so the build context matches the pin.
# Skipped when:
#   - SKIP_CHECKOUT is true (--no-checkout flag)
#   - TXWTF_RELEASE is empty or set to "master"/"HEAD" (dev/staging mode)
#   - the working tree is dirty (refuse to clobber uncommitted changes)
checkout_release() {
    if [ "$SKIP_CHECKOUT" = true ]; then
        log_warn "Skipping git checkout (--no-checkout); building from current working tree"
        return 0
    fi
    case "$TXWTF_RELEASE" in
        ""|master|main|HEAD)
            log_warn "TXWTF_RELEASE=${TXWTF_RELEASE:-<empty>} — not pinning to a tag (dev/staging mode)"
            return 0
            ;;
    esac

    if ! command -v git &> /dev/null; then
        log_warn "git not available; cannot pin to ${TXWTF_RELEASE}, building from current tree"
        return 0
    fi
    if [ ! -d "$PROJECT_DIR/.git" ]; then
        log_warn "Not a git checkout; cannot pin to ${TXWTF_RELEASE}, building from current tree"
        return 0
    fi

    # Refuse to checkout over uncommitted changes
    if ! git -C "$PROJECT_DIR" diff --quiet || ! git -C "$PROJECT_DIR" diff --cached --quiet; then
        log_error "Working tree has uncommitted changes; refusing to check out ${TXWTF_RELEASE}"
        log_info "Commit/stash your changes, or re-run with --no-checkout to build from the current tree"
        exit 1
    fi

    log_info "Fetching tags from origin..."
    git -C "$PROJECT_DIR" fetch --tags --quiet origin || log_warn "git fetch failed; using local tags"

    if ! git -C "$PROJECT_DIR" rev-parse --verify "refs/tags/${TXWTF_RELEASE}" >/dev/null 2>&1; then
        log_error "Release tag ${TXWTF_RELEASE} not found in this repository"
        log_info "Available tags:"
        git -C "$PROJECT_DIR" tag -l | tail -10 | sed 's/^/    /'
        exit 1
    fi

    local current
    current=$(git -C "$PROJECT_DIR" rev-parse HEAD)
    local target
    target=$(git -C "$PROJECT_DIR" rev-parse "refs/tags/${TXWTF_RELEASE}^{commit}")
    if [ "$current" = "$target" ]; then
        log_success "Already on release ${TXWTF_RELEASE} (${target:0:7})"
        return 0
    fi

    log_info "Checking out release ${TXWTF_RELEASE} (${target:0:7})..."
    git -C "$PROJECT_DIR" -c advice.detachedHead=false checkout "refs/tags/${TXWTF_RELEASE}"
    log_success "Checked out ${TXWTF_RELEASE}"
}

# Start infrastructure (PostgreSQL and Redis)
start_infrastructure() {
    local compose_cmd=$(get_compose_cmd)
    local services="postgres redis"
    
    if [ "$USE_SEAWEEDFS" = true ]; then
        log_info "Starting infrastructure services (PostgreSQL, Redis, SeaweedFS)..."
        services="postgres redis seaweedfs"
    else
        log_info "Starting infrastructure services (PostgreSQL, Redis)..."
    fi
    
    $compose_cmd up -d $services
    
    log_info "Waiting for services to be healthy..."
    local max_wait=120
    local waited=0
    
    while [ $waited -lt $max_wait ]; do
        local postgres_healthy=$($compose_cmd ps postgres 2>/dev/null | grep -c "healthy" || echo "0")
        local redis_healthy=$($compose_cmd ps redis 2>/dev/null | grep -c "healthy" || echo "0")
        
        if [ "$postgres_healthy" -ge 1 ] && [ "$redis_healthy" -ge 1 ]; then
            if [ "$USE_SEAWEEDFS" = true ]; then
                local seaweedfs_healthy=$($compose_cmd ps seaweedfs 2>/dev/null | grep -c "healthy" || echo "0")
                if [ "$seaweedfs_healthy" -ge 1 ]; then
                    log_success "Infrastructure services are healthy (including SeaweedFS)"
                    return 0
                fi
            else
                log_success "Infrastructure services are healthy"
                return 0
            fi
        fi
        
        sleep 2
        waited=$((waited + 2))
        echo -n "."
    done
    
    echo ""
    log_error "Timeout waiting for services to become healthy"
    $compose_cmd logs postgres redis
    exit 1
}

# Run database migrations
run_migrations() {
    log_info "Running database migrations..."
    local compose_cmd=$(get_compose_cmd)
    
    # alembic.ini lives at the repo root; the migration scripts live under
    # migrations/. This used to look for migrations/alembic.ini, which has
    # never existed, so the check was always false and every deploy through
    # this script silently skipped its migrations while reporting success.
    if [ -f "$PROJECT_DIR/alembic.ini" ]; then
        $compose_cmd exec backend python -m alembic upgrade head
        log_success "Database migrations completed"
    else
        # Not a warning: a deploy that cannot migrate should not continue and
        # then fail later with a missing column.
        log_error "alembic.ini not found at $PROJECT_DIR - refusing to deploy without migrations"
        return 1
    fi
}

# Check if database is already initialized
check_db_initialized() {
    log_info "Checking if database is already initialized..."
    
    # Source env file for credentials
    source "$ENV_FILE" 2>/dev/null || true
    
    # Check if the users table exists and has at least the system user
    local result=$(docker exec txwtf-prod-postgres psql \
        -U "${POSTGRES_USER:-txwtf}" \
        -d "${POSTGRES_DB:-txwtf}" \
        -tAc "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'users';" 2>/dev/null || echo "0")
    
    if [ "$result" = "1" ]; then
        # Table exists, check if there's a root user
        local user_count=$(docker exec txwtf-prod-postgres psql \
            -U "${POSTGRES_USER:-txwtf}" \
            -d "${POSTGRES_DB:-txwtf}" \
            -tAc "SELECT COUNT(*) FROM users WHERE username = '${TXWTF_ROOT_USERNAME:-root}';" 2>/dev/null || echo "0")
        
        if [ "$user_count" -ge 1 ]; then
            return 0  # Already initialized
        fi
    fi
    
    return 1  # Not initialized
}

# Initialize database with root user
init_database() {
    local force="${1:-false}"
    
    log_info "Initializing database..."
    
    # Source env file for credentials
    source "$ENV_FILE" 2>/dev/null || true
    
    # Check if root password is set
    if [ -z "${TXWTF_ROOT_PASSWORD:-}" ] || [ "${TXWTF_ROOT_PASSWORD:-}" = "CHANGE_ME_USE_OPENSSL_RAND_HEX_16" ]; then
        log_error "TXWTF_ROOT_PASSWORD not set or using placeholder value!"
        log_warn "Please set a secure password in $ENV_FILE"
        echo ""
        log_info "Generate a secure password with:"
        echo "  openssl rand -hex 16"
        echo ""
        exit 1
    fi
    
    # Check if already initialized (unless force flag is set)
    if [ "$force" != "true" ]; then
        if check_db_initialized; then
            log_success "Database is already initialized"
            log_info "Root user '${TXWTF_ROOT_USERNAME:-root}' already exists"
            log_info "Use --init-db --force to re-initialize (WARNING: this will reset the database!)"
            return 0
        fi
    fi
    
    # Build force flag for init-db command
    local force_flag=""
    if [ "$force" = "true" ]; then
        log_warn "Force flag set - this will drop and recreate all tables!"
        read -p "Are you sure you want to continue? (yes/no): " confirm
        if [ "$confirm" != "yes" ]; then
            log_info "Aborted."
            exit 0
        fi
        force_flag="--force"
    fi
    
    log_info "Running init-db with root user '${TXWTF_ROOT_USERNAME:-root}'..."
    
    # Run init-db inside the backend container
    local compose_cmd=$(get_compose_cmd)
    $compose_cmd run --rm backend python -m txwtf init-db \
        --root-username="${TXWTF_ROOT_USERNAME:-root}" \
        --root-password="${TXWTF_ROOT_PASSWORD}" \
        --root-email="${TXWTF_ROOT_EMAIL:-admin@example.com}" \
        $force_flag
    
    if [ $? -eq 0 ]; then
        log_success "Database initialized successfully"
        log_info "Root user: ${TXWTF_ROOT_USERNAME:-root}"
        log_info "Root email: ${TXWTF_ROOT_EMAIL:-admin@example.com}"
    else
        log_error "Database initialization failed"
        exit 1
    fi
}

# Start the backend service
start_backend() {
    log_info "Starting backend service..."
    local compose_cmd=$(get_compose_cmd)
    $compose_cmd up -d backend
    
    log_info "Waiting for backend to be healthy..."
    local max_wait=120
    local waited=0
    
    while [ $waited -lt $max_wait ]; do
        local backend_healthy=$($compose_cmd ps backend 2>/dev/null | grep -c "healthy" || echo "0")
        
        if [ "$backend_healthy" -ge 1 ]; then
            log_success "Backend is healthy and ready"
            return 0
        fi
        
        sleep 3
        waited=$((waited + 3))
        echo -n "."
    done
    
    echo ""
    log_warn "Backend health check timed out (this may be normal during initial startup)"
    log_info "Check logs with: $0 --logs backend"
}

# Full deployment
deploy() {
    local do_build="${1:-false}"
    
    print_banner
    check_dependencies
    check_env_file
    create_directories
    checkout_release
    
    log_prod "Release pinned: ${TXWTF_RELEASE}"
    
    if [ "$do_build" = true ]; then
        build_backend
    fi
    
    # Build if image for this release doesn't exist
    if ! docker images "txwtf-backend:${TXWTF_RELEASE}" --format '{{.Repository}}:{{.Tag}}' | grep -q "txwtf-backend:${TXWTF_RELEASE}"; then
        log_info "No image found for txwtf-backend:${TXWTF_RELEASE}, building..."
        build_backend
    fi
    
    start_infrastructure
    start_backend
    
    echo ""
    log_prod "=========================================="
    log_prod "  TX.WTF Production Deployment Complete"
    log_prod "=========================================="
    echo ""
    log_info "Backend running at: http://127.0.0.1:8086"
    log_info "API documentation: http://127.0.0.1:8086/docs"
    echo ""
    log_info "Useful commands:"
    echo "  View logs:     $0 --logs"
    echo "  Check status:  $0 --status"
    echo "  Create backup: $0 --backup"
    echo "  Stop services: $0 --down"
    echo ""
    log_warn "Remember to configure your reverse proxy (Apache2/Nginx)"
    log_info "See docs/PRODUCTION_DEPLOYMENT.md for reverse proxy setup"
}

# Stop all services
stop_services() {
    log_info "Stopping production services..."
    local compose_cmd=$(get_compose_cmd)
    $compose_cmd down
    log_success "All services stopped"
}

# Show logs
show_logs() {
    local service="${1:-}"
    local compose_cmd=$(get_compose_cmd)
    
    if [ -n "$service" ]; then
        $compose_cmd logs -f "$service"
    else
        $compose_cmd logs -f
    fi
}

# Show service status
show_status() {
    log_info "Service status:"
    echo ""
    local compose_cmd=$(get_compose_cmd)
    $compose_cmd ps
    echo ""
    
    # Show resource usage
    log_info "Resource usage:"
    local containers="txwtf-prod-postgres txwtf-prod-redis txwtf-prod-backend"
    if [ "$USE_SEAWEEDFS" = true ]; then
        containers="$containers txwtf-prod-seaweedfs"
    fi
    docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.NetIO}}" \
        $containers 2>/dev/null || true
}

# Backup database
backup_database() {
    local timestamp=$(date +%Y%m%d_%H%M%S)
    local backup_file="$BACKUP_DIR/postgres/txwtf_${timestamp}.sql"
    
    log_info "Creating database backup..."
    
    # Source env file for credentials
    source "$ENV_FILE" 2>/dev/null || true
    
    docker exec txwtf-prod-postgres pg_dump \
        -U "${POSTGRES_USER:-txwtf}" \
        -d "${POSTGRES_DB:-txwtf}" \
        --no-owner \
        --no-privileges \
        > "$backup_file"
    
    gzip "$backup_file"
    
    log_success "Backup created: ${backup_file}.gz"
    
    # Show backup size
    local size=$(du -h "${backup_file}.gz" | cut -f1)
    log_info "Backup size: $size"

    # Prune old backups, keeping only the most recent $BACKUP_RETENTION. This
    # prevents the backups/postgres dir from growing without bound (which both
    # fills the disk and bloats the docker build context).
    if [[ "$BACKUP_RETENTION" -gt 0 ]]; then
        local pruned=0
        while IFS= read -r old; do
            [[ -z "$old" ]] && continue
            rm -f -- "$old" && pruned=$((pruned + 1))
        done < <(ls -1t "$BACKUP_DIR/postgres/"*.sql.gz 2>/dev/null | tail -n +$((BACKUP_RETENTION + 1)))
        if [[ "$pruned" -gt 0 ]]; then
            log_info "Pruned $pruned old backup(s), keeping newest $BACKUP_RETENTION"
        fi
    fi

    # List recent backups
    log_info "Recent backups:"
    ls -lh "$BACKUP_DIR/postgres/"*.gz 2>/dev/null | tail -5
}

# Print a database backup's SQL, decompressing a .gz one
read_backup() {
    if [[ "$1" == *.gz ]]; then
        gunzip -c -- "$1"
    else
        cat -- "$1"
    fi
}

# Restore database from backup
restore_database() {
    local backup_file="$1"

    if [ -z "$backup_file" ]; then
        log_error "No backup file specified"
        echo ""
        log_info "Available backups:"
        ls -lh "$BACKUP_DIR/postgres/"*.gz 2>/dev/null | tail -10
        echo ""
        log_info "Usage: $0 --restore-db <backup_file>"
        exit 1
    fi

    if [ ! -f "$backup_file" ]; then
        log_error "Backup file not found: $backup_file"
        exit 1
    fi

    # Read the whole backup before anything changes. A truncated one would
    # load part of the data and commit it (psql ends a COPY at the end of its
    # input). A plain pg_dump writes this line last, followed only by
    # \unrestrict from pg_dump 16.10 and 17.6 on, and gunzip fails on a
    # truncated .gz.
    log_info "Checking the backup..."
    local backup_tail
    if ! backup_tail=$(set -o pipefail; read_backup "$backup_file" | tail -n 5) \
        || ! grep -qx -- '-- PostgreSQL database dump complete' <<< "$backup_tail"; then
        log_error "Not a complete pg_dump backup (plain SQL, as --backup writes): $backup_file"
        exit 1
    fi

    log_warn "This will replace everything in the database with the backup's contents!"
    read -p "Are you sure you want to continue? (yes/no): " confirm
    if [ "$confirm" != "yes" ]; then
        log_info "Aborted."
        exit 0
    fi

    log_info "Restoring database from: $backup_file"

    # Source env file for credentials
    source "$ENV_FILE" 2>/dev/null || true

    # Stop the backend for the restore. Left running, it would read and write
    # a half-restored database, and keep serving the settings it held before
    # (txwtf/core/settings.py) until its next reconcile.
    local compose_cmd=$(get_compose_cmd)
    local backend_was_running=false
    if [ "$(docker inspect -f '{{.State.Running}}' txwtf-prod-backend 2>/dev/null)" = "true" ]; then
        backend_was_running=true
        log_info "Stopping the backend for the restore..."
        $compose_cmd stop backend
    fi

    # Empty the public schema, then load the backup, all in one transaction.
    # The backup has no DROP statements (pg_dump without --clean). Loaded over
    # the current tables, every CREATE fails, a COPY whose rows collide fails,
    # the other COPYs add the backup's rows to the current ones, and psql
    # still exits 0. With ON_ERROR_STOP the first error rolls everything back,
    # the drop included. The schema is made again as initdb makes it on
    # PostgreSQL 15+ (owned by the database owner, USAGE for everyone).
    # lock_timeout (the drop's; the backup sets its own) fails the restore
    # rather than waiting on another connection's lock, and
    # client_min_messages leaves out the drop's list of every table.
    # Keeping psql's status: set -e would exit here.
    local status=0
    read_backup "$backup_file" | docker exec -i txwtf-prod-postgres psql \
        -X --quiet --output=/dev/null --single-transaction -v ON_ERROR_STOP=1 \
        -U "${POSTGRES_USER:-txwtf}" \
        -d "${POSTGRES_DB:-txwtf}" \
        -c "SET lock_timeout = '1min'" \
        -c 'SET client_min_messages = warning' \
        -c 'DROP SCHEMA public CASCADE' \
        -c 'CREATE SCHEMA public AUTHORIZATION pg_database_owner' \
        -c 'GRANT USAGE ON SCHEMA public TO PUBLIC' \
        -c "COMMENT ON SCHEMA public IS 'standard public schema'" \
        -f - || status=$?

    if [ "$status" -eq 0 ]; then
        log_success "Database restored successfully"
    else
        log_error "Database restore failed; it ran as one transaction, so the database is unchanged"
        if [ "$backend_was_running" = true ]; then
            log_warn "The backend is still stopped; check the database, then: $compose_cmd up -d backend"
        fi
        exit 1
    fi

    if [ "$backend_was_running" = true ]; then
        start_backend
    fi
}

# Detect storage backend from environment
detect_storage_backend() {
    # Source env file for configuration
    source "$ENV_FILE" 2>/dev/null || true
    
    local backend="${TXWTF_STORAGE_BACKEND:-filesystem}"
    echo "$backend"
}

# Backup uploaded files - filesystem backend
backup_files_filesystem() {
    local timestamp="$1"
    local backup_file="$BACKUP_DIR/uploads/txwtf_uploads_${timestamp}.tar.gz"
    
    log_info "Backing up filesystem storage..."
    
    # Check if uploads volume has data
    local file_count=$(docker exec txwtf-prod-backend find /app/uploads -type f 2>/dev/null | wc -l || echo "0")
    
    if [ "$file_count" -eq 0 ]; then
        log_warn "No files found in uploads directory"
        return 0
    fi
    
    log_info "Found $file_count files to backup"
    
    # Create tar archive from container
    docker exec txwtf-prod-backend tar -czf - -C /app uploads | cat > "$backup_file"
    
    if [ $? -eq 0 ]; then
        local size=$(du -h "$backup_file" | cut -f1)
        log_success "Filesystem backup created: $backup_file"
        log_info "Backup size: $size"
    else
        log_error "Filesystem backup failed"
        rm -f "$backup_file"
        exit 1
    fi
}

# Run rclone inside the backend container against the S3 bucket.
#
# The remote "txwtfs3" exists only as RCLONE_CONFIG_TXWTFS3_* environment
# variables of this one `docker exec`, and RCLONE_CONFIG is empty (rclone's
# in-memory configuration), so no rclone.conf holding the keys is ever
# written. The keys are passed by name (`-e VAR` takes the value from this
# script's environment), so they are not on the docker command line either.
#   usage: backend_rclone <endpoint> <access_key> <secret_key> <region> rclone ARGS...
backend_rclone() {
    local endpoint="$1" access_key="$2" secret_key="$3" region="$4"
    shift 4
    RCLONE_CONFIG_TXWTFS3_ACCESS_KEY_ID="$access_key" \
    RCLONE_CONFIG_TXWTFS3_SECRET_ACCESS_KEY="$secret_key" \
    docker exec \
        -e RCLONE_CONFIG= \
        -e RCLONE_CONFIG_TXWTFS3_TYPE=s3 \
        -e RCLONE_CONFIG_TXWTFS3_PROVIDER=Other \
        -e RCLONE_CONFIG_TXWTFS3_ENDPOINT="$endpoint" \
        -e RCLONE_CONFIG_TXWTFS3_REGION="$region" \
        -e RCLONE_CONFIG_TXWTFS3_FORCE_PATH_STYLE=true \
        -e RCLONE_CONFIG_TXWTFS3_NO_CHECK_BUCKET=true \
        -e RCLONE_CONFIG_TXWTFS3_ACCESS_KEY_ID \
        -e RCLONE_CONFIG_TXWTFS3_SECRET_ACCESS_KEY \
        txwtf-prod-backend "$@"
}

# rclone is optional in the backend image: install the official static binary
# (https://rclone.org/install/) or the cvcpkg `rclone` package into it.
backend_has_rclone() {
    docker exec txwtf-prod-backend sh -c 'command -v rclone' &>/dev/null
}

s3_tool_missing_help() {
    log_error "Neither rclone nor the AWS CLI is available in the txwtf-prod-backend container"
    log_info "Install rclone (MIT) in the backend image, e.g. the static binary from https://rclone.org/install/"
    log_info "  or the cvcpkg package: cvcpkg install rclone --prefix /usr/local"
    log_info "Or install the AWS CLI: pip install awscli"
}

# Backup uploaded files - S3 backend
backup_files_s3() {
    local timestamp="$1"
    local backup_dir="$BACKUP_DIR/uploads"
    local backup_prefix="txwtf_s3_${timestamp}"
    
    # Source env file for configuration
    source "$ENV_FILE" 2>/dev/null || true
    
    local bucket="${TXWTF_STORAGE_S3_BUCKET:-txwtf-uploads}"
    local endpoint="${TXWTF_STORAGE_S3_ENDPOINT_URL:-http://seaweedfs:8333}"
    local access_key="${TXWTF_STORAGE_S3_ACCESS_KEY:-}"
    local secret_key="${TXWTF_STORAGE_S3_SECRET_KEY:-}"
    local region="${TXWTF_STORAGE_S3_REGION:-us-east-1}"
    
    if [ -z "$access_key" ] || [ -z "$secret_key" ]; then
        log_error "S3 credentials not configured in environment"
        exit 1
    fi
    
    log_info "Backing up S3 storage from bucket: $bucket"
    
    # Create temporary directory for S3 backup
    local temp_dir=$(mktemp -d)
    local backup_file="$backup_dir/${backup_prefix}.tar.gz"
    
    # Prefer rclone if it is in the backend container, else the AWS CLI
    if backend_has_rclone; then
        log_info "Using rclone for backup..."
        
        docker exec txwtf-prod-backend sh -c 'rm -rf /tmp/s3-backup && mkdir -p /tmp/s3-backup'
        # Copy every object, then verify the copy (sizes, and MD5 where the
        # store has one) before archiving it.
        if ! backend_rclone "$endpoint" "$access_key" "$secret_key" "$region" \
                rclone copy --checksum "txwtfs3:$bucket" /tmp/s3-backup/ \
            || ! backend_rclone "$endpoint" "$access_key" "$secret_key" "$region" \
                rclone check --one-way "txwtfs3:$bucket" /tmp/s3-backup/; then
            docker exec txwtf-prod-backend rm -rf /tmp/s3-backup
            log_error "S3 backup failed (rclone)"
            exit 1
        fi
        
        # Create tar from the backup
        docker exec txwtf-prod-backend tar -czf - -C /tmp s3-backup | cat > "$backup_file"
        
        # Cleanup
        docker exec txwtf-prod-backend rm -rf /tmp/s3-backup
        
    elif docker exec txwtf-prod-backend which aws &>/dev/null; then
        log_info "Using AWS CLI for backup..."
        
        docker exec -e AWS_ACCESS_KEY_ID="$access_key" \
                    -e AWS_SECRET_ACCESS_KEY="$secret_key" \
                    txwtf-prod-backend sh -c "
            mkdir -p /tmp/s3-backup
            aws --endpoint-url '$endpoint' s3 sync s3://$bucket /tmp/s3-backup/
        "
        
        # Create tar from the backup
        docker exec txwtf-prod-backend tar -czf - -C /tmp s3-backup | cat > "$backup_file"
        
        # Cleanup
        docker exec txwtf-prod-backend rm -rf /tmp/s3-backup
        
    else
        s3_tool_missing_help
        rm -rf "$temp_dir"
        exit 1
    fi
    
    if [ -f "$backup_file" ]; then
        local size=$(du -h "$backup_file" | cut -f1)
        log_success "S3 backup created: $backup_file"
        log_info "Backup size: $size"
    else
        log_error "S3 backup failed"
        exit 1
    fi
    
    rm -rf "$temp_dir"
}

# Backup uploaded files (auto-detects backend)
backup_files() {
    local timestamp=$(date +%Y%m%d_%H%M%S)
    
    mkdir -p "$BACKUP_DIR/uploads"
    
    log_info "Creating uploads backup..."
    
    local backend=$(detect_storage_backend)
    log_info "Detected storage backend: $backend"
    
    case "$backend" in
        s3|S3)
            backup_files_s3 "$timestamp"
            ;;
        filesystem|fs|local|"")
            backup_files_filesystem "$timestamp"
            ;;
        *)
            log_warn "Unknown storage backend: $backend, defaulting to filesystem"
            backup_files_filesystem "$timestamp"
            ;;
    esac
    
    # List recent backups
    log_info "Recent uploads backups:"
    ls -lh "$BACKUP_DIR/uploads/"*.tar.gz 2>/dev/null | tail -5 || true
}

# Restore uploaded files - filesystem backend
restore_files_filesystem() {
    local backup_file="$1"
    
    log_info "Restoring filesystem storage from: $backup_file"
    
    # Restore tar archive to container
    cat "$backup_file" | docker exec -i txwtf-prod-backend tar -xzf - -C /app
    
    if [ $? -eq 0 ]; then
        log_success "Filesystem uploads restored successfully"
    else
        log_error "Filesystem uploads restore failed"
        exit 1
    fi
}

# Restore uploaded files - S3 backend
restore_files_s3() {
    local backup_file="$1"
    
    # Source env file for configuration
    source "$ENV_FILE" 2>/dev/null || true
    
    local bucket="${TXWTF_STORAGE_S3_BUCKET:-txwtf-uploads}"
    local endpoint="${TXWTF_STORAGE_S3_ENDPOINT_URL:-http://seaweedfs:8333}"
    local access_key="${TXWTF_STORAGE_S3_ACCESS_KEY:-}"
    local secret_key="${TXWTF_STORAGE_S3_SECRET_KEY:-}"
    local region="${TXWTF_STORAGE_S3_REGION:-us-east-1}"
    
    if [ -z "$access_key" ] || [ -z "$secret_key" ]; then
        log_error "S3 credentials not configured in environment"
        exit 1
    fi
    
    log_info "Restoring S3 storage to bucket: $bucket"
    
    # Extract backup to temp location in container
    cat "$backup_file" | docker exec -i txwtf-prod-backend tar -xzf - -C /tmp
    
    # Prefer rclone if it is in the backend container, else the AWS CLI
    if backend_has_rclone; then
        log_info "Using rclone for restore..."
        
        # Upload every backed-up object, overwriting ones that differ; objects
        # in the bucket that are not in the backup are left alone.
        if ! backend_rclone "$endpoint" "$access_key" "$secret_key" "$region" \
                rclone copy --checksum /tmp/s3-backup/ "txwtfs3:$bucket"; then
            docker exec txwtf-prod-backend rm -rf /tmp/s3-backup
            log_error "S3 restore failed (rclone)"
            exit 1
        fi
        
    elif docker exec txwtf-prod-backend which aws &>/dev/null; then
        log_info "Using AWS CLI for restore..."
        
        docker exec -e AWS_ACCESS_KEY_ID="$access_key" \
                    -e AWS_SECRET_ACCESS_KEY="$secret_key" \
                    txwtf-prod-backend sh -c "
            aws --endpoint-url '$endpoint' s3 sync /tmp/s3-backup/ s3://$bucket
        "
        
    else
        docker exec txwtf-prod-backend rm -rf /tmp/s3-backup
        s3_tool_missing_help
        exit 1
    fi
    
    # Cleanup temp directory
    docker exec txwtf-prod-backend rm -rf /tmp/s3-backup
    
    log_success "S3 uploads restored successfully"
}

# Restore uploaded files (auto-detects backend from backup filename)
restore_files() {
    local backup_file="$1"
    
    if [ -z "$backup_file" ]; then
        log_error "No backup file specified"
        echo ""
        log_info "Available backups:"
        ls -lh "$BACKUP_DIR/uploads/"*.tar.gz 2>/dev/null | tail -10
        echo ""
        log_info "Usage: $0 --restore-files <backup_file>"
        exit 1
    fi
    
    if [ ! -f "$backup_file" ]; then
        log_error "Backup file not found: $backup_file"
        exit 1
    fi
    
    log_warn "This will overwrite existing uploaded files!"
    read -p "Are you sure you want to continue? (yes/no): " confirm
    if [ "$confirm" != "yes" ]; then
        log_info "Aborted."
        exit 0
    fi
    
    log_info "Restoring uploads from: $backup_file"
    
    # Detect backend from backup filename or environment
    local filename=$(basename "$backup_file")
    local backend
    
    if [[ "$filename" == *"_s3_"* ]]; then
        backend="s3"
        log_info "Detected S3 backup from filename"
    else
        backend=$(detect_storage_backend)
        log_info "Using configured storage backend: $backend"
    fi
    
    case "$backend" in
        s3|S3)
            restore_files_s3 "$backup_file"
            ;;
        filesystem|fs|local|"")
            restore_files_filesystem "$backup_file"
            ;;
        *)
            log_warn "Unknown storage backend: $backend, defaulting to filesystem"
            restore_files_filesystem "$backup_file"
            ;;
    esac
}

# Full backup (database + files)
backup_all() {
    log_prod "Creating full backup (database + files)..."
    echo ""
    backup_database
    echo ""
    backup_files
    echo ""
    log_success "Full backup complete!"
    echo ""
    log_info "Database backups: $BACKUP_DIR/postgres/"
    log_info "Uploads backups: $BACKUP_DIR/uploads/"
}

# Shell into backend container
shell_backend() {
    log_info "Opening shell in backend container..."
    local compose_cmd=$(get_compose_cmd)
    $compose_cmd exec backend /bin/bash
}

# =============================================================================
# SeaweedFS S3 Storage Functions
# =============================================================================

# Write the SeaweedFS S3 identities file for one key pair. SeaweedFS reads it
# from inside the container as the image's `seaweed` user, so the file is
# owned by that uid and mode 600 rather than world-readable.
write_seaweedfs_s3_config() {
    local access_key="$1"
    local secret_key="$2"
    local image owner

    mkdir -p "$(dirname "$SEAWEEDFS_S3_CONFIG_FILE")"
    (
        umask 077
        cat > "$SEAWEEDFS_S3_CONFIG_FILE" << JSON_EOF
{
  "identities": [
    {
      "name": "txwtf",
      "credentials": [
        {
          "accessKey": "${access_key}",
          "secretKey": "${secret_key}"
        }
      ],
      "actions": ["Admin", "Read", "Write", "List", "Tagging"]
    }
  ]
}
JSON_EOF
    )

    image=$(grep -m1 -o 'chrislusf/seaweedfs:[^"[:space:]]*' "$COMPOSE_SEAWEEDFS_FILE")
    owner=$(docker run --rm --entrypoint sh "$image" -c 'echo "$(id -u seaweed):$(id -g seaweed)"')
    if ! chown "$owner" "$SEAWEEDFS_S3_CONFIG_FILE"; then
        log_error "Could not chown $SEAWEEDFS_S3_CONFIG_FILE to $owner (the container's seaweed user)"
        exit 1
    fi
    log_success "Wrote $SEAWEEDFS_S3_CONFIG_FILE (owner $owner, mode 600)"
}

# Set up SeaweedFS S3 storage: credentials, the S3 config file, the bucket
init_seaweedfs() {
    log_info "Initializing SeaweedFS S3 storage..."

    source "$ENV_FILE" 2>/dev/null || true

    local access_key="${TXWTF_STORAGE_S3_ACCESS_KEY:-}"
    local secret_key="${TXWTF_STORAGE_S3_SECRET_KEY:-}"
    local bucket_name="${TXWTF_STORAGE_S3_BUCKET:-txwtf-uploads}"

    if [ -z "$access_key" ] || [ -z "$secret_key" ]; then
        # Same shape as AWS keys: 20-char id, 40-char secret.
        access_key=$(openssl rand -hex 10 | tr 'a-f' 'A-F')
        secret_key=$(openssl rand -hex 20)
        log_info "Saving new S3 credentials to $ENV_FILE..."
        {
            echo ""
            echo "# SeaweedFS S3 credentials (generated $(date -Iseconds))"
            echo "TXWTF_STORAGE_S3_ACCESS_KEY=${access_key}"
            echo "TXWTF_STORAGE_S3_SECRET_KEY=${secret_key}"
        } >> "$ENV_FILE"
    else
        log_info "Using TXWTF_STORAGE_S3_ACCESS_KEY/SECRET_KEY from $ENV_FILE"
    fi

    if [ -f "$SEAWEEDFS_S3_CONFIG_FILE" ]; then
        if ! grep -q "\"accessKey\": \"${access_key}\"" "$SEAWEEDFS_S3_CONFIG_FILE"; then
            log_error "$SEAWEEDFS_S3_CONFIG_FILE exists but does not hold TXWTF_STORAGE_S3_ACCESS_KEY from $ENV_FILE"
            log_info "Fix one of them so both name the same key pair, then re-run."
            exit 1
        fi
        log_info "S3 config already present: $SEAWEEDFS_S3_CONFIG_FILE"
    else
        write_seaweedfs_s3_config "$access_key" "$secret_key"
    fi

    # seaweedfs-init waits for the server to be healthy, creates the bucket if
    # needed, and fails unless unsigned requests are refused.
    local compose_cmd=$(get_compose_cmd)
    log_info "Starting SeaweedFS and creating bucket $bucket_name..."
    $compose_cmd up -d seaweedfs
    if ! $compose_cmd run --rm seaweedfs-init; then
        log_error "SeaweedFS initialization failed (see output above)"
        exit 1
    fi

    echo ""
    log_success "=============================================="
    log_success "  SeaweedFS S3 Initialization Complete!"
    log_success "=============================================="
    echo ""
    log_info "Bucket: ${bucket_name}"
    log_info "Access Key: ${access_key}"
    echo ""
    log_warn "Restart the backend to apply the S3 backend:"
    echo "  $0 --with-seaweedfs"
}

# Print usage
print_usage() {
    cat << EOF
TX.WTF Production Deployment Script

Deploys TX.WTF with PostgreSQL and Redis in production configuration.

Usage:
    $(basename "$0") [OPTIONS]

Options:
    --help, -h              Show this help message
    --release TAG           Pin deployment to this git release tag (default: v0.3.0;
                            override via TXWTF_RELEASE in .env.production or env var).
                            Use "master" to track the development branch.
    --no-checkout           Skip "git checkout <release>"; build from the current
                            working tree (image is still tagged with TXWTF_RELEASE)
    --build, -b             Force rebuild of backend image
    --with-seaweedfs        Deploy with SeaweedFS S3 storage
    --down                  Stop all production services (graceful shutdown)
    --logs [SERVICE]        Show logs (optionally for specific service)
    --status                Show service status and resource usage
    --init-db               Initialize database with root user (safe - skips if already done)
    --init-db --force       Force re-initialize database (WARNING: drops all data!)
    --init-seaweedfs        Create S3 credentials, the SeaweedFS S3 config and the bucket
    --migrate               Run database migrations
    --shell                 Open shell in backend container

Backup & Restore:
    --backup                Create database backup only
    --backup-files          Create uploaded files backup only  
    --backup-all            Create full backup (database + files)
    --restore-db FILE       Replace the database with a --backup file's contents
    --restore-files FILE    Restore uploaded files from backup file

Quick Start (Filesystem Storage):
    1. Copy environment file:
       cp .env.production.example .env.production

    2. Generate secure secrets:
       openssl rand -hex 32  # Use for POSTGRES_PASSWORD
       openssl rand -hex 32  # Use for TXWTF_JWT_SECRET
       openssl rand -hex 16  # Use for TXWTF_ROOT_PASSWORD

    3. Update .env.production with the secure values

    4. Deploy and initialize:
       ./scripts/deploy-production.sh --build
       ./scripts/deploy-production.sh --init-db

Quick Start (with SeaweedFS S3 Storage):
    1. Follow steps 1-3 above.

    2. Create S3 credentials and the bucket, then deploy with SeaweedFS:
       ./scripts/deploy-production.sh --init-seaweedfs
       ./scripts/deploy-production.sh --with-seaweedfs --build
       ./scripts/deploy-production.sh --with-seaweedfs --init-db

Examples:
    # Initial deployment with database setup
    $(basename "$0") --build
    $(basename "$0") --init-db

    # Deploy with SeaweedFS S3 storage
    $(basename "$0") --init-seaweedfs
    $(basename "$0") --with-seaweedfs --build

    # View backend logs
    $(basename "$0") --logs backend

    # Create full backup before upgrade
    $(basename "$0") --backup-all

    # Restore from backup after rebuild
    $(basename "$0") --restore-db backups/postgres/txwtf_20260204_120000.sql.gz
    $(basename "$0") --restore-files backups/uploads/txwtf_uploads_20260204_120000.tar.gz

    # Graceful shutdown
    $(basename "$0") --down

    # Force re-initialize database (DANGER: destroys data!)
    $(basename "$0") --init-db --force

See docs/PRODUCTION_DEPLOYMENT.md for complete documentation.
EOF
}

# Main entry point
main() {
    cd "$PROJECT_DIR"
    
    # Pick up TXWTF_RELEASE from .env.production if present and not overridden in env.
    # CLI --release will override this below.
    if [ -z "${TXWTF_RELEASE_FROM_ENV:-}" ] && [ -f "$ENV_FILE" ]; then
        local env_release
        env_release=$(grep -E '^TXWTF_RELEASE=' "$ENV_FILE" 2>/dev/null | tail -1 | cut -d= -f2- | tr -d '"' | tr -d "'")
        if [ -n "$env_release" ]; then
            TXWTF_RELEASE="$env_release"
        fi
    fi
    
    local do_build=false
    local do_init_db=false
    local do_force=false
    
    # Handle no arguments - default to deploy
    if [ $# -eq 0 ]; then
        deploy false
        exit 0
    fi
    
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --help|-h)
                print_usage
                exit 0
                ;;
            --release)
                shift
                if [ -z "${1:-}" ]; then
                    log_error "--release requires a tag argument (e.g. --release v0.3.0)"
                    exit 1
                fi
                TXWTF_RELEASE="$1"
                shift
                ;;
            --release=*)
                TXWTF_RELEASE="${1#--release=}"
                shift
                ;;
            --no-checkout)
                SKIP_CHECKOUT=true
                shift
                ;;
            --build|-b)
                do_build=true
                shift
                ;;
            --force|-f)
                do_force=true
                shift
                ;;
            --with-seaweedfs)
                USE_SEAWEEDFS=true
                shift
                ;;
            --down)
                check_dependencies
                log_info "Initiating graceful shutdown..."
                stop_services
                exit 0
                ;;
            --logs)
                check_dependencies
                shift
                show_logs "$1"
                exit 0
                ;;
            --status)
                check_dependencies
                show_status
                exit 0
                ;;
            --backup)
                check_dependencies
                check_env_file
                backup_database
                exit 0
                ;;
            --backup-files)
                check_dependencies
                check_env_file
                backup_files
                exit 0
                ;;
            --backup-all)
                check_dependencies
                check_env_file
                backup_all
                exit 0
                ;;
            --restore-db)
                check_dependencies
                check_env_file
                start_infrastructure
                shift
                restore_database "$1"
                exit 0
                ;;
            --restore-files)
                check_dependencies
                check_env_file
                shift
                restore_files "$1"
                exit 0
                ;;
            --init-db)
                do_init_db=true
                shift
                ;;
            --init-seaweedfs)
                check_dependencies
                check_env_file
                USE_SEAWEEDFS=true
                init_seaweedfs
                exit 0
                ;;
            --migrate)
                check_dependencies
                check_env_file
                start_infrastructure
                run_migrations
                exit 0
                ;;
            --shell)
                check_dependencies
                shell_backend
                exit 0
                ;;
            --with-garage|--init-garage)
                log_error "$1 is gone: Garage (AGPL-3.0) was replaced by SeaweedFS (Apache-2.0)."
                log_info "Use --with-seaweedfs / --init-seaweedfs; to move existing objects see docs/SEAWEEDFS_MIGRATION.md"
                exit 1
                ;;
            *)
                log_error "Unknown option: $1"
                print_usage
                exit 1
                ;;
        esac
    done
    
    # Handle --init-db
    if [ "$do_init_db" = true ]; then
        check_dependencies
        check_env_file
        create_directories
        checkout_release
        
        # Build if image for this release doesn't exist
        if ! docker images "txwtf-backend:${TXWTF_RELEASE}" --format '{{.Repository}}:{{.Tag}}' | grep -q "txwtf-backend:${TXWTF_RELEASE}"; then
            build_backend
        fi
        
        start_infrastructure
        init_database "$do_force"
        exit 0
    fi
    
    deploy "$do_build"
}

main "$@"
