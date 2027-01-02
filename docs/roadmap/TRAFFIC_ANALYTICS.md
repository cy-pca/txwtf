# Traffic Analytics

> **Status: done (2026-12), shipping in v0.7.0.** TA1-TA7 are built; see [Milestones](#milestones).
> Requested by the owner on 2026-11-15: traffic analytics
> belong in txwtf itself, and on its roadmap. They will be picked up alongside the analytics of
> [cy-pca/sublevels](https://github.com/cy-pca/sublevels) (its `docs/ROADMAP.md`, decisions
> D11-D14, merged as cy-pca/sublevels#4), and the two should share series names, downsampling
> tiers and geo fields where that makes sense. The owner's answers of 2026-11-15 to the first
> draft's questions are in [Decisions](#decisions).
>
> **Related:** [ANALYTICS_AND_PERMISSIONS_ROADMAP.md](ANALYTICS_AND_PERMISSIONS_ROADMAP.md)
> (the permission family and the site admin overview of Phase 3, which embeds this),
> [ARIADNE_CLIENT.md](ARIADNE_CLIENT.md) (nicotina),
> [STATISTICS.md](../STATISTICS.md), [DATA_RETENTION.md](../DATA_RETENTION.md).

## What this is

Global, operator-facing analytics for one txwtf instance (and its cluster): who is connected now,
how much traffic each part of the API carries, who is being refused and why, where traffic comes
from by country, and how all of that changes over hours, weeks and months.

It is not product analytics. DAU/MAU, cohorts, funnels and creator leaderboards stay in Phase 3 of
[ANALYTICS_AND_PERMISSIONS_ROADMAP.md](ANALYTICS_AND_PERMISSIONS_ROADMAP.md), and per-post and
author analytics stay in `txwtf/api/social.py`. The Phase 3 overview links to the traffic view
instead of recomputing it.

## What already exists

Checked against `master` at 2042498 (0.5.0).

| Piece | Where | What it gives | Gap for traffic analytics |
|---|---|---|---|
| `RequestLog` | `txwtf/core/model.py`; written by `RequestLoggingMiddleware` in `txwtf/api/__init__.py` | One row per HTTP request: endpoint, method, status, `response_time_ms`, `user_id`, `response_size`, user agent, `remote_addr`, referrer | One synchronous DB insert per request. `request_size` is never set (always 0). `geo_*` columns are never filled. `remote_addr` is `request.client.host`, which is the reverse proxy behind nginx (the `remote_addr()` helper in `txwtf/core/__init__.py` and the trusted-proxy logic in `txwtf/core/ratelimit.py` are not used). WebSocket scopes are skipped entirely. |
| `/stats/api` | `get_api_stats` in `txwtf/core/stats.py`; SPA `loadApiStats` in `txwtf/static/js/app.js` | Totals, average latency, counts by endpoint and status, unique hosts, hourly series | Computed by scanning `RequestLog`; hourly buckets capped at 24; raw paths, not endpoint groups; no bytes, countries or percentiles. |
| `CachedStatistic` | `txwtf/core/model.py`; 60 s stats job | Precomputed summaries keyed by category, key and period | A cache of summaries, not a time-series store. |
| Geolocation | `txwtf/core/geo.py` (`GeoIPService`, `geoip2`, `GeoLite2-City.mmdb` at `GEOIP_DATABASE_PATH`) | `ClientTracking` gives `geo_country_code`, `geo_country_name`, `geo_region`, `geo_city` to `SystemLog`, `AuthorizedSession` and `RequestLog`; filled at session creation and login; `User.last_login_country` | Only sessions and login logs are geolocated. The reader is opened once and never reloaded when the file is updated. |
| WebSocket connections | `ConnectionManager.active_connections` in `txwtf/api/websocket.py` (`/ws/events`, `/ws/user/{id}`, `/ws/market`) | In-memory map per process | Not counted, not exported, not summed across nodes. |
| Cluster | `ClusterNode` rows and the Redis TTL heartbeat in `txwtf/core/cluster.py` | Which nodes are up, leader lease | No per-node traffic figures; nothing aggregates counters across nodes. |
| Federation | `/admin/federation/dashboard`, `/network-health` in `txwtf/api/admin_federation.py` | Peer trust, probes, abuse and rate-violation counts | No live peer connection count or inbox/outbox traffic over time. |
| Refusals | `txwtf/core/ratelimit.py`, login in `txwtf/core/__init__.py` | 429s, auth failures | Not recorded: a rate-limited request leaves no reason, and a wrong password raises `LoginError` without a `SystemLog` row (only `LoginTwoFactorFailed` is logged). |
| Retention | `txwtf/core/retention.py` | Purges `request_logs` and `system_logs` after 1095 days by default | Purge only: no rollup, so history is either raw or gone. |

## Proposal

### 1. Collect cheaply and correctly

- Count in memory per process (counters, gauges, latency histograms) and flush every 10 s. The
  flush writes the node's 10 s bucket to Valkey; a leader-elected job (the existing job manager and
  leader lease) merges the nodes' buckets into the stored series. Single-node instances skip
  Valkey and write directly.
- Keep `RequestLog` for per-request forensics, but make it accurate: use the proxy-aware client
  address, record `request_size`, and fill `geo_country_code` (country only, see Privacy). Batch
  its writes instead of one insert per request, and let the operator sample or turn it off.
- Count WebSocket connections and messages in `ConnectionManager`, and federation traffic in the
  inbox and outbox paths.
- Record refusals with a reason code: rate limit (which bucket), bad credentials, unknown user,
  2FA failure, banned or deactivated account, federation trust refusal, and the country policy
  (section 7).
- Geolocate every request in process, with a small LRU cache keyed by address, since the country
  policy and the public stats need it. A GeoLite2 lookup is an in-memory read of the mmdb file.

### 2. Series

One naming scheme, settled with sublevels before either side implements it. Proposed names, with
labels in braces:

| Series | Labels | Shared with sublevels D14 |
|---|---|---|
| `connections.live` (gauge) | `proto` (`http`, `ws`, `federation`; sublevels: `nmdc`, `nmdcs`, `native`), `tls`, `country` | yes |
| `sessions.active` (gauge) | | yes (logged-in users) |
| `logins` | `result` (`ok`, `fail`), `method` (password, OIDC, federated, device) | yes |
| `refusals` | `reason` | yes |
| `bytes.in`, `bytes.out` | `proto`, `group` | yes |
| `clients` (gauge) | `family` (browser, nicotina, bot, SDK; sublevels: client tag) | yes (client mix) |
| `requests` | `group`, `method`, `status_class` (`2xx`...`5xx`) | txwtf only |
| `requests.geo` | `country`, `region` | txwtf only (sublevels could use it for connections) |
| `latency_ms` (histogram: p50, p95, p99) | `group` | txwtf only |
| `ws.messages` | `direction`, `kind` (the message type; channels are unbounded) | txwtf only |
| `federation.peers.live` (gauge), `federation.activities` | `direction`, `peer` | txwtf only |

- `group` is the router prefix (`auth`, `social`, `federation`, `ws`, `admin`, `mail`, `oidc`,
  `bank`, `mkt`, `static`, ...), not the raw path, so label cardinality stays bounded.
- `country` is the ISO 3166-1 alpha-2 code from GeoLite2, `ZZ` for unknown or private addresses.
- `region` is GeoLite2's most specific subdivision as an ISO 3166-2 code (`US-TX`), with its name
  looked up for display. Today `geo.py` keeps only the subdivision's name in `geo_region`.
  `requests.geo` is stored at the 1 min and 1 h tiers only, to bound its size.
- Each stored point holds count, sum, min and max, so averages and rates survive downsampling;
  latency keeps a small fixed-bucket histogram.

### 3. Downsampled history and retention

The same tiers as sublevels D14: **10 s points for a day, 1 min for a month, 1 h after that.** A
rollup job folds 10 s into 1 min and 1 min into 1 h. Each tier is a data type in the existing
retention policy (`txwtf/core/retention.py`), so the retention job purges it and an admin can
change its window like any other type:

| Retention type | Default | Why |
|---|---|---|
| `traffic_10s` | 2 days | A day of 10 s points, plus a day of slack for the rollup job |
| `traffic_1m` | 31 days | A month of minute points |
| `traffic_1h` | 1095 days | The existing default, so long-term history is kept as long as today's raw logs |
| `request_logs` (changed) | 30 days, from 1095 | Long enough to investigate abuse and support requests; long-term figures live in the rollups. The new default applies only once TA2's rollups ship, so no history is lost. |

`system_logs` keeps its 1095 days: it holds login and security events. Stored addresses are kept
whole for the 30 days, since bans and abuse reports need them; truncating them is a setting, off
by default.

Storage is plain tables, one per tier (`traffic_point_10s`, `traffic_point_1m`,
`traffic_point_1h`: series, label set, bucket start, count, sum, min, max), indexed on series and
bucket start. It works on SQLite, MySQL and PostgreSQL, and needs nothing new in the deploy. The
databases come from cvcpkg (section 9). See
[Decisions](#decisions) for a time-series extension.

### 4. Admin API

Under the `analytics_admin` bundle from Phase 1 of the analytics roadmap, with a new
`StatsTrafficView` permission (or `StatsApiView` reused):

- `GET /admin/traffic/live`: current gauges and the last minute's rates, per node and summed.
- `GET /admin/traffic/series?name=&labels=&from=&to=&step=`: a series from the tier that fits the
  range.
- `GET /admin/traffic/top?by=group|country|client|refusal_reason&hours=`: top-N tables.
- A live push of the same tiles over `/ws/events` (Phase 4's "real-time tiles"), for admins only.
- `GET/PUT /admin/traffic/country-policy`: the country policy (section 7).
- `GET/PUT /admin/traffic/public`: what the public stats show (section 8).

Responses are typed SQLModel responses, and the Python client SDK gets matching methods.

### 5. Admin views

- **Web SPA:** a Traffic tab in admin stats, which grows out of the API tab: live tiles,
  connections and requests over time, bytes in and out, latency, refusals by reason, and a country
  table (a map is optional).
- **Ariadne (nicotina):** an admin document that reads the same API and live stream and draws them
  with libcvc's chart widget (`chart`, in libcvc 4.0.0; transfix/libcvc#1169, `docs/ARIADNE.md`).
  sublevels' admin document uses the same widget for D14; with shared series names, one document
  can show the txwtf instance and the hubs on the same host side by side.

### 6. Geolocation

- Keep `GeoIPService` and the operator-supplied GeoLite2 City file (MaxMind's license forbids
  redistribution). On a shared arisrvx host txwtf and sublevels read the same file (sublevels D11
  reads it with `maxminddb`; `geoip2` uses the same reader underneath).
- Reload the reader when the file's mtime changes, as sublevels D11 does, so a monthly database
  update needs no restart.
- Geo fields stay as they are (`geo_country_code`, `geo_country_name`, `geo_region`, `geo_city`).
  sublevels' connection log (D13) records country, region and city, and should use the same names.

### 7. Country policy

As sublevels D12 has it. Owner decision, 2026-11-15.

- Mode: off (the default), a denylist, or an allowlist, with a list of ISO country codes.
- Addresses GeoLite2 cannot place (private ranges, unknown) follow a setting, admitted by default.
- It is checked in an ASGI middleware beside the rate limiter, on the client address from the
  rate limiter's trusted-proxy logic (`client_identity` in `txwtf/core/ratelimit.py`), for HTTP
  requests and WebSocket upgrades.
- Exempt: accounts with the admin permission and accounts an admin lists. Exemption is decided
  after authentication. A login from a refused country checks the password as usual, but only an
  exempt account gets a session; every other account gets the country refusal whether or not the
  password was right, so the refusal reveals nothing about the account. A live session that moves
  into a refused country is refused on its next request unless exempt.
- Exempt by default, with a setting each: signed server-to-server calls (the federation inbox and
  API, governed by federation trust instead) and back-channel endpoints called by other servers
  (OIDC token, userinfo and JWKS; webhooks).
- A refused request gets a 403 with error code `CountryRefused` and the country, and the SPA shows
  one line saying why. It is counted in `refusals{reason="country", country}` and appears in
  `RequestLog` with its status. No `SystemLog` row per request.
- Managed from an admin settings section in the SPA and the admin API.
- The policy is coarse: a VPN or proxy defeats it, and it is not presented as more than that.

*Shipped in TA6 (2026-12).* `txwtf/core/country_policy.py` and `txwtf/api/country_policy.py`:

- The policy is one setting (`traffic.country_policy`), read through a 5 s per-process cache, so
  a change reaches every node within seconds. It is managed at
  `GET/PUT /admin/traffic/country-policy` (permissions `TrafficCountryPolicyGet` and
  `TrafficCountryPolicySet`) and in the SPA's Site Settings, Country Policy tab. Exempt accounts
  are named by username and stored by id.
- "Admin rights" is the `TrafficCountryPolicyExempt` permission. The admin group holds every
  code, so admins are exempt, and an admin can grant it to another group.
- `CountryPolicyMiddleware` runs just inside the rate limiter. For a refused address it serves
  the SPA's shell, static files and health probes (so the app can say why, and an exempt admin
  can reach the login form), and passes a request whose bearer token or OIDC browser-session
  cookie belongs to an exempt account. An exemption is remembered for 30 s.
- Logins (`/user/login`, `/user/login/2fa`, `/user/login/oidc`, `/oauth/authorize/login` and
  `/2fa`) and the OIDC pages that lead to one (`GET /oauth/authorize`, `/oauth/device`) reach
  their handlers marked, and the login rule is applied in the core login functions, ending in
  `_complete_login`, which every login goes through. A refused OIDC login page re-renders with
  the refusal and status 403.
- A WebSocket upgrade from a refused address with no ticket or token is closed before it is
  accepted (a 403 handshake). One with a ticket or token is decided after it is authenticated,
  and the middleware converts its accept into a close (code 4451) unless it was found exempt.
- The federation exemption covers `/federation/` except `/federation/auth/` (a person signing in
  through a peer), `/.well-known/txwtf` and webfinger. The back-channel exemption covers the OIDC
  token, userinfo, JWKS, discovery, introspection and revocation endpoints, and `/webhooks/`.
- A refusal is `403 {"detail", "error": "CountryRefused", "country"}`, with `ZZ` for an address
  GeoLite2 can't place, and a request-log row with that status, counted in the
  `refusals{reason="country"}` series (TA2).

### 8. Public stats

A public interface for general figures. Owner decision, 2026-11-15.

- `GET /stats/public`: no login, rate-limited, served from a cache refreshed every 60 s. Fields:
  - requests per second, averaged over the last minute, hour and day, and today's peak minute;
  - live connections and users online (counts only);
  - the most active countries and regions (states, provinces) by requests, over the last day and
    week, with their share of the total;
  - requests per day over the last 30 days.
- A public page in the SPA draws them; nicotina can show the same figures.
- A country or region is listed only if at least 10 distinct clients reached the site from it in
  the window, counted with a Valkey HyperLogLog per region and hour (in process on a single node
  without Valkey). Below that it is folded into "other", so a ranking cannot point at one
  person. The threshold is a setting.
- An admin can turn the endpoint off or hide sections (`/admin/traffic/public`); it is on by
  default.
- sublevels makes its live user count public (D14). If it uses the same field names, a page can
  show the TX.WTF instance and the hubs on one host together.

### 9. Databases from cvcpkg from the start

Owner direction, 2026-11-15: lean on cvcpkg's database packages from the start. This follows the
2026-10-19 decision to run prod under systemd from a cvcpkg prefix, with no Docker. The unit
templates and `deploy/systemd/install-services.sh` from atx-crypto-club/txwtf#300 already install
cvcpkg's PostgreSQL and Valkey, and the systemd-rehearsal workflow runs them on a clean host.

Packages on cvcpkg.org, checked 2026-11-15 (linux x86_64 and arm64):

| Role | Package | Version |
|---|---|---|
| PostgreSQL | `postgresql-server`, `postgresql-client` | 18.4+cvc.3 |
| Valkey (counters, HyperLogLogs, the cross-node merge) | `valkey` | 9.1.2+cvc.1 |
| SQLite (single-node instances, unit tests) | `sqlite` | 3.49.1+cvc.6 |
| MySQL dialect | `mariadb-server` | 11.4.13+cvc.1 |

- Traffic analytics is built and tested against these versions, not only the Docker images.
  The `Integration Tests (traffic, cvcpkg PostgreSQL 18.4)` lane in `ci.yaml` installs
  `postgresql-server`/`postgresql-client` 18.4 and `valkey` 9.1.2 from cvcpkg.org, starts them as
  the runner's user (`.github/scripts/cvcpkg-test-services.sh`), and runs `tests/test_traffic.py`,
  `tests/test_traffic_api.py` and `tests/test_public_stats.py` on them, with the same trigger as the
  other integration lanes (master pushes, or a PR labelled `run-integration`).
- CI's other integration lanes still start their databases from Docker images (`mysql:8.0` and
  the Valkey image in `ci.yaml`, and `postgres:16` through compose); the PostgreSQL and SeaweedFS
  lanes run the whole suite there, the traffic tests included. Moving them to the cvcpkg packages
  belongs to the hermetic-deploy work.
- Prod still runs `postgres:16-alpine` until the cutover. Going from 16 to 18.4 needs a dump and
  restore (or `pg_upgrade`) in a downtime window, already an open item in the txwtf workstream.
  Nothing here depends on 18-only features, so TA1 can ship before the cutover.
- With the deploy on cvcpkg, the Docker images' TimescaleDB question goes away, and TimescaleDB
  becomes one more recipe ([Decisions](#decisions)).

## Privacy

Addresses and locations are personal data. Before this ships:

- Series carry no addresses, user ids or session ids. Region (state or province) is the finest
  location in a series, and only in `requests.geo`; city stays on the per-session records that
  already exist.
- Per-request rows (`RequestLog`) keep the country code only, and are kept 30 days (section 3).
  The address can be truncated (a /24 for IPv4, a /48 for IPv6) by a setting, off by default:
  `TXWTF_REQUEST_LOG_TRUNCATE_ADDRESSES` (docs/STATISTICS.md).
- Public figures (section 8) are aggregates over at least 10 distinct clients per listed country
  or region; everything else is admin-only.
- Users keep seeing their own sessions with locations, as today.
- The retention types of section 3 are added to [DATA_RETENTION.md](../DATA_RETENTION.md) when
  they ship.

## Milestones

1. **TA1, accurate collection.** Proxy-aware addresses, `request_size`, per-request geolocation
   and country on `RequestLog`,
   batched writes, refusal reasons, WebSocket and federation counters, GeoIP reload.
   *Done (2026-12):* the real client address, the request size, the country, the bearer
   token's user (it was never recorded before), batched writes, the rate limiter's 429s,
   WebSocket sessions, and GeoIP reload. Refusal reasons beyond the status code, and the
   federation counters, move to TA2's series.
2. **TA2, series and rollups.** In-memory counters, the 10 s flush, cross-node merge, the
   `traffic_series` table, the rollup job, the three retention types, and `request_logs` cut to
   30 days. Tested on cvcpkg's PostgreSQL 18.4 and Valkey 9.1.2 (section 9).
   *Done (2026-12):* the counters, the 10 s flush, the cross-node merge (insert-only rows
   that readers and the rollup sum, so no shared state), one table per tier, the leader-only
   rollup job with a watermark, the three retention types (purged hourly by the rollup job, as
   the app doesn't start the general retention job), `request_logs` cut to 30 days, and
   `read_series` for TA3. Series: `requests`, `latency_ms`, `bytes.in`/`bytes.out`,
   `requests.geo` (country), `ws.sessions`, `connections.live` (WebSocket), `logins`, `refusals`
   (`rate_limit`, `country`, `auth`) and `sessions.active`; see
   [STATISTICS.md](../STATISTICS.md#traffic-series). Then (cy-pca/txwtf#32, #34): a latency
   histogram on every point, with p50, p95 and p99 at any tier;
   `requests.geo{country, region}` with ISO 3166-2 regions (kept in the 10 s tier too, whose
   two-day retention bounds it); `clients{family}` from the User-Agent, with the SDK naming
   itself `txwtf-client/<version>`; the `tls` label on requests and WebSocket sessions;
   `federation.activities` and `federation.peers.live`; a country refusal at login counted as
   `country`, and the OIDC provider's sign-in and device pages as logins; and a backfill of
   the minute and hour tiers from the request log, so its 30-day default loses nothing; and
   `ws.messages{direction, kind}` (with TA3's live push). The series names are settled as
   section 2's (see [Decisions](#decisions)). Tested on SQLite in the unit lane, on Docker's
   `postgres:16` in the PostgreSQL and SeaweedFS lanes, and on cvcpkg's PostgreSQL 18.4 and
   Valkey 9.1.2 in the traffic lane (section 9, cy-pca/txwtf#33). Valkey isn't needed for the
   series, since nodes merge through the table.
3. **TA3, admin API** and SDK methods, with tests on SQLite and PostgreSQL.
   *Done (2026-12):* `GET /admin/traffic/live`, `/series` and `/top` under a new
   `StatsTrafficView` permission (there is no `analytics_admin` group; the admin and site admin
   groups hold it), typed responses, and `client.traffic` in the SDK (with the country policy).
   Reads stitch the tiers at the rollup watermarks. `connections.live` carries a `node` label,
   so live shows it per node and summed; rates are summed only, since the other series have no
   node label. `top` ranks by `region` and `client` too, and live gives latency percentiles and
   the client mix. The live push is the `traffic.live` channel on `/ws/events`: the live figures
   every 10 s to sockets whose user holds `StatsTrafficView`, from a task per socket, with
   `ws.messages{direction, kind}` counted there too
   ([STATISTICS.md](../STATISTICS.md#live-push)). Tested on SQLite, on `postgres:16` in the
   integration lanes, and on cvcpkg's PostgreSQL 18.4 in the traffic lane (section 9).
4. **TA4, SPA Traffic tab** with Playwright coverage.
   *Done (2026-12):* a Traffic tab in Site Settings, next to Country Policy, shown to
   accounts holding `StatsTrafficView`. Live tiles from `/admin/traffic/live` polled every 10 s
   while the tab is open; charts of `requests` by status class (per second), `latency_ms` (average
   and peak), `bytes.in`/`bytes.out` (per second) and `connections.live` per node over 1 h, 24 h,
   7 d or 30 d, with the ApexCharts setup of the /stats pages; top tables by country, group,
   refusal reason and login method over the same range. `frontend/playwright/traffic-admin.spec.js`
   covers it against a stubbed API. While the tab is open it subscribes to `traffic.live` over
   the events socket: each push updates the tiles and adds its minute to the charts, and the
   10 s poll reads only when no push has come for 15 s. A range change or Refresh still rereads
   the whole history.
5. **TA5, nicotina admin document**, after nicotina's admin screens exist
   ([ARIADNE_CLIENT.md](ARIADNE_CLIENT.md)).
   *Done (2026-12):* a Traffic part in nicotina's admin screens (cy-pca/nicotina#65) reading
   `/admin/traffic/live`, `/series` and `/top`; a Stats view of `/stats/public` for anyone
   signed in (cy-pca/nicotina#68), and the same figures from the sign-in form before signing in
   (cy-pca/nicotina#71).
6. **TA6, country policy** (section 7). Needs TA1's per-request geolocation only, so it can ship
   before TA2.
   *Done (2026-12):* the policy, its middleware, the login rule, the exemptions, the admin API and
   the SPA settings tab, as section 7 describes.
7. **TA7, public stats** (section 8): `/stats/public`, the HyperLogLog counts and the public page.
   Needs TA2.
   *Done (2026-12):* `GET /stats/public` (rates, live connections and users online,
   countries over the last day and week with shares, requests per day for 30 days), on its own
   rate-limit tier and cached 60 s; the distinct-client rule with a Valkey HyperLogLog per
   country and hour, or in-process sets without Valkey, and the threshold as a setting
   (`min_clients`, 10 by default, at least 2); `GET/PUT /admin/traffic/public`
   (`TrafficPublicStatsGet`/`Set`): off, hidden sections, threshold, how many countries; the
   public page at `/app/public-stats`; SDK methods. See
   [STATISTICS.md](../STATISTICS.md#public-stats). "Users online" is accounts with a request in
   the last 5 minutes. Regions are listed too, each needing `min_clients` distinct clients of
   its own. sublevels' public live count (`GET /stats/live`, D14) uses the same field names
   where they mean the same (`generated_at`, `live.connections`, `live.users_online`, and
   per-country `share` as a fraction; cy-pca/sublevels#146); it lists every country, as its P11
   decided, counting users rather than requests. nicotina shows the figures (TA5).

All seven milestones are done as of 2026-12 and ship in v0.7.0. Possible next steps, none
planned: the time-series extension (see Decisions), and charts that append instead of rereading
on a range change.

## Decisions

The owner's answers of 2026-11-15:

- **Series names: txwtf's** (owner, 2026-12-05). Section 2 is the shared list. sublevels renamed
  its P11 series where they overlap (cy-pca/sublevels#146), keeping protocol-only series of its
  own, and its specs cite this section.
- **Storage: a plain table.** A PostgreSQL time-series extension (TimescaleDB) is welcome if it
  doesn't make the deploy much more complex. With the databases from cvcpkg (section 9), it is a
  `timescaledb` recipe in cy-pca/cvcpkg, built against `postgresql-server` 18.4 with its
  `pg_config` and installed into the same prefix (`lib/postgresql/`,
  `share/postgresql/extension/`). That needs:
  - `postgresql-server` to ship its server headers. The 18.4+cvc.3 package keeps `pg_config` and
    `lib/postgresql/`, but its file list leaves out `include/postgresql/server/`, which extensions
    compile against. That means a new revision, or a `-dev` split.
  - A TimescaleDB release that supports PostgreSQL 18 (not checked).
  - `shared_preload_libraries = 'timescaledb'` in the `postgresql.conf` written by
    `install-services.sh`.
  - A license choice. An Apache-only build (`-DAPACHE_ONLY=ON`) gives hypertables and
    `time_bucket`. Continuous aggregates and compression, which would help most here, are under
    the Timescale License. That matters after the project's move to permissively licensed
    infrastructure (Valkey, SeaweedFS).

  So the table is the only requirement, and the code keeps the extension optional. Revisit it if
  `traffic_series` grows too large for plain indexes.
- **Raw request log retention: in the retention policy**, 30 days once rollups exist, with the tier
  defaults in section 3.
- **Country policy: yes** (section 7).
- **Public figures: yes**, a public stats interface (section 8).
