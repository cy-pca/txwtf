# Development

How to set up a working checkout, run the app locally, run the tests the way CI
does, and get a PR through the required checks. For packaging, dependency
changes and releases, see [CVCPKG.md](CVCPKG.md).

## Prerequisites

- **Python 3.11 to 3.13.** `requires-python` still allows 3.10, but the lock is
  pinned to cvcpkg's versions only from 3.11 up. Production, the Docker images
  and the cvcpkg package all use 3.12.
- **Poetry 2.x.** `pyproject.toml` uses PEP 621 `[project]` metadata, which
  Poetry 1.x can't read. The Docker images pin Poetry 2.4.1.
- **Optional:**
  - Docker with Compose, for the integration lanes and the production-like stack.
  - PostgreSQL 14+ and Valkey, to run natively against real services. The project
    uses Valkey because Redis 7.4 and later are not open source.
  - Node.js, for the frontend tests.

## Set up

```bash
git clone https://github.com/cy-pca/txwtf.git
cd txwtf
poetry install --with dev --all-extras
```

`--all-extras` installs every optional feature. The extras and what each one
enables are listed in [CLI.md](CLI.md#installation). Poetry installs
`txwtf-client` from `clients/python` in editable mode, so you can change the
client and the server together. CI's unit lanes install every extra except
`postgres` (`TEST_EXTRAS` in `ci.yaml`). On Windows, `uvloop` is skipped
automatically.

## Run the backend

```bash
poetry run txwtf backend --init-db --db-file dev.db --root-password 'Devpass1$'
```

Then open:

- http://localhost:8086/app for the web app (log in as `root`)
- http://localhost:8086/docs for the Swagger UI

Notes:

- This runs on a SQLite file and needs no other services.
- `--init-db` creates the schema and the `root` user. Use it on the first run
  only.
- Root passwords need 8 to 64 characters, with upper case, lower case, a digit
  and one of `$@#%`.
- **Sessions:** without a JWT secret the backend generates a new one on every
  start, which logs everyone out. To keep sessions across restarts, set
  `export TXWTF_JWT_SECRET=$(poetry run txwtf gen-secret)`.
- **Valkey:** pass `--redis-url redis://localhost:6379/0` to use it for the
  registry and cross-process events.
- **PostgreSQL:** pass `--db-url postgresql+asyncpg://user:pass@host/txwtf`.
  This needs the `postgres` extra.
- Every command and option is in [CLI.md](CLI.md).

## Tests

The full unit suite is large: CI's unit job takes hours. Locally, run the files
you touched, and leave the full suite to CI.

```bash
# One file
poetry run pytest tests/test_bank.py -v

# The unit lane, as ci.yaml runs it (SQLite, no external services)
export TXWTF_API_DB_URL=sqlite+aiosqlite:///./test_unit.db
export TXWTF_API_DATABASE_URL=$TXWTF_API_DB_URL
poetry run pytest tests/ -n 4 --dist load -m "not integration and not slow" \
  --ignore=tests/test_wallet.py --ignore=tests/test_registry.py \
  --ignore=tests/test_streams.py --ignore=tests/test_notification.py \
  --ignore=tests/test_email.py
```

The unit lane needs both database variables: `create_app()` reads
`TXWTF_API_DB_URL` and `get_engine()` reads `TXWTF_API_DATABASE_URL`.

The suites that need real services run in Docker:

| Command | What it runs | Docs |
|---|---|---|
| `./scripts/run-tests.sh` | The whole test suite in a container | [DOCKER.md](DOCKER.md) |
| `./scripts/integration-test.sh` | The integration tests against PostgreSQL, Valkey, a bitcoind regtest node and GreenMail | [INTEGRATION_TESTING.md](INTEGRATION_TESTING.md) |
| `./scripts/run-tests.sh --frontend-only` | The frontend tests: Jest, then Playwright against a backend on port 8087. Use `--frontend` to run pytest as well. | [INTEGRATION_TESTING.md](INTEGRATION_TESTING.md#frontend-smoke-tests) |

## Formatting

CI checks formatting with black, using the version `poetry.lock` locks for the
dev group, so `poetry run black` formats exactly the way CI checks:

```bash
poetry run black txwtf tests clients/python
```

## CI

All lanes run on self-hosted runners. Lint, Unit Tests and llm-gate are required
to merge.

| Workflow | When it runs | What it checks |
|---|---|---|
| `ci.yaml` | PRs to `master` and pushes to `master` | **Lint** (black, plus the jest frontend unit tests), **Unit Tests** and the Playwright frontend tests. The PostgreSQL, SQLite, MySQL and SeaweedFS integration lanes run on pushes to `master`, and on a PR labelled `run-integration` (add the label, then push). They run 4-wide, each worker on its own database. Lint, Unit Tests and the SQLite and MySQL lanes install their Python packages from cvcpkg.org, not PyPI (`.github/cvcpkg-test-requirements.yaml`, see [CVCPKG.md](CVCPKG.md)). |
| `llm-gate.yml` | PRs, pushes to `master` and the merge queue | **Required.** Fails when a commit carries AI-assistant attribution: a co-author trailer naming an AI, a "generated with" footer, a session link or a bot author. Keep commits free of these. |
| `cvcpkg-validate.yml` | PRs that touch `recipes/`, `pyproject.toml`, `poetry.lock`, `clients/python/pyproject.toml`, `alembic.ini`, `scripts/cvcpkg_pins.py` or the cvcpkg workflows | The recipes and the cvcpkg version pins. See [CVCPKG.md](CVCPKG.md). |
| `systemd-rehearsal.yml` | PRs that touch `deploy/systemd/` or the server recipe | Runs the systemd deployment end to end on a clean Ubuntu runner, including the pre-deploy and daily database dumps |
| `windows-tests.yaml` | Nightly, or started by hand | Unit tests on Windows. Not a PR gate. |
| `.gitlab-ci.yml` | Every push to the GitLab mirror (`sync-repos.yaml` pushes there) | Installs txwtf with Poetry, then runs the whole test suite |

The Playwright lane is not a required check.
