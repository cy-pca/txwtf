# Docker Integration

This document describes how to run TX.WTF using Docker for testing, development, and production deployments.

## Prerequisites

Before using any of the Docker scripts, ensure you have:

1. **Docker Engine** installed and running
2. **Docker Compose** (v2 recommended, included with Docker Desktop)
3. Your user added to the `docker` group (Linux):
   ```bash
   sudo usermod -aG docker $USER
   # Log out and back in, or use:
   sg docker -c "./scripts/script-name.sh"
   ```

## Quick Start

| Use Case | Script | Command |
|----------|--------|---------|
| Run tests | `run-tests.sh` | `./scripts/run-tests.sh` |
| Load testing | `load-test.sh` | `./scripts/load-test.sh` |
| Integration test | `integration-test.sh` | `./scripts/integration-test.sh --ccxt` |
| QA stack (backend + deps) | `integration-test.sh` | `./scripts/integration-test.sh --qa` |
| **Production** | `deploy-production.sh` | `./scripts/deploy-production.sh` |

> 📘 **Production Deployment**: For complete production setup including Apache2 reverse proxy configuration and SSL/TLS, see [PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md)

---

## Test Suite Runner (`run-tests.sh`)

Runs the complete pytest test suite with PostgreSQL and Redis in Docker containers.

### Features

- Ephemeral PostgreSQL database (uses tmpfs for speed)
- Redis for registry and event store
- Automatic Dockerfile generation
- Poetry-based dependency management (no requirements.txt)
- Isolated network for tests
- Non-conflicting ports (5435 for PostgreSQL, 6382 for Redis)

### Usage

```bash
# Run all tests in Docker
./scripts/run-tests.sh

# Run tests locally using Docker infrastructure only
./scripts/run-tests.sh --local

# Run specific test file
./scripts/run-tests.sh --local -- tests/test_api.py

# Open shell in test container for debugging
./scripts/run-tests.sh --shell

# Clean up test containers
./scripts/run-tests.sh --down
```

### Options

| Option | Description |
|--------|-------------|
| `--local` | Run pytest locally, only use Docker for PostgreSQL/Redis |
| `--shell` | Start interactive shell in test container |
| `--down` | Stop and remove test containers |
| `--help` | Show help message |

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `TEST_POSTGRES_PORT` | `5435` | PostgreSQL port on host |
| `TEST_REDIS_PORT` | `6382` | Redis port on host |

### Example: CI Pipeline

```bash
#!/bin/bash
set -e
./scripts/run-tests.sh
echo "Tests passed!"
```

---

## Load Testing (`load-test.sh`)

Runs high-load stress tests with many concurrent agents and real market data.

### Features

- 64 agents across 8 processes (configurable)
- 30-day historical backfill (720 hours)
- Real market pricing from Coinbase and Kraken via CCXT
- PostgreSQL tuned for write-heavy workloads
- Resource limits on containers
- Quick mode for CI testing

### Usage

```bash
# Full load test (64 agents, 30 days backfill)
./scripts/load-test.sh

# Quick test for CI (16 agents, 24 hours backfill)
./scripts/load-test.sh --quick

# Custom configuration
AGENT_COUNT=128 AGENT_PROCESSES=16 ./scripts/load-test.sh

# Clean up after test
./scripts/load-test.sh --down
```

### Options

| Option | Description |
|--------|-------------|
| `--quick` | Quick test mode (24h backfill, 16 agents) |
| `--down` | Stop and remove load test containers |
| `--help` | Show help message |

### Environment Variables

| Variable | Default | Description |
|----------|---------|-------------|
| `AGENT_COUNT` | `64` | Total number of agents to spawn |
| `AGENT_PROCESSES` | `8` | Number of agent processes |
| `BACKFILL_HOURS` | `720` | Hours of historical data (30 days) |
| `NUM_USERS` | `256` | Number of test users to create |
| `NUM_TRADES` | `500` | Number of trades to simulate |
| `LOADTEST_POSTGRES_PORT` | `5436` | PostgreSQL port on host |
| `LOADTEST_REDIS_PORT` | `6383` | Redis port on host |

### PostgreSQL Tuning

The load test uses aggressive PostgreSQL settings for maximum write throughput:

```
synchronous_commit=off      # Async commits for speed
fsync=off                   # Skip fsync (test only!)
full_page_writes=off        # Reduce WAL volume
shared_buffers=512MB        # Large buffer pool
work_mem=32MB               # Per-operation memory
```

> ⚠️ **Warning**: These settings sacrifice durability for speed. Never use in production.

---

## Production Deployment (`run-production.sh`)

Runs the TX.WTF backend in a production-ready configuration with persistent storage.

### Features

- PostgreSQL 16 with persistent volume storage
- Valkey 9 (Redis-compatible, BSD-3) with AOF persistence
- Multi-stage Docker build for smaller images
- Poetry-based dependency management (uses `pyproject.toml`, no requirements.txt export)
- Health checks and automatic restarts
- Secure defaults with generated secrets
- Database backup support
- Non-root container execution

### Usage

```bash
# Start in foreground (for testing)
./scripts/run-production.sh

# Start in background (production)
./scripts/run-production.sh --detach

# View logs
./scripts/run-production.sh --logs
./scripts/run-production.sh --logs backend

# Check status
./scripts/run-production.sh --status

# Create database backup
./scripts/run-production.sh --backup

# Stop all services
./scripts/run-production.sh --down

# Rebuild after code changes
./scripts/run-production.sh --build --detach
```

### Options

| Option | Description |
|--------|-------------|
| `--detach`, `-d` | Run in background |
| `--down` | Stop all services |
| `--build` | Force rebuild backend image |
| `--logs [SERVICE]` | View logs (optionally for specific service) |
| `--status` | Show service status |
| `--backup` | Create PostgreSQL backup |
| `--shell` | Start shell in backend container |
| `--help` | Show help message |

### Configuration

On first run, the script generates `.env.production` with secure defaults:

```bash
# .env.production
POSTGRES_USER=txwtf
POSTGRES_PASSWORD=<generated>
POSTGRES_DB=txwtf

TXWTF_JWT_SECRET=<generated>
TXWTF_BACKEND_HOSTNAME=0.0.0.0
TXWTF_BACKEND_PORT=8086

# Optional: CCXT API keys for real market data
# CCXT_API_KEY=
# CCXT_API_SECRET=
```

> ⚠️ **Important**: Review and update `.env.production` before deploying!

### Data Persistence

Data is stored in named Docker volumes:

| Volume | Purpose |
|--------|---------|
| `txwtf-prod-postgres-data` | PostgreSQL database files |
| `txwtf-prod-redis-data` | Redis AOF persistence |
| `txwtf-prod-data` | Application data (uploads, exports) |
| `txwtf-prod-logs` | Application logs |

### Backups

Database backups are stored in `./backups/postgres/`:

```bash
# Create manual backup
./scripts/run-production.sh --backup

# List backups
ls -la backups/postgres/

# Restore from backup: replaces everything in the database
./scripts/run-production.sh --restore backups/postgres/txwtf_20260129_120000.sql.gz
```

`--restore` works the same way as `./scripts/deploy-production.sh --restore-db`:

- It refuses a backup that doesn't decompress, or whose last lines don't
  include pg_dump's `-- PostgreSQL database dump complete` line.
- It stops the backend, then empties the `public` schema and loads the dump in
  one transaction. If anything fails, the database is unchanged, the command
  exits non-zero, and the backend stays stopped.
- After a successful restore, it starts the backend again.

The backend must be stopped for a restore. A running one reads and writes the
database while it is half restored, and serves the settings it held before
the restore until it reloads them (a settings reconcile runs every
`TXWTF_SETTINGS_RECONCILE_SECONDS`, 30 s by default).

To restore by hand, follow
[Restore from Backup](PRODUCTION_DEPLOYMENT.md#restore-from-backup). A dump
piped straight into `psql` doesn't replace a database that has its tables. It
mixes the backup's rows into the current ones, and psql still exits 0. Use the
`txwtf-prod-postgres` container's own `psql`, as the scripts do: dumps from
pg_dump 16.10 and later carry `\restrict`/`\unrestrict` meta-commands that an
older `psql` doesn't know.

### Security Checklist

Before deploying to production:

- [ ] Update `POSTGRES_PASSWORD` in `.env.production`
- [ ] Update `TXWTF_JWT_SECRET` in `.env.production`
- [ ] Configure firewall rules for ports 5432, 6379, 8086
- [ ] Set up SSL/TLS termination with nginx or Traefik
- [ ] Configure log rotation
- [ ] Set up automated backups
- [ ] Use Docker secrets for sensitive values

### Reverse Proxy Example (nginx)

```nginx
server {
    listen 443 ssl http2;
    server_name api.tx.wtf;

    ssl_certificate /etc/letsencrypt/live/api.tx.wtf/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/api.tx.wtf/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:8086;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

### Reverse Proxy Example (Apache2)

Enable required modules:

```bash
sudo a2enmod proxy proxy_http ssl headers rewrite
sudo systemctl restart apache2
```

Virtual host configuration:

```apache
<VirtualHost *:443>
    ServerName api.tx.wtf
    
    SSLEngine on
    SSLCertificateFile /etc/letsencrypt/live/api.tx.wtf/fullchain.pem
    SSLCertificateKeyFile /etc/letsencrypt/live/api.tx.wtf/privkey.pem
    
    # Proxy settings
    ProxyPreserveHost On
    ProxyRequests Off
    
    # Backend proxy
    ProxyPass / http://127.0.0.1:8086/
    ProxyPassReverse / http://127.0.0.1:8086/
    
    # Headers
    RequestHeader set X-Forwarded-Proto "https"
    RequestHeader set X-Forwarded-Port "443"
    
    # Optional: WebSocket support (if needed)
    RewriteEngine On
    RewriteCond %{HTTP:Upgrade} websocket [NC]
    RewriteCond %{HTTP:Connection} upgrade [NC]
    RewriteRule ^/?(.*) ws://127.0.0.1:8086/$1 [P,L]
    
    # Logging
    ErrorLog ${APACHE_LOG_DIR}/txwtf-error.log
    CustomLog ${APACHE_LOG_DIR}/txwtf-access.log combined
</VirtualHost>

# Redirect HTTP to HTTPS
<VirtualHost *:80>
    ServerName api.tx.wtf
    Redirect permanent / https://api.tx.wtf/
</VirtualHost>
```

---

## Integration Testing (`integration-test.sh`)

The existing integration test script for comprehensive backend testing.

### Usage

```bash
# Basic integration test
./scripts/integration-test.sh

# With real CCXT pricing
./scripts/integration-test.sh --ccxt --ccxt-exchange=coinbase

# With backfill
./scripts/integration-test.sh --ccxt --ccxt-exchange=coinbase --backfill

# With agents
./scripts/integration-test.sh --agents

# Full test
./scripts/integration-test.sh --ccxt --ccxt-exchange=coinbase --backfill --agents
```

### Common Options

| Option | Description |
|--------|-------------|
| `--ccxt` | Enable real market pricing via CCXT |
| `--ccxt-exchange=NAME` | Exchange to use (coinbase, kraken, etc.) |
| `--backfill` | Generate historical price data |
| `--agents` | Start agent processes |
| `--down` | Clean up containers |

---

## Troubleshooting

### Permission Denied

If you see permission errors when running Docker commands:

```bash
# Add user to docker group
sudo usermod -aG docker $USER

# Option 1: Log out and back in
# Option 2: Use sg to run in docker group
sg docker -c "./scripts/run-tests.sh"
```

### Port Already in Use

Each script uses different ports to avoid conflicts:

| Script | PostgreSQL | Redis | Backend |
|--------|------------|-------|---------|
| `integration-test.sh` | 5433 | 6380 | 8087 |
| `run-tests.sh` | 5435 | 6382 | - |
| `load-test.sh` | 5436 | 6383 | 8088 |
| `run-production.sh` | 5432 | 6379 | 8086 |

If ports conflict, set environment variables:

```bash
TEST_POSTGRES_PORT=5440 TEST_REDIS_PORT=6390 ./scripts/run-tests.sh
```

### Container Won't Start

Check logs for the failing container:

```bash
# For production
./scripts/run-production.sh --logs postgres

# For tests
docker compose -f docker-compose.test.yml logs
```

### Database Connection Errors

Ensure the database is healthy before the backend starts:

```bash
# Check service health
docker compose -f docker-compose.production.yml ps

# Manually test connection
docker exec txwtf-prod-postgres pg_isready -U txwtf
```

### Cleaning Up

Remove all containers and volumes:

```bash
# Stop and remove containers
./scripts/run-production.sh --down

# Remove volumes (WARNING: deletes all data!)
docker volume rm txwtf-prod-postgres-data txwtf-prod-redis-data txwtf-prod-data txwtf-prod-logs
```

---

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                        Docker Host                          │
│  ┌─────────────────────────────────────────────────────┐   │
│  │                  txwtf-prod network                  │   │
│  │                                                      │   │
│  │  ┌──────────────┐  ┌──────────────┐  ┌──────────┐   │   │
│  │  │  PostgreSQL  │  │    Redis     │  │ Backend  │   │   │
│  │  │   :5432      │  │    :6379     │  │  :8086   │   │   │
│  │  └──────┬───────┘  └──────┬───────┘  └────┬─────┘   │   │
│  │         │                 │               │         │   │
│  │         └─────────────────┴───────────────┘         │   │
│  │                         │                           │   │
│  └─────────────────────────┼───────────────────────────┘   │
│                            │                               │
│  ┌─────────────────────────┼───────────────────────────┐   │
│  │         Docker Volumes  │                           │   │
│  │  ┌──────────────┐  ┌────┴─────┐  ┌──────────────┐   │   │
│  │  │ postgres-data│  │redis-data│  │  app-data    │   │   │
│  │  └──────────────┘  └──────────┘  └──────────────┘   │   │
│  └─────────────────────────────────────────────────────┘   │
│                                                             │
└─────────────────────────────────────────────────────────────┘
                              │
                              ▼
                    ┌─────────────────┐
                    │  nginx/Traefik  │
                    │   (optional)    │
                    └─────────────────┘
                              │
                              ▼
                         Internet
```

---

## Clustered Deployment (`docker-compose.cluster.yml`)

For horizontal scaling and high availability, `docker-compose.cluster.yml`
brings up a multi-node reference topology (see also the federation guide in
[FEDERATION.md](FEDERATION.md)):

```
                       ┌──────────────┐
        Internet ───▶  │  nginx LB    │  :8080
                       └──────┬───────┘
                   ┌──────────┴──────────┐
                   ▼                     ▼
             ┌──────────┐          ┌──────────┐
             │ backend1 │          │ backend2 │   TXWTF_CLUSTER_MODE=1
             └────┬─────┘          └────┬─────┘
                  │  shared backing services │
      ┌───────────┼─────────────┬───────────┼───────────┐
      ▼           ▼             ▼           ▼           ▼
  Postgres    Postgres        Redis       SeaweedFS (event bus,
  primary  ◀─ replica      (bus, leader   (S3       WS fan-out)
  (writes)    (reads)       lease, locks) uploads)
```

What the cluster demonstrates:

- **Stateless app nodes** — every node runs the identical image; there is no
  node-local state. Node-local concerns are externalized: uploads go to
  **SeaweedFS (S3)**, the event bus / WebSocket fan-out / presence go through
  **Redis**, and locks + the leader lease live in Redis.
- **Leader election for singletons** — only one node holds the
  `singleton-jobs` lease at a time, so background jobs (stats, GC, billing
  sweeps, federation workers, ...) run exactly once cluster-wide.
- **Read/write split** — writes target the Postgres primary; read paths can
  route to the streaming replica via `TXWTF_API_READ_DATABASE_URL`, with a
  per-user read-your-writes window in Redis.
- **Health probes** — each node exposes `/healthz` (liveness) and `/readyz`
  (DB + Redis + drain). The LB should route only to `readyz`-passing nodes.

### Bring it up

```bash
export TXWTF_JWT_SECRET=change-me
export TXWTF_ROOT_PASSWORD=change-me
export POSTGRES_PASSWORD=change-me
docker compose -f docker-compose.cluster.yml up --build
# LB is on http://localhost:8080 ; /healthz and /readyz are proxied per node.
```

The `migrate` one-shot runs Alembic against the primary before either app node
starts (no init-db race), and `seaweedfs-init` creates the uploads bucket
(SeaweedFS reads the test-only S3 credentials from `seaweedfs/s3.json`).

### Rolling deploy / graceful drain

The app supports zero-downtime rollouts because migrations are written to be
backward-compatible (expand/contract) so mixed-version nodes coexist:

1. Apply the (backward-compatible) migration: `alembic upgrade head` against
   the primary (the `migrate` service, or manually).
2. Deploy the new image to **one** node at a time. On `SIGTERM` a node flips
   `/readyz` to `503` (draining), finishes in-flight requests, releases its
   leader lease, and exits.
3. Wait for the replacement node's `/readyz` to pass before draining the next.
4. If the leader node is drained, the surviving node acquires the lease within
   ~1 lease TTL and resumes singleton jobs.

> Every singleton job is idempotent and re-entrant, so the brief two-leader
> window possible during failover cannot double-charge or double-delete.

### Verify the cluster

```bash
# Which node served the request? (LB logs the upstream)
docker compose -f docker-compose.cluster.yml logs -f lb

# Cluster membership + live heartbeats (admin, needs StatsJobView):
curl -H "Authorization: Bearer <admin-jwt>" http://localhost:8080/admin/cluster/nodes

# Kill the current leader and watch the other node take over singleton jobs:
docker compose -f docker-compose.cluster.yml stop backend1
```

