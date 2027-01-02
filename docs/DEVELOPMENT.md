# Development

How to set up a working checkout, run the app locally, run the tests the way CI
does, and get a PR through the required checks. For packaging, dependency
changes and releases, see [CVCPKG.md](CVCPKG.md).

## Prerequisites

- **Python 3.12, cvcpkg's.** TX.WTF reaches libcvc through pycvc, which is not on
  PyPI: it ships in a cvcpkg prefix built for cvcpkg's CPython 3.12, and the setup
  below makes the virtualenv from that interpreter. (`requires-python` still
  allows 3.10, and the lock is pinned to cvcpkg's versions from 3.11 up.)
  Production, the Docker images and the cvcpkg package all use 3.12.
- **The cvcpkg CLI** ([cvcpkg.org](https://cvcpkg.org/guide)), to install pycvc.
- **Poetry 2.x.** `pyproject.toml` uses PEP 621 `[project]` metadata, which
  Poetry 1.x can't read. The Docker images pin Poetry 2.4.1.
- **Optional:**
  - Docker with Compose, for the integration lanes and the production-like stack.
  - PostgreSQL 14+ and Valkey, to run natively against real services. The project
    uses Valkey because Redis 7.4 and later are not open source.

## Set up

```bash
git clone https://github.com/cy-pca/txwtf.git
cd txwtf
scripts/cvcpkg-pycvc.sh ~/.cache/txwtf-cvc .venv
. .venv/bin/activate
poetry install --with dev --all-extras
```

`scripts/cvcpkg-pycvc.sh` installs libcvc and pycvc from cvcpkg.org, at the
versions `deploy/libcvc.pins` names, into the prefix (about 900 MB: CPython,
numpy, libcvc and their libraries), makes `.venv` from the prefix's
`python3.12`, and adds a `.pth` file that puts pycvc beside the venv's own
packages. Poetry then installs into the active venv. Use cvcpkg's interpreter,
not the system's: on Ubuntu 24.04 the system Python links OpenSSL 3.0, and
pycvc's libraries need 3.2 or later, so `import pycvc` fails once `ssl` is
imported. With `ARISRVX=1` the script installs arisrvx and ari too (below).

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

- http://localhost:8086/app for the web app (log in as `root`); see below
- http://localhost:8086/docs for the Swagger UI

The web app is its own project, [cy-pca/txwtf-spa](https://github.com/cy-pca/txwtf-spa).
To serve it from a source checkout, point `TXWTF_WEB_DIR` at a txwtf-spa checkout's
`web/` (or an installed txwtf-spa's `share/txwtf-spa/web`):

```bash
TXWTF_WEB_DIR=~/src/txwtf-spa/web poetry run txwtf backend --db-file dev.db
```

Without it `/app` answers 404 with a short note; the API and the backend's own pages work.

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

### Hosted: under arisrvx

`txwtf backend` runs **plain**: pycvc gives it a private state tree, and there is
no relay. **Hosted**, arisrvx (libcvc's relay, with CPython inside) runs TX.WTF on
its own loop, configured by the same `TXWTF_*` variables
(docs/roadmap/LIBCVC_INTEGRATION.md, section 1):

```bash
ARISRVX=1 scripts/cvcpkg-pycvc.sh ~/.cache/txwtf-cvc .venv
PYTHONPATH=$PWD/clients/python:$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])') \
TXWTF_DB_URL=sqlite+aiosqlite:///$PWD/dev.db ~/.cache/txwtf-cvc/bin/arisrvx \
  --python share/txwtf/arisrvx_main.py --doc share/txwtf/server.ari
```

arisrvx passes its program no arguments, so every `backend` option comes from its
environment variable, and the ones without one (`--db-file`, `--init-db`) aren't
available: point `TXWTF_DB_URL` at a database the plain command above created.
`GET /health` says which mode a process runs in
(`"mode": "plain"` or `"hosted"`). Without arisrvx, `python -m txwtf.arisrvx`
runs the same way on a standalone pycvc Host.

`share/txwtf/server.ari` decides what every relay client is sent: the `txwtf`
namespace, and none of the settings the backend mirrors into the relay's tree.
Its tests are a client's, `tests/ari/server_client.ari`, since no relay runs a
`tests:` block. `tests/test_arisrvx.py` starts arisrvx as above and runs
`ari test --relay URL` on it:

```bash
TXWTF_TEST_ARISRVX=~/.cache/txwtf-cvc/bin/arisrvx TXWTF_TEST_ARI=~/.cache/txwtf-cvc/bin/ari \
  poetry run pytest tests/test_arisrvx.py -v
```

With `CVC_ARI_COVERAGE=DIR` set as well (libcvc 4.0.19 or newer), both hosts
write Ariadne document coverage shards to `DIR`, and libcvc's
`ari coverage report --code-base ci/ari_coverage/code_base.txt --shards DIR
--lcov out.info --summary out.md` reports `server.ari`'s figure.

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
| `ci.yaml` | PRs to `master` and pushes to `master` | **Lint** (black) and **Unit Tests**; the web app's Jest and Playwright tests run in cy-pca/txwtf-spa. The PostgreSQL, SQLite, MySQL and SeaweedFS integration lanes run on pushes to `master`, and on a PR labelled `run-integration` (add the label, then push). They run 4-wide, each worker on its own database. Lint, Unit Tests and the lanes that run on the runner host (SQLite, MySQL, traffic, FreeIPA) install their Python packages from cvcpkg.org, not PyPI (`.github/cvcpkg-test-requirements.yaml`, see [CVCPKG.md](CVCPKG.md)). |
| `llm-gate.yml` | PRs, pushes to `master` and the merge queue | **Required.** Fails when a commit carries AI-assistant attribution: a co-author trailer naming an AI, a "generated with" footer, a session link or a bot author. Keep commits free of these. |
| `cvcpkg-validate.yml` | PRs that touch `recipes/`, `pyproject.toml`, `poetry.lock`, `clients/python/pyproject.toml`, `alembic.ini`, `scripts/cvcpkg_pins.py` or the cvcpkg workflows | The recipes and the cvcpkg version pins. See [CVCPKG.md](CVCPKG.md). |
| `systemd-rehearsal.yml` | PRs that touch `deploy/systemd/` or the server recipe | Runs the systemd deployment end to end on a clean Ubuntu runner, including the pre-deploy and daily database dumps |

