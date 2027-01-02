# txwtf on systemd, from cvcpkg packages

The production deployment without containers, source checkouts or pip: the
backend, its CPython and every Python dependency come from the `txwtf-cp312`
cvcpkg bundle (public org `cy-pca`), the web app from `txwtf-spa`, both
installed together as `txwtf-full`, and PostgreSQL and Valkey from the
public `postgresql-server`, `postgresql-client` and `valkey` packages. Each runs
as a systemd unit. These files ship in the bundle under `share/txwtf/deploy/`.

| File | What it does |
|---|---|
| `install-services.sh` | One-time: installs PostgreSQL + Valkey prefixes, initializes the cluster, installs and starts `txwtf-postgres` and `txwtf-valkey`, enables `txwtf-backup.timer`. |
| `deploy.sh <version> [<label>]` | Every release: installs `txwtf-full==<version>` (the backend and the web app) into a new release prefix, import-checks it, hands over to that release's own `deploy.sh`, dumps the database, runs `alembic upgrade head`, switches `current`, restarts `txwtf-backend`, waits for `/health`, rolls back on failure. |
| `backup.sh [<label>]` | One `pg_dump -Fc` into `/srv/txwtf/backups`, checked before it replaces anything; keeps the newest few per label. Run daily by `txwtf-backup.timer` and before every migration by `deploy.sh`. |
| `txwtf-*.service.in`, `txwtf-backup.timer.in` | Unit templates (`@PREFIX@`, `@STATE_DIR@`, `@USER@`, ...). |

## Host layout

```
/opt/txwtf/services/postgresql-18.4/   cvcpkg postgresql-server + postgresql-client
/opt/txwtf/services/valkey-9.1.2/      cvcpkg valkey
/opt/txwtf/releases/<version>-<label>-<timestamp>/   one txwtf-full prefix per deploy
    share/txwtf-spa/web/                             the web app (TXWTF_WEB_DIR)
/opt/txwtf/current -> releases/...     what txwtf-backend runs
/srv/txwtf/                            state (TXWTF_STATE_DIR), owned by the txwtf user
    txwtf.env       configuration and secrets (mode 0600)
    postgres/       the cluster;  valkey/  appendonly data;  run/  sockets
    data/uploads/   TXWTF_STORAGE_PATH;  data/geoip/  GeoLite2-City.mmdb;  logs/
    backups/        <db>-<label>-<UTC time>.dump (daily, pre-deploy, ...)
```

## Prerequisites (once per host)

- A `txwtf` system account (the services run as it) and a deploy account with
  the cvcpkg CLI (`$CVCPKG`, default `~/.local/bin/cvcpkg`): the
  `cvcpkg-linux-x86_64` binary from a cy-pca/cvcpkg release, checked against
  its `.sha256`. No token is needed; `deploy.sh` passes
  `~/.config/txwtf/cvcpkg-token` (mode 0600) to cvcpkg if that file exists.
- glibc 2.35 or newer (Ubuntu 22.04 or later): the bundle's `libpython3.12`
  needs `GLIBC_2.35`.
- `/opt/txwtf` owned by the deploy account.
- `/srv/txwtf/txwtf.env`: the variables `docker-compose.production.yml` gives
  the backend container, in systemd's `KEY=VALUE` format, plus the database
  credentials, for example:

  ```
  POSTGRES_USER=txwtf
  POSTGRES_PASSWORD=...
  POSTGRES_DB=txwtf
  TXWTF_DB_URL=postgresql+asyncpg://txwtf:...@127.0.0.1:5432/txwtf
  TXWTF_REDIS_URL=redis://127.0.0.1:6379/0
  TXWTF_JWT_SECRET=...
  TXWTF_ROOT_PASSWORD=...
  TXWTF_LOCAL_DOMAIN=tx.wtf
  ```
- sudo for the deploy account, limited to what the scripts run:

  ```
  deploy ALL=(root) NOPASSWD: /usr/bin/install -m 0644 /opt/txwtf/units/txwtf-backend.service /etc/systemd/system/txwtf-backend.service
  deploy ALL=(root) NOPASSWD: /usr/bin/systemctl daemon-reload
  deploy ALL=(root) NOPASSWD: /usr/bin/systemctl enable txwtf-backend, /usr/bin/systemctl restart txwtf-backend
  ```
  `deploy.sh` renders the unit to that one path first. An account that can
  have root install a unit file it writes is effectively root, so treat the
  deploy account accordingly. `install-services.sh` is run once by an admin
  with full sudo (state directories, `initdb` as `txwtf`, the two service
  units). Run as root instead (with `CVCPKG` naming the deploy account's CLI),
  it gives `$TXWTF_STATE_DIR` and `backups/` root's group; `chgrp` them to the
  deploy account's group afterwards, since `deploy.sh` reads `txwtf.env` and
  writes pre-deploy dumps there.

## First setup

```
TXWTF_STATE_DIR=/srv/txwtf share/txwtf/deploy/install-services.sh
share/txwtf/deploy/deploy.sh <version> first
```

`deploy.sh` needs a release whose bundle contains `share/txwtf/deploy/`
(built from a commit that has this directory, 0.5.0 or later).

`deploy.sh` runs from the live release (`/opt/txwtf/current/share/txwtf/deploy/`)
and hands over to the new release's `deploy.sh` once that is installed and
imports, so a change to the script takes effect in the release that ships it.
A release whose `deploy.sh` predates the handover is deployed by the running
one.

## The web app

`txwtf-full` installs the backend (`txwtf-cp312`) and the web app (`txwtf-spa`,
from cy-pca/txwtf-spa) into the same release prefix. The unit sets
`TXWTF_WEB_DIR` to the release's `share/txwtf-spa/web`, so `/app` serves it, and
one `current` switch deploys or rolls back both. The `<version>` given to
`deploy.sh` is a `txwtf-full` version; its recipe pins compatible ranges of the
two packages.

To run the backend alone, with the web app served from elsewhere (pointed at
this backend by its `config.json`, docs/FRONTEND.md#runtime-config), deploy with
`TXWTF_DEPLOY_COMPONENT=cy-pca/txwtf-cp312` and a `txwtf-cp312` version. `/app`
then answers 404 with a short note; the API and the backend's own pages work as
usual. List the web app's origin in `TXWTF_CORS_ORIGINS` in `txwtf.env`.

### Moving to txwtf-full

A host whose live release predates `txwtf-full` runs an older `deploy.sh`,
which installs `txwtf-cp312` alone. This one refuses such a release rather than
deploy a backend without its web app ("is not a txwtf-full release; nothing
changed"). Run this release's `deploy.sh` itself once, as the deploy account:

```
tmp="$(mktemp -d)"
~/.local/bin/cvcpkg install "cy-pca/txwtf-full==<version>" --prefix "$tmp"
bash "$tmp/share/txwtf/deploy/deploy.sh" <version> move-to-full
rm -rf "$tmp"
```

It installs the release again into `releases/` and deploys it as usual (dump,
migrations, switch, health check, rollback). Every later deploy starts from the
live release as before.

## Deploying a release remotely

A deploy is one command as the deploy account:

```
/opt/txwtf/current/share/txwtf/deploy/deploy.sh <version> [<label>]
```

To start it from CI, give the CI job an SSH key whose `authorized_keys` entry
forces a small wrapper that accepts only `release <version> [<label>]`,
validates both, and runs the command above. Then the key can deploy a
published version and nothing else; it cannot run a script of its choosing.
tx.wtf's own workflow and wrapper live in its operators' private repository.
The site only misses the backend restart (about 10-30 s).

## Backups

- **Daily:** `txwtf-backup.timer` starts `txwtf-backup.service` at 04:15 UTC
  (within 10 minutes), which runs the live release's `backup.sh` as the service
  user and keeps the newest 7 `<db>-daily-*.dump`.
- **Before migrations:** `deploy.sh` runs `backup.sh pre-deploy` (newest 5
  kept). If the dump fails, the deploy stops before anything changes.
  `TXWTF_DEPLOY_SKIP_BACKUP=1` skips it, for a deploy right after a restore
  from a dump kept elsewhere.
- Each dump is written to a `.part` file, read back with `pg_restore --list`,
  and only then renamed into place, so a failed or truncated dump never
  replaces a good one. Dumps are mode 0600.
- Restore one with the package's client, with the backend stopped (as an
  admin; the deploy account's sudo rules don't cover `stop`):

  ```
  sudo systemctl stop txwtf-backend
  pg_restore --clean --if-exists --no-owner -h 127.0.0.1 -U <user> -d <db> <dump>
  sudo systemctl start txwtf-backend
  ```
  A running backend reads and writes the database while it is half restored,
  and serves the settings it held before the restore until it reloads them (a
  settings reconcile runs every `TXWTF_SETTINGS_RECONCILE_SECONDS`, 30 s by
  default).
- **These dumps live on the host's own disk, and uploads (`data/uploads/`) are
  not in them.** Off-host copies are the host backup's job: copy the newest
  dump, `txwtf.env` and `data/uploads/` (incrementally) to wherever the host's
  backups go. For tx.wtf that is the fleet's nightly host backup, which has to
  learn this layout before a host is cut over: it only looks for
  `txwtf-prod-postgres` containers.

## Migrating from docker compose

Do this in a maintenance window, with the compose stack stopped:

1. **Valkey:** `valkey/valkey:9.1.2` and cvcpkg's `valkey` 9.1.2 read the same
   files. Copy the `txwtf-prod-redis-data` volume's contents (`appendonlydir/`,
   `dump.rdb`) into `/srv/txwtf/valkey/` before starting `txwtf-valkey`.
2. **PostgreSQL:** compose runs 16; cvcpkg packages 18.4. Dump from the old
   container (`pg_dump -Fc`) and `pg_restore` into the new cluster, or run
   `pg_upgrade` with both binaries. Either way, rehearse it on a copy first.
3. **Files:** copy the `txwtf-prod-data` volume to `/srv/txwtf/data/` and
   `./data/geoip` to `/srv/txwtf/data/geoip/`.
4. Deploy the release with `deploy.sh`, check `/health`, then retire the
   compose stack.

The new services can be set up and rehearsed beside a running compose stack:
compose publishes 5432, 6379 and 8086, so give `install-services.sh`
`PG_PORT`/`VALKEY_PORT`, point `TXWTF_DB_URL`/`TXWTF_REDIS_URL` in `txwtf.env`
at them, and set `TXWTF_BACKEND_PORT` there for the backend. Stop
`txwtf-backend` after the rehearsal: it runs the site's jobs and federation
under the site's identity. To go back to the standard ports, stop
`txwtf-postgres` and `txwtf-valkey` first, then run `install-services.sh`
again without the overrides; it re-renders the units, but `enable --now`
doesn't restart a running service.

### An unstamped database

A database with tables but no `alembic_version` either predates the
migrations or was made by `txwtf init-db` (`create_all`) at some later
version, which never stamps. `deploy.sh` can't tell them apart, so it refuses
such a database until `TXWTF_DEPLOY_STAMP` names the revision to stamp:

1. Compare the schema with the release's models (alembic's
   `compare_metadata`). What is missing names the revision the schema stops
   at. dev.tx.wtf's (`create_all` at an old master) matched `k4l5m6`.
2. Fix any drift no migration covers. dev.tx.wtf's
   `emailverification.verified_at` was `timestamp`, where migrated databases
   have `timestamptz`.
3. `TXWTF_DEPLOY_STAMP=<revision> deploy.sh <version> <label>`. Only a schema
   from before the migrations takes `initial_baseline`.

Stamping `initial_baseline` on a `create_all` schema re-runs migrations whose
changes are already there: on a copy of dev.tx.wtf's database that committed
v2w3x4 to t9u0v3 and then failed at a1b2c3 (`relation "ownershipledger"
already exists`), leaving it half-migrated.

Compose's `.env.production` is not a `txwtf.env` as it is. Build `txwtf.env`
from the backend container's environment (`docker inspect txwtf-prod-backend`)
plus `POSTGRES_USER/PASSWORD/DB`, without the image's own variables (`PATH`,
`PYTHON*`, `LANG`, `GPG_KEY`), `TXWTF_RELEASE` and `TXWTF_INIT_DB`, and
without `TXWTF_STORAGE_PATH` and `GEOIP_DATABASE_PATH`: those are `/app/...`
paths there, and a value in `txwtf.env` overrides the unit's `/srv/txwtf/...`
defaults. The hosts `postgres` and `redis` become `127.0.0.1`.
