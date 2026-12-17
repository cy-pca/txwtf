#!/bin/bash
#
# Production Backend Runner for TX.WTF
#
# This script runs the TX.WTF backend in a production-like configuration with:
# - PostgreSQL database with persistent storage
# - Valkey (Redis-compatible) for registry and events with persistence
# - Proper health checks and restart policies
# - Volume mounts for data persistence
#
# Usage:
#   ./scripts/run-production.sh                # Start production backend
#   ./scripts/run-production.sh --detach       # Run in background
#   ./scripts/run-production.sh --down         # Stop services
#   ./scripts/run-production.sh --logs         # View logs
#

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"
COMPOSE_FILE="$PROJECT_DIR/docker-compose.production.yml"
ENV_FILE="$PROJECT_DIR/.env.production"

# Default configuration
POSTGRES_PORT="${POSTGRES_PORT:-5432}"
REDIS_PORT="${REDIS_PORT:-6379}"
BACKEND_PORT="${BACKEND_PORT:-8086}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-$(openssl rand -hex 16 2>/dev/null || echo 'change-me-in-production')}"
JWT_SECRET="${TXWTF_JWT_SECRET:-$(openssl rand -hex 32 2>/dev/null || echo 'change-me-in-production')}"
ROOT_PASSWORD="${TXWTF_ROOT_PASSWORD:-$(openssl rand -base64 16 2>/dev/null || echo 'ChangeMe123!')}"
APP_TIMEZONE="${TXWTF_TIMEZONE:-UTC}"
DO_INIT_DB="${TXWTF_INIT_DB:-false}"
BITCOIN_RPC_HOST="${BITCOIN_RPC_HOST:-bitcoin}"
BITCOIN_RPC_PORT="${BITCOIN_RPC_PORT:-18443}"
BITCOIN_P2P_PORT="${BITCOIN_P2P_PORT:-18444}"
BITCOIN_RPC_USER="${BITCOIN_RPC_USER:-txwtf}"
BITCOIN_RPC_PASSWORD="${BITCOIN_RPC_PASSWORD:-$(openssl rand -hex 16 2>/dev/null || echo 'change-me-in-production')}"
BITCOIN_WALLET_NAME="${BITCOIN_WALLET_NAME:-txwtf-hot}"
ENABLE_BITCOIN_NODE="${ENABLE_BITCOIN_NODE:-false}"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
MAGENTA='\033[0;35m'
NC='\033[0m' # No Color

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

# Check dependencies
check_dependencies() {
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

# Generate .env.production if it doesn't exist
generate_env_file() {
    if [ ! -f "$ENV_FILE" ]; then
        log_info "Generating production environment file..."
        cat > "$ENV_FILE" << EOF
# TX.WTF Production Environment Configuration
# Generated on $(date)
#
# IMPORTANT: Review and update these values for your deployment!
#

# PostgreSQL Configuration
POSTGRES_USER=txwtf
POSTGRES_PASSWORD=$POSTGRES_PASSWORD
POSTGRES_DB=txwtf

# Redis Configuration
REDIS_PASSWORD=

# Backend Configuration
TXWTF_BACKEND_HOSTNAME=0.0.0.0
TXWTF_BACKEND_PORT=8086
TXWTF_JWT_SECRET=$JWT_SECRET

# Root User Configuration (for database initialization)
TXWTF_ROOT_PASSWORD=$ROOT_PASSWORD
TXWTF_INIT_DB=true

# Application Timezone (e.g., UTC, America/New_York, Europe/London)
TXWTF_TIMEZONE=$APP_TIMEZONE

# GeoIP Database (for IP geolocation)
# Run './scripts/run-production.sh --update-geoip' to download
# Requires MAXMIND_LICENSE_KEY from https://www.maxmind.com
GEOIP_DATABASE_PATH=/app/data/geoip/GeoLite2-City.mmdb

# Port Mapping (host:container)
POSTGRES_PORT=5432
REDIS_PORT=6379
BACKEND_PORT=8086

# Optional: CCXT API keys for real market data
# CCXT_API_KEY=
# CCXT_API_SECRET=
# CCXT_API_KEY_COINBASE=
# CCXT_API_SECRET_COINBASE=

# SMTP Email Configuration (for verification, notifications, etc.)
# Can also be configured at runtime via the admin UI.
SMTP_HOST=
SMTP_PORT=587
SMTP_USER=
SMTP_PASSWORD=
SMTP_FROM_ADDRESS=
SMTP_FROM_NAME=tx.wtf

# Bitcoin Regtest Node (optional)
BITCOIN_RPC_HOST=$BITCOIN_RPC_HOST
BITCOIN_RPC_PORT=$BITCOIN_RPC_PORT
BITCOIN_P2P_PORT=$BITCOIN_P2P_PORT
BITCOIN_RPC_USER=$BITCOIN_RPC_USER
BITCOIN_RPC_PASSWORD=$BITCOIN_RPC_PASSWORD
BITCOIN_WALLET_NAME=$BITCOIN_WALLET_NAME

# Wallet RPC (external full nodes; optional overrides)
TXWTF_BTC_RPC_HOST=
TXWTF_BTC_RPC_PORT=8332
TXWTF_BTC_RPC_USER=
TXWTF_BTC_RPC_PASSWORD=

TXWTF_LTC_RPC_HOST=
TXWTF_LTC_RPC_PORT=9332
TXWTF_LTC_RPC_USER=
TXWTF_LTC_RPC_PASSWORD=

TXWTF_DOGE_RPC_HOST=
TXWTF_DOGE_RPC_PORT=22555
TXWTF_DOGE_RPC_USER=
TXWTF_DOGE_RPC_PASSWORD=

# Optional: External database URL (if not using local PostgreSQL)
# TXWTF_DB_URL=postgresql+asyncpg://user:password@host:5432/database

# Optional: External Redis URL (if not using local Redis)
# TXWTF_REDIS_URL=redis://host:6379/0
EOF
        log_warn "Created $ENV_FILE - please review and update for your deployment!"
        log_warn "Especially update POSTGRES_PASSWORD and TXWTF_JWT_SECRET"
    else
        log_info "Using existing $ENV_FILE"
    fi
}

# Generate docker-compose file
generate_compose_file() {
    cat > "$COMPOSE_FILE" << 'COMPOSE_HEADER'
# Docker Compose configuration for TX.WTF Production
#
# This file is auto-generated by scripts/run-production.sh
#
# Features:
# - Persistent PostgreSQL with optimized settings
# - Persistent Valkey (Redis-compatible, BSD-3) with AOF persistence
# - Health checks and restart policies
# - Resource limits
# - Network isolation
# - Optional Bitcoin Core regtest node for wallet smoke tests
#

services:
    # PostgreSQL Database
    postgres:
        image: postgres:16-alpine
        container_name: txwtf-prod-postgres
        restart: unless-stopped
        environment:
            POSTGRES_USER: ${POSTGRES_USER:-txwtf}
            POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?POSTGRES_PASSWORD is required}
            POSTGRES_DB: ${POSTGRES_DB:-txwtf}
        ports:
            - "${POSTGRES_PORT:-5432}:5432"
        volumes:
            - txwtf-prod-postgres-data:/var/lib/postgresql/data
            - ./backups/postgres:/backups
        command: >
            postgres
            -c shared_buffers=256MB
            -c effective_cache_size=768MB
            -c work_mem=16MB
            -c maintenance_work_mem=128MB
            -c max_connections=100
            -c checkpoint_timeout=15min
            -c max_wal_size=1GB
            -c min_wal_size=256MB
            -c wal_compression=on
            -c log_statement=mod
            -c log_min_duration_statement=1000
        healthcheck:
            test: ["CMD-SHELL", "pg_isready -U ${POSTGRES_USER:-txwtf} -d ${POSTGRES_DB:-txwtf}"]
            interval: 10s
            timeout: 5s
            retries: 5
            start_period: 30s
        networks:
            - txwtf-prod
        deploy:
            resources:
                limits:
                    memory: 1G
                reservations:
                    memory: 256M

    # Valkey (BSD-3 fork of Redis 7.2, same protocol) for Registry and Events.
    # The service, container and volume keep their `redis` names so the data
    # volume carries over and TXWTF_REDIS_URL is unchanged. Moving off Redis
    # 7.4 data is a one-time cutover (scripts/valkey-cutover.sh, run by
    # auto-deploy.sh); see docs/VALKEY_MIGRATION.md.
    redis:
        image: valkey/valkey:9.1.2-alpine
        container_name: txwtf-prod-redis
        restart: unless-stopped
        ports:
            - "${REDIS_PORT:-6379}:6379"
        volumes:
            - txwtf-prod-redis-data:/data
        # --rdb-version-check relaxed lets Valkey load the RDB-v12 AOF base a
        # Redis 7.4 volume still has if the service is recreated without the
        # cutover script (e.g. by an auto-deploy.sh that predates it). It only
        # skips the version-number check: Valkey still aborts the load on any
        # record type it does not understand.
        command: >
            valkey-server
            --appendonly yes
            --appendfsync everysec
            --maxmemory 512mb
            --maxmemory-policy noeviction
            --tcp-keepalive 300
            --timeout 0
            --rdb-version-check relaxed
        healthcheck:
            test: ["CMD", "valkey-cli", "ping"]
            interval: 10s
            timeout: 5s
            retries: 5
            start_period: 10s
        networks:
            - txwtf-prod
        deploy:
            resources:
                limits:
                    memory: 768M
                reservations:
                    memory: 128M
COMPOSE_HEADER

        if [ "$ENABLE_BITCOIN_NODE" = "true" ]; then
                cat >> "$COMPOSE_FILE" << 'BITCOIN_SERVICE'

    # Bitcoin Core regtest node (optional)
    bitcoin:
        image: btcpayserver/bitcoin:26.0
        container_name: txwtf-prod-bitcoin
        restart: unless-stopped
        command: >
            bitcoind
            -regtest=1
            -server=1
            -txindex=1
            -fallbackfee=0.0002
            -rpcbind=0.0.0.0:18443
            -rpcallowip=0.0.0.0/0
            -rpcuser=${BITCOIN_RPC_USER:-txwtf}
            -rpcpassword=${BITCOIN_RPC_PASSWORD}
            -wallet=${BITCOIN_WALLET_NAME:-txwtf-hot}
            -listen=1
            -listenonion=0
            -printtoconsole
        ports:
            - "${BITCOIN_P2P_PORT:-18444}:18444"
            - "${BITCOIN_RPC_PORT:-18443}:18443"
        volumes:
            - txwtf-prod-bitcoin-data:/home/bitcoin/.bitcoin
        healthcheck:
            test: ["CMD-SHELL", "bitcoin-cli -regtest -rpcuser=${BITCOIN_RPC_USER:-txwtf} -rpcpassword=${BITCOIN_RPC_PASSWORD} -rpcport=${BITCOIN_RPC_PORT:-18443} getblockchaininfo"]
            interval: 10s
            timeout: 5s
            retries: 10
            start_period: 20s
        networks:
            - txwtf-prod
        deploy:
            resources:
                limits:
                    memory: 512M
                reservations:
                    memory: 128M
BITCOIN_SERVICE
        fi

        cat >> "$COMPOSE_FILE" << 'BACKEND_HEAD'

    # TX.WTF Backend
    backend:
        build:
            context: .
            dockerfile: Dockerfile.production
        container_name: txwtf-prod-backend
        restart: unless-stopped
        depends_on:
            postgres:
                condition: service_healthy
            redis:
                condition: service_healthy
BACKEND_HEAD

        if [ "$ENABLE_BITCOIN_NODE" = "true" ]; then
                cat >> "$COMPOSE_FILE" << 'BACKEND_BITCOIN_DEP'
            bitcoin:
                condition: service_healthy
BACKEND_BITCOIN_DEP
        fi

        cat >> "$COMPOSE_FILE" << 'BACKEND_TAIL'
        environment:
            TXWTF_DB_URL: postgresql+asyncpg://${POSTGRES_USER:-txwtf}:${POSTGRES_PASSWORD}@postgres:5432/${POSTGRES_DB:-txwtf}
            TXWTF_REDIS_URL: redis://redis:6379/0
            TXWTF_BTC_RPC_HOST: ${BITCOIN_RPC_HOST:-bitcoin}
            TXWTF_BTC_RPC_PORT: ${BITCOIN_RPC_PORT:-18443}
            TXWTF_BTC_RPC_USER: ${BITCOIN_RPC_USER:-txwtf}
            TXWTF_BTC_RPC_PASSWORD: ${BITCOIN_RPC_PASSWORD}
            TXWTF_BTC_WALLET: ${BITCOIN_WALLET_NAME:-txwtf-hot}
            TXWTF_LTC_RPC_HOST: ${TXWTF_LTC_RPC_HOST:-}
            TXWTF_LTC_RPC_PORT: ${TXWTF_LTC_RPC_PORT:-9332}
            TXWTF_LTC_RPC_USER: ${TXWTF_LTC_RPC_USER:-}
            TXWTF_LTC_RPC_PASSWORD: ${TXWTF_LTC_RPC_PASSWORD:-}
            TXWTF_DOGE_RPC_HOST: ${TXWTF_DOGE_RPC_HOST:-}
            TXWTF_DOGE_RPC_PORT: ${TXWTF_DOGE_RPC_PORT:-22555}
            TXWTF_DOGE_RPC_USER: ${TXWTF_DOGE_RPC_USER:-}
            TXWTF_DOGE_RPC_PASSWORD: ${TXWTF_DOGE_RPC_PASSWORD:-}
            TXWTF_BACKEND_HOSTNAME: ${TXWTF_BACKEND_HOSTNAME:-0.0.0.0}
            TXWTF_BACKEND_PORT: ${TXWTF_BACKEND_PORT:-8086}
            TXWTF_JWT_SECRET: ${TXWTF_JWT_SECRET:?TXWTF_JWT_SECRET is required}
            TXWTF_ROOT_PASSWORD: ${TXWTF_ROOT_PASSWORD:?TXWTF_ROOT_PASSWORD is required}
            TXWTF_INIT_DB: ${TXWTF_INIT_DB:-false}
            TZ: ${TXWTF_TIMEZONE:-UTC}
            GEOIP_DATABASE_PATH: ${GEOIP_DATABASE_PATH:-/app/data/geoip/GeoLite2-City.mmdb}
            # Storage path for file uploads (must be on persistent volume)
            TXWTF_STORAGE_PATH: /app/data/uploads
            PYTHONPATH: /app
            # Optional CCXT configuration
            CCXT_API_KEY: ${CCXT_API_KEY:-}
            CCXT_API_SECRET: ${CCXT_API_SECRET:-}
            # SMTP email configuration
            SMTP_HOST: ${SMTP_HOST:-}
            SMTP_PORT: ${SMTP_PORT:-587}
            SMTP_USER: ${SMTP_USER:-}
            SMTP_PASSWORD: ${SMTP_PASSWORD:-}
            SMTP_FROM_ADDRESS: ${SMTP_FROM_ADDRESS:-}
            SMTP_FROM_NAME: ${SMTP_FROM_NAME:-tx.wtf}
        ports:
            - "${BACKEND_PORT:-8086}:8086"
        volumes:
            # Persistent data directory (for file uploads, exports, etc.)
            - txwtf-prod-data:/app/data
            # GeoIP database directory (bind mount for easy updates)
            - ./data/geoip:/app/data/geoip:ro
            # Log directory
            - txwtf-prod-logs:/app/logs
        healthcheck:
            test: ["CMD", "curl", "-f", "http://localhost:8086/health"]
            interval: 30s
            timeout: 10s
            retries: 3
            start_period: 60s
        networks:
            - txwtf-prod
        deploy:
            resources:
                limits:
                    memory: 2G
                reservations:
                    memory: 512M

networks:
    txwtf-prod:
        driver: bridge

volumes:
    txwtf-prod-postgres-data:
        name: txwtf-prod-postgres-data
    txwtf-prod-redis-data:
        name: txwtf-prod-redis-data
    txwtf-prod-data:
        name: txwtf-prod-data
    txwtf-prod-logs:
        name: txwtf-prod-logs
BACKEND_TAIL

        if [ "$ENABLE_BITCOIN_NODE" = "true" ]; then
                cat >> "$COMPOSE_FILE" << 'FOOTER_BITCOIN_VOLUME'
    txwtf-prod-bitcoin-data:
        name: txwtf-prod-bitcoin-data
FOOTER_BITCOIN_VOLUME
        fi

        log_info "Generated docker-compose file: $COMPOSE_FILE"
}

# Generate production Dockerfile
generate_dockerfile() {
    local dockerfile="$PROJECT_DIR/Dockerfile.production"
    cat > "$dockerfile" << 'DOCKERFILE_EOF'
# Dockerfile for TX.WTF Production
#
# This file is auto-generated by scripts/run-production.sh
#
# Multi-stage build for smaller final image
#

# Build stage
FROM python:3.12-slim as builder

WORKDIR /app

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install poetry
ENV POETRY_HOME=/opt/poetry
ENV POETRY_VERSION=2.4.1
RUN curl -sSL https://install.python-poetry.org | python3 - && \
    ln -s /opt/poetry/bin/poetry /usr/local/bin/poetry

# Configure poetry to not create virtual environment (we're in a container)
ENV POETRY_VIRTUALENVS_CREATE=false

# Copy dependency files first (for better caching)
COPY pyproject.toml poetry.lock* ./
# txwtf-client is a path dependency (pyproject), so poetry needs it here too
COPY clients/python ./clients/python

# Install dependencies using poetry, plus the optional features production
# uses (pyproject [project.optional-dependencies]): PostgreSQL drivers, S3 storage, IMAP,
# GeoIP and uvloop/httptools. psycopg2 builds against libpq-dev above.
RUN poetry install --no-interaction --no-ansi --no-root --only main \
    --extras "postgres s3 mail geo perf"

# The web app, txwtf-spa, from cvcpkg.org (cy-pca/txwtf-spa;
# docs/roadmap/SPA_SPLIT.md): the release deploy/txwtf-spa.version pins, or
# TXWTF_SPA_VERSION when given. This repository no longer carries the web app.
ARG TXWTF_SPA_VERSION=
# The cvcpkg CLI, pinned as .github/workflows/cvcpkg-publish.yml pins it.
ARG CVCPKG_SHA=77eeb5033af0ecb718146ff43d9d0e4c4ca7515d
COPY deploy/txwtf-spa.version /tmp/txwtf-spa.version
RUN spa="${TXWTF_SPA_VERSION:-$(tr -d '[:space:]' < /tmp/txwtf-spa.version)}" && \
    test -n "$spa" && \
    apt-get update && apt-get install -y --no-install-recommends git && \
    python3 -m venv /tmp/cvcpkg && \
    /tmp/cvcpkg/bin/pip install --quiet "cvcpkg @ git+https://github.com/cy-pca/cvcpkg@${CVCPKG_SHA}" && \
    /tmp/cvcpkg/bin/cvcpkg install "cy-pca/txwtf-spa==${spa}" --prefix /tmp/txwtf-spa && \
    mkdir -p /opt/txwtf-spa && \
    cp -a /tmp/txwtf-spa/share/txwtf-spa/web /opt/txwtf-spa/web && \
    test -f /opt/txwtf-spa/web/index.html && \
    printf '%s\n' "$spa" > /opt/txwtf-spa/VERSION && \
    rm -rf /tmp/cvcpkg /tmp/txwtf-spa /tmp/txwtf-spa.version /var/lib/apt/lists/*

# pycvc, libcvc's Python bindings (docs/roadmap/LIBCVC_INTEGRATION.md, LC0):
# from cvcpkg.org at deploy/libcvc.pins' versions into /opt/cvc, with a .pth
# that puts it beside this image's Python (scripts/cvcpkg-pycvc.sh).
# The image grows by its closure (about 900 MB: CPython, numpy, libcvc and
# their libraries).
COPY deploy/libcvc.pins /tmp/pycvc/deploy/libcvc.pins
COPY scripts/cvcpkg-pycvc.sh /tmp/pycvc/scripts/cvcpkg-pycvc.sh
RUN python3 -m venv /tmp/cvcpkg && \
    /tmp/cvcpkg/bin/pip install --quiet "cvcpkg @ git+https://github.com/cy-pca/cvcpkg@${CVCPKG_SHA}" && \
    CVCPKG=/tmp/cvcpkg/bin/cvcpkg /tmp/pycvc/scripts/cvcpkg-pycvc.sh /opt/cvc "$(command -v python3)" && \
    rm -rf /tmp/cvcpkg /tmp/pycvc

# Production stage
FROM python:3.12-slim

# Release tag this image was built from (override at build time via --build-arg)
ARG TXWTF_RELEASE=unknown
ENV TXWTF_RELEASE=${TXWTF_RELEASE}
LABEL org.opencontainers.image.title="txwtf-backend" \
      org.opencontainers.image.source="https://github.com/cy-pca/txwtf" \
      org.opencontainers.image.version="${TXWTF_RELEASE}"

WORKDIR /app

# Install runtime dependencies only
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 \
    curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /bin/bash txwtf

# Copy installed packages from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin
# The web app (/opt/txwtf-spa/VERSION says which txwtf-spa release).
COPY --from=builder /opt/txwtf-spa /opt/txwtf-spa
# pycvc and its closure; site-packages above holds the .pth that points here.
COPY --from=builder /opt/cvc /opt/cvc

# Copy application code
COPY --chown=txwtf:txwtf . .

# Install the package itself (editable mode)
RUN pip install --no-cache-dir -e .

# Create data directories
RUN mkdir -p /app/data /app/logs && chown -R txwtf:txwtf /app

# Switch to non-root user
USER txwtf

# Environment
ENV PYTHONPATH=/app
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Expose port
EXPOSE 8086

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD curl -f http://localhost:8086/health || exit 1

# Entrypoint script to handle conditional --init-db
COPY --chown=txwtf:txwtf <<'ENTRYPOINT_SCRIPT' /app/docker-entrypoint.sh
#!/bin/bash
set -e

CMD_ARGS="--host 0.0.0.0 --port 8086"

# Serve the txwtf-spa this image was built with, unless TXWTF_WEB_DIR says
# otherwise.
export TXWTF_WEB_DIR="${TXWTF_WEB_DIR:-/opt/txwtf-spa/web}"

if [ "${TXWTF_INIT_DB}" = "true" ]; then
    echo "Database initialization enabled (TXWTF_INIT_DB=true)"
    CMD_ARGS="$CMD_ARGS --init-db"
fi

exec python -m txwtf backend $CMD_ARGS
ENTRYPOINT_SCRIPT

RUN chmod +x /app/docker-entrypoint.sh

# Run the backend via entrypoint
CMD ["/app/docker-entrypoint.sh"]
DOCKERFILE_EOF
    log_info "Generated Dockerfile: $dockerfile"
}

# Create backup directories
create_directories() {
    mkdir -p "$PROJECT_DIR/backups/postgres"
    mkdir -p "$PROJECT_DIR/backups/redis"
    log_info "Created backup directories"
}

# Start infrastructure
start_infrastructure() {
    log_info "Starting production infrastructure..."
    $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d postgres redis
    
    log_info "Waiting for services to be healthy..."
    local max_wait=120
    local waited=0
    
    while [ $waited -lt $max_wait ]; do
        local postgres_healthy
        local redis_healthy
        postgres_healthy=$($DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" ps postgres 2>/dev/null | grep -c "healthy" 2>/dev/null || echo "0")
        postgres_healthy=$(echo "$postgres_healthy" | tr -d '\n' | head -c 10)
        redis_healthy=$($DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" ps redis 2>/dev/null | grep -c "healthy" 2>/dev/null || echo "0")
        redis_healthy=$(echo "$redis_healthy" | tr -d '\n' | head -c 10)
        
        # Ensure we have valid integers
        [[ "$postgres_healthy" =~ ^[0-9]+$ ]] || postgres_healthy=0
        [[ "$redis_healthy" =~ ^[0-9]+$ ]] || redis_healthy=0
        
        if [ "$postgres_healthy" -ge 1 ] && [ "$redis_healthy" -ge 1 ]; then
            log_success "Infrastructure is healthy"
            return 0
        fi
        
        sleep 2
        waited=$((waited + 2))
        echo -n "."
    done
    
    echo ""
    log_error "Timeout waiting for services"
    $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" logs
    exit 1
}

# Build backend
build_backend() {
    log_info "Building production backend image..."
    $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" build backend
    log_success "Backend image built"
}

# Start everything
start_all() {
    local detach="${1:-false}"
    
    log_prod "=========================================="
    log_prod "      TX.WTF PRODUCTION STARTUP"
    log_prod "=========================================="
    echo ""
    
    start_infrastructure
    
    log_info "Starting backend..."
    if [ "$detach" = true ]; then
        $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d backend
        log_success "Backend started in background"
        echo ""
        
        # Run database migrations after backend starts
        log_info "Waiting for backend to be ready..."
        sleep 5
        apply_migrations
        echo ""
        
        log_info "Backend available at: http://localhost:${BACKEND_PORT:-8086}"
        log_info "View logs with: $(basename "$0") --logs"
        log_info "Stop with: $(basename "$0") --down"
    else
        log_info "Backend available at: http://localhost:${BACKEND_PORT:-8086}"
        log_info "Press Ctrl+C to stop"
        echo ""
        
        # Start backend and run migrations in background
        (
            sleep 10
            apply_migrations
        ) &
        
        $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up backend
    fi
}

# Stop services
stop_services() {
    log_info "Stopping production services..."
    $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" down
    log_success "Services stopped"
}

# Show logs
show_logs() {
    local service="${1:-}"
    local follow="${2:-true}"
    
    if [ "$follow" = true ]; then
        if [ -n "$service" ]; then
            $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" logs -f "$service"
        else
            $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" logs -f
        fi
    else
        if [ -n "$service" ]; then
            $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" logs "$service"
        else
            $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" logs
        fi
    fi
}

# Show status
show_status() {
    log_info "Service status:"
    $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" ps
}

# Backup database
backup_database() {
    local backup_dir="$PROJECT_DIR/backups/postgres"
    mkdir -p "$backup_dir"
    local backup_file="$backup_dir/txwtf_$(date +%Y%m%d_%H%M%S).sql"
    log_info "Creating database backup: $backup_file"
    
    # Source env file for password
    source "$ENV_FILE" 2>/dev/null || true
    
    docker exec txwtf-prod-postgres pg_dump \
        -U "${POSTGRES_USER:-txwtf}" \
        -d "${POSTGRES_DB:-txwtf}" \
        > "$backup_file"
    
    gzip "$backup_file"
    log_success "Backup created: ${backup_file}.gz"
    log_info "To restore, use: $(basename "$0") --restore ${backup_file}.gz"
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
        log_info "Usage: $(basename "$0") --restore <backup_file.sql.gz>"
        log_info "Available backups:"
        ls -la "$PROJECT_DIR/backups/postgres/"*.gz 2>/dev/null || echo "  No backups found"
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

    log_warn "This will REPLACE ALL DATA in the database!"
    read -p "Are you sure you want to restore from $backup_file? (yes/no): " confirm

    if [ "$confirm" != "yes" ]; then
        log_info "Restore cancelled"
        exit 0
    fi

    # Source env file for credentials
    source "$ENV_FILE" 2>/dev/null || true

    log_info "Restoring database from: $backup_file"

    # Stop the backend for the restore. Left running, it would read and write
    # a half-restored database, and keep serving the settings it held before
    # (txwtf/core/settings.py) until its next reconcile.
    local backend_was_running=false
    if [ "$(docker inspect -f '{{.State.Running}}' txwtf-prod-backend 2>/dev/null)" = "true" ]; then
        backend_was_running=true
        log_info "Stopping the backend for the restore..."
        $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" stop backend
    fi

    # Empty the public schema, then load the backup, all in one transaction,
    # as deploy-production.sh --restore-db does (its comment says why).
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

    if [ "$status" -ne 0 ]; then
        log_error "Database restore failed; it ran as one transaction, so the database is unchanged"
        if [ "$backend_was_running" = true ]; then
            log_warn "The backend is still stopped; check the database, then: $DOCKER_COMPOSE -f $COMPOSE_FILE --env-file $ENV_FILE up -d backend"
        fi
        exit 1
    fi

    log_success "Database restored from: $backup_file"

    if [ "$backend_was_running" = true ]; then
        log_info "Starting the backend again..."
        $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d backend
        log_info "View logs with: $(basename "$0") --logs backend"
    fi
}

# Reset database (dangerous!)
reset_database() {
    log_warn "==============================================="
    log_warn "  WARNING: This will DELETE ALL DATA!"
    log_warn "==============================================="
    log_warn ""
    log_warn "This will:"
    log_warn "  1. Stop all services"
    log_warn "  2. Delete the PostgreSQL volume (all data)"
    log_warn "  3. Restart with a fresh database"
    log_warn ""
    
    read -p "Type 'DELETE ALL DATA' to confirm: " confirm
    
    if [ "$confirm" != "DELETE ALL DATA" ]; then
        log_info "Reset cancelled"
        exit 0
    fi
    
    log_info "Creating backup before reset..."
    backup_database || log_warn "Backup failed, continuing anyway..."
    
    log_info "Stopping services..."
    $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" down
    
    log_info "Removing PostgreSQL volume..."
    docker volume rm txwtf-prod-postgres-data 2>/dev/null || true
    
    log_info "Database volume removed. On next start, use --init-db to reinitialize."
    log_success "Database reset complete"
    log_info ""
    log_info "To start with fresh database:"
    log_info "  $(basename "$0") --init-db --root-password <YOUR_PASSWORD>"
}

# Reset storage backend (dangerous!)
reset_storage() {
    log_warn "==============================================="
    log_warn "  WARNING: This will DELETE ALL UPLOADED FILES!"
    log_warn "==============================================="
    log_warn ""
    log_warn "This will delete all user uploads including:"
    log_warn "  - Post attachments (images, videos, files)"
    log_warn "  - User avatars"
    log_warn "  - Any other uploaded content"
    log_warn ""
    
    # Source env file to check storage backend type
    source "$ENV_FILE" 2>/dev/null || true
    
    local storage_backend="${TXWTF_STORAGE_BACKEND:-filesystem}"
    local storage_path="${TXWTF_STORAGE_PATH:-/tmp/txwtf-uploads}"
    
    log_warn "Storage backend: $storage_backend"
    if [ "$storage_backend" = "filesystem" ]; then
        log_warn "Storage path: $storage_path"
    fi
    log_warn ""
    
    read -p "Type 'DELETE ALL FILES' to confirm: " confirm
    
    if [ "$confirm" != "DELETE ALL FILES" ]; then
        log_info "Reset cancelled"
        exit 0
    fi
    
    case "$storage_backend" in
        filesystem)
            log_info "Removing filesystem storage volume..."
            # Stop services first to release the volume
            $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" down 2>/dev/null || true
            
            # Remove the data volume
            docker volume rm txwtf-prod-data 2>/dev/null || true
            
            # Also clear local path if it exists outside Docker
            if [ -d "$storage_path" ] && [ "$storage_path" != "/" ]; then
                log_info "Clearing local storage path: $storage_path"
                rm -rf "${storage_path:?}"/* 2>/dev/null || true
            fi
            
            log_success "Filesystem storage cleared"
            ;;
        s3)
            log_info "Clearing S3 storage..."
            
            local s3_bucket="${TXWTF_STORAGE_S3_BUCKET:-txwtf-uploads}"
            local s3_endpoint="${TXWTF_STORAGE_S3_ENDPOINT_URL:-}"
            local s3_access_key="${TXWTF_STORAGE_S3_ACCESS_KEY:-}"
            local s3_secret_key="${TXWTF_STORAGE_S3_SECRET_KEY:-}"
            
            if [ -z "$s3_endpoint" ] || [ -z "$s3_access_key" ] || [ -z "$s3_secret_key" ]; then
                log_error "S3 credentials not configured in $ENV_FILE"
                log_info "Set TXWTF_STORAGE_S3_ENDPOINT_URL, TXWTF_STORAGE_S3_ACCESS_KEY, TXWTF_STORAGE_S3_SECRET_KEY"
                exit 1
            fi
            
            # Use the AWS CLI or rclone, whichever is installed
            if command -v aws &> /dev/null; then
                log_info "Using AWS CLI to clear bucket: $s3_bucket"
                AWS_ACCESS_KEY_ID="$s3_access_key" \
                AWS_SECRET_ACCESS_KEY="$s3_secret_key" \
                aws --endpoint-url "$s3_endpoint" s3 rm "s3://$s3_bucket" --recursive
            elif command -v rclone &> /dev/null; then
                log_info "Using rclone to clear bucket: $s3_bucket"
                # Remote defined only in the environment; RCLONE_CONFIG='' keeps
                # rclone's configuration in memory (no rclone.conf is written).
                # Deletes every object and keeps the bucket, like `aws s3 rm --recursive`.
                RCLONE_CONFIG='' \
                RCLONE_CONFIG_TXWTFRESET_TYPE=s3 \
                RCLONE_CONFIG_TXWTFRESET_PROVIDER=Other \
                RCLONE_CONFIG_TXWTFRESET_ENDPOINT="$s3_endpoint" \
                RCLONE_CONFIG_TXWTFRESET_REGION="${TXWTF_STORAGE_S3_REGION:-us-east-1}" \
                RCLONE_CONFIG_TXWTFRESET_FORCE_PATH_STYLE=true \
                RCLONE_CONFIG_TXWTFRESET_NO_CHECK_BUCKET=true \
                RCLONE_CONFIG_TXWTFRESET_ACCESS_KEY_ID="$s3_access_key" \
                RCLONE_CONFIG_TXWTFRESET_SECRET_ACCESS_KEY="$s3_secret_key" \
                rclone delete "txwtfreset:$s3_bucket"
            else
                log_error "Neither the 'aws' CLI nor 'rclone' found"
                log_info "Install AWS CLI: pip install awscli"
                log_info "Or install rclone (MIT): https://rclone.org/install/ or 'cvcpkg install rclone'"
                exit 1
            fi
            
            log_success "S3 storage cleared"
            ;;
        *)
            log_error "Unknown storage backend: $storage_backend"
            exit 1
            ;;
    esac
    
    log_info ""
    log_info "Storage has been cleared. Uploaded files will need to be re-uploaded."
    log_warn "Note: Database still contains references to deleted files."
    log_info "Consider running --reset-db as well for a complete reset."
}

# Download/update GeoIP database
update_geoip() {
    log_info "Updating GeoIP database..."
    
    local geoip_dir="${PROJECT_DIR}/data/geoip"
    local geoip_file="${geoip_dir}/GeoLite2-City.mmdb"
    local license_key="${MAXMIND_LICENSE_KEY:-}"
    
    # Create directory if not exists
    mkdir -p "$geoip_dir"
    
    if [ -z "$license_key" ]; then
        log_error "MAXMIND_LICENSE_KEY not set"
        log_info ""
        log_info "To use GeoIP, you need a MaxMind account and license key:"
        log_info "  1. Create account at https://www.maxmind.com/en/geolite2/signup"
        log_info "  2. Generate a license key in your account settings"
        log_info "  3. Set MAXMIND_LICENSE_KEY environment variable or add to $ENV_FILE"
        log_info ""
        log_info "Example:"
        log_info "  export MAXMIND_LICENSE_KEY=your_license_key"
        log_info "  $(basename "$0") --update-geoip"
        exit 1
    fi
    
    local download_url="https://download.maxmind.com/app/geoip_download?edition_id=GeoLite2-City&license_key=${license_key}&suffix=tar.gz"
    local temp_file="${geoip_dir}/GeoLite2-City.tar.gz"
    
    log_info "Downloading GeoLite2-City database..."
    if curl -sSL -o "$temp_file" "$download_url"; then
        log_info "Extracting database..."
        
        # Extract the mmdb file from the tarball
        local extract_dir=$(mktemp -d)
        tar -xzf "$temp_file" -C "$extract_dir"
        
        # Find the mmdb file
        local mmdb_file=$(find "$extract_dir" -name "GeoLite2-City.mmdb" -type f | head -1)
        
        if [ -n "$mmdb_file" ] && [ -f "$mmdb_file" ]; then
            mv "$mmdb_file" "$geoip_file"
            rm -rf "$extract_dir" "$temp_file"
            log_success "GeoIP database updated: $geoip_file"
            
            # Set environment variable for the application
            export GEOIP_DATABASE_PATH="$geoip_file"
            log_info "Set GEOIP_DATABASE_PATH=$geoip_file"
        else
            rm -rf "$extract_dir" "$temp_file"
            log_error "Failed to find GeoLite2-City.mmdb in downloaded archive"
            exit 1
        fi
    else
        log_error "Failed to download GeoIP database"
        log_info "Check your license key and network connection"
        exit 1
    fi
}

# Check GeoIP database status
check_geoip() {
    log_info "Checking GeoIP database..."
    
    local geoip_dir="${PROJECT_DIR}/data/geoip"
    local geoip_file="${geoip_dir}/GeoLite2-City.mmdb"
    
    if [ -f "$geoip_file" ]; then
        local file_date=$(stat -c %y "$geoip_file" 2>/dev/null || stat -f "%Sm" "$geoip_file" 2>/dev/null || echo "unknown")
        local file_size=$(stat -c %s "$geoip_file" 2>/dev/null || stat -f "%z" "$geoip_file" 2>/dev/null || echo "unknown")
        
        log_success "GeoIP database found"
        log_info "  Path: $geoip_file"
        log_info "  Modified: $file_date"
        log_info "  Size: $file_size bytes"
        log_info ""
        log_info "Database is updated monthly by MaxMind."
        log_info "Run '$(basename "$0") --update-geoip' to update."
    else
        log_warn "GeoIP database not found"
        log_info "  Expected at: $geoip_file"
        log_info ""
        log_info "IP geolocation is disabled without the database."
        log_info "Run '$(basename "$0") --update-geoip' to download."
    fi
}

# Apply database migrations (handles existing databases without alembic_version)
apply_migrations() {
    log_info "Running database migrations..."
    
    # Check if alembic_version table exists (indicates migrations are already set up)
    local has_alembic_version
    has_alembic_version=$($DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
        exec -T backend python -c "
import asyncio
import os
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

async def check():
    url = os.getenv('TXWTF_DATABASE_URL') or os.getenv('DATABASE_URL') or 'sqlite+aiosqlite:///./txwtf.db'
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        try:
            result = await conn.execute(text('SELECT 1 FROM alembic_version LIMIT 1'))
            result.fetchone()
            print('yes')
        except:
            print('no')
    await engine.dispose()

asyncio.run(check())
" 2>/dev/null || echo "error")
    
    if [ "$has_alembic_version" = "no" ]; then
        # Existing database without migrations - check if user table exists
        log_info "Detected existing database without migration tracking"
        log_info "Stamping database with initial_baseline..."
        if $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
            exec -T backend alembic stamp initial_baseline 2>/dev/null; then
            log_success "Database stamped with initial_baseline"
        else
            log_warn "Failed to stamp database - may need manual intervention"
            return 1
        fi
    elif [ "$has_alembic_version" = "error" ]; then
        log_warn "Could not check migration status - backend may not be ready"
        return 1
    fi
    
    # Now run upgrade
    if $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
        exec -T backend alembic upgrade head 2>/dev/null; then
        log_success "Database migrations applied"
    else
        log_warn "Migration failed or already up to date"
    fi
}

# Run database migrations
run_migrations() {
    local migration_arg="${1:-upgrade}"
    local migration_target="${2:-head}"
    
    log_info "Running database migrations..."
    
    # Ensure services are running
    if ! $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" ps | grep -q "backend.*running"; then
        log_info "Starting services for migration..."
        $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" up -d
        log_info "Waiting for services to be ready..."
        sleep 10
    fi
    
    case "$migration_arg" in
        upgrade)
            log_info "Upgrading database to: $migration_target"
            $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
                exec backend alembic upgrade "$migration_target"
            log_success "Migration complete"
            ;;
        downgrade)
            log_warn "Downgrading database to: $migration_target"
            $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
                exec backend alembic downgrade "$migration_target"
            log_success "Downgrade complete"
            ;;
        current)
            log_info "Current migration version:"
            $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
                exec backend alembic current
            ;;
        history)
            log_info "Migration history:"
            $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
                exec backend alembic history
            ;;
        stamp)
            log_info "Stamping database at: $migration_target"
            $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
                exec backend alembic stamp "$migration_target"
            log_success "Database stamped at $migration_target"
            ;;
        *)
            log_error "Unknown migration command: $migration_arg"
            log_info "Valid commands: upgrade, downgrade, current, history, stamp"
            exit 1
            ;;
    esac
}

# Print usage
print_usage() {
    cat << EOF
TX.WTF Production Runner

Runs the TX.WTF backend in a production-like configuration with
PostgreSQL and Redis persistence.

Usage:
    $(basename "$0") [OPTIONS]

Options:
    --help, -h          Show this help message
    --detach, -d        Run in background (detached mode)
    --timezone, -tz TZ  Set application timezone (e.g., America/New_York, UTC)
    --init-db           Initialize database on first startup (creates schema and root user)
    --root-password PW  Set the root user password (required with --init-db)
    --down              Stop all services
    --build             Force rebuild backend image
    --logs [SERVICE]    Show logs (optionally for specific service)
    --status            Show service status
    --backup            Create database backup (saved to ./backups/postgres/)
    --restore FILE      Restore database from backup file (.sql or .sql.gz)
    --reset-db          DELETE ALL DATABASE DATA (creates backup first)
    --reset-storage     DELETE ALL UPLOADED FILES (images, videos, attachments)
    --reset-all         DELETE EVERYTHING (database + storage)
    --update-geoip      Download/update the GeoIP database (requires MAXMIND_LICENSE_KEY)
    --check-geoip       Check status of GeoIP database
    --migrate [CMD]     Run database migrations (CMD: upgrade, downgrade, current, history, stamp)
    --shell             Start shell in backend container

Configuration:
    Edit $ENV_FILE to customize:
    - Database credentials (POSTGRES_PASSWORD)
    - JWT secret (TXWTF_JWT_SECRET)
    - Root user password (TXWTF_ROOT_PASSWORD)
    - Database initialization (TXWTF_INIT_DB=true/false)
    - Port mappings
    - CCXT API keys

Examples:
    # Start in foreground
    $(basename "$0")

    # Start in background
    $(basename "$0") --detach

    # View logs
    $(basename "$0") --logs backend

    # Create backup before upgrade
    $(basename "$0") --backup

    # Stop everything
    $(basename "$0") --down

Database Management:
    FIRST TIME SETUP:
        $(basename "$0") --init-db --root-password MySecurePass123

    BACKUP:
        $(basename "$0") --backup
        Creates: ./backups/postgres/txwtf_YYYYMMDD_HHMMSS.sql.gz

    RESTORE:
        $(basename "$0") --restore ./backups/postgres/txwtf_20260205_120000.sql.gz
        WARNING: This replaces all data in the database!

    RESET DATABASE (CLEAR ALL DATA):
        $(basename "$0") --reset-db
        This will:
        1. Create a backup of current data
        2. Stop all services
        3. Delete the PostgreSQL data volume
        4. You must then restart with --init-db to recreate the schema

        After reset, start fresh with:
        $(basename "$0") --init-db --root-password MyNewPassword

Storage Management:
    Storage backend is configured via TXWTF_STORAGE_BACKEND in $ENV_FILE:
    - filesystem: Local/Docker volume storage (default)
    - s3: S3-compatible object storage (SeaweedFS, AWS S3, ...)

    RESET STORAGE (DELETE ALL UPLOADS):
        $(basename "$0") --reset-storage
        This will delete all uploaded files:
        - Post attachments (images, videos, documents)
        - User avatars
        - Any other uploaded content
        
        For the S3 backend, requires the 'aws' CLI or 'rclone'.

    RESET EVERYTHING:
        $(basename "$0") --reset-all
        Resets both database AND storage for a complete fresh start.

Data Persistence:
    Data is stored in Docker volumes:
    - txwtf-prod-postgres-data: PostgreSQL database
    - txwtf-prod-redis-data: Redis data
    - txwtf-prod-data: Application data (uploads, etc.)
    - txwtf-prod-logs: Application logs

    Backups are stored in:
    - ./backups/postgres/

Security Notes:
    1. Change POSTGRES_PASSWORD in $ENV_FILE
    2. Change TXWTF_JWT_SECRET in $ENV_FILE
    3. Consider using Docker secrets for sensitive values
    4. Enable firewall rules for exposed ports
    5. Set up SSL/TLS termination with a reverse proxy

EOF
}

# Main entry point
main() {
    cd "$PROJECT_DIR"
    
    local do_build=false
    local do_detach=false
    
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --help|-h)
                print_usage
                exit 0
                ;;
            --detach|-d)
                do_detach=true
                shift
                ;;
            --timezone|-tz)
                shift
                APP_TIMEZONE="$1"
                export TXWTF_TIMEZONE="$1"
                shift
                ;;
            --init-db)
                DO_INIT_DB="true"
                export TXWTF_INIT_DB="true"
                shift
                ;;
            --root-password)
                shift
                ROOT_PASSWORD="$1"
                export TXWTF_ROOT_PASSWORD="$1"
                shift
                ;;
            --down)
                check_dependencies
                generate_compose_file
                stop_services
                exit 0
                ;;
            --build)
                do_build=true
                shift
                ;;
            --logs)
                check_dependencies
                generate_compose_file
                generate_env_file
                shift
                show_logs "$1"
                exit 0
                ;;
            --status)
                check_dependencies
                generate_compose_file
                show_status
                exit 0
                ;;
            --backup)
                check_dependencies
                backup_database
                exit 0
                ;;
            --restore)
                check_dependencies
                shift
                restore_database "$1"
                exit 0
                ;;
            --reset-db)
                check_dependencies
                generate_compose_file
                generate_env_file
                reset_database
                exit 0
                ;;
            --reset-storage)
                check_dependencies
                generate_compose_file
                generate_env_file
                reset_storage
                exit 0
                ;;
            --reset-all)
                check_dependencies
                generate_compose_file
                generate_env_file
                log_warn "This will reset BOTH database AND storage!"
                reset_database
                reset_storage
                exit 0
                ;;
            --update-geoip)
                update_geoip
                exit 0
                ;;
            --check-geoip)
                check_geoip
                exit 0
                ;;
            --migrate)
                check_dependencies
                generate_compose_file
                generate_env_file
                shift
                local migrate_cmd="${1:-upgrade}"
                local migrate_target="${2:-head}"
                if [ -n "$1" ]; then shift; fi
                if [ -n "$1" ]; then shift; fi
                run_migrations "$migrate_cmd" "$migrate_target"
                exit 0
                ;;
            --shell)
                check_dependencies
                generate_compose_file
                generate_env_file
                $DOCKER_COMPOSE -f "$COMPOSE_FILE" --env-file "$ENV_FILE" \
                    exec backend /bin/bash
                exit 0
                ;;
            *)
                log_error "Unknown option: $1"
                print_usage
                exit 1
                ;;
        esac
    done
    
    check_dependencies
    generate_compose_file
    generate_dockerfile
    generate_env_file
    create_directories
    
    if [ "$do_build" = true ]; then
        build_backend
    fi
    
    # Build if image doesn't exist
    if ! docker images | grep -q "txwtf.*prod.*backend\|txwtf.*production.*backend"; then
        build_backend
    fi
    
    start_all "$do_detach"
}

main "$@"
