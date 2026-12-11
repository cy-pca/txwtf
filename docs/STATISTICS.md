# Statistics System Documentation

## Overview

The Statistics system provides comprehensive analytics for monitoring exchange activity, transfers, API usage, and user behavior. It includes:

- **Real-time statistics** with configurable time periods (1h, 24h, 7d)
- **Database caching** for efficient queries
- **Background job processing** for computing complex statistics
- **Permission-based access** to each statistics category
- **Live polling updates** in the frontend

## Architecture

### Components

1. **Permission Codes** (`txwtf/core/codes.py`)
   - `StatsExchangeView` - View exchange statistics
   - `StatsTransferView` - View transfer statistics
   - `StatsApiView` - View API statistics
   - `StatsUserView` - View user statistics

2. **Database Models** (`txwtf/core/model.py`)
   - `RequestLog` - Logs API requests for statistics
   - `CachedStatistic` - Stores precomputed statistics

3. **Core Stats Module** (`txwtf/core/stats.py`)
   - Functions to compute and cache statistics
   - Supports exchange, transfer, API, and user stats

4. **Background Jobs** (`txwtf/core/jobs.py`)
   - `StatsJobManager` - Manages periodic stats computation
   - Runs every 60 seconds by default

5. **API Endpoints** (`txwtf/api/__init__.py`)
   - `/stats/exchange` - Exchange statistics
   - `/stats/transfer` - Transfer statistics
   - `/stats/api` - API statistics
   - `/stats/user` - User statistics
   - `/stats/user/{user_id}` - Detailed user statistics

6. **Frontend** (`txwtf/static/`)
   - Statistics screen with tabbed interface
   - ApexCharts for time series visualization
   - Auto-refresh every 30 seconds

## API Reference

### Exchange Statistics

```
GET /stats/exchange?hours=24
```

Returns:
```json
{
  "total_trades": 150,
  "total_volume": 25000.50,
  "volume_by_pair": [
    {
      "from_currency_id": 1,
      "to_currency_id": 2,
      "trade_count": 50,
      "from_volume": 10000.0,
      "to_volume": 5000.0
    }
  ],
  "trades_over_time": [
    {"time": "2024-01-15T14:00:00Z", "count": 10}
  ],
  "period_hours": 24,
  "computed_at": "2024-01-15T15:30:00Z"
}
```

**Required Permission:** `StatsExchangeView`

### Transfer Statistics

```
GET /stats/transfer?hours=24
```

Returns:
```json
{
  "total_transfers": 500,
  "total_volume": 100000.0,
  "volume_by_currency": [
    {
      "currency_id": 1,
      "transfer_count": 200,
      "volume": 50000.0
    }
  ],
  "transfers_over_time": [
    {"time": "2024-01-15T14:00:00Z", "count": 25}
  ],
  "period_hours": 24,
  "computed_at": "2024-01-15T15:30:00Z"
}
```

**Required Permission:** `StatsTransferView`

### API Statistics

```
GET /stats/api?hours=24
```

Returns:
```json
{
  "total_requests": 10000,
  "avg_response_time_ms": 45.2,
  "requests_by_endpoint": [
    {
      "endpoint": "/user/info",
      "count": 1500,
      "avg_time_ms": 25.0
    }
  ],
  "requests_by_status": [
    {"status_code": 200, "count": 9500},
    {"status_code": 401, "count": 250}
  ],
  "unique_hosts": 150,
  "requests_over_time": [
    {"time": "2024-01-15T14:00:00Z", "count": 500}
  ],
  "period_hours": 24,
  "computed_at": "2024-01-15T15:30:00Z"
}
```

**Required Permission:** `StatsApiView`

### User Statistics

```
GET /stats/user?hours=24
```

Returns:
```json
{
  "total_users": 1000,
  "new_users": 25,
  "active_sessions": 150,
  "logins": 200,
  "logouts": 180,
  "activity_over_time": [
    {"time": "2024-01-15T14:00:00Z", "logins": 15}
  ],
  "period_hours": 24,
  "computed_at": "2024-01-15T15:30:00Z"
}
```

**Required Permission:** `StatsUserView`

### User Detail Statistics

```
GET /stats/user/{user_id}?hours=24
```

Returns:
```json
{
  "user_id": 123,
  "login_count": 5,
  "last_login": "2024-01-15T10:00:00Z",
  "session_count": 3,
  "trade_count": 10,
  "transfer_count": 25,
  "period_hours": 24,
  "computed_at": "2024-01-15T15:30:00Z"
}
```

**Required Permission:** `StatsUserView`

## Caching

Statistics are cached in the `CachedStatistic` table with configurable TTL:

- **Short TTL (60s)**: Real-time stats like current request counts
- **Medium TTL (5min)**: Periodic summaries 
- **Long TTL (1hr)**: Historical aggregates

The cache is keyed by:
- `category`: 'exchange', 'transfer', 'api', 'user'
- `stat_key`: e.g., 'summary_24h'
- `period_start`: Start of the period (or NULL for all-time)

## Background Jobs

The `StatsJobManager` runs automatically when the API starts:

```python
# In create_app() lifespan
await start_stats_job(engine, interval_seconds=60)
```

It computes statistics for multiple time periods (1h, 24h, 7d) and caches results.

## Request Logging

All API requests and WebSocket sessions (except static files and the root page) are logged to the
`RequestLog` table by `RequestLoggingMiddleware`:

- Request method (`WS` for a WebSocket session), endpoint, status code (a WebSocket session is
  101 when accepted, 403 when refused)
- Response time in milliseconds (a WebSocket session's duration)
- User ID, when a bearer token named one
- User agent and referrer
- The client's address, resolved the way the rate limiter does it: `X-Forwarded-For` counts only
  from a trusted proxy (`TXWTF_TRUSTED_PROXIES`, default loopback and private ranges), so it is
  the real client and can't be forged from outside
- The client's country (`geo_country_code`), from a cached GeoLite2 lookup; country only. The
  database (`GEOIP_DATABASE_PATH`) is reopened within a minute when its file changes or appears
- Request and response sizes in bytes
- Requests the rate limiter refuses, with status 429, and the country policy's refusals, with
  status 403; both with a response time of 0

Rows are written in batches by `txwtf.core.request_log.RequestLogWriter`: every
`TXWTF_REQUEST_LOG_FLUSH_SECONDS` (default 2 on PostgreSQL and MySQL) and at shutdown. On SQLite the
default is 0, which writes at the end of each request. The queue holds at most
`TXWTF_REQUEST_LOG_MAX_QUEUE` rows (default 20000); beyond that new rows are dropped and counted
rather than growing memory.

`TXWTF_REQUEST_LOG_TRUNCATE_ADDRESSES` (off by default) stores each row's address cut to its
network: a /24 for IPv4 (`203.0.113.0/24`) and a /48 for IPv6 (`2001:db8:1::/48`). The country,
region and traffic counters are taken from the full address before it is cut, and session and
login records keep the full address. With it on, the admin statistics' `unique_hosts` (distinct
`remote_addr` in the request log) counts those networks, not addresses.

## Traffic Series

`txwtf.core.traffic` keeps traffic counters (TA2 of
[roadmap/TRAFFIC_ANALYTICS.md](roadmap/TRAFFIC_ANALYTICS.md)). Each request-log row is counted
into in-memory 10-second buckets as it is recorded, and the buckets are written when the request
log flushes. Only complete buckets are written, except at shutdown.

| Series | Labels | Value |
|---|---|---|
| `requests` | `group`, `method`, `status_class`, `tls` | 1 per HTTP request |
| `latency_ms` | `group` | response time of an HTTP request the app answered, with a histogram |
| `bytes.in`, `bytes.out` | `proto` (`http`, `ws`), `group` | request and response sizes |
| `requests.geo` | `country` (`ZZ` when unknown), `region` (ISO 3166-2, when known) | 1 per HTTP request |
| `clients` | `family` (`browser`, `nicotina`, `sdk`, `bot`, `other`) | 1 per HTTP request |
| `ws.sessions` | `result` (`accepted`, `refused`), `tls` | 1 per WebSocket session |
| `connections.live` | `proto=ws`, `node` | this node's open WebSocket sessions, sampled at each flush (a gauge) |
| `logins` | `method` (`password`, `2fa`, `oidc`, `oauth`, `device`), `result` (`ok`, `fail`) | 1 per login attempt |
| `refusals` | `reason` (`rate_limit`, `country`, `auth`) | 1 per refused request |
| `sessions.active` | | logged-in sessions, sampled each minute by the rollup job |
| `ws.messages` | `direction` (`in`, `out`), `kind` | 1 per `/ws/events` message |
| `federation.activities` | `direction` (`in`, `out`), `result`, `peer` | 1 per envelope received or delivery tried |
| `federation.peers.live` | | active peers seen in the last 15 minutes, sampled each minute |

`requests`, `latency_ms`, `requests.geo` and `clients` count HTTP requests only, so their totals
agree (a country's share of `requests.geo` is its share of `requests`). A WebSocket session counts
in `ws.sessions` and the byte series; its duration is in the request log but not in any series.
A refusal by the rate limiter or the country policy counts in `requests` and `refusals` but not in
`latency_ms`: it is answered before anything is timed, and counting it as 0 ms would pull the
average and percentiles down during a flood.

`ws.messages` is counted by `txwtf/api/websocket.py`, not from the request log. `kind` is the
message's `type`: `ping`, `subscribe` or `unsubscribe` from the client, and `connected`, `event`
(an event bus event), `pong`, `subscribed`, `unsubscribed`, `error` or `traffic.live` to it.
Anything else counts as `other`, so a client can't make up labels.

- **`tls`** is `yes` when the client's connection was TLS: the request's own scheme, or
  `X-Forwarded-Proto` from a trusted proxy (`TXWTF_TRUSTED_PROXIES`, as for the address).
- **`region`** is GeoLite2's most specific subdivision as an ISO 3166-2 code (`US-TX`), looked up
  and cached with the country.
- **`family`** comes from the User-Agent:
  - nicotina's libcvc host sends `cvc-net/1` and `cvc-ari`;
  - the Python SDK sends `txwtf-client/<version>`;
  - crawlers, previewers and command-line tools are `bot`.
- **Logins:**
  - The OIDC provider's own sign-in pages (`/oauth/authorize/login`, `/oauth/authorize/2fa`) and
    device approval (`/oauth/device`) count as logins.
  - A redirect counts as success.
- **Federation results:**
  - inbound: `accepted`, `duplicate`, `loop` or `refused`, from the signing peer;
  - outbound: `delivered` or `failed`.

`group` is the first path segment when it is a router prefix, `other` for paths no router owns,
and `root` for `/`, so label sets stay bounded. A failed login is a 4xx from a login route; a
login the rate limiter or country policy refused counts as that refusal instead.

Each point holds count, sum, min and max, so averages and rates survive downsampling.
`latency_ms` points also keep a histogram over fixed bucket edges (5, 10, 25, 50, 100, 250, 500,
1000, 2500, 5000 and 10000 ms, and above), summed like the counts. Reads give p50, p95 and p99
from it, interpolated within a bucket, at any tier.

There are three tables, `traffic_point_10s`, `traffic_point_1m` and `traffic_point_1h`. Rows are
only ever inserted: several nodes (or several flushes) can write the same bucket, and readers and
the rollup add them up, so no node needs to coordinate with another.

`TrafficRollupJobManager` runs on the leader every `TXWTF_TRAFFIC_ROLLUP_INTERVAL` seconds
(default 60). On SQLite, where the request log is written at the end of each request, it first
flushes the counters, so an idle node still writes its `connections.live` samples and its
`ws.messages` and federation counts. It folds 10 s points into minutes and minutes into hours, waiting 20 s (2 min for
hours) after a bucket ends so late flushes land first. Its progress is a watermark in the settings
(`traffic.rollup.tier_1m`, `traffic.rollup.tier_1h`), so each bucket is folded once. The same job
samples `sessions.active` and `federation.peers.live`.

**Backfill:** until it's done, each run of the job first folds a chunk (5000 rows) of the request
log from before the series began into the minute and hour tiers. That way `request_logs` can keep
its 30-day default without losing history the series need.
- The cut-off is the first 10 s point.
- The request log has no refusal column, so refusals are inferred: a 429 with a response time of
  0 is `rate_limit` and a 403 with a response time of 0 is `country` (the app's own 429s and 403s
  have a real response time). A rate-limited login counts as a refusal, not a failed login. A
  login the country policy refused inside the login route can't be told from a failed one.
- Rows from before that point's hour go to the hour tier, and also to the minute tier when they're
  less than 31 days old.
- Rows in the same hour as the first point go to the minute tier. The rollup folds them into that
  hour. If the rollup is already past that hour, they go to the hour tier too.
- The group comes from the app's known groups. Old rows have no region or TLS.
- Progress is kept in the `traffic.backfill.*` settings (cut-off, cursor, done), so the backfill
  runs once.

`read_series(session, series, start, end, tier=None, labels=None, group_by=None)` returns one
point per bucket, summed across nodes, filtered by labels and split by the labels in `group_by`.
Without a tier it picks one by the range: 10 s up to 2 hours, 1 min up to 3 days, 1 h beyond. A
coarse tier is read up to its rollup watermark and the finer tiers after it, so the latest minutes
show up before the rollup reaches them, and nothing is counted twice. `read_gauge` reads a per-node
gauge: each node's average over a bucket, and the nodes added up.

Each tier is its own retention data type: `traffic_10s` (2 days), `traffic_1m` (31 days) and
`traffic_1h` (1095 days). The rollup job purges the three once an hour by those settings, since the
app doesn't start the general retention job. `request_logs` now defaults to 30 days; it is purged
only when an admin runs a purge, as before.

### Traffic admin API

All three need `StatsTrafficView` (held by the admin and site admin groups).

- `GET /admin/traffic/live`: the minute that ended one 10 s bucket ago, summed across nodes:
  requests and requests per second, by status class, average, peak, p50, p95 and p99 latency,
  bytes in and out per second, logins by result, refusals by reason, WebSocket sessions by result,
  requests by client family, live WebSocket connections (total and per node) and logged-in
  sessions.
- `GET /admin/traffic/series?name=&from=&to=&step=&labels=&group_by=`: one series. `from` and
  `to` are ISO 8601 (default the last hour), `step` is `10s`, `1m`, `1h` or `auto`, `labels`
  filters (`group=user,status_class=5xx`) and `group_by` keeps labels apart (comma separated). A
  point's `value` is what the series measures, given as `kind`: events (`count`), bytes (`sum`),
  the average (`mean`, `gauge`) or the nodes added up (`node_gauge`; `group_by=node` gives each
  node). `latency_ms` points add `p50`, `p95`, `p99` and the histogram (`hist`); a
  `node_gauge` point's `max` is its peak. `step=1d` folds the hour tier by UTC day. At most 5000
  buckets per read (about 208 days at `1h`); `auto` picks `1d` when hours would be more.
- `GET /admin/traffic/top?by=&hours=24&limit=10&labels=`: the `group`, `country`, `region`,
  `client`, `status_class`, `refusal_reason` or `login_method` values with the most events, with
  their share of the total. `labels` filters on the ranked series' other labels
  (`by=region&labels=country=US`, `by=group&labels=status_class=5xx`).

The Python SDK has them as `client.traffic.live()`, `.series(...)` and `.top(...)`, with
`.get_country_policy()` and `.set_country_policy(...)` for the country policy.

### Live push

A `/ws/events` socket whose user holds `StatsTrafficView` may hold the `traffic.live` channel,
from the `channels` query or with `{"type": "subscribe", "channel": "traffic.live"}`. It then gets

```json
{"type": "traffic.live", "data": {...}}
```

at once and every 10 seconds, where `data` is what `GET /admin/traffic/live` returns. Each socket
has its own task for this, not an event bus channel, and the task stops on unsubscribe or close.
The permission is checked again on every read: once it is gone the socket gets
`{"type": "unsubscribed", "channel": "traffic.live", "reason": "permission"}` and no more
pushes. Without the permission the channel is refused like any other (close 4003 at connect, an
`error` message on subscribe), including through a ticket bound to it.

The SPA's Traffic tab subscribes while it is open over the socket it already holds. Each push
updates the tiles. When the charts are at one-minute steps (the last 24 hours) and the push's
minute lines up with a minute bucket, it is also added to the charts as that bucket: requests and
bytes as per-second rates, logins, refusals and WebSocket sessions as per-minute rates, latency as
its average, peak and percentiles, gauges as their reading. Charts at 10 s or hourly steps get no
points from pushes. The tab still polls `/admin/traffic/live` every 10 s, but only when no push
has come in the last 15 s, e.g. while the socket is reconnecting. On
`{"type": "unsubscribed", "reason": "permission"}`, or a 403 from any of the reads, it stops
polling and says the account can no longer read the figures.

### Public stats

`GET /stats/public` (TA7, `txwtf.core.public_stats`) serves general figures to anyone, without a
login. It is on the `public_stats` rate-limit tier (30 a minute, 10 in 10 s, per client) and is
computed at most once a minute per node (`Cache-Control: public, max-age` says how long is left).
Sections:

- `rates`: requests per second averaged over the last minute, hour and day (windows ending one
  10 s bucket ago, as in live), and today's busiest minute (`peak_minute`, since midnight UTC);
- `live`: live WebSocket connections across nodes, and users online (accounts with a request in
  the last 5 minutes, from the request log);
- `countries`: for the last `day` and `week` (the current hour and the 23 or 167 before it), the
  countries with the most requests, each with its requests and share of the total, `other`, and
  `regions` (ISO 3166-2 codes such as `US-TX`, with their country, requests and share);
- `daily`: requests per UTC day over the last 30 days.

A country is listed only if at least `min_clients` (10 by default) distinct clients reached the
site from it in the window. The rest, countries past `max_countries` (10), and `ZZ` are in
`other`. Distinct clients are counted per country and hour: when the cluster has Valkey, a
HyperLogLog per country and hour (`txwtf:traffic:clients:<country>:<hour>`, added to with
`PFADD` whenever the traffic counters flush, kept 8 days, counted with `PFCOUNT` over the
window's keys); without it, in-process sets per node (capped at 1000 members per country and
hour, which decides any allowed threshold exactly). A client is its address as the request log
records it, hashed with a key derived from the JWT secret, so neither Valkey nor memory holds
addresses. A region is listed by the same rule, with distinct clients counted per region and
hour alongside the country, and at most `max_countries` regions.

`GET/PUT /admin/traffic/public` (`TrafficPublicStatsGet`/`TrafficPublicStatsSet`, held by the
admin group) reads and sets the setting `traffic.public_stats`: `enabled` (true by default; off,
`/stats/public` is a 404), `hidden_sections` (`rates`, `live`, `countries`, `daily`; hidden ones
are `null`), `min_clients` (2 to 1000) and `max_countries` (1 to 50). The response adds
`distinct_clients`: `valkey` or `local`. The SDK has `client.traffic.public()`,
`.get_public_config()` and `.set_public_config(...)`.

The web app draws them at `/app/public-stats` ("Site traffic" under the login form, and
**Site Traffic** in the main menu), refreshed every minute.

## Frontend Usage

1. Navigate to **Main Menu → Statistics**
2. Use the period dropdown to select time range (1h, 24h, 7d)
3. Switch between tabs based on your permissions:
   - **Exchanges**: Trading volume and pair breakdown
   - **Transfers**: Transfer volume by currency
   - **API**: Request metrics and endpoint performance
   - **Users**: Login activity and user search

The frontend automatically refreshes every 30 seconds.

Traffic figures are in **Site Settings → Traffic**, for accounts with `StatsTrafficView`:

- tiles for the last complete minute, refreshed every 10 seconds: requests per second, status
  classes, latency (average, peak, p50, p95, p99), bytes, clients by family, logins, refusals,
  WebSocket sessions opened, live WebSocket connections and logged-in sessions;
- charts over the last hour, day, 7 days or 30 days, read at 10 s, 1 min, 1 h and 1 h steps:
  requests by status class, latency (average, peak, p50, p95, p99) and bytes; logins by result,
  refusals by reason and logged-in sessions; live WebSocket connections by node, WebSocket
  sessions by result and messages by direction; federation activities by direction and result,
  and live federation peers. The range is whole steps ending with the last complete one, so
  neither end is a partial bucket;
- the top countries, regions, client families, route groups, status classes, refusal reasons and
  login methods over the same range.

What `/stats/public` shows is set in **Site Settings → Public Stats**, for accounts with
`TrafficPublicStatsGet` (read) or `TrafficPublicStatsSet` (change): on or off, the sections
shown, the distinct clients a country or region needs, and how many are listed.

## Permission Groups

Statistics permissions are included in the `site_admin` group by default:

```python
site_admin = (
    # ... other permissions ...
    PermissionCode.StatsExchangeView,
    PermissionCode.StatsTransferView,
    PermissionCode.StatsApiView,
    PermissionCode.StatsUserView,
)
```

To grant stats access to other users, add the appropriate permission codes to their groups.

## Configuration

### Environment Variables

None specific to statistics - uses standard database configuration.

### Tuning

Adjust these constants in `txwtf/core/stats.py`:

```python
CACHE_TTL_SHORT = 60    # 1 minute
CACHE_TTL_MEDIUM = 300  # 5 minutes
CACHE_TTL_LONG = 3600   # 1 hour
```

Adjust job interval in `txwtf/api/__init__.py`:

```python
await start_stats_job(engine, interval_seconds=60)
```

## Testing

Run the statistics tests:

```bash
pytest tests/test_stats.py -v
```

## Troubleshooting

### Stats not updating

1. Check that the background job is running (look for log messages)
2. Verify cache hasn't expired
3. Check database connectivity

### Missing permissions

1. Ensure user is in a group with stats permissions
2. Verify permission codes are correctly set
3. Check the browser console for 401/403 errors

### Charts not rendering

1. Verify ApexCharts is loaded
2. Check browser console for JavaScript errors
3. Ensure data is being returned from API
