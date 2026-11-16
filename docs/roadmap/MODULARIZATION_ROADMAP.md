# Plan: TX.WTF Modularization Roadmap

Split the monolithic `txwtf` package into a layered set of independently versioned, independently testable Python distributions in a monorepo, with a thin orchestration project composing them for production. Goal: shrink the inner-loop test/build surface to one domain at a time without sacrificing end-to-end integration coverage.

## TL;DR

Today: one Poetry package (`txwtf`), flat `txwtf/core` (~35 modules) + a 4,000+ line `txwtf/api/__init__.py`, one `txwtf/core/model.py` holding every SQLModel table, one flat `tests/` folder, one Alembic head, one CI run. The "god module" `txwtf/core/__init__.py` and god-schema `model.py` are the tightest coupling points — every change forces the whole 60+ test-file suite to run.

Target: a uv/Poetry **workspace monorepo** with ~10 sibling packages:

- `txwtf-core` — foundation: db, events, codes, errors, defaults, retention, storage, geo, links, jobs/job_manager, auth+users+groups+settings, registry, notification base. No business domains.
- `txwtf-bank` — banking + scrip + loans + invites (anchor vertical; many others depend on it).
- `txwtf-markets` — order-book exchange + crypto wallets (BTC/LTC/DOGE RPC).
- `txwtf-mail` — email, mailbox, mailinabox, matterbridge, mail_crypto/pricing/notify/retention, mailbox_marketplace, notification_email.
- `txwtf-billing` — billing + square + square_catalog + admin_billing + webhook.
- `txwtf-social` — social posts, streams, notification, websocket fan-out.
- `txwtf-cfos` — CFOS scheduler + DSL/script runtime.
- `txwtf-stats` — statistics aggregators / background jobs.
- `txwtf-sim` — simulation/test harness (dev-only).
- `txwtf-app` (**orchestrator**) — FastAPI composition, Alembic head merge, frontend SPA, Docker, deploy. Pins exact sibling versions. This is what ships.

Each package owns its own slice of today's `model.py`, its own Alembic migration branch (merged at the orchestrator via Alembic multiple-heads), its own tests, its own `pyproject.toml`, and a stable public API surface. Cross-package communication goes through three explicit channels only: typed Python imports of declared public APIs, the existing `core.events` bus, and `txwtf-core`'s registry/notification primitives.

## Steps

### Phase 0 — Repository preparation (foundation, no behavior changes)

1. Convert the repo to a **monorepo workspace**: top-level `packages/` directory; introduce a workspace tool (uv workspaces or Poetry path dependencies). Root `pyproject.toml` becomes a meta-project that declares the workspace members. Lockfile stays at root.
2. Add a `tools/` directory holding the shared CI scripts, lint configs (`ruff`, `black`), and a single `pytest` plugin package `txwtf-testing` that exposes the current shared fixtures (Redis docker, DB reset, app builder, `gen_user`, etc.) so each package can depend on it without copying `conftest.py`.
3. Stand up **affected-package CI**: a script that diffs paths against the merge base, maps changed paths → owning packages, and runs only those packages' test matrices in parallel. The orchestrator package runs the full integration suite. Keep today's monolithic CI job as a nightly safety net until Phase 5 lands.
4. Introduce **package boundary linting** via `import-linter` with a contracts file forbidding `txwtf-bank` → `txwtf-mail` etc., to prevent regression as we carve. Layer contract: `core` ← {bank, markets, mail, billing, social, cfos, stats} ← `app`. Siblings may not import siblings.
5. *(Decision needed — see Further Considerations.)* Choose the namespace strategy: PEP 420 implicit namespace `txwtf.bank`, `txwtf.mail`, etc. (recommended) **vs.** flat top-level `txwtf_bank`. Affects every import path.

### Phase 1 — Carve `txwtf-core` (the foundation, hardest piece)

This is the most disruptive phase because `core/__init__.py` is a god module and `core/model.py` is a god schema. Done first because everything else depends on a stable core API.

1. **Freeze the public surface.** Audit every `from txwtf.core import …` across the codebase, classify each symbol as: `core` (truly foundational), `auth/users/groups/settings` (belongs in core), or *domain-leaking* (belongs in a vertical module — e.g., banking helpers that ended up in `__init__.py`). Move domain-leaking symbols to deprecation shims that re-export from their future home so we can migrate call sites incrementally.
2. **Split `core/__init__.py`** into themed submodules: `core.auth`, `core.users`, `core.groups`, `core.settings`, `core.sessions`, `core.passwords`, `core.background`, `core.profile`. Leave `__init__.py` as a thin re-export façade marked stable.
3. **Split `core/model.py`** by domain. Tables clearly owned by a vertical (e.g., `MailboxListing`, `BillingOrder`, `Loan*`, `Mkt*`) are moved into that vertical's `models.py` *in place* (still under `txwtf/core/` for now, behind compatibility re-exports). Pure foundation tables (`User`, `Group`, `GroupAssociation`, `AuthorizedSession`, `GlobalSettings`, `SystemLog`, `ObjectMetadata`, `SystemObject`, `UserStatus`, `UserPreference`, `UserFile`, `Notification`) stay in `txwtf-core`.
4. **Adopt Alembic branch labels** (`core@head`, `bank@head`, etc.). The orchestrator does `alembic upgrade heads`. Each package owns its migration tree and tests it against an empty DB.
5. Extract `txwtf-core` into `packages/txwtf-core/` with its own `pyproject.toml`. Tests for core (auth/users/groups/settings/db/events/registry/storage/jobs/notification base) move into `packages/txwtf-core/tests/`. Run `import-linter` to confirm `txwtf-core` has no imports from `txwtf.api` or any vertical.

### Phase 2 — Carve leaf packages first (low coupling, fast wins)

Done in parallel after Phase 1 lands. These have the fewest reverse dependencies, so they validate the workflow without risk.

1. **`txwtf-stats`** — move `core/stats.py` + its background job + `tests/test_stats.py`. Depends only on `txwtf-core`.
2. **`txwtf-cfos`** — move `txwtf/cfos/` + `tests/test_cfos_*`. Depends on `txwtf-core`. Document the CFOS DSL public API.
3. **`txwtf-sim`** — move `txwtf/simulation/` + `tests/utils.py` + `tests/test_simulation.py`. Dev/test-only dependency.

### Phase 3 — Carve `txwtf-bank` (anchor vertical)

Banking is the foundation many domains touch (scrip, loans, billing reserves). Done before mail/billing/markets so they can depend on a stable banking API.

1. Move `core/bank.py`, `core/scrip.py`, `core/loan.py`, `core/invites.py` into `packages/txwtf-bank/src/txwtf/bank/`. Tables: `BankAccount`, `Currency`, `LedgerEntry`, `Loan*`, `InviteCode*`, scrip ledger tables.
2. Move the bank/scrip/loan/invite routers out of `api/__init__.py` into `txwtf-bank/api.py` exporting `get_router()` functions the orchestrator mounts.
3. Migrate corresponding tests (`test_bank.py`, `test_billing.py` portions, `test_scrip.py`, `test_loan*.py`, `test_invite_codes.py`, `test_agent_balance.py`).
4. Define the **`txwtf-bank` public API**: `Bank`, `transfer()`, `LoanService`, scrip helpers, event names emitted on the bus.

### Phase 4 — Carve remaining verticals (parallel)

After Phase 3, these can be carved concurrently by different contributors. Each follows the same pattern: move core/* files, move api/* routers, move tests, move models, declare public API, add Alembic branch.

1. **`txwtf-markets`** — `core/mkt.py`, `core/wallet/`, `tests/test_mkt*.py`, `tests/test_wallet*.py`. Depends on `txwtf-core` + `txwtf-bank` (uses Bank for crediting deposits).
2. **`txwtf-mail`** — `core/email.py`, `core/mail_crypto.py`, `core/mail_pricing.py`, `core/mailbox*.py`, `core/mailinabox.py`, `core/matterbridge.py`, `core/notification_email.py`, `api/admin_mail.py`, `api/marketplace.py` (mailbox listings), all `test_mail*.py` / `test_mailbox*.py` / `test_email*.py`. Depends on `txwtf-core` + `txwtf-bank` (mail_pricing → scrip).
3. **`txwtf-billing`** — `core/billing.py`, `core/square.py`, `core/square_catalog.py`, `api/admin_billing.py`, `api/square_webhook.py`, `tests/test_billing*.py`, `tests/test_square_client.py`, `tests/test_attachment_billing_api.py`. Depends on `txwtf-core` + `txwtf-bank` (scrip reserves).
4. **`txwtf-social`** — `core/social.py`, `core/streams.py`, `core/notification.py` extensions, `api/social.py`, `api/streams.py`, `api/notification.py`, `api/websocket.py`, `tests/test_social.py`, `tests/test_stream*.py`, `tests/test_notification*.py`, `tests/test_websocket.py`, `tests/test_links.py`. Depends on `txwtf-core` only.

### Phase 5 — Carve `txwtf-app` (orchestrator) & retire monolith

1. Move `txwtf/api/__init__.py`'s composition logic (FastAPI app factory, lifespan, CORS, static mount, SPA catch-all) into `packages/txwtf-app/`. Routers are imported from each vertical and mounted by domain prefix.
2. Move Docker, deploy, frontend SPA, top-level migrations runner here. Pin exact sibling package versions.
3. Move full-stack integration tests (`test_api.py`, `test_api_client.py`, `test_client_ws.py`, Playwright suite) into `txwtf-app/tests/`.
4. Delete the legacy `txwtf/` top-level package once all compatibility shims are unused (tracked via `import-linter` deprecation contract).
5. Publish each package privately (internal index) with semver; the orchestrator's lockfile is the production source of truth.

### Phase 6 — Independent iteration enablement (the actual payoff)

1. Each package gets its own `tox`/`nox` matrix and pytest invocation: `cd packages/txwtf-mail && pytest`. Developers in mail land never run social/markets/cfos tests.
2. Each package exposes a `make smoke` running a 30-second subset.
3. CI fan-out: changed-packages → run only those + their reverse dependents (computed from `pyproject.toml` dep graph). Orchestrator runs the full E2E suite on a separate cadence (nightly or pre-release).
4. Cross-package **contract tests** live in the orchestrator: a small pytest suite that asserts each vertical's public API surface and event emissions match what siblings depend on (catches breaking changes that lint can't).

## Relevant files

- `pyproject.toml` — split into workspace root + per-package `packages/*/pyproject.toml`. Move `[tool.pytest.ini_options]`, `[tool.black]`, `[tool.ruff]` to root for shared config; per-package files inherit and override only dependencies/scripts.
- `txwtf/core/__init__.py` — the god module; the Phase 1 split target. Will become a thin re-export façade then be removed.
- `txwtf/core/model.py` — the god schema; sharded across packages in Phase 1 step 3. Each domain's `Mailbox*`, `Billing*`, `Loan*`, `Mkt*`, `Wallet*` tables move to that package's `models.py`.
- `txwtf/api/__init__.py` — 4000+ lines, many inline `APIRouter`s (lines 558, 1370, 1782, 1868, 2307, 2605, 3163, 3217, 3271, 4301, …). Each `def …_router(...) -> APIRouter:` block migrates into its vertical's `api.py`. The orchestrator's `build_app()` becomes a short composition root.
- `tests/conftest.py` — Docker Redis fixture, PG/SQLite reset, app builder, `gen_user` helpers. Becomes the `txwtf-testing` plugin package consumed by every package's `conftest.py`.
- `migrations/` — splits into per-package Alembic branches with branch labels; orchestrator runs `alembic upgrade heads`.
- `docker-compose.*.yml`, `Dockerfile.*`, `scripts/` — stay with the orchestrator (`txwtf-app`).
- `docs/ARCHITECTURE.md` — updated after Phase 1 and Phase 5 to reflect the new layering. New per-package READMEs document the public API of each vertical.
- `docs/roadmap/MODULARIZATION_ROADMAP.md` — this plan, the canonical reference.

## Verification

For each phase:

1. **Boundary lint passes.** `lint-imports` (from `import-linter`) exits 0 with the layering contract.
2. **Per-package test suite passes in isolation.** From inside the package directory, `pytest` succeeds with only that package and `txwtf-core` (+ `txwtf-testing`) installed.
3. **Wall-clock improvement.** Record baseline full-suite time today; after each carve, measure `pytest packages/<name>` time and confirm it is < 25% of the monolith time for that domain.
4. **Orchestrator integration suite green.** After every phase the `txwtf-app` E2E suite (existing `test_api.py`, Playwright, etc.) still passes in CI.
5. **Alembic round-trip.** `alembic upgrade heads` then `downgrade base` on a clean DB succeeds for every branch.
6. **Import graph audit.** `pydeps` or `snakefood` shows zero sibling→sibling edges and no `app→core` cycles.
7. **Deprecation budget.** Track number of compatibility shims in `txwtf/core/__init__.py` — must trend to zero by end of Phase 5.

## Decisions (recommended defaults)

- **Monorepo over polyrepo.** One git repo with workspace packages. Atomic cross-package changes, single PR review, no version-skew hell during the transition. Can split to polyrepo later if a package earns independent release velocity.
- **PEP 420 namespace package `txwtf.*`.** Each package installs into the `txwtf` namespace (`txwtf.core`, `txwtf.bank`, `txwtf.mail`, …). Preserves import ergonomics and most current call sites.
- **Single database, multiple Alembic branches.** Verticals share one Postgres/SQLite database (FK relationships across domains exist today and shouldn't be artificially broken). Per-branch migrations give each team migration autonomy. Cross-domain FKs are pinned in `txwtf-core` or in the orchestrator's merge migration.
- **Event bus for soft coupling.** Use the existing `core.events` bus for cross-domain notifications (e.g., billing → mail credit, social post → notification). Reduces direct import edges.
- **Orchestrator owns Docker, deploy, frontend.** Verticals are pure Python libraries with optional FastAPI routers; they do not ship containers themselves.
- **Excluded from scope:** rewriting domain logic, changing the DB engine, replacing FastAPI/SQLModel, splitting the frontend, moving to gRPC/microservices over the network. This is *modularization*, not *re-architecture*.

## Further Considerations

1. **Namespace style.** Option A: `txwtf.bank` PEP-420 namespace (recommended — minimal churn). Option B: `txwtf_bank` flat top level (cleaner package boundaries, painful import migration). Option C: keep `txwtf` as a meta-package that re-exports children (worst of both, not recommended).
2. **Single DB vs per-package schemas.** Option A: one DB, branched migrations (recommended — preserves cross-domain FKs and transactions). Option B: per-package Postgres schemas with cross-schema FKs (cleaner ownership, harder local dev). Option C: per-package databases (true service isolation, requires saga/event patterns for what is today a single transaction — large rewrite).
3. **Public/private repos.** Option A: stay in one private repo (recommended for now). Option B: extract `txwtf-core` to an open-source repo once stable. Option C: per-package public repos from day one (premature).
