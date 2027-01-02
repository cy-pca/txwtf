# Production Deployment Guide

This guide covers deploying TX.WTF in a production environment with PostgreSQL, Redis, and Apache2 as a reverse proxy.

## Table of Contents

- [Prerequisites](#prerequisites)
- [Quick Start](#quick-start)
- [Configuration](#configuration)
- [Deployment](#deployment)
- [Automated Deploys from the prod Branch](#automated-deploys-from-the-prod-branch)
- [Apache2 Reverse Proxy Setup](#apache2-reverse-proxy-setup)
- [SSL/TLS Configuration](#ssltls-configuration)
- [Monitoring](#monitoring)
- [Backup and Recovery](#backup-and-recovery)
- [Maintenance](#maintenance)
- [Troubleshooting](#troubleshooting)

---

## Prerequisites

### Server Requirements

- **OS**: Linux (Ubuntu 22.04+ or Debian 12+ recommended)
- **RAM**: Minimum 4GB, recommended 8GB+
- **CPU**: 2+ cores recommended
- **Storage**: 20GB+ for application and data
- **Docker**: 24.0+ with Docker Compose v2
- **Apache2**: 2.4+ with mod_proxy, mod_proxy_http, mod_proxy_wstunnel, mod_ssl

### Install Docker

```bash
# Ubuntu/Debian
curl -fsSL https://get.docker.com -o get-docker.sh
sudo sh get-docker.sh
sudo usermod -aG docker $USER

# Log out and back in, then verify
docker --version
docker compose version
```

### Install Apache2

```bash
sudo apt update
sudo apt install -y apache2
sudo a2enmod proxy proxy_http proxy_wstunnel ssl headers rewrite
sudo systemctl enable apache2
sudo systemctl start apache2
```

---

## Quick Start

```bash
# 1. Clone the repository (if not already done)
git clone https://github.com/yourorg/txwtf.git
cd txwtf

# 2. Create production environment file
cp .env.production.example .env.production

# 3. Generate secure secrets and update .env.production
POSTGRES_PASSWORD=$(openssl rand -hex 32)
TXWTF_JWT_SECRET=$(openssl rand -hex 32)
TXWTF_ROOT_PASSWORD=$(openssl rand -hex 16)

echo "Generated secrets (save these!):"
echo "POSTGRES_PASSWORD=$POSTGRES_PASSWORD"
echo "TXWTF_JWT_SECRET=$TXWTF_JWT_SECRET"
echo "TXWTF_ROOT_PASSWORD=$TXWTF_ROOT_PASSWORD"

# 4. Update .env.production with the generated secrets
nano .env.production

# 5. Build and deploy
./scripts/deploy-production.sh --build

# 6. Initialize the database (only needed once - safe to run again)
./scripts/deploy-production.sh --init-db

# 7. Start the backend
./scripts/deploy-production.sh

# 8. Configure Apache2 reverse proxy (see below)
```

---

## Configuration

### Environment Variables

Edit `.env.production` with your settings:

```bash
# Database - REQUIRED: Change password!
POSTGRES_USER=txwtf
POSTGRES_PASSWORD=your_secure_password_here
POSTGRES_DB=txwtf

# Redis binding (localhost only for security)
REDIS_HOST_PORT=127.0.0.1:6379

# Backend binding (localhost only - accessed via reverse proxy)
BACKEND_HOST_PORT=127.0.0.1:8086
TXWTF_JWT_SECRET=your_secure_jwt_secret_here

# Root admin user (for init-db)
TXWTF_ROOT_USERNAME=root
TXWTF_ROOT_PASSWORD=your_secure_root_password_here
TXWTF_ROOT_EMAIL=admin@example.com

# Storage backend (filesystem is default, s3 for SeaweedFS/AWS S3)
TXWTF_STORAGE_BACKEND=filesystem
TXWTF_STORAGE_FS_PATH=/app/uploads
TXWTF_STORAGE_MAX_FILE_SIZE=1073741824  # 1GB

# Optional: Real market data via CCXT
# CCXT_API_KEY_COINBASE=your_key
# CCXT_API_SECRET_COINBASE=your_secret
```

### Storage Configuration

The storage backend controls where file uploads (attachments, avatars, etc.) are stored:

**Filesystem (default)**:
```bash
TXWTF_STORAGE_BACKEND=filesystem
TXWTF_STORAGE_FS_PATH=/app/uploads
```
Files are stored in a Docker volume and can be backed up/restored with the deploy script.

**S3-compatible (for SeaweedFS, AWS S3)**:
```bash
TXWTF_STORAGE_BACKEND=s3
TXWTF_STORAGE_S3_BUCKET=txwtf-uploads
TXWTF_STORAGE_S3_ENDPOINT_URL=http://localhost:8333  # For SeaweedFS and other self-hosted S3
TXWTF_STORAGE_S3_ACCESS_KEY=your_access_key
TXWTF_STORAGE_S3_SECRET_KEY=your_secret_key
```

### SeaweedFS S3 Storage (Self-Hosted)

[SeaweedFS](https://github.com/seaweedfs/seaweedfs) (Apache-2.0) runs as a
single-node `weed server -s3` container (master, volume server, filer and S3
gateway in one process) next to the backend. It replaces Garage, which is
AGPL-3.0; to move objects from an existing Garage deployment see
[SEAWEEDFS_MIGRATION.md](SEAWEEDFS_MIGRATION.md).

#### Quick Setup with SeaweedFS

1. **Create credentials, the S3 config and the bucket** (first time only):
```bash
./scripts/deploy-production.sh --init-seaweedfs
```

This will:
- Generate an access/secret key pair and append it to `.env.production` as
  `TXWTF_STORAGE_S3_ACCESS_KEY` / `TXWTF_STORAGE_S3_SECRET_KEY` (an existing
  pair there is reused)
- Write `seaweedfs/s3.production.json` (git-ignored, mode 600, owned by the
  container's `seaweed` user), the S3 identities file SeaweedFS mounts
- Start SeaweedFS and run `seaweedfs-init`, which creates the bucket and fails
  unless unsigned requests are refused

2. **Deploy with SeaweedFS S3**:
```bash
./scripts/deploy-production.sh --with-seaweedfs --build
# or
docker compose -f docker-compose.production.yml -f docker-compose.production-seaweedfs.yml --env-file .env.production up -d
```

The backend depends on `seaweedfs-init` completing, so a missing bucket or
an unenforced S3 config stops the deploy instead of failing uploads later.

#### SeaweedFS Configuration Options

| Variable | Default | Description |
|----------|---------|-------------|
| `TXWTF_STORAGE_S3_ACCESS_KEY` | (required) | S3 access key; must match `seaweedfs/s3.production.json` |
| `TXWTF_STORAGE_S3_SECRET_KEY` | (required) | S3 secret key; must match `seaweedfs/s3.production.json` |
| `TXWTF_STORAGE_S3_BUCKET` | `txwtf-uploads` | S3 bucket name for uploads |
| `TXWTF_STORAGE_S3_REGION` | `us-east-1` | SigV4 region (SeaweedFS accepts any) |
| `TXWTF_STORAGE_S3_PUBLIC_URL` | (empty) | Public URL for S3 if behind reverse proxy |
| `TXWTF_STORAGE_S3_MAX_POOL_CONNECTIONS` | `32` | Connections per backend process for short S3 operations (HEAD, PUT, DELETE, small GETs) |
| `TXWTF_STORAGE_S3_MAX_STREAM_CONNECTIONS` | `100` | Connections per backend process for streamed downloads; each one in progress holds a connection, and one past the limit waits for a free one |
| `SEAWEEDFS_S3_CONFIG` | `./seaweedfs/s3.production.json` | S3 identities JSON mounted into SeaweedFS |
| `SEAWEEDFS_S3_HOST_PORT` | `127.0.0.1:8333` | Host-side S3 bind address |

The S3 identities file has this shape (one identity, full access to its
buckets):

```json
{
  "identities": [
    {
      "name": "txwtf",
      "credentials": [{ "accessKey": "...", "secretKey": "..." }],
      "actions": ["Admin", "Read", "Write", "List", "Tagging"]
    }
  ]
}
```

To rotate keys, add the new pair to the file's `credentials`, restart
`seaweedfs`, switch `.env.production`, recreate the backend, then drop the old
pair. Only the S3 port is published (localhost); the master (9333), volume
(8080) and filer (8888) ports are reachable only inside the compose network.

#### Backing Up S3 Storage

The deploy script automatically detects the storage backend and backs up appropriately:

```bash
# Backup files (works with both filesystem and S3)
./scripts/deploy-production.sh --backup-files

# Full backup (database + files)
./scripts/deploy-production.sh --backup-all
```

S3 backups are stored as `txwtf_s3_YYYYMMDD_HHMMSS.tar.gz` in `./backups/uploads/`.

The S3 backup and restore run inside the `txwtf-prod-backend` container and use
[rclone](https://rclone.org/) (MIT) when it is installed there, otherwise the
AWS CLI; with neither, they stop with an error. rclone is optional and not part
of the image by default. To add it, install the official static binary
(<https://rclone.org/install/>, e.g. `rclone-v1.75.2-linux-amd64.zip` checked
against the release's signed `SHA256SUMS`) or the cvcpkg package
(`cvcpkg install rclone --prefix /usr/local`) into the image. The remote is
defined only through `RCLONE_CONFIG_TXWTFS3_*` environment variables of the
`docker exec` and rclone runs with an in-memory configuration, so no
`rclone.conf` with the S3 keys is written.
`--reset-storage` in `run-production.sh` likewise uses the AWS CLI or rclone on
the host.

#### Restoring S3 Storage

```bash
# Restore from S3 backup
./scripts/deploy-production.sh --restore-files backups/uploads/txwtf_s3_YYYYMMDD_HHMMSS.tar.gz
```

The script detects the backup type from the filename and restores appropriately.

### SMTP / Email Configuration

TX.WTF uses SMTP to send outgoing emails for:

- **Email verification** — users verify their email address after registration
- **Notification digests** — periodic emails summarizing unread notifications

SMTP settings can be provided in three ways (in order of precedence):

1. **Admin UI** — change settings at runtime in **Site Settings → Email**
2. **CLI flags** — `--smtp-host`, `--smtp-port`, `--smtp-user`, `--smtp-password`, `--smtp-from-address`, `--smtp-from-name`
3. **Environment variables** — `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM_ADDRESS`, `SMTP_FROM_NAME`

CLI/env values are seeded into the database on startup. Once stored, they can be changed by admins through the web UI without restarting the backend.

#### Environment Variables

Add these to your `.env.production`:

```bash
# SMTP Email Configuration
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USER=apikey
SMTP_PASSWORD=your-smtp-password
SMTP_FROM_ADDRESS=noreply@example.com
SMTP_FROM_NAME=tx.wtf
```

| Variable | Default | Description |
|----------|---------|-------------|
| `SMTP_HOST` | (empty) | SMTP server hostname (e.g., `smtp.gmail.com`, `smtp.sendgrid.net`) |
| `SMTP_PORT` | `587` | SMTP port — `587` for STARTTLS, `465` for SSL/TLS, `25` for unencrypted |
| `SMTP_USER` | (empty) | SMTP authentication username |
| `SMTP_PASSWORD` | (empty) | SMTP authentication password |
| `SMTP_FROM_ADDRESS` | (empty) | Sender email address for all outgoing site emails |
| `SMTP_FROM_NAME` | `tx.wtf` | Display name shown in the "From" field |

> ⚠️ **Security**: `SMTP_PASSWORD` is stored in the database after first startup. Use the admin UI to rotate credentials without exposing them in environment variables.

#### Example: SendGrid (External Email Service)

```bash
SMTP_HOST=smtp.sendgrid.net
SMTP_PORT=587
SMTP_USER=apikey
SMTP_PASSWORD=SG.xxxxxx
SMTP_FROM_ADDRESS=noreply@txwtf.example
SMTP_FROM_NAME=tx.wtf
```

After updating `.env.production`, restart the backend and send a test email:

```bash
sg docker -c "docker compose -f docker-compose.production.yml restart backend"
sg docker -c "docker compose -f docker-compose.production.yml logs -f backend"
```

#### Admin UI Configuration

Admins can manage all SMTP (and IMAP) settings from **Site Settings → Email** in the web interface. This tab provides:

- SMTP host, port, username, password, security mode (STARTTLS / SSL / None)
- From address and display name
- **Test Connection** button to verify SMTP connectivity
- IMAP settings for incoming mail (optional)

#### Verifying Email is Working

After configuring SMTP, use the **Test Connection** button in the Email settings tab, or trigger a verification email from a user's profile to confirm delivery.

### External Wallet RPC Nodes (BTC / LTC / DOGE)

Production deployments typically lean on already-synced full nodes. Populate the new wallet RPC block in `.env.production` (or the generated file from `run-production.sh`) so the backend talks directly to those daemons:

```bash
# BTC Core
TXWTF_BTC_RPC_HOST=btc-rpc.internal
TXWTF_BTC_RPC_PORT=8332
TXWTF_BTC_RPC_USER=wallet_rpc
TXWTF_BTC_RPC_PASSWORD=supersecret

# LTC Core
TXWTF_LTC_RPC_HOST=ltc-rpc.internal
TXWTF_LTC_RPC_PORT=9332
TXWTF_LTC_RPC_USER=wallet_rpc
TXWTF_LTC_RPC_PASSWORD=supersecret

# DOGE Core
TXWTF_DOGE_RPC_HOST=doge-rpc.internal
TXWTF_DOGE_RPC_PORT=22555
TXWTF_DOGE_RPC_USER=wallet_rpc
TXWTF_DOGE_RPC_PASSWORD=supersecret
```

These values are passed directly into the backend container (`TXWTF_*_RPC_*`) so the wallet workers can initialize BTC/LTC/DOGE clients on startup. If you no longer need the built-in regtest node, stop and remove it to save resources:

```bash
sg docker -c "docker compose -f docker-compose.production.yml stop bitcoin"
sg docker -c "docker compose -f docker-compose.production.yml rm -f bitcoin"
```

You can always re-enable the embedded regtest node later by running the deploy script again (it will recreate the service if missing) or by invoking `docker compose ... up -d bitcoin`.

| Variable | Purpose |
|----------|---------|
| `TXWTF_BTC_RPC_HOST/PORT/USER/PASSWORD` | External Bitcoin Core RPC endpoint |
| `TXWTF_LTC_RPC_HOST/PORT/USER/PASSWORD` | External Litecoin Core RPC endpoint |
| `TXWTF_DOGE_RPC_HOST/PORT/USER/PASSWORD` | External Dogecoin Core RPC endpoint |

Refer to [docs/WALLET_INTEGRATION.md](docs/WALLET_INTEGRATION.md) for network-specific tuning (confirmations, fee targets, worker pools).

### Security Notes

1. **Never commit `.env.production`** to version control
2. **Use strong passwords**: Generate with `openssl rand -hex 32`
3. **Restrict file permissions**: `chmod 600 .env.production`
4. **Bind to localhost**: Services bind to 127.0.0.1 by default

---

## Deployment

### Initial Deployment

```bash
# Build and start all services
./scripts/deploy-production.sh --build
```

### Initialize Database

The database must be initialized before the application can be used. This creates the schema, default groups, and root admin user.

```bash
# Initialize database (safe to run multiple times - skips if already done)
./scripts/deploy-production.sh --init-db
```

The init-db command will:
- Create all database tables
- Create the system user and default groups
- Create the root admin user with credentials from `.env.production`
- Skip initialization if already completed (safe to run repeatedly)

To force re-initialization (⚠️ **WARNING: destroys all data!**):

```bash
# Only use this if you need to reset the database
./scripts/deploy-production.sh --init-db --force
```

### Verify Deployment

```bash
# Check service status
./scripts/deploy-production.sh --status

# Test the API locally
curl http://127.0.0.1:8086/health
curl http://127.0.0.1:8086/version
```

### View Logs

```bash
# All services
./scripts/deploy-production.sh --logs

# Backend only
./scripts/deploy-production.sh --logs backend
```

### Maintenance: Re-render Stored Post HTML

Posts and direct messages render their `content_html` once, at create/update
time, and store it on the row. When the renderer changes (for example the
emoji shortcode boundary fix that stopped `14:50:47` from being rendered as
the emoji `:50:`), rows written before the change keep the old HTML until they
are re-rendered. Two scripts in `scripts/` do that inside the running backend
container. Both support `--dry-run` (preview, no writes), never modify the raw
`content`, skip deleted rows, and commit per batch:

```bash
# Preview which posts the current renderer would change (no writes)
docker exec txwtf-prod-backend python /app/scripts/rerender_posts.py --dry-run

# Repair only the rows hit by the timestamp/emoji bug, posts and plaintext DMs
docker exec txwtf-prod-backend python /app/scripts/rerender_posts.py \
    --only-broken-emoji --include-dms

# Narrow by post id, creation date or author
docker exec txwtf-prod-backend python /app/scripts/rerender_posts.py --post-ids 2015
docker exec txwtf-prod-backend python /app/scripts/rerender_posts.py \
    --since 2026-08-01 --username tfx

# Backfill short links for URLs that never got one (creates ShortenedUrl rows)
docker exec txwtf-prod-backend python /app/scripts/rerender_posts_with_shortlinks.py --dry-run
```

`rerender_posts.py` rebuilds the emoji mapping from the emoji table and the
URL mapping from each post's *existing* short links, so it is idempotent and
safe to re-run (a row is only written when its HTML actually differs).
Messages in end-to-end-encrypted conversations are always skipped. A row that
fails to render rolls back its whole batch (nothing from that batch is
written), is counted, and the script exits non-zero; fix the cause and re-run.
`--post-ids` selects posts only and cannot be combined with `--include-dms`.
The shortlink backfill can also be driven from GitHub through the
`backfill-shortlinks` workflow; `rerender_posts.py` currently has no workflow
and must be run by hand on the prod host.

### Maintenance: Copy Custom Emoji Images

`GET /social/emojis/{id}/image` serves the instance's own copy of a custom
emoji's image (see
[Custom Emoji Shortcodes](POSTS_AND_FEED.md#custom-emoji-shortcodes)). Emojis
made before that, such as a whole Slack import, still name the image on
another server. Nothing needs to be run after a deploy: the backend's
[emoji image copy job](JOBS.md#emojiimagecopyjobmanager) copies them 30 seconds
after every start, then hourly, and each emoji is also copied on its first image
request. Its log lines start with `[emoji_image_copy:`. To run it by hand, for
example to see each failure, use the command inside the running backend
container, so the copies land in the storage it serves from:

```bash
# Download and check every image; store and change nothing
docker exec txwtf-prod-backend txwtf copy-emoji-images --dry-run

# Copy them
docker exec txwtf-prod-backend txwtf copy-emoji-images
```

Each emoji copied and each failure, with its reason and source URL, is
printed, and the exit status is 1 when any failed. The command is idempotent: a
second run touches only the emojis that failed. With the cvcpkg/systemd deploy,
run `/opt/txwtf/current/bin/python3.12 -I -m txwtf copy-emoji-images` as the
service user from the state directory, with the variables
`txwtf-backend.service` sets (its `Environment=` lines, among them
`TXWTF_STORAGE_PATH`, and `txwtf.env`).

---

## Automated Deploys from the prod Branch

tx.wtf itself is not updated by hand with `deploy-production.sh`; it is
deployed by GitHub Actions whenever the `prod` branch moves. The flow is:

1. **Feature PRs merge into `master`** (squash). Branch protection requires
   the `Lint (black)` and `Unit Tests` checks; the Playwright and integration
   lanes are informational.
2. **A `promote/*` PR merges `master` into `prod`** (also squash, so `prod`
   carries no history from `master`: every promote is a single commit whose
   tree must equal `master`'s). The promote PR title lists the PRs it carries.
3. **`.github/workflows/deploy-prod.yml`** runs on every push to `prod` (and
   on `workflow_dispatch` with an optional `sha` input). It runs on the
   self-hosted runner labelled `deploy`, optionally raises the maintenance
   page, then SSHes to the production host with the command `deploy <sha>`.
   That account has a forced-command `authorized_keys` entry
   (`~/bin/txwtf-deploy`) which validates the sha and runs
   `lxc exec cfos-00 -- bash -lc "cd /root/txwtf && ./scripts/auto-deploy.sh <sha>"`
   inside the production LXC.
4. **`scripts/auto-deploy.sh`** fetches `origin` (with `--force --tags`, so a
   re-pointed release tag can never block a deploy), refuses to run on a
   dirty tree, checks out the sha detached, builds
   `txwtf-backend:prod-<short-sha>`, re-tags it as `txwtf-backend:prod`,
   recreates the backend, waits for `/health` to report healthy, and logs
   everything to `/var/log/txwtf-deploy.log`.

The required repository secrets are documented at the top of
`deploy-prod.yml` (`PROD_DEPLOY_SSH_KEY`, `PROD_DEPLOY_HOST`,
`PROD_DEPLOY_USER`, `PROD_DEPLOY_HOST_KEY`, plus the optional
`PROD_MAINT_*` set for the maintenance page; see `scripts/maint/`).

### Rolling back

Every successful deploy leaves a `txwtf-backend:prod-<short-sha>` image
behind. Inside the production LXC:

```bash
cd /root/txwtf
./scripts/rollback-prod.sh              # list candidate images
./scripts/rollback-prod.sh <short-sha>  # re-tag as :prod, check out the sha, recreate, wait for /health
```

Rollback does not run migrations or restore backups; if the bad commit ran a
destructive migration, restore the backup `auto-deploy.sh` took first, with
the backend stopped ([Restore from Backup](#restore-from-backup)).

### Re-running or dispatching a deploy

```bash
# Re-run the failed job of a deploy run
gh api -X POST repos/atx-crypto-club/txwtf/actions/runs/<run-id>/rerun-failed-jobs

# Deploy a specific sha without pushing to prod
gh workflow run deploy-prod.yml -R atx-crypto-club/txwtf -f sha=<sha>
```

### Runner contention

The `deploy` runner is also a CI runner. After a promote, the post-merge CI
pipeline for `master` can hold it and leave the deploy job queued. That CI run
is redundant (the PR already passed), so cancel it to let the deploy start:

```bash
gh api -X POST repos/atx-crypto-club/txwtf/actions/runs/<master-ci-run-id>/cancel
```

---

## Apache2 Reverse Proxy Setup

This section covers configuring Apache2 as a reverse proxy for TX.WTF. The Apache2 server can run on:
- The same machine as the Docker containers (localhost)
- A different machine on the local network
- Multiple proxy servers for load balancing/high availability

### Network Architecture

```
                                    ┌─────────────────────────────────────────┐
                                    │         Backend Server (Docker)         │
┌─────────────┐                     │  ┌─────────────────────────────────┐   │
│   Client    │                     │  │  txwtf-backend (0.0.0.0:8086)   │   │
│  Browser    │                     │  └─────────────────────────────────┘   │
└──────┬──────┘                     │  ┌──────────────┐  ┌──────────────┐   │
       │                            │  │  PostgreSQL  │  │    Redis     │   │
       │ HTTPS                      │  │   :5432      │  │    :6379     │   │
       ▼                            │  └──────────────┘  └──────────────┘   │
┌─────────────────┐   HTTP/WS       │         IP: 192.168.1.100             │
│   Apache2       │────────────────▶└─────────────────────────────────────────┘
│   Proxy         │
│ (SSL Termination)│
│ 192.168.1.10    │
└─────────────────┘
```

### Backend Configuration for Network Access

When Apache2 is on a different machine, the backend must listen on a network-accessible interface.

**On the Docker host machine**, update `.env.production`:

```bash
# Option 1: Bind to all interfaces (simplest, use firewall for security)
BACKEND_HOST_PORT=0.0.0.0:8086

# Option 2: Bind to specific network interface
BACKEND_HOST_PORT=192.168.1.100:8086

# IMPORTANT: Use firewall rules to restrict access to trusted proxies only
# sudo ufw allow from 192.168.1.10 to any port 8086
# sudo ufw allow from 192.168.1.11 to any port 8086  # second proxy
```

### Firewall Configuration (Backend Server)

Secure the backend by only allowing connections from your proxy servers:

```bash
# Allow specific proxy IPs
sudo ufw allow from 192.168.1.10 to any port 8086 comment 'Apache2 proxy 1'
sudo ufw allow from 192.168.1.11 to any port 8086 comment 'Apache2 proxy 2'

# Block all other access to the backend port
sudo ufw deny 8086

# Enable firewall
sudo ufw enable
```

### Basic Configuration (Single Proxy, HTTP)

On the Apache2 proxy server, create the virtual host configuration:

```bash
sudo nano /etc/apache2/sites-available/txwtf.conf
```

Replace `BACKEND_IP` with the IP address of your Docker host (e.g., `192.168.1.100`):

```apache
# Define the backend server
Define BACKEND_IP 192.168.1.100
Define BACKEND_PORT 8086

<VirtualHost *:80>
    ServerName example.com
    ServerAlias www.example.com
    
    # Redirect HTTP to HTTPS (enable after SSL is configured)
    # RewriteEngine On
    # RewriteCond %{HTTPS} off
    # RewriteRule ^ https://%{HTTP_HOST}%{REQUEST_URI} [L,R=301]
    
    # Logging
    ErrorLog ${APACHE_LOG_DIR}/txwtf_error.log
    CustomLog ${APACHE_LOG_DIR}/txwtf_access.log combined
    
    # Proxy settings
    ProxyPreserveHost On
    ProxyRequests Off
    
    # Pass the real client IP to the backend
    RequestHeader set X-Forwarded-For "%{REMOTE_ADDR}s"
    RequestHeader set X-Forwarded-Proto "%{REQUEST_SCHEME}s"
    RequestHeader set X-Real-IP "%{REMOTE_ADDR}s"
    
    # Security headers
    Header always set X-Content-Type-Options "nosniff"
    Header always set X-Frame-Options "SAMEORIGIN"
    Header always set X-XSS-Protection "1; mode=block"
    Header always set Referrer-Policy "strict-origin-when-cross-origin"
    
    # API endpoints - proxy to backend
    ProxyPass /api http://${BACKEND_IP}:${BACKEND_PORT}/api
    ProxyPassReverse /api http://${BACKEND_IP}:${BACKEND_PORT}/api
    
    # WebSocket support for real-time features
    RewriteEngine On
    RewriteCond %{HTTP:Upgrade} websocket [NC]
    RewriteCond %{HTTP:Connection} upgrade [NC]
    RewriteRule ^/api/ws/(.*) ws://${BACKEND_IP}:${BACKEND_PORT}/api/ws/$1 [P,L]
    
    # Health check endpoint
    ProxyPass /health http://${BACKEND_IP}:${BACKEND_PORT}/health
    ProxyPassReverse /health http://${BACKEND_IP}:${BACKEND_PORT}/health
    
    # Version endpoint
    ProxyPass /version http://${BACKEND_IP}:${BACKEND_PORT}/version
    ProxyPassReverse /version http://${BACKEND_IP}:${BACKEND_PORT}/version
    
    # API documentation
    ProxyPass /docs http://${BACKEND_IP}:${BACKEND_PORT}/docs
    ProxyPassReverse /docs http://${BACKEND_IP}:${BACKEND_PORT}/docs
    ProxyPass /openapi.json http://${BACKEND_IP}:${BACKEND_PORT}/openapi.json
    ProxyPassReverse /openapi.json http://${BACKEND_IP}:${BACKEND_PORT}/openapi.json
    
    # Serve the web app from the /app endpoint
    ProxyPass /app http://${BACKEND_IP}:${BACKEND_PORT}/app
    ProxyPassReverse /app http://${BACKEND_IP}:${BACKEND_PORT}/app
    
    # Static files (if serving separately)
    # Alias /static /var/www/txwtf/static
    # <Directory /var/www/txwtf/static>
    #     Require all granted
    #     Options -Indexes
    # </Directory>
    
    # Root redirect to app
    RedirectMatch ^/$ /app
</VirtualHost>
```

Enable the site:

```bash
sudo a2ensite txwtf.conf
sudo apache2ctl configtest
sudo systemctl reload apache2
```

### Multiple Proxy Servers / Load Balancing

For high availability or load balancing across multiple Apache2 proxies:

#### Option 1: Multiple Independent Proxies (DNS Round-Robin)

Each proxy server uses identical configuration pointing to the backend:

```apache
# /etc/apache2/sites-available/txwtf.conf (same on all proxies)
Define BACKEND_IP 192.168.1.100
Define BACKEND_PORT 8086

<VirtualHost *:443>
    # ... (same config as above)
</VirtualHost>
```

Configure DNS to return multiple A records for your domain.

#### Option 2: Apache2 with mod_proxy_balancer (Load Balancer)

For a single entry point that distributes load across multiple backend instances:

```bash
sudo a2enmod proxy_balancer lbmethod_byrequests slotmem_shm
```

```apache
# Define multiple backend servers
<Proxy "balancer://txwtf-cluster">
    BalancerMember http://192.168.1.100:8086 route=backend1
    BalancerMember http://192.168.1.101:8086 route=backend2
    ProxySet lbmethod=byrequests
    ProxySet stickysession=ROUTEID
</Proxy>

<VirtualHost *:443>
    ServerName example.com
    
    # ... SSL and header config ...
    
    # Use the balancer for API endpoints
    ProxyPass /api balancer://txwtf-cluster/api
    ProxyPassReverse /api balancer://txwtf-cluster/api
    
    # WebSocket with sticky sessions (required for WS connections)
    RewriteEngine On
    RewriteCond %{HTTP:Upgrade} websocket [NC]
    RewriteCond %{HTTP:Connection} upgrade [NC]
    RewriteRule ^/api/ws/(.*) balancer://txwtf-cluster/api/ws/$1 [P,L]
    
    # ... other endpoints ...
</VirtualHost>
```

#### Option 3: HAProxy or Nginx as Load Balancer (Recommended for HA)

For production high-availability, consider using a dedicated load balancer like HAProxy in front of multiple Apache2 or Nginx proxies, or use cloud load balancers (AWS ALB, GCP LB, etc.).

### Proxy Health Checks

Configure Apache2 to monitor backend health:

```apache
<Proxy "balancer://txwtf-cluster">
    BalancerMember http://192.168.1.100:8086 route=backend1 \
        ping=5 ttl=30 retry=30
    BalancerMember http://192.168.1.101:8086 route=backend2 \
        ping=5 ttl=30 retry=30 status=+H
    ProxySet lbmethod=byrequests
</Proxy>
```

Or use external health monitoring scripts:

```bash
#!/bin/bash
# /usr/local/bin/check-txwtf-backend.sh
BACKEND="192.168.1.100"
PORT="8086"

if curl -sf "http://${BACKEND}:${PORT}/health" > /dev/null; then
    echo "OK"
    exit 0
else
    echo "FAIL"
    exit 1
fi
```

---

## SSL/TLS Configuration

### Option 1: Let's Encrypt (Recommended)

```bash
# Install Certbot
sudo apt install -y certbot python3-certbot-apache

# Obtain certificate
sudo certbot --apache -d example.com -d www.example.com

# Certbot will automatically:
# - Obtain the certificate
# - Configure Apache with SSL
# - Set up auto-renewal
```

### Option 2: Manual SSL Configuration

Create the SSL virtual host:

```bash
sudo nano /etc/apache2/sites-available/txwtf-ssl.conf
```

```apache
# Define the backend server (update for your network)
Define BACKEND_IP 192.168.1.100
Define BACKEND_PORT 8086

<VirtualHost *:443>
    ServerName example.com
    ServerAlias www.example.com
    
    # SSL Configuration
    SSLEngine on
    SSLCertificateFile /etc/ssl/certs/example.com.crt
    SSLCertificateKeyFile /etc/ssl/private/example.com.key
    SSLCertificateChainFile /etc/ssl/certs/example.com-chain.crt
    
    # Modern SSL settings
    SSLProtocol all -SSLv3 -TLSv1 -TLSv1.1
    SSLCipherSuite ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384
    SSLHonorCipherOrder off
    SSLSessionTickets off
    
    # HSTS (uncomment after testing)
    # Header always set Strict-Transport-Security "max-age=63072000"
    
    # Logging
    ErrorLog ${APACHE_LOG_DIR}/txwtf_ssl_error.log
    CustomLog ${APACHE_LOG_DIR}/txwtf_ssl_access.log combined
    
    # Proxy settings
    ProxyPreserveHost On
    ProxyRequests Off
    
    # Pass the real client IP to the backend
    RequestHeader set X-Forwarded-For "%{REMOTE_ADDR}s"
    RequestHeader set X-Forwarded-Proto "https"
    RequestHeader set X-Real-IP "%{REMOTE_ADDR}s"
    
    # Security headers
    Header always set X-Content-Type-Options "nosniff"
    Header always set X-Frame-Options "SAMEORIGIN"
    Header always set X-XSS-Protection "1; mode=block"
    Header always set Referrer-Policy "strict-origin-when-cross-origin"
    
    # API endpoints
    ProxyPass /api http://${BACKEND_IP}:${BACKEND_PORT}/api
    ProxyPassReverse /api http://${BACKEND_IP}:${BACKEND_PORT}/api
    
    # WebSocket support
    RewriteEngine On
    RewriteCond %{HTTP:Upgrade} websocket [NC]
    RewriteCond %{HTTP:Connection} upgrade [NC]
    RewriteRule ^/api/ws/(.*) ws://${BACKEND_IP}:${BACKEND_PORT}/api/ws/$1 [P,L]
    
    # Health and version endpoints
    ProxyPass /health http://${BACKEND_IP}:${BACKEND_PORT}/health
    ProxyPassReverse /health http://${BACKEND_IP}:${BACKEND_PORT}/health
    ProxyPass /version http://${BACKEND_IP}:${BACKEND_PORT}/version
    ProxyPassReverse /version http://${BACKEND_IP}:${BACKEND_PORT}/version
    
    # API documentation
    ProxyPass /docs http://${BACKEND_IP}:${BACKEND_PORT}/docs
    ProxyPassReverse /docs http://${BACKEND_IP}:${BACKEND_PORT}/docs
    ProxyPass /openapi.json http://${BACKEND_IP}:${BACKEND_PORT}/openapi.json
    ProxyPassReverse /openapi.json http://${BACKEND_IP}:${BACKEND_PORT}/openapi.json
    
    # Web app
    ProxyPass /app http://${BACKEND_IP}:${BACKEND_PORT}/app
    ProxyPassReverse /app http://${BACKEND_IP}:${BACKEND_PORT}/app
    
    # Root redirect
    RedirectMatch ^/$ /app
</VirtualHost>
```

Enable the SSL site:

```bash
sudo a2ensite txwtf-ssl.conf
sudo apache2ctl configtest
sudo systemctl reload apache2
```

### Update HTTP to redirect to HTTPS

Edit `/etc/apache2/sites-available/txwtf.conf` and uncomment the redirect rules:

```apache
RewriteEngine On
RewriteCond %{HTTPS} off
RewriteRule ^ https://%{HTTP_HOST}%{REQUEST_URI} [L,R=301]
```

---

## Monitoring

### Check Service Status

```bash
./scripts/deploy-production.sh --status
```

### View Real-time Logs

```bash
# All services
./scripts/deploy-production.sh --logs

# Backend only
./scripts/deploy-production.sh --logs backend

# PostgreSQL only
./scripts/deploy-production.sh --logs postgres
```

### Health Checks

```bash
# Local health check
curl http://127.0.0.1:8086/health

# Via reverse proxy
curl https://example.com/health

# Check version
curl https://example.com/version
```

### Resource Monitoring

```bash
# Docker stats
docker stats txwtf-prod-backend txwtf-prod-postgres txwtf-prod-redis

# System resources
htop
```

---

## Backup and Recovery

### Create Backups

```bash
# Database only
./scripts/deploy-production.sh --backup

# Uploaded files only
./scripts/deploy-production.sh --backup-files

# Full backup (database + files)
./scripts/deploy-production.sh --backup-all
```

Backups are stored in:
- Database: `./backups/postgres/` 
- Uploads: `./backups/uploads/`

### Automated Backups

Add to crontab for daily backups:

```bash
crontab -e
```

```cron
# Daily full backup at 3 AM
0 3 * * * /path/to/txwtf/scripts/deploy-production.sh --backup-all >> /var/log/txwtf-backup.log 2>&1

# Weekly cleanup of old backups (keep 30 days)
0 4 * * 0 find /path/to/txwtf/backups -name "*.gz" -mtime +30 -delete
0 4 * * 0 find /path/to/txwtf/backups -name "*.tar.gz" -mtime +30 -delete
```

### Restore from Backup

Use the built-in restore commands:

```bash
# Restore database
./scripts/deploy-production.sh --restore-db backups/postgres/txwtf_YYYYMMDD_HHMMSS.sql.gz

# Restore uploaded files
./scripts/deploy-production.sh --restore-files backups/uploads/txwtf_uploads_YYYYMMDD_HHMMSS.tar.gz
```

`--restore-db` replaces everything in the database with the backup's
contents:

- It first reads the whole backup. The file must decompress, and its last
  lines must include pg_dump's `-- PostgreSQL database dump complete` line, so
  a truncated backup is refused before anything changes.
- It stops the backend, then empties the `public` schema and loads the dump in
  one transaction. If any statement fails, the whole restore rolls back, the
  database is unchanged, the command exits non-zero, and the backend is left
  stopped.
- After a successful restore, it starts the backend again.
- The schema is made again as a new PostgreSQL 15+ database has it. Extensions
  in `public` come back from the dump's `CREATE EXTENSION` lines.
- Only `public` is reset, and that's the only schema TX.WTF uses. A database
  with another schema makes the dump's `CREATE SCHEMA` fail, so the restore is
  rolled back.

Restore with the backend stopped however you do it: a running backend reads
and writes the database while it is half restored, and serves the settings it
held before the restore until it reloads them (a settings reconcile runs
every `TXWTF_SETTINGS_RECONCILE_SECONDS`, 30 s by default).

Or manually:

```bash
# Stop the backend first
./scripts/deploy-production.sh --down

# Start just PostgreSQL
docker compose -f docker-compose.production.yml --env-file .env.production up -d postgres

# Wait for it to be healthy
sleep 10

# Check that the backup is whole: this prints the line only if it is
gunzip -c backups/postgres/txwtf_YYYYMMDD_HHMMSS.sql.gz | tail -n 5 | \
  grep -x -- '-- PostgreSQL database dump complete'

# Replace the database's contents with the backup, in one transaction
gunzip -c backups/postgres/txwtf_YYYYMMDD_HHMMSS.sql.gz | \
  docker exec -i txwtf-prod-postgres psql -X --single-transaction -v ON_ERROR_STOP=1 \
    -U txwtf -d txwtf \
    -c 'DROP SCHEMA public CASCADE' \
    -c 'CREATE SCHEMA public AUTHORIZATION pg_database_owner' \
    -c 'GRANT USAGE ON SCHEMA public TO PUBLIC' \
    -f -

# Restart everything
./scripts/deploy-production.sh
```

Keep the schema reset and `ON_ERROR_STOP`. The backups have no `DROP`
statements, so a dump piped into a database that has its tables fails on
every `CREATE`, and the `COPY`s that don't collide add the backup's rows to
the current ones. psql still exits 0.

Run the restore with the database container's own `psql`, as above and as the
scripts do. pg_dump from PostgreSQL 16.10 and 17.6 on starts a plain dump with
a `\restrict` meta-command and ends it with `\unrestrict`, and an older `psql`
doesn't know them.

---

## Maintenance

### Update Application

This section covers the manual `deploy-production.sh` path used by
self-hosted instances. tx.wtf production is updated by the pipeline in
[Automated Deploys from the prod Branch](#automated-deploys-from-the-prod-branch),
which pins by commit sha (`txwtf-backend:prod-<short-sha>`) rather than by
`TXWTF_RELEASE`.

Production deployments are pinned to a git release tag via `TXWTF_RELEASE` in
`.env.production` (default `v0.3.0`). The deploy script will:

1. Fetch tags from `origin`
2. `git checkout` the pinned tag (refuses to clobber a dirty tree)
3. Build/tag the image as `txwtf-backend:${TXWTF_RELEASE}`

To upgrade to a newer release:

```bash
# Edit .env.production and bump the pin
sed -i 's/^TXWTF_RELEASE=.*/TXWTF_RELEASE=v0.3.0/' .env.production

# Rebuild and deploy at the new tag
./scripts/deploy-production.sh --build
```

The web app is its own package, `txwtf-spa` (cy-pca/txwtf-spa;
docs/roadmap/SPA_SPLIT.md). `deploy/txwtf-spa.version` holds the txwtf-spa release
this commit runs with, and `Dockerfile.production` builds that release into the
image; the entrypoint points `TXWTF_WEB_DIR` at it. To build another release in,
pass it as a build argument:

```bash
docker build -f Dockerfile.production --build-arg TXWTF_SPA_VERSION=<version> .
```

Deploy scripts that build the image from a checkout (cy-pca/ops `auto-deploy.sh`)
pass the pin explicitly, so it moves with the backend commit.

You can also pin per-invocation without editing the env file:

```bash
./scripts/deploy-production.sh --release v0.3.0 --build
```

To build from the current working tree (for hotfixes or staging) without
checking out a tag, pass `--no-checkout`:

```bash
./scripts/deploy-production.sh --release master --no-checkout --build
```

### Database Migrations

TX.WTF uses Alembic for database schema migrations. Migrations are automatically applied when the application starts, but you can also manage them manually.

#### Automatic Migration (Recommended)

Migrations run automatically when you start the backend with `./scripts/run-production.sh`. This ensures your database schema is always up to date.

#### Manual Migration Commands

```bash
# Apply all pending migrations
./scripts/run-production.sh --migrate upgrade head

# Check current migration version
./scripts/run-production.sh --migrate current

# View migration history
./scripts/run-production.sh --migrate history

# Rollback one migration
./scripts/run-production.sh --migrate downgrade -1

# Rollback to specific revision
./scripts/run-production.sh --migrate downgrade <revision_id>
```

#### Migrating Existing Databases

If you have an existing database that was created before Alembic migrations were set up, you need to "stamp" it with the baseline migration:

```bash
# 1. First, stamp your existing database with the initial baseline
./scripts/run-production.sh --migrate stamp initial_baseline

# 2. Then apply any new migrations
./scripts/run-production.sh --migrate upgrade head
```

This tells Alembic that the `initial_baseline` migration has already been applied (since your database schema already exists), and subsequent migrations will apply normally.

#### Creating New Migrations

For developers adding new database changes:

```bash
# 1. Make changes to models in txwtf/core/model.py

# 2. Generate a migration (run from project root, inside the Docker container or with proper Python env)
alembic revision --autogenerate -m "description of changes"

# 3. Review the generated migration in migrations/versions/

# 4. Apply the migration locally for testing
alembic upgrade head
```

For data migrations (not auto-generated):

```bash
alembic revision -m "data migration description"
# Then edit the generated file to add your data migration logic
```

### Stop Services

```bash
./scripts/deploy-production.sh --down
```

### Shell Access

```bash
# Backend container
./scripts/deploy-production.sh --shell

# PostgreSQL
docker exec -it txwtf-prod-postgres psql -U txwtf -d txwtf

# Valkey (the `redis` service)
docker exec -it txwtf-prod-redis valkey-cli
```

---

## Troubleshooting

### Common Issues

#### Backend won't start

```bash
# Check logs
./scripts/deploy-production.sh --logs backend

# Common causes:
# - Database not ready
# - Invalid environment variables
# - Port already in use
```

#### Automated deploy fails at "fetching origin"

**Symptom**: the `deploy-prod` run fails within seconds and the log shows
`! [rejected] v0.1.0 -> v0.1.0 (would clobber existing tag)` right after
`auto-deploy starting`.

**Cause**: a release tag was re-pointed on GitHub while the production clone
still held the old tag object; `git fetch --tags` refused to overwrite it and
the script aborted before checking anything out. Every deploy between
2026-08-28 and 2026-09-05 failed this way while the site quietly kept running
the previous image.

**Fix**: `auto-deploy.sh` now fetches with `--force`, but the script that runs
is the one already checked out, so a clone that is stuck needs one manual
fetch before the next deploy can land:

```bash
lxc exec cfos-00 -- bash -lc 'cd /root/txwtf && git fetch --force --tags --prune origin'
```

Then re-run the deploy job. Do not re-point release tags; cut a new one.

#### Database connection errors

```bash
# Check PostgreSQL is healthy
docker exec txwtf-prod-postgres pg_isready -U txwtf

# Check connection from backend
docker exec txwtf-prod-backend python -c "
from sqlalchemy import create_engine
import os
engine = create_engine(os.environ['TXWTF_DB_URL'].replace('+asyncpg', ''))
with engine.connect() as conn:
    print('Connection OK')
"
```

#### Apache proxy errors

```bash
# Check Apache error log
sudo tail -f /var/log/apache2/txwtf_error.log

# Test Apache config
sudo apache2ctl configtest

# Check if backend is responding
curl http://127.0.0.1:8086/health
```

#### WebSocket issues

Ensure mod_proxy_wstunnel is enabled:

```bash
sudo a2enmod proxy_wstunnel
sudo systemctl reload apache2
```

### Getting Help

- Check the logs first: `./scripts/deploy-production.sh --logs`
- Review configuration: `./scripts/deploy-production.sh --status`
- Test locally: `curl http://127.0.0.1:8086/health`

---

## Security Checklist

- [ ] Changed default passwords in `.env.production`
- [ ] Set secure TXWTF_ROOT_PASSWORD for admin user
- [ ] Generated secure JWT secret
- [ ] Restricted file permissions on `.env.production` (`chmod 600`)
- [ ] Database initialized with `--init-db`
- [ ] Services bound to 127.0.0.1 (not 0.0.0.0)
- [ ] SSL/TLS configured with valid certificate
- [ ] HTTP redirects to HTTPS
- [ ] Firewall configured (only ports 80, 443 open)
- [ ] Regular backups configured
- [ ] Log rotation configured
- [ ] Monitoring alerts set up
- [ ] Graceful shutdown tested (`--down`)

## Horizontal Scaling & High Availability (Clustering)

The single-node production compose above scales vertically. To run **multiple
stateless app nodes** behind a load balancer with shared backing services, use
the clustered topology. A ready-to-run reference is
`docker-compose.cluster.yml` (LB + 2 app nodes + Postgres primary/replica +
Redis + SeaweedFS); see [DOCKER.md](DOCKER.md#clustered-deployment-docker-composeclusteryml)
for the diagram and the rolling-deploy / drain procedure, and
[FEDERATION.md](FEDERATION.md) for the as-built federation guide.

Enable clustering on each node via environment variables:

| Variable | Purpose |
| --- | --- |
| `TXWTF_CLUSTER_MODE=1` | Turn on leader election, distributed locks, cluster heartbeats. Default off (single-node behavior). |
| `TXWTF_REDIS_URL` | Shared Redis: event bus, WebSocket fan-out/presence, leader lease, locks, read-your-writes window. Required in cluster mode. |
| `TXWTF_BROKER_TYPE=redis` | Route the event bus through Redis so events reach subscribers on any node. |
| `TXWTF_NODE_ID` | Stable node identity for the registry/leader lease (defaults to `{hostname}-{pid}-{uuid}`). |
| `TXWTF_API_READ_DATABASE_URL` | Optional read-replica URL. Reads route here; writes always go to the primary. Read-your-writes is enforced per user via Redis. |
| `TXWTF_STORAGE_BACKEND=s3` + `TXWTF_STORAGE_S3_*` | Node-agnostic object storage (SeaweedFS or any S3) so any node can serve any upload. |

Operational notes:

- **Singleton jobs run once cluster-wide.** Background workers only execute on
  the node holding the `singleton-jobs` leader lease; the others idle-skip.
- **Health probes.** Point the load balancer at `/readyz` (DB + Redis + drain)
  and route only to passing nodes; `/healthz` is a cheap liveness probe.
- **Rolling deploys.** Migrations must be backward-compatible (expand/contract)
  so mixed-version nodes coexist; drain one node at a time and wait for the
  replacement's `/readyz` before continuing (see DOCKER.md).
- **Backward compatible.** With `TXWTF_CLUSTER_MODE` unset the app behaves
  exactly as a single node — no Redis or replica required.

