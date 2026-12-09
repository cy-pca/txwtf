# TX.WTF CLI Reference

This document describes the command-line interface (CLI) tools provided by TX.WTF.

## Installation

The CLI is available after installing the txwtf package:

```bash
poetry install
# or, with pip (txwtf-client lives in clients/python, install it alongside)
pip install -e ./clients/python -e .
```

Optional features are extras (`pip install -e ./clients/python -e '.[s3,geo]'`,
or `poetry install --extras "s3 geo"`; `--all-extras` for everything):

| Extra | Installs | Needed for |
|-------|----------|------------|
| `postgres` | asyncpg, psycopg2 | PostgreSQL (`postgresql+asyncpg://` URLs, alembic migrations) |
| `s3` | aiobotocore | `TXWTF_STORAGE_BACKEND=s3` |
| `sftp` | asyncssh | SFTP storage backend |
| `mail` | aioimaplib | IMAP mailbox access |
| `geo` | geoip2 | IP geolocation (GeoLite2 database) |
| `perf` | uvloop (not Windows), httptools | faster event loop and HTTP parsing in uvicorn |
| `kafka` | aiokafka | Kafka event backend |
| `sim` | ccxt, faker | `txwtf test-backend`, `txwtf generate-data` |
| `tui` | urwid | `txwtf terminal` |

Development tools (pytest, black, flake8, ...) are in Poetry's
`dev` group: `poetry install --with dev`.

## Basic Usage

```bash
txwtf --help
txwtf <command> --help
```

## Global Options

| Option | Environment Variable | Description |
|--------|---------------------|-------------|
| `--log-file` | `LOG_FILE` | Log file path. Use `-` for stdout (default) |
| `--log-level` | `LOG_LEVEL` | Log output level: DEBUG, INFO, WARNING, ERROR |
| `--profiling/--no-profiling` | - | Print performance profiling info on exit |

---

## Commands

### `version`

Print the txwtf version.

```bash
txwtf version
```

### `gen-secret`

Generate a random secret key suitable for JWT signing.

```bash
txwtf gen-secret
```

### `init-db`

Initialize the database with schema and root user.

```bash
txwtf init-db --root-password MySecurePass123$
txwtf init-db --db-url postgresql+asyncpg://user:pass@localhost/txwtf
txwtf init-db --db-file /var/lib/txwtf/data.db --force
```

| Option | Environment Variable | Description |
|--------|---------------------|-------------|
| `--db-url` | `TXWTF_DB_URL` | Database URL (PostgreSQL, SQLite, etc.) |
| `--db-file` | - | SQLite database file path (default: `txwtf.db`) |
| `--root-username` | - | Root admin username (default: `root`) |
| `--root-password` | `TXWTF_ROOT_PASSWORD` | Root admin password |
| `--root-email` | - | Root admin email (default: `root@example.com`) |
| `--skip-root-user` | - | Skip creating root user |
| `--force` | - | Drop and recreate tables |

### `register-oidc-client`

Register a relying party (OAuth/OIDC client) so it can use this deployment as
an identity provider. See [OIDC.md](OIDC.md) for the full integration guide.

```bash
# Confidential client (server-side web app) — prints a one-time secret
txwtf register-oidc-client \
    --name "pkg.tx.wtf" \
    --redirect-uri https://pkg.tx.wtf/oauth/callback

# Public client (SPA or native app) — no secret, PKCE only
txwtf register-oidc-client \
    --name "Mobile app" \
    --redirect-uri app.txwtf:/callback \
    --public

# Allow refresh tokens by adding offline_access to the client's scopes
txwtf register-oidc-client \
    --name "Dashboard" \
    --redirect-uri https://dash.tx.wtf/cb \
    --scopes "openid profile email groups offline_access"

# A first-party native/terminal/browser app that signs users in to the API
# (loopback redirects match on any port; see OIDC.md)
txwtf register-oidc-client --name nicotina --public --first-party --device-grant \
    --redirect-uri http://127.0.0.1/callback \
    --redirect-uri https://tx.wtf/apps/nicotina/ \
    --scopes "openid profile offline_access txwtf.api"
```

| Option | Environment Variable | Description |
|--------|---------------------|-------------|
| `--db-url` | `TXWTF_DB_URL` | Database URL (PostgreSQL, SQLite, etc.) |
| `--db-file` | - | SQLite database file path (default: `txwtf.db`) |
| `--name` | - | Relying-party name shown on the consent screen (**required**) |
| `--redirect-uri` | - | Exact redirect URI to allow; repeat for multiple (**required**) |
| `--scopes` | - | Space-delimited allowed scopes (default: `openid profile email groups`) |
| `--public` | - | Register a public (PKCE-only) client; no secret is issued |
| `--first-party` | - | One of tx.wtf's own apps; required before `--scopes` may include `txwtf.api` (access tokens exchangeable for API sessions) |
| `--device-grant` | - | Allow the Device Authorization Grant (RFC 8628) for clients with no browser |

The `client_secret` is printed **once** and only its hash is stored — record it
immediately. To rotate it, register a new client and retire the old one.

### `copy-emoji-images`

Copy custom emoji images that are still only on another server into this
instance's storage. `GET /social/emojis/{id}/image` serves the copy, with this
instance's CORS and cache headers, so browser clients on other origins can draw
it. Emojis made before tx.wtf kept copies (every one a Slack import brought in,
and any a user made from a link) need this once. The backend's
[emoji image copy job](JOBS.md#emojiimagecopyjobmanager) does the same 30 seconds
after every start and hourly, so this is for running it by hand. New imports
store copies as they import, and an emoji not copied yet is also copied on its
first image request.

```bash
txwtf copy-emoji-images --dry-run   # download and check each image, change nothing
txwtf copy-emoji-images             # copy them all
txwtf copy-emoji-images --emoji-id 2288
```

Every emoji copied, and every one that failed and why, is printed; the exit
status is 1 when any failed. Emojis already copied are not touched again, so a
re-run only retries the failures. Run it where the backend runs, with the same
environment, so the copies land in the storage the backend serves from
(`TXWTF_STORAGE_BACKEND`, `TXWTF_STORAGE_PATH`, `TXWTF_STORAGE_S3_*`).

| Option | Env Var | Description |
|---|---|---|
| `--db-url` | `TXWTF_DB_URL` | Database URL |
| `--db-file` | - | SQLite database file path |
| `--dry-run` | - | Download and check each image, but store and change nothing |
| `--emoji-id` | - | Only this emoji; repeat for more |
| `--limit` | - | Handle at most this many emojis |

### `rotate-call-key`

Rotate the Ed25519 key that signs call tokens
([CALLS_AND_GUESTS.md](roadmap/CALLS_AND_GUESTS.md), C1e). The new key is
published at once, in `GET /calls/keys` and `txwtf call-keys`, but signs only
from an hour later (its `not_before`), so each relay's key file, refreshed
every 10 minutes, has it before any token it signed arrives. The current key
signs until then and stays published for the grace window after.

```bash
txwtf rotate-call-key
txwtf rotate-call-key --grace-hours 48 --prune
```

| Option | Env Var | Description |
|---|---|---|
| `--db-url` | `TXWTF_DB_URL` | Database URL |
| `--db-file` | - | SQLite database file path |
| `--grace-hours` | - | How long the outgoing key stays published after it stops signing (default 24) |
| `--prune` | - | Also delete retired calls keys past their grace window |

### `call-keys`

Print the call-signing public keys as a JWK Set (`kty: OKP`, `crv: Ed25519`),
the same set as `GET /calls/keys`. An arisrv relay reads it from its
`--call-keys` file, which a timer beside the relay rewrites every 10 minutes.
`--output` replaces the file in one step, so the relay never reads half of it.

```bash
txwtf call-keys
txwtf call-keys --output /var/lib/arisrv/call-keys.json
```

| Option | Env Var | Description |
|---|---|---|
| `--db-url` | `TXWTF_DB_URL` | Database URL |
| `--db-file` | - | SQLite database file path |
| `--output`, `-o` | - | Write the key set to this file instead of stdout |

### `backend`

Launch the FastAPI backend server.

```bash
txwtf backend --host 0.0.0.0 --port 8086
txwtf backend --db-url postgresql+asyncpg://user:pass@localhost/txwtf
txwtf backend --init-db --root-password Pass123$
```

| Option | Environment Variable | Description |
|--------|---------------------|-------------|
| `--host, -h` | `TXWTF_BACKEND_HOSTNAME` | Host interface to bind (default: `localhost`) |
| `--port, -p` | `TXWTF_BACKEND_PORT` | Service port (default: `8086`) |
| `--jwt-secret` | `TXWTF_JWT_SECRET` | JWT signing secret |
| `--jwt-algorithm` | `TXWTF_JWT_ALGORITHM` | JWT algorithm (default: `HS256`) |
| `--db-url` | `TXWTF_DB_URL` | Database URL |
| `--db-file` | - | SQLite database file path |
| `--origins` | `TXWTF_CORS_ORIGINS` | Allowed CORS origins (multiple) |
| `--redis-url` | `TXWTF_REDIS_URL` | Redis URL for pub/sub |
| `--init-db` | - | Initialize database on startup |
| `--root-password` | `TXWTF_ROOT_PASSWORD` | Root password for `--init-db` |

### `test-backend`

Launch backend with generated test data for development.

```bash
txwtf test-backend
txwtf test-backend --persistent --num-users 500
txwtf test-backend --ccxt --backfill --backfill-hours 168
txwtf test-backend --spawn-agents --agent-count 8
```

| Option | Description |
|--------|-------------|
| `--persistent/--no-persistent` | Use persistent SQLite instead of in-memory |
| `--db-file` | SQLite filename when persistent (default: `txwtf-data.db`) |
| `--skip-generate` | Skip data generation (reuse existing) |
| `--num-users, -n` | Number of test users (default: 128) |
| `--num-orderbook-orders` | Orders in order books (default: 1000) |
| `--num-trades` | Trades per pair (default: 200) |
| `--backfill/--no-backfill` | Generate historical trade data |
| `--backfill-hours` | Hours of history (default: 24) |
| `--ccxt/--no-ccxt` | Fetch real market prices |
| `--ccxt-exchange` | Exchange(s) to use (multiple) |
| `--spawn-agents/--no-spawn-agents` | Spawn trading agents |
| `--agent-count` | Number of agents (default: 4) |

### `generate-data`

Generate simulation data to a database file.

```bash
txwtf generate-data --db-file my-data.db
txwtf generate-data --ccxt --backfill-hours 168 --num-users 500
```

Then use:
```bash
txwtf test-backend --persistent --db-file my-data.db --skip-generate
```

### `test-agent`

Run trading agents against a running backend.

```bash
txwtf test-agent --host localhost --port 8086 --num-agents 4
```

| Option | Description |
|--------|-------------|
| `--host, -h` | Backend host (default: `localhost`) |
| `--port, -p` | Backend port (default: `8086`) |
| `--num-agents, -n` | Number of agents (default: 4) |
| `--password` | Password for test users |
| `--trade-interval` | Seconds between trades (default: 2.0) |
| `--duration` | Run duration in seconds (0 = forever) |
| `--websocket/--no-websocket` | Use WebSocket for events (default: enabled) |

### `terminal`

Launch the interactive terminal: a text UI over the API, logged in as you.

```bash
txwtf terminal
```

### `flake8`

Run the flake8 linter.

```bash
txwtf flake8
```

---

## Integration Commands

### `matterbridge-digest`

Listen to [Matterbridge](https://github.com/42wim/matterbridge) and post chat digests to the txwtf news feed.

This command connects to a Matterbridge API, collects messages in time-based blocks, and posts them as social media posts to txwtf. It's useful for bridging external chat platforms (IRC, Discord, Slack, etc.) into the txwtf social feed.

```bash
txwtf matterbridge-digest \
    --api-url http://localhost:4242 \
    --backend-url http://localhost:8086 \
    --username digest_bot \
    --password BotPassword123$
```

#### Features

- **Time-based digests**: Collects messages in blocks. Timer resets on each new message. After 15 minutes of inactivity (configurable), the digest is posted.
- **Privacy protection**: Usernames are hashed with MD5 for privacy
- **Visibility control**: Posts are `unlisted` by default. Include `+public!` in any message to make the digest public.
- **Media attachments**: Images, videos, and other media URLs in messages are downloaded and attached to the post.
- **Gateway filtering**: Filter which gateways/channels to process
- **Auto re-login**: Automatically re-authenticates if the session token expires

#### Options

| Option | Environment Variable | Description |
|--------|---------------------|-------------|
| `--api-url, -a` | `MATTERBRIDGE_API_URL` | Matterbridge API URL (required) |
| `--backend-url, -b` | `TXWTF_BACKEND_URL` | txwtf backend URL (required) |
| `--username, -u` | `TXWTF_DIGEST_USERNAME` | txwtf username for posting (required) |
| `--password, -p` | `TXWTF_DIGEST_PASSWORD` | txwtf password (required) |
| `--digest-interval, -t` | - | Seconds of inactivity before posting (default: 900 = 15 min) |
| `--attachment-dir, -q` | - | Directory for downloaded attachments (temp if not set) |
| `--max-attachment-size, -s` | - | Maximum attachment size in bytes (default: 16MB) |
| `--ignore-gateway, -i` | - | Gateways to ignore (can specify multiple) |
| `--allow-gateway, -g` | - | Only allow these gateways (takes precedence) |
| `--auto-relogin/--no-auto-relogin` | - | Auto re-login on token expiry (default: enabled) |

#### Example: Bridge IRC to txwtf

1. Set up Matterbridge to bridge your IRC channels
2. Enable the Matterbridge API in `matterbridge.toml`:
   ```toml
   [api]
   BindAddress="127.0.0.1:4242"
   ```
3. Create a bot user on txwtf:
   ```bash
   # Via API or admin panel
   ```
4. Run the digest collector:
   ```bash
   txwtf matterbridge-digest \
       -a http://localhost:4242 \
       -b http://localhost:8086 \
       -u irc_digest_bot \
       -p SecurePassword123$
   ```

#### How It Works

1. Connects to Matterbridge's SSE stream (`/api/stream`)
2. For each incoming message:
   - Extracts and downloads any media URLs
   - Hashes the username for privacy
   - Adds the message to the channel's buffer
   - Resets the inactivity timer
3. After the digest interval with no new messages:
   - Uploads all collected attachments to txwtf
   - Creates a post with the digest content
   - Clears the buffer for new messages
4. If the authentication token expires:
   - Automatically re-authenticates (if `--auto-relogin` enabled)
   - Retries the failed operation

#### Post Format

Posts are created with the following format:

```markdown
**#gateway:channel**

(*a1b2c3d4*) First message text
(*e5f6g7h8*) Second message with https://example.com/image.png
(*a1b2c3d4*) Third message
```

Where `a1b2c3d4` is the truncated MD5 hash of the username.

---

## Development Commands

### Running in Development

```bash
# Start backend with auto-reload (via uvicorn directly)
uvicorn txwtf.api:create_app --factory --reload --host 0.0.0.0 --port 8086

# Or use the CLI
txwtf test-backend --persistent
```

### Database Migrations

Alembic is used for database migrations:

```bash
# Generate a migration
alembic revision --autogenerate -m "Add new table"

# Apply migrations
alembic upgrade head

# Rollback
alembic downgrade -1
```

---

## Environment Variables Summary

| Variable | Description |
|----------|-------------|
| `LOG_FILE` | Log file path (`-` for stdout) |
| `LOG_LEVEL` | Logging level (DEBUG, INFO, etc.) |
| `TXWTF_DB_URL` | Database connection URL |
| `TXWTF_REDIS_URL` | Redis connection URL |
| `TXWTF_JWT_SECRET` | JWT signing secret |
| `TXWTF_JWT_ALGORITHM` | JWT algorithm |
| `TXWTF_BACKEND_HOSTNAME` | Backend bind address |
| `TXWTF_BACKEND_PORT` | Backend port |
| `TXWTF_ROOT_PASSWORD` | Root user password |
| `TXWTF_CORS_ORIGINS` | Allowed CORS origins |
| `TXWTF_WS_SESSION_CHECK_SECONDS` | Seconds between re-checks of the sessions behind open WebSockets (default 60) |
| `MATTERBRIDGE_API_URL` | Matterbridge API URL |
| `TXWTF_BACKEND_URL` | txwtf backend URL (for clients) |
| `TXWTF_DIGEST_USERNAME` | Matterbridge digest bot username |
| `TXWTF_DIGEST_PASSWORD` | Matterbridge digest bot password |
