# Integration Testing

TX.WTF includes a comprehensive integration testing infrastructure that runs tests against real PostgreSQL, Redis, Bitcoin regtest, and SMTP/IMAP services in Docker containers. This ensures the application behaves correctly in production-like environments, including wallet flows and outbound email delivery.

## Overview

Integration tests validate:
- Database operations with PostgreSQL (timezone handling, transactions, constraints)
- Redis operations (caching, pub/sub, registry)
- Background job lifecycle and coordination
- API endpoints with real dependencies
- WebSocket connections and events

## Quick Start

```bash
# Run the dockerized pytest test suite (backend + wallets + email)
./scripts/run-tests.sh --build        # first time; rebuild runner
./scripts/run-tests.sh                # subsequent runs

# Run specific tests inside the test-runner container
./scripts/run-tests.sh tests/test_wallet_smoke.py -v

# Run tests locally (on host) while reusing the same Docker services
./scripts/run-tests.sh --local tests/test_email.py -k "smtp"

# Exercise the SeaweedFS-backed S3 storage backend
./scripts/run-tests.sh --seaweedfs tests/test_storage_s3.py -v
```

## Frontend tests

The web app and its Jest and Playwright suites moved to
[cy-pca/txwtf-spa](https://github.com/cy-pca/txwtf-spa) (docs/roadmap/SPA_SPLIT.md). Its CI
runs Playwright against a stub backend, and nightly against a released `txwtf-cp312`. To run
them against a backend from this repository, start one and set `PLAYWRIGHT_TEST_BASE_URL`
in a txwtf-spa checkout.

For QA scenarios where you want an interactive backend plus the same dependencies:

```bash
# Stand up the full integration environment and run smoke tests
./scripts/integration-test.sh --test tests/test_wallet_smoke.py -v

# Launch the environment only, then run pytest manually
./scripts/integration-test.sh --shell

# Switch the backend to SeaweedFS S3 for attachment tests
./scripts/integration-test.sh --seaweedfs --test tests/test_storage_s3.py -v

# Keep Postgres/Redis/Bitcoin/GreenMail plus the FastAPI backend running for a QA session
./scripts/integration-test.sh --qa
```

The `--qa` (or `--qa-stack`) flag bootstraps _all_ integration services, waits for the backend health check, and then exits while leaving the containers running. The API is exposed on [http://localhost:8087](http://localhost:8087), so Playwright, manual UI checks, or external clients can hit the stack directly. Shut everything down later with `./scripts/integration-test.sh --down`.

If you see Docker permission errors:

```bash
sg docker -c "./scripts/run-tests.sh"
```

## Hands-on QA with Regtest

When you need to reproduce wallet flows manually (for example ahead of a deploy), bring up the long-lived stack and then drive deposits, withdrawals, and notification checks against it.

### 1. Start the QA stack

```bash
./scripts/integration-test.sh --qa
# Containers keep running; the FastAPI backend listens on http://localhost:8087
```

The script materializes `docker-compose.integration.yml`. You can always inspect or operate on the stack directly:

```bash
docker compose -f docker-compose.integration.yml ps
```

> **Tip:** If your shell user is not in the `docker` group, wrap any of the commands below with `sg docker -c "..."` so they run with the required permissions:

```bash
sg docker -c "docker compose -f docker-compose.integration.yml exec bitcoin \
    bitcoin-cli -regtest getblockchaininfo"
```

### 2. Fund deposits from the regtest node

1. In the wallet UI (or via `/api/wallet/deposit`), create a deposit request and copy the generated regtest address.
2. Send coins from the bundled Bitcoin Core node:

     ```bash
     docker compose -f docker-compose.integration.yml exec bitcoin \
         bitcoin-cli -regtest \
         -rpcuser=txwtf -rpcpassword=txwtf -rpcwallet=txwtf-hot \
         sendtoaddress <deposit_address> 1
     ```

3. Mine a block so the deposit confirms:

     ```bash
     MINER_ADDR=$(docker compose -f docker-compose.integration.yml exec bitcoin \
         bitcoin-cli -regtest getnewaddress | tr -d '\r')
     docker compose -f docker-compose.integration.yml exec bitcoin \
         bitcoin-cli -regtest generatetoaddress 1 "$MINER_ADDR"
     ```

     (Any regtest address works for the miner reward; grabbing one from the same wallet keeps things simple.)
4. Refresh the wallet UI; the balance should reflect the on-chain confirmation within a few seconds.

### 3. Exercise withdrawals

1. Grab a regtest destination address for the payout:

     ```bash
     docker compose -f docker-compose.integration.yml exec bitcoin \
         bitcoin-cli -regtest getnewaddress
     ```

2. In the admin UI, queue the withdrawal to that address and approve it (or hit the relevant API endpoint).
3. The hot wallet broadcasts via the same regtest daemon. Confirm it landed by mining one more block and inspecting the mempool:

     ```bash
     docker compose -f docker-compose.integration.yml exec bitcoin \
         bitcoin-cli -regtest getrawmempool
     MINER_ADDR=$(docker compose -f docker-compose.integration.yml exec bitcoin \
         bitcoin-cli -regtest getnewaddress | tr -d '\r')
     docker compose -f docker-compose.integration.yml exec bitcoin \
         bitcoin-cli -regtest generatetoaddress 1 "$MINER_ADDR"
     ```

4. Use `bitcoin-cli -regtest listtransactions` to double-check the debit/credit trail if needed.

### 4. Inspect outbound email via GreenMail

GreenMail is already wired up with two accounts:

| Purpose | Address | Password | Port |
|---------|---------|----------|------|
| Outgoing SMTP (what the backend uses) | integration-mailer@txwtf.test | mailerpass | 3025 |
| QA IMAP inbox (where notifications land) | qa-inbox@txwtf.test | readerpass | 3143 |

Use any IMAP client that supports plaintext auth. Example with `curl`:

```bash
curl --url 'imap://localhost:3143/INBOX' \
         --user 'qa-inbox@txwtf.test:readerpass' \
         --request 'FETCH 1 BODY[TEXT]'
```

You can also exec into the mail container to run IMAP commands without exposing ports outside Docker:

```bash
docker compose -f docker-compose.integration.yml exec mail \
    curl --url 'imap://mail:3143/INBOX' \
    --user 'qa-inbox@txwtf.test:readerpass' --request 'FETCH 1 BODY[TEXT]'
```

Shut everything down once QA is complete:

```bash
./scripts/integration-test.sh --down
```

## Infrastructure

### Docker Compose Setup

The integration environments are defined in two docker-compose stacks:

1. `docker-compose.test-suite.yml` (generated by `run-tests.sh`) runs the full pytest suite inside a container, driven by Postgres, Redis, Bitcoin regtest, and GreenMail.
2. `docker-compose.integration.yml` (generated by `integration-test.sh`) runs the backend application plus the same dependencies for end-to-end QA.

| Service | Image | Port | Purpose |
|---------|-------|------|---------|
| PostgreSQL | `postgres:16-alpine` | 5433 / 5435 | Primary database for integration + pytest |
| Valkey (Redis protocol) | `valkey/valkey:9.1.2-alpine` | 6380 / 6382 | Cache, events, registry |
| Bitcoin | `btcpayserver/bitcoin:26.0` | 18443-18444 | Regtest node for wallet flows |
| GreenMail | `greenmail/standalone:2.1.8` | 3025 / 3143 (forwarded to 3035 / 3153 in run-tests) | Mock SMTP + IMAP inbox |
| Frontend API | `Dockerfile.test-suite` (txwtf-testsuite-backend) | 8087 | FastAPI instance that Playwright hits when `--frontend` is enabled |

### Fresh Database Per Run

Each test run:
1. Stops any existing containers
2. Removes volumes (ensuring a clean database)
3. Creates fresh containers
4. Waits for health checks to pass
5. Runs the test suite
6. Cleans up containers

This ensures complete isolation between test runs.

## Test Categories

### Unit Tests

Fast, isolated tests using SQLite in-memory:

```bash
pytest tests/test_model.py
```

### Integration Tests

Full-stack tests with PostgreSQL and Redis:

```bash
./scripts/integration-test.sh --test tests/test_api.py
./scripts/run-tests.sh tests/test_api.py -v
```

### API Tests

Test all REST endpoints:

```bash
./scripts/integration-test.sh --test tests/test_api.py
./scripts/integration-test.sh --test tests/test_api_client.py
```

### Exchange Tests

Test the trading engine:

```bash
./scripts/integration-test.sh --test tests/test_exchange.py
```

### Social Tests

Test social media features:

```bash
./scripts/integration-test.sh --test tests/test_social.py
```

## Writing Integration Tests

### Test Setup

Use the provided fixtures from `conftest.py`:

```python
import pytest
from httpx import AsyncClient

@pytest.fixture
async def client(app) -> AsyncClient:
    """HTTP client for API testing."""
    async with AsyncClient(app=app, base_url="http://test") as client:
        yield client

async def test_register_user(client: AsyncClient):
    response = await client.post("/api/auth/register", json={
        "username": "testuser",
        "email": "test@example.com",
        "password": "SecurePass123!",
    })
    assert response.status_code == 200
```

### Admin Helpers

For tests requiring admin permissions:

```python
from tests.conftest import make_user_admin

async def test_admin_operation(client, db_session):
    # Register a user
    response = await client.post("/api/auth/register", json={...})
    user_id = response.json()["user"]["id"]
    
    # Make them an admin
    await make_user_admin(db_session, user_id)
    
    # Now they can access admin endpoints
    response = await client.get("/api/admin/users")
    assert response.status_code == 200
```

### Database Session Access

```python
from sqlmodel import select
from txwtf.core.model import User

async def test_database_access(db_session):
    # Query directly
    result = await db_session.exec(select(User))
    users = result.all()
    
    # Create records
    user = User(username="test", email="test@example.com")
    db_session.add(user)
    await db_session.commit()
```

### Timezone-Aware Datetimes

All datetime fields use UTC with timezone awareness:

```python
from datetime import datetime, timezone

async def test_datetime_handling(db_session):
    now = datetime.now(timezone.utc)
    
    # Create record with timezone-aware datetime
    log = SystemLog(
        event_time=now,
        event_code=SystemLogEventCode.UserLogin,
        ...
    )
```

## Environment Variables

The integration tooling exports these automatically (values differ slightly between `run-tests.sh` and `integration-test.sh` but the semantics are the same):

| Variable | Value | Purpose |
|----------|-------|---------|
| `TXWTF_TEST_DB_URL` / `TXWTF_SQLALCHEMY_DATABASE_URI` | `postgresql+asyncpg://...` | PostgreSQL connection |
| `TXWTF_REDIS_URL` | `redis://redis:6379/0` (or forwarded host port) | Redis connection |
| `TXWTF_BTC_RPC_HOST/PORT/USER/PASSWORD/WALLET` | `bitcoin`, `18443`, `txwtf`, ... | Bitcoin regtest RPC credentials |
| `SMTP_HOST/PORT/USER/PASSWORD/FROM_*` | `mail`, `3025`, seeded test account | Outbound email sender config |
| `IMAP_HOST/PORT/USER/PASSWORD` | `mail`, `3143`, QA inbox | Inbox used to assert delivered emails |
| `TXWTF_SECRET_KEY` | (generated) | Secret key for crypto |
| `TXWTF_API_JWT_SECRET` | (generated) | JWT signing key |
| `TXWTF_TEST_MODE` | `1` | Enable testing knobs (NullPool, deterministic seeds) |

## Test Fixtures

### Core Fixtures

| Fixture | Scope | Purpose |
|---------|-------|---------|
| `app` | function | FastAPI application instance |
| `client` | function | HTTP client for API requests |
| `db_session` | function | Async database session |
| `async_engine` | function | SQLAlchemy async engine |
| `redis_client` | function | Redis client |
| `seaweedfs_docker` | session | SeaweedFS S3 configuration (env, or a throwaway container) |
| `s3_backend` | function | S3StorageBackend connected to SeaweedFS |

### Helper Fixtures

| Fixture | Purpose |
|---------|---------|
| `registered_user` | User with login credentials |
| `admin_user` | User with admin permissions |
| `authenticated_client` | Client with auth token set |

## S3 Storage Testing with SeaweedFS

TX.WTF supports S3-compatible storage for file uploads. Integration tests can validate S3 operations using [SeaweedFS](https://github.com/seaweedfs/seaweedfs) (Apache-2.0), run as a single-node `weed server -s3`.

### Running S3 Tests

```bash
# Run tests with SeaweedFS S3 (scripts wire everything up)
./scripts/run-tests.sh --seaweedfs tests/test_storage_s3.py -v

# Manual compose: pytest stack + SeaweedFS override
docker compose -f docker-compose.test-suite.yml -f docker-compose.test-suite-seaweedfs.yml up -d
docker compose -f docker-compose.test-suite.yml -f docker-compose.test-suite-seaweedfs.yml run --rm test-runner \
    pytest tests/test_storage_s3.py -v

# Manual compose: integration backend + SeaweedFS override
docker compose -f docker-compose.integration.yml -f docker-compose.integration-seaweedfs.yml up -d
docker compose -f docker-compose.integration.yml -f docker-compose.integration-seaweedfs.yml run --rm backend \
    pytest tests/test_storage_s3.py -v
```

### S3 Test Configuration

When running with the SeaweedFS overrides (via the `--seaweedfs` flag or the `docker-compose.*-seaweedfs.yml` files), these environment variables are set automatically. SeaweedFS reads the matching credentials from the mounted `seaweedfs/s3.json` (test-only), and the `seaweedfs-init` job creates the bucket:

| Variable | Value | Purpose |
|----------|-------|---------|
| `TXWTF_STORAGE_S3_BUCKET` | `txwtf-uploads` | Test bucket name |
| `TXWTF_STORAGE_S3_ENDPOINT_URL` | `http://seaweedfs:8333` | SeaweedFS S3 gateway |
| `TXWTF_STORAGE_S3_ACCESS_KEY` | (test key) | S3 access key |
| `TXWTF_STORAGE_S3_SECRET_KEY` | (test secret) | S3 secret key |
| `TXWTF_STORAGE_S3_REGION` | `us-east-1` | S3 region (SeaweedFS accepts any) |

### Writing S3 Tests

```python
import pytest
from txwtf.core.storage import S3StorageBackend, StorageConfig

@pytest.mark.asyncio
async def test_s3_upload(s3_backend: S3StorageBackend):
    """Test uploading to S3."""
    result = await s3_backend.store(
        file_data=b"Hello, S3!",
        filename="test.txt",
        mime_type="text/plain",
        user_id=1,
    )
    
    assert result.storage_key is not None
    assert result.size == 10
    
    # Verify we can retrieve it
    content = await s3_backend.retrieve(result.storage_key)
    assert content == b"Hello, S3!"
```

### Local S3 Testing (outside the compose stacks)

Without any `TXWTF_STORAGE_S3_*` variables, `tests/test_storage_s3.py` starts
a throwaway SeaweedFS container itself (Docker required; ephemeral
`127.0.0.1` port, removed afterwards) using the test-only credentials in
`seaweedfs/s3.json`:

```bash
pytest tests/test_storage_s3.py -v
```

To run against a SeaweedFS you started yourself:

```bash
# Start SeaweedFS (single node: master + volume + filer + S3 gateway)
docker run -d --name seaweedfs-test -p 127.0.0.1:8333:8333 \
    -v "$PWD/seaweedfs/s3.json:/etc/seaweedfs/s3.json:ro" \
    chrislusf/seaweedfs:4.48 server -s3 -s3.config=/etc/seaweedfs/s3.json -master.telemetry=false

# Create the bucket
docker exec seaweedfs-test sh -c 'echo "s3.bucket.create -name txwtf-uploads" | weed shell'

# Run tests with environment variables (keys from seaweedfs/s3.json)
export TXWTF_STORAGE_S3_ENDPOINT_URL=http://localhost:8333
export TXWTF_STORAGE_S3_BUCKET=txwtf-uploads
export TXWTF_STORAGE_S3_ACCESS_KEY=TXWTFTESTACCESSKEY01
export TXWTF_STORAGE_S3_SECRET_KEY=txwtftestsecretkey0123456789abcdefghijkl
pytest tests/test_storage_s3.py -v
```

## FreeIPA Testing

`txwtf.core.freeipa` (and the sync built on it) is tested two ways
([FREEIPA_INTEGRATION.md](roadmap/FREEIPA_INTEGRATION.md)):

- **Unit, no server:** `tests/test_freeipa_client.py` runs against
  `tests/freeipa_fake.py`, an in-memory FreeIPA served through
  `httpx.MockTransport`, in the ordinary Unit Tests lane.
- **A real FreeIPA:** `tests/test_freeipa_integration.py`, marked `integration`
  and `freeipa`, skipped unless `TXWTF_TEST_FREEIPA_SERVER` is set. CI's
  *Integration Tests (FreeIPA)* lane runs it on master pushes and on PRs
  labelled `run-integration` or `freeipa`.

`scripts/freeipa-test-server.sh` runs the official
`quay.io/freeipa/freeipa-server:almalinux-9-4.13.4` image and prints the
variables the tests read. The install takes 5-25 minutes, depending on the
host:

```bash
scripts/freeipa-test-server.sh start > .freeipa-test.env   # Docker or DOCKER=podman
set -a; . ./.freeipa-test.env; set +a
TXWTF_TEST_MODE=1 pytest tests/test_freeipa_integration.py -v
scripts/freeipa-test-server.sh stop
```

| Variable | Value |
|----------|-------|
| `TXWTF_TEST_FREEIPA_SERVER` | `ipa.txwtf.test`, the server's name (TLS and `Referer` use it) |
| `TXWTF_TEST_FREEIPA_ADDRESS` | `127.0.0.1:<port>`, what the client dials instead of the name |
| `TXWTF_TEST_FREEIPA_CA_FILE` | the IPA CA, copied out of the container |
| `TXWTF_TEST_FREEIPA_ADMIN_PASSWORD` | random per start |

The tests set up the `txwtf-sync` service account the way the runbook does (a
role with six privileges, a password the account sets itself, a non-expiring
password policy) and then run as it, so a privilege the role lacks fails the
lane. Names carry a per-run suffix, so a server can be reused across runs.

Notes:

- The `almalinux-10` image needs an x86-64-v3 CPU (`Fatal glibc error: CPU does
  not support x86-64-v3` on, for example, an Ivy Bridge Xeon); `almalinux-9`
  ships the same FreeIPA and runs anywhere.
- The container runs systemd. On Docker with cgroups v2 and no userns
  remapping it needs `--cgroupns=host -v /sys/fs/cgroup:/sys/fs/cgroup:rw`,
  which the script passes; it also passes `--skip-mem-check`, since the
  install cannot read the container's memory limit.
- The admin password is random per start and goes in through the image's
  `PASSWORD` variable. The image passes it to `ipa-server-install` as
  arguments, so `ps` on the host shows it during the install: never point this
  at anything but a throwaway server.

## Running Specific Tests

```bash
# Run a single test
./scripts/integration-test.sh --test tests/test_api.py::TestAPI::test_login -v

# Run tests matching a pattern
./scripts/integration-test.sh --test tests/test_api.py -k "bank"

# Run with coverage
./scripts/integration-test.sh --test tests/ --cov=txwtf --cov-report=html
```

## Debugging Failed Tests

### Verbose Output

```bash
./scripts/integration-test.sh --test tests/test_api.py -v --tb=long
```

### Keep Containers Running

```bash
# Start infrastructure without running tests
docker compose -f docker-compose.integration.yml up -d

# Run tests manually
TXWTF_SQLALCHEMY_DATABASE_URI=postgresql+asyncpg://txwtf:txwtf@localhost:5433/txwtf_test \
TXWTF_REDIS_URL=redis://localhost:6380/0 \
pytest tests/test_api.py -v

# Connect to database
psql postgresql://txwtf:txwtf@localhost:5433/txwtf_test

# Connect to Valkey (redis-cli works too)
valkey-cli -p 6380
```

### Check Container Logs

```bash
docker compose -f docker-compose.integration.yml logs postgres
docker compose -f docker-compose.integration.yml logs redis
```

## CI/CD Integration

### GitHub Actions

```yaml
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      
      - name: Run integration tests
        run: ./scripts/integration-test.sh
```

### GitLab CI

```yaml
integration-tests:
  stage: test
  services:
    - postgres:16-alpine
    - valkey/valkey:9.1.2-alpine
  script:
    - ./scripts/integration-test.sh
```

## Performance

### Test Parallelization

For faster test runs, use pytest-xdist:

```bash
./scripts/integration-test.sh --test tests/ -n auto
```

### Selective Testing

Run only affected tests:

```bash
# Tests related to banking
./scripts/integration-test.sh --test tests/ -k "bank or transfer or account"

# Tests for specific features
./scripts/integration-test.sh --test tests/test_exchange.py tests/test_api.py::TestAPI::test_market
```

## Common Issues

### Connection Refused

**Symptom:** `ConnectionRefusedError: [Errno 111] Connection refused`

**Solution:** Wait for containers to be healthy:
```bash
docker compose -f docker-compose.integration.yml ps
# Ensure STATUS shows "healthy"
```

### Timezone Errors

**Symptom:** `can't compare offset-naive and offset-aware datetimes`

**Solution:** Always use timezone-aware datetimes:
```python
from datetime import datetime, timezone
now = datetime.now(timezone.utc)  # ✓ Correct
now = datetime.utcnow()            # ✗ Deprecated
```

### Authentication Failures

**Symptom:** `401 Unauthorized` on endpoints that should work

**Solution:** Ensure the user has required permissions:
```python
await make_user_admin(db_session, user_id)
```

### Database Lock Errors

**Symptom:** Tests hang or fail with lock timeout

**Solution:** Ensure proper session cleanup:
```python
async def test_example(db_session):
    try:
        # ... test code ...
    finally:
        await db_session.rollback()
```

## Best Practices

1. **Isolate tests** - Each test should be independent
2. **Clean up state** - Use fixtures for setup/teardown
3. **Test real behavior** - Use PostgreSQL for accurate SQL behavior
4. **Cover edge cases** - Test error paths and boundary conditions
5. **Keep tests fast** - Avoid unnecessary delays
6. **Use meaningful assertions** - Clear failure messages help debugging

## Warning Filters

The test suite configures warning filters in `pyproject.toml` to suppress intentional deprecation warnings from third-party libraries:

```toml
[tool.pytest.ini_options]
filterwarnings = [
    "default",
    # SQLModel session.execute() - intentional for aggregate queries
    "ignore::DeprecationWarning:sqlmodel.ext.asyncio.session",
    "ignore::DeprecationWarning:txwtf.core.stats",
    # Pydantic V2 warnings from SQLModel (third-party)
    "ignore::pydantic.warnings.PydanticDeprecatedSince20:sqlmodel.main",
]
```

**Why these warnings are suppressed:**

1. **SQLModel `session.execute()`** - We use `session.execute()` intentionally for aggregate queries with `func.count()`, `func.sum()`, `func.avg()` etc., where we need scalar results rather than model instances. The warning suggests using `session.exec()` but that's not appropriate for aggregate functions.

2. **Pydantic class-based config** - This comes from SQLModel's internal implementation, not our code. SQLModel will update to use `ConfigDict` in a future release.
