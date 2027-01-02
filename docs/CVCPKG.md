# Packaging and Releases with cvcpkg

TX.WTF is released as [cvcpkg](https://github.com/cy-pca/cvcpkg) packages, and
its Python dependencies are locked to the versions cvcpkg ships. cvcpkg is a
hermetic package manager. `cvcpkg install` resolves a set of prebuilt bundles
from [cvcpkg.org](https://cvcpkg.org) and installs them into one prefix, with
its own CPython. Nothing is built or pip-installed on the target host.

Day-to-day development still uses Poetry (see [DEVELOPMENT.md](DEVELOPMENT.md)).
cvcpkg affects you in three places:

1. **Dependencies.** Every runtime package must exist in cvcpkg at the version
   `poetry.lock` pins. Adding or upgrading one takes a few extra steps, and CI
   fails the PR if you skip them. See
   [Adding or upgrading a dependency](#adding-or-upgrading-a-dependency).
2. **Releases.** Pushing a `v*` tag builds the packages and publishes them. See
   [Releasing](#releasing).
3. **Deployment.** Production is moving from Docker Compose to systemd units
   that run from a cvcpkg prefix. See [Deploying](#deploying).

## At a glance

| | |
|---|---|
| Packages | `txwtf-cp312` (server, `txwtf` CLI, migrations, deploy scripts); `txwtf-client-cp311`, `-cp312` and `-cp313` (the API client) |
| Registry | [cvcpkg.org](https://cvcpkg.org), public organization `cy-pca` (installing needs no token) |
| Recipes | [`recipes/`](../recipes) in this repository. They build from this checkout and are never pushed to the server. |
| Version scheme | `<version>+cvc.<N>`, for example `0.4.0+cvc.1` |
| Platforms | linux-x86_64 only. macOS should resolve but is untested; Windows is not supported. |
| CI | [`cvcpkg-validate.yml`](../.github/workflows/cvcpkg-validate.yml) on PRs that touch packaging; [`cvcpkg-publish.yml`](../.github/workflows/cvcpkg-publish.yml) on `v*` tags |
| cvcpkg pin | `CVCPKG_SHA`, a cy-pca/cvcpkg commit, set in both workflows and in `systemd-rehearsal.yml` |

## Installing a published release

You need:

- The cvcpkg CLI: `curl -fsSL https://cvcpkg.org/install.sh | sh` installs it to
  `~/.local/bin/cvcpkg`. Other options are in cvcpkg's
  [install guide](https://github.com/cy-pca/cvcpkg/blob/master/docs/pypi-install.md).

```bash
cvcpkg install cy-pca/txwtf-cp312==0.7.5 --org cy-pca --prefix ./txwtf-0.7.5
./txwtf-0.7.5/bin/python3.12 -I -m txwtf version
```

The prefix holds CPython 3.12, every runtime dependency and txwtf itself. Under
`share/txwtf/` the bundle also ships:

- `alembic.ini` and `migrations/`. Run migrations with
  `bin/python3.12 -m alembic -c share/txwtf/alembic.ini upgrade head`.
- `deploy/`: the systemd unit templates and the `install-services.sh` and
  `deploy.sh` scripts. The first release to include these is 0.5.0.

These are not in the bundle and must be provided by the operator:

- Configuration, through `TXWTF_*` environment variables.
- Uploaded files, which live wherever `TXWTF_STORAGE_PATH` (or the S3/SFTP
  backend) points.
- The GeoLite2 database for the `geo` feature. MaxMind's license does not
  allow it to be redistributed.

Other projects get the client the same way. For example,
`cvcpkg install cy-pca/txwtf-client-cp312==0.7.5 --org cy-pca --prefix ./deps`
installs it with httpx and websockets.

## How dependencies are locked

The cvcpkg package installs txwtf on top of cvcpkg's own packages, and cvcpkg
ships each Python package at exactly one version. So the lock has to follow
cvcpkg's versions, and the parts are kept in step like this:

- **`pyproject.toml`** declares ordinary version ranges, in `[project]`
  `dependencies` and the optional extras.
- **The `cvcpkg` Poetry group** (`[tool.poetry.group.cvcpkg.dependencies]`)
  pins every runtime package, from the main group and all extras, to its cvcpkg
  version. The group is optional and never installed: it exists only to steer
  `poetry lock`. The pins apply from Python 3.11 up, because cvcpkg ships
  CPython 3.11 to 3.13. On 3.10 the lock resolves freely.
- **`poetry.lock`** therefore gives CI, the Docker images and the cvcpkg package
  the same versions.
- **`recipes/txwtf-cp312/recipe.yaml`** lists `<name>-cp312` in
  `depends.runtime` for every package the lock installs with the production
  extras (`postgres s3 mail geo perf`). The list between the
  `# >>> poetry.lock` and `# <<< poetry.lock` markers is generated.
  Windows-only packages (colorama, tzdata) are left out. Above the list,
  `pycvc-cp312` and `libcvc` aren't on PyPI, so the lock can't name them: they
  are pinned by hand to the exact builds in `deploy/libcvc.pins`, which CI and
  the Docker images install too (`scripts/cvcpkg-pycvc.sh`).
  Their recipes are transfix/libcvc's, which `cvcpkg-validate.yml` overlays
  from the matching libcvc tag.
- **[`scripts/cvcpkg_pins.py`](../scripts/cvcpkg_pins.py)** writes and checks
  all of the above. Its docstring has the details.

- **[`.github/cvcpkg-test-requirements.yaml`](../.github/cvcpkg-test-requirements.yaml)**
  is the Python environment of CI's host-side test lanes (Unit Tests, SQLite,
  MySQL, traffic, FreeIPA): every package the lock installs with `--with dev`
  and `TEST_EXTRAS`, minus the dev tools CI never runs (`CVCPKG_TEST_SKIP` in
  `ci.yaml`: black, flake8, ruff and what only they pull in). Those lanes
  install it from cvcpkg.org with cvcpkg's release binary, with pycvc and
  libcvc at `deploy/libcvc.pins`' builds in the same prefix, and Lint installs
  `black-cp312` the same way, so those lanes fetch nothing from PyPI. Each lane
  then checks the prefix against the lock's versions (`installed-check`), so
  the dev group's packages must exist in cvcpkg at the locked versions too.

## Adding or upgrading a dependency

1. **Check that cvcpkg ships it.** cy-pca/cvcpkg needs a `<name>-cp312` recipe at
   the version you want, at the commit pinned by `CVCPKG_SHA` (see
   `recipes/<name>-cp312/recipe.yaml` in a cvcpkg checkout at that commit).

   If the recipe is missing or out of date, open a cvcpkg PR that adds or updates
   it. Until that PR merges:

   - Add it to `CVCPKG_PENDING` in `cvcpkg-validate.yml` as `<pr>:<sha>`, so
     validation overlays its recipes.
   - The publish workflow does not overlay pending PRs, so a release can't
     ship until the PR merges.

   After the PR merges, remove it from `CVCPKG_PENDING` and move `CVCPKG_SHA` to
   a cvcpkg master commit that contains it (see
   [Moving the cvcpkg pin](#moving-the-cvcpkg-pin)).
2. **Declare it.** Add the requirement to `pyproject.toml`, in `dependencies` or
   in an extra.
3. **Re-pin and re-lock** against a cvcpkg checkout at `CVCPKG_SHA`. If you
   overlay pending PRs, pass extra `--recipes-dir` options; later ones win.

   ```bash
   CVC=~/src/cvcpkg/recipes   # cy-pca/cvcpkg checkout at CVCPKG_SHA
   poetry run python scripts/cvcpkg_pins.py --recipes-dir "$CVC" write
   poetry lock
   poetry run python scripts/cvcpkg_pins.py --recipes-dir "$CVC" check
   ```

   If `check` reports new transitive packages, run `write` and `poetry lock`
   again.
4. **Update the server recipe** if the package is a runtime dependency of the
   server, meaning it is in the main group or in one of the production extras.
   This step reads only `poetry.lock`:

   ```bash
   poetry run python scripts/cvcpkg_pins.py --extras postgres,s3,mail,geo,perf \
     --recipe recipes/txwtf-cp312/recipe.yaml recipe-write
   ```
5. **Client dependencies** are listed by hand. If `clients/python/pyproject.toml`
   changes, update `depends` in all three `recipes/txwtf-client-cp3*/recipe.yaml`.
6. **Update CI's test environment** for any change to the main group, the
   `TEST_EXTRAS` extras or the `dev` group. This step reads only `poetry.lock`;
   a dev package also needs a `<name>-cp312` recipe at the locked version
   (step 1), or CI's `installed-check` fails:

   ```bash
   poetry run python scripts/cvcpkg_pins.py --extras s3,geo,sim,mail,perf,kafka,sftp \
     --with dev --skip "$CVCPKG_TEST_SKIP" \
     --recipe .github/cvcpkg-test-requirements.yaml recipe-write
   ```

   with `CVCPKG_TEST_SKIP` as set in `ci.yaml`.

`cvcpkg-validate` runs `cvcpkg validate` on `recipes/`, then the script's
`check` and its two `recipe-check`s. The table below maps each failure to its fix.

| CI step that failed | Fix |
|---|---|
| `cvcpkg validate recipes/` | A recipe is malformed, or one of its dependencies has no cvcpkg recipe (step 1). |
| `poetry.lock is on cvcpkg's versions` | Step 3. If the version you need isn't in cvcpkg, step 1 first. |
| `txwtf-cp312 depends on what poetry.lock installs` | Step 4. |
| `CI's test environment matches poetry.lock` (cvcpkg validate), or `Python environment from cvcpkg` (ci.yaml) with `MISSING`/`EXTRA` | Step 6. |
| `Python environment from cvcpkg` with `MISMATCH` or `not installed` | cvcpkg ships the package at another version, or not at all: step 1, then step 3 or 6. |
| `tests/test_version_consistency.py` (unit tests) | A version string was missed while bumping. See [Releasing](#releasing). |

## Releasing

1. **Bump the version** in every place that
   [`tests/test_version_consistency.py`](../tests/test_version_consistency.py)
   checks:
   - `version` in `pyproject.toml`
   - `txwtf/version.py`
   - `version` in `clients/python/pyproject.toml`, and `__version__` in
     `clients/python/txwtf_client/__init__.py`
   - `upstream_version` in every `recipes/*/recipe.yaml`

   When the minor version changes, also move the `txwtf-client[ws]>=…,<…` range
   in `pyproject.toml`.
2. **Merge to `master`.**
3. **Tag and push:**

   ```bash
   git tag v0.4.1
   git push origin v0.4.1
   ```

   `cvcpkg-publish` then:

   - Checks that the tag matches every version string.
   - Builds `txwtf-client-cp311` and `-cp313`, then `txwtf-client-cp312` and
     `txwtf-cp312` into one prefix. Each recipe's `build.sh` refuses a wheel of
     the wrong version, and `recipes/txwtf-cp312/test.sh` smoke-tests the
     result: `create_app()`, the packaged assets, the production extras and a
     single alembic head.
   - Packs each package as `<version>+cvc.<N>`, where N is one more than the
     highest revision already published.
   - Keeps the bundles as a workflow artifact for 30 days and publishes them to
     `cy-pca`.

For a dry run, start **cvcpkg publish** from the Actions tab with **publish**
unticked. It builds and packs the bundles and keeps them as an artifact without
publishing them. The workflow runs on self-hosted runners labelled
`cvcpkg-publish` and needs the `CVCPKG_PUBLISHER_TOKEN` repository secret.

A tag does not deploy anything.

## Deploying

There are two deployment paths:

- **Current production** uses Docker. A push to the `prod` branch runs
  [`deploy-prod.yml`](../.github/workflows/deploy-prod.yml), which builds Docker
  images on the production host and runs `docker-compose.production.yml`. See
  [PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md).
- **The replacement** runs the backend, PostgreSQL 18.4 and Valkey 9.1.2 from
  cvcpkg packages as systemd units, with no Docker, pip or source checkout on the
  host. [`deploy/systemd/README.md`](../deploy/systemd/README.md) covers the host
  layout, prerequisites, sudoers rules and the migration from Compose.
  [`systemd-rehearsal.yml`](../.github/workflows/systemd-rehearsal.yml) tests the
  whole path on a clean Ubuntu 24.04 runner on every PR that touches it. Once a
  host runs it, one command deploys a published release there
  ([deploy/systemd/README.md](../deploy/systemd/README.md), "Deploying a
  release remotely"). The production cutover
  hasn't been scheduled yet. It needs a data migration, since production runs
  PostgreSQL 16 and cvcpkg packages 18.4.

The Docker deploy path (`Dockerfile.production`, the production compose files,
`scripts/auto-deploy.sh`, `run-production.sh`, `deploy-production.sh`,
`rollback-prod.sh`, and the `deploy-prod`, `deploy-prod-ncviz` and
`promote-ncviz` workflows) is removed after the cutover. That leaves cvcpkg as
the only way txwtf is built and deployed. Docker stays for the test stacks.

## Moving the cvcpkg pin

`CVCPKG_SHA` pins both the cvcpkg CLI that CI uses and cvcpkg's bundled recipe
tree, which is the shared dependency set. Move it to the same commit in
`cvcpkg-validate.yml`, `cvcpkg-publish.yml` and `systemd-rehearsal.yml`. Then
run `check` against a checkout at the new commit. If cvcpkg changed any
versions, run `write` and `poetry lock` to follow them.
