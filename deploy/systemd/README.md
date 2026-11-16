# txwtf on systemd, from cvcpkg packages

The production deployment without containers, source checkouts or pip: the
backend, its CPython and every Python dependency come from the `txwtf-cp312`
cvcpkg bundle (public org `cy-pca`), and PostgreSQL and Valkey from the
public `postgresql-server`, `postgresql-client` and `valkey` packages. Each runs
as a systemd unit. These files ship in the bundle under `share/txwtf/deploy/`.

| File | What it does |
|---|---|
| `install-services.sh` | One-time: installs PostgreSQL + Valkey prefixes, initializes the cluster, installs and starts `txwtf-postgres` and `txwtf-valkey`. |
| `deploy.sh <version> [<label>]` | Every release: installs `txwtf-cp312==<version>` into a new release prefix, import-checks it, runs `alembic upgrade head`, switches `current`, restarts `txwtf-backend`, waits for `/health`, rolls back on failure. |
| `txwtf-*.service.in` | Unit templates (`@PREFIX@`, `@STATE_DIR@`, `@USER@`, ...). |

## Host layout

```
/opt/txwtf/services/postgresql-18.4/   cvcpkg postgresql-server + postgresql-client
/opt/txwtf/services/valkey-9.1.2/      cvcpkg valkey
/opt/txwtf/releases/<version>-<label>-<timestamp>/   one txwtf-cp312 prefix per deploy
/opt/txwtf/current -> releases/...     what txwtf-backend runs
/srv/txwtf/                            state (TXWTF_STATE_DIR), owned by the txwtf user
    txwtf.env       configuration and secrets (mode 0600)
    postgres/       the cluster;  valkey/  appendonly data;  run/  sockets
    data/uploads/   TXWTF_STORAGE_PATH;  data/geoip/  GeoLite2-City.mmdb;  logs/
```

## Prerequisites (once per host)

- A `txwtf` system account (the services run as it) and a deploy account with
  the cvcpkg CLI (`$CVCPKG`, default `~/.local/bin/cvcpkg`). No token is
  needed; `deploy.sh` passes `~/.config/txwtf/cvcpkg-token` (mode 0600) to
  cvcpkg if that file exists.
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
  units).

## First setup

```
TXWTF_STATE_DIR=/srv/txwtf share/txwtf/deploy/install-services.sh
share/txwtf/deploy/deploy.sh <version> first
```

`deploy.sh` needs a release whose bundle contains `share/txwtf/deploy/`
(built from a commit that has this directory).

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
