# TX.WTF Analytics & Permission-Family Roadmap

> **Document Version:** 1.1
> **Created:** August 28, 2026
> **Last updated:** August 28, 2026
> **Status:** Proposed
> **Estimated Effort:** 24–36 engineering days (Phases 1–3)
> **Owners:** Platform / API team

## Executive Summary

TX.WTF already collects and exposes a surprising amount of analytics, but the
surface has grown organically across three unrelated modules and two different
permission styles. This document proposes consolidating that surface into a
coherent **analytics permission family**, a **unified per-user analytics
dashboard**, and a **site-wide admin analytics dashboard**.

There are two analytics systems today, and they do not know about each other:

1. **Financial / traffic / session stats** — the `/stats/*` router
   ([`txwtf/api/__init__.py:5803`](../../txwtf/api/__init__.py), computed in
   [`txwtf/core/stats.py`](../../txwtf/core/stats.py)). Admin-gated, strongly
   typed, backed by `RequestLog`, `SystemLog`, `AuthorizedSession`,
   `ExchangeLog`, `LedgerEntry`, `BankAccount`, cached in `CachedStatistic` by a
   background job that runs every 60s.
2. **Content / engagement / revenue stats** — the `/social/.../analytics`
   endpoints ([`txwtf/api/social.py:2362`](../../txwtf/api/social.py), computed
   in [`txwtf/core/social.py:3198`](../../txwtf/core/social.py)) plus
   `/admin/monetization/analytics`. Self-service, untyped (`Dict[str, Any]`),
   backed by `PostView`, `Reaction`, and per-post/user counters.

The core problems are (a) the `Stats*` permissions are **flat/global-only** and
do not follow the project's established three-tier hierarchy (see
[`docs/PERMISSIONS.md`](../PERMISSIONS.md)); (b) a regular user can see their own
*content* analytics but **cannot see their own login/session/trade stats**; (c)
the two systems use **different enforcement mechanisms and response
conventions**; and (d) there is **no unified per-user view** and **no single
site-admin overview** — the data exists but is scattered across 4+ endpoints.

---

## 1. Current State (verified against `master` @ 665 commits)

### 1.1 Endpoint inventory

| Endpoint | Scope | Permission | Enforcement | Response |
|---|---|---|---|---|
| `GET /stats/exchange` | site | `StatsExchangeView` | `get_session(required_perms=...)` | `ExchangeStatsResponse` |
| `GET /stats/transfer` | site | `StatsTransferView` | `get_session(required_perms=...)` | `TransferStatsResponse` |
| `GET /stats/api` | site | `StatsApiView` | `get_session(required_perms=...)` | `ApiStatsResponse` |
| `GET /stats/user` | site | `StatsUserView` | `get_session(required_perms=...)` | `UserStatsResponse` |
| `GET /stats/user/{id}` | per-user | `StatsUserView` | `get_session(required_perms=...)` | `UserDetailStatsResponse` |
| `GET /stats/job/status` | admin | `StatsJobView` | `get_session(required_perms=...)` | `StatsJobStatusResponse` |
| `PUT /stats/job/config` | admin | `StatsJobManage` | `get_session(required_perms=...)` | `StatsJobStatusResponse` |
| `POST /stats/job/run` | admin | `StatsJobManage` | `get_session(required_perms=...)` | `StatsJobStatusResponse` |
| `GET /social/posts/{id}/analytics` | per-post | `SocialAnalyticsReadAsUser` | in-handler author/admin check | `Dict[str, Any]` |
| `GET /social/user/{id}/analytics` | per-user | `SocialAnalyticsReadAsUser` | in-handler self/admin check | `Dict[str, Any]` |
| `GET /social/user/{id}/analytics/revenue` | per-user | `SocialAnalyticsReadAsUser` | in-handler self/admin check | `Dict[str, Any]` |
| `GET /social/monetization/me/score` | self | `SocialMonetizationReadAsUser` | in-handler self check | `Dict[str, Any]` |
| `GET /admin/monetization/analytics` | site | `MonetizationAdmin` | `get_session(required_perms=...)` | `Dict[str, Any]` |

### 1.2 What each per-user surface actually measures

- **`/stats/user/{id}`** → `login_count`, `last_login`, `session_count`,
  `trade_count`, `transfer_count`. Financial & session activity. **Admin-only.**
- **`/social/user/{id}/analytics`** → aggregate engagement/revenue across the
  author's posts (views, unique/anon viewers, reactions, replies, reposts, tips,
  unlocks, revenue, time series, top referrers). **Self-or-admin.**

These are complementary halves of "how is this user doing" that never appear
together.

### 1.3 Permission-model gap

`docs/PERMISSIONS.md` defines a **three-tier** convention:

```
Global (no suffix)  →  *AsGroup (group-admin scope)  →  *AsUser / *Self (own resource)
```

- `Social*` analytics permissions **follow** it (`SocialAnalyticsReadAsUser`,
  `SocialMonetizationReadAsUser` — both in the default user role).
- `Stats*` permissions **do not** — they are flat, single-tier, admin-only
  (`StatsUserView` grants "view *any* user's detail" with no `*AsUser`
  self-scoped counterpart). This is the root inconsistency this roadmap fixes.

---

## Phase 0 — Repository hygiene

**Goal:** secrets and local data never reach a commit.

1. ⏳ **Prevent committed secrets:**
   - Add a `gitleaks` pre-commit hook and a CI secret-scan gate (blocking).
   - Audit `.gitignore` (already covers `.env*`, `*.db`, `backups/` — confirm).
   - Add a `CONTRIBUTING.md` note: never `git add -A`; DB/backup files are local.

**Effort:** ~1 day (hook + CI gate).

---

## Phase 1 — Unify the permission families

**Goal:** one consistent analytics permission model that follows the existing
three-tier hierarchy, so self-service and admin scopes are explicit and
uniformly enforced.

### 1.1 Introduce self-scoped stats permissions

Bring `Stats*` into the three-tier convention. For each site-level stat, add an
`*AsUser` (own) tier where it makes sense:

| Today (flat) | Proposed family |
|---|---|
| `StatsUserView` | `StatsUserView` (global/any) + **`StatsSelfView`** (`*AsUser`, own financial/session) |
| `StatsExchangeView` | keep global; add `StatsExchangeSelfView` for own trades |
| `StatsTransferView` | keep global; add `StatsTransferSelfView` for own transfers |
| `StatsApiView` | admin/global only (no self tier — it is infra telemetry) |
| `StatsJobView` / `StatsJobManage` | unchanged (admin) |

Grant `StatsSelfView` (+ the two self variants) to the **default user role**
alongside the existing `Social*AsUser` perms in
[`txwtf/core/codes.py`](../../txwtf/core/codes.py).

### 1.2 Group analytics permissions into a named family

Define an **Analytics** grouping and two role bundles for clarity:

- `analytics_viewer` — self-service (`StatsSelfView`, `SocialAnalyticsReadAsUser`,
  `SocialMonetizationReadAsUser`).
- `analytics_admin` — site-wide (`Stats*View`, `MonetizationAdmin`,
  `StatsJobManage`).

### 1.3 Unify enforcement

Today stats enforce via `get_session(required_perms=[...])` while social does an
ad-hoc `requesting_user_id == target` check inside each handler. Extract a shared
FastAPI dependency, e.g. `require_self_or_perm(target_user_id, self_perm,
any_perm)`, and use it on **every** per-user analytics route. This removes the
duplicated self/admin logic in [`txwtf/api/social.py`](../../txwtf/api/social.py)
and makes the rule auditable in one place.

### 1.4 Naming, aliases, migration

- Standardize on the `*View` verb for read stats (or migrate stats to `*Read` to
  match social — pick one; recommend `*View` since more call sites use it).
- Keep **backward-compatible aliases** for one release so existing group grants
  don't break.
- Data migration: grant the new self-scoped perms to all existing users.
- Update [`docs/PERMISSIONS.md`](../PERMISSIONS.md) and
  [`docs/STATISTICS.md`](../STATISTICS.md).

**Files:** `txwtf/core/codes.py`, `txwtf/api/__init__.py` (stats router),
`txwtf/api/social.py`, a new `txwtf/api/deps.py` (or existing deps module), a
new Alembic migration, `tests/test_security_authz.py`.

**Acceptance:** a non-admin user can read their own financial/session stats;
no handler contains an inline self/admin comparison; `docs/PERMISSIONS.md`
tables regenerate cleanly.

**Effort:** ~6–8 days. **Risk:** permission migration touching live grants —
mitigate with aliases + a dry-run migration report.

---

## Phase 2 — Unified per-user analytics dashboard

**Goal:** one endpoint and one screen that answer "how is this user/account
doing" across both financial and content dimensions.

### 2.1 Aggregation layer

New module `txwtf/core/analytics.py` that composes existing core functions —
`stats.get_user_detail_stats(...)` + `social.get_author_analytics(...)` +
`social.get_author_revenue_summary(...)` — into a single normalized object.
Reuse the `CachedStatistic` caching pattern.

### 2.2 Endpoint

```
GET /user/{id}/analytics/overview?hours=720&bucket=day
```

- **Permission:** `require_self_or_perm(id, StatsSelfView, StatsUserView)` — the
  financial slice degrades gracefully (omitted) if the caller only holds the
  content-analytics perm.
- **Response:** a **typed** `UserAnalyticsOverviewResponse` (SQLModel) — no more
  `Dict[str, Any]`. Sections: `identity`, `activity` (logins/sessions),
  `finance` (trades/transfers), `content` (engagement), `revenue`, and aligned
  `*_over_time[]` series.

### 2.3 Reconcile the time model

`/stats/*` defaults to `hours=24` and caps hourly buckets at 24; `/social`
defaults to `hours=720` with `day`/`hour` buckets. The unified endpoint adopts
the social convention (`hours`, `bucket`) and back-fills stats buckets to match.

### 2.4 Frontend

Extend the existing profile **Analytics** tab (`loadProfileAnalytics`,
regression-tested in
[`frontend/playwright/profile-analytics-tab.spec.js`](../../frontend/playwright/profile-analytics-tab.spec.js))
to render the combined overview with a small chart set.

**Files:** `txwtf/core/analytics.py` (new), `txwtf/api/__init__.py` or a new
`txwtf/api/analytics.py` router, `txwtf/api/model.py` (response models),
`txwtf/client/txwtf_client.py` (SDK method), frontend profile screen, tests.

**Acceptance:** a user hits one endpoint and gets both halves; an admin can view
any user; response is fully typed and OpenAPI-documented.

**Effort:** ~6–9 days. **Risk:** N+1 queries when composing — mitigate with the
existing background-job cache + a single combined query pass.

---

## Phase 3 — Site admin analytics dashboard

**Goal:** a single admin overview that unifies the fragmented site stats and
adds the growth metrics that are currently missing.

### 3.1 Endpoint

```
GET /admin/analytics/overview?hours=168
```

- **Permission:** `analytics_admin` bundle (`Stats*View` + `MonetizationAdmin`).
- **Composes:** `/stats/exchange` + `/stats/transfer` + `/stats/api` +
  `/stats/user` + `/admin/monetization/analytics` + new content totals, into one
  typed `SiteAnalyticsOverviewResponse`.

### 3.2 New metrics (currently absent)

- **Engagement:** DAU / WAU / MAU, stickiness (DAU/MAU).
- **Retention / cohorts:** N-day retention curves keyed off `SystemLog` login
  events and `User.created`.
- **Growth funnel:** registrations → verified → first-post → first-trade.
- **Top content / creators:** leaderboards from `PostView` / revenue counters.
- **Federation health:** inbound/outbound volume (see `core/fed_*`), if in scope.

Traffic figures (live connections, requests and bytes by endpoint group, refusals,
countries, downsampled history) are planned separately in
[TRAFFIC_ANALYTICS.md](TRAFFIC_ANALYTICS.md); this overview links to that view
rather than recomputing it.

### 3.3 Precompute via the existing job

Extend `compute_all_stats()` in [`txwtf/core/stats.py`](../../txwtf/core/stats.py)
and the 60s background stats job to materialize the new aggregates into
`CachedStatistic`, so the admin dashboard reads cache, not live scans. Add the
new categories to [`docs/DATA_RETENTION.md`](../DATA_RETENTION.md) purge config.

### 3.4 Frontend

New admin dashboard view (chart grid: traffic, users, revenue, retention),
gated on `analytics_admin`.

**Files:** `txwtf/core/stats.py`, `txwtf/core/analytics.py`,
`txwtf/api/analytics.py` (new router), `txwtf/api/model.py`, frontend admin
view, `docs/STATISTICS.md`, tests.

**Acceptance:** one admin screen replaces manual stitching of 5 endpoints;
new metrics are cached and retention-managed.

**Effort:** ~8–12 days. **Risk:** cohort/retention queries are heavy — keep them
job-computed and time-bounded.

---

## Phase 4 — Stretch / follow-ups

- **Exports & scheduled reports** — reuse `ExportDataRequest` and the retention
  export path for CSV/JSON analytics exports.
- **Real-time tiles** — stream selected counters over the existing `/ws` router.
- **Per-endpoint SLA view** — surface `avg_response_time_ms` percentiles.
- **Data-viz consistency** — one chart component/theme across both dashboards.

---

## Dependencies & Sequencing

```
Phase 0 (hygiene)
Phase 1 (permissions) ──▶ Phase 2 (per-user)  ──▶ Phase 4
                     └──▶ Phase 3 (site admin) ──▶ Phase 4
```

Phase 1 gates 2 and 3 because both new dashboards depend on the unified
self/admin permission model and the shared enforcement dependency.

## Success Criteria

- A regular user can view a complete, typed overview of their own account.
- An admin has one site-analytics screen instead of five endpoints.
- Every analytics route is authorized through one shared, tested dependency.
- No `Dict[str, Any]` analytics responses remain; all are OpenAPI-typed.
- A CI secret-scan gate blocks any commit that carries a secret.
