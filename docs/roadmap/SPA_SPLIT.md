# The web front end as its own project: `txwtf-spa`

> **Created:** December 6, 2026
> **Status:** Approved (Joe, 2026-12-06).
> - Phase 1: done (#40).
> - Phase 2: done in cy-pca/txwtf-spa (#1, #2). The packages are published on its first `v*` tag.
> - Phase 3: done (#53).
> - Phase 4: done (cy-pca/ops#20, cy-pca/txwtf-fleet#9, cy-pca/provisioning#133, cy-pca/nicotina#80, cy-pca/sublevels#185).
> - Phase 5: this cut-over. `txwtf/static/`, `frontend/` and the Node tooling are gone; web app changes go to cy-pca/txwtf-spa.
> **Decided:**
> - The package is `txwtf-spa`, in its own repository, `cy-pca/txwtf-spa`.
> - It deploys either on its own, pointed at a separate backend, or with the backend as today.
> - Packaging is option (a): two recipes and no cvcpkg change. `txwtf-spa` is the web files only,
>   and a `txwtf-full` bundle depends on `txwtf-cp312` and `txwtf-spa`. The bundle recipe lives in
>   the `txwtf-spa` repository. Optional dependencies in cvcpkg are left for later.
> - When the split lands, every TX.WTF site in the fleet is redeployed with it.

## Why

- **Separate projects.** The SPA and the backend change at different rates and for different
  reasons. nicotina already lives on its own as a client of the TX.WTF API, and this does the
  same for the web SPA.
- **Backend PRs stop running front-end CI.** Today every PR runs jest (inside the required Lint
  job) and Playwright (about 5 minutes, not required), with no path filters. After the split,
  backend PRs run neither, and SPA PRs don't run the backend's unit and integration suites.

  The long poles stay where they are. Backend unit tests take 100–170 minutes and integration tests
  30–126, so the split saves minutes per backend PR, not hours. The bigger gains are the clean
  split and the SPA-only deploy.
- **The SPA can run without the backend beside it.** It can be served from any static host and
  pointed at a TX.WTF elsewhere.

## What moves, and what stays

At cy-pca/txwtf `887c193`:

**These move to `cy-pca/txwtf-spa`, history included:**
- `txwtf/static/`: 27 files, about 54k lines. It is hand-written JS with no build step:
  - `index.html`, 10.7k lines;
  - `js/app.js`, 27.2k lines;
  - `js/api.js`, `js/mailbox.js`, the e2ee scripts, `js/federation-admin.js` and the rest;
  - `css/app.css`, `img/` and `textures/`.
- `frontend/` (the jest and Playwright tests), `package.json`, `package-lock.json`,
  `jest.config.js` and `playwright.config.js`.

**These stay in the backend.** They are pages the backend renders, and federation and third
parties depend on them:
- The OIDC sign-in, consent, two-factor and device pages, and every `/oauth/*`, `/authorize/*`
  and `/federation/auth/*` route (`api/oidc.py`, `api/fed_auth.py`).
- The `/social/p/{id}` permalink, the `/p/{id}/embed` widget and `/social/oembed`
  (`api/social.py`).
- The `/l/{code}` link pages, `/favicon.ico`, `/apple-touch-icon*.png` and uploads.

**Assets those backend pages load stay at their URLs, served by the backend.** They move from
`txwtf/static/` to a small `txwtf/assets/` that the backend mounts at the same paths:
- `/static/js/backgrounds/earth.js` and `/static/textures/*` (the permalink background);
- `/static/js/embed.js`, which third-party sites embed and so is a public, stable URL;
- `/static/img/*`, the defaults in `core/defaults.py`: site logo, small logo, avatar, card and
  header images, plus the favicon fallbacks.

The SPA keeps its own copies under the same paths. When both are installed, the backend's copy of
these few files wins, so their URLs never break.

## The contracts between the two

1. **The API.** REST and the WebSocket, as described by `/openapi.json`. Both deploy modes go
   through `api.js`'s `TxwtfAPI(baseUrl)`.
2. **The `/app/...` routes.** The backend emits these URLs:
   - search results (`core/search.py`);
   - federation actor profile links (`core/federation.py`);
   - the crawler redirect and permalinks (`api/__init__.py`, `api/social.py`).

   They are written down in `docs/FRONTEND.md` as a list: `/app/post/{id}`, `/app/profile/{id}`,
   `/app/hashtag/{tag}`, `/app/markets/...`, `/app/group/{id}`, `/app/media/...` and
   `/app/messages/...`. The SPA must keep routing them. The SPA's tests check each one.
3. **Branding injection.** In the together mode, `_rendered_index()` writes the site title and logos
   into `index.html` before first paint, by element ID: `<title>`, `#navbar-site-title`,
   `#login-site-title`, `#navbar-logo` and `#login-logo`. The SPA keeps those IDs. A test on each
   side pins them.
4. **The SPA's runtime config:** `config.json`, beside `index.html`. It has `api_base`, `ws_base` and
   `public_base`, and each is optional.
   - **Together:** the file is absent or empty, and the SPA uses its own origin as today.
   - **SPA only:** `api_base` names the backend. `public_base` is the origin used for share,
     embed, `/l/` and `/social/p/` links, which today come from `window.location.origin`.

## The two ways to deploy

- **Together (today's shape).**
  - The backend serves the SPA at `/app` and `/static` from `TXWTF_WEB_DIR`, which defaults to
    `txwtf-spa`'s installed `share/txwtf-spa/web`. With no SPA installed, `/app` answers 404 with a
    short note, and the API and backend pages work as usual.
  - Same origin, with no CORS and the token in localStorage, as today.
  - Installed as `txwtf-full`.
- **SPA only, with a separate backend.**
  - Any static server serves `share/txwtf-spa/web`, with an `/app/*` → `index.html` fallback.
    `config.json` points at the backend.
  - The backend lists the SPA's origin in `TXWTF_CORS_ORIGINS`.
  - Branding comes from `/site/*` after load, so there is a brief flash of the default.
  - Installed as `txwtf-spa` alone.

## Packaging (option a)

- **`txwtf-spa`** (in `cy-pca/txwtf-spa`):
  - a platform-independent recipe (`kind: data`) that installs `share/txwtf-spa/web/` and nothing
    else, with no runtime dependencies;
  - versioned on its own;
  - its `test.sh` checks `index.html`, `js/api.js` and the `/app` routing contract.
- **`txwtf-full`** (also in `cy-pca/txwtf-spa`): a bundle recipe with no files of its own.
  - `depends.runtime` lists `txwtf-cp312` and `txwtf-spa`, each pinned to a compatible range.
  - Its `test.sh` runs `create_app()` from the installed prefix and checks that `/app` serves the
    SPA with branding injected and that `/static/js/embed.js` comes from the backend.
  - A release of either package republishes it.
- **`txwtf-cp312`** (in cy-pca/txwtf) stops shipping `static/`. It ships `txwtf/assets/` instead.
  - The `pyproject.toml` include changes to match.
  - `recipe.yaml` drops the `static/index.html` glob.
  - `test.sh:42` checks the assets instead.
  - `deploy/systemd/deploy.sh` installs `txwtf-full` (see Ops).
- **Later:** optional dependencies in cvcpkg, so `txwtf-spa` could pull in `txwtf-cp312` on
  request. That is a cvcpkg schema and resolver change, and it would replace `txwtf-full`.

## Ops and deploy changes

**cy-pca/ops:**
- `.github/workflows/deploy-release.yml`:
  - its `version` input names a **`txwtf-full`** version, not a `txwtf-cp312` one;
  - an optional `spa_version` input can redeploy only the SPA (the together mode reads it from
    the prefix, so no backend restart is needed);
  - the job summary records both versions.
- `scripts/txwtf-release.sh`, the forced command on the LXD hosts: it accepts the `txwtf-full`
  version and passes it on. Its argument checks change; it stays a single-purpose key.
- `scripts/auto-deploy.sh` and `deploy.yml`, for sites still on the Docker deploy: the image build
  takes the SPA from a pinned `txwtf-spa` release (see below). That lasts until those sites move to
  the systemd layout.
- `cyberpcangel/txwtf-deploy-cyberpcangel` and anything else that calls a txwtf deploy get the same
  change.
- A new **SPA-only path**, for a site that runs only the SPA. It installs `txwtf-spa` into a
  docroot and writes `config.json`, the same way `nicotina-deploy.sh` places static files.

**cy-pca/txwtf:**
- `deploy/systemd/deploy.sh`:
  - it installs `cy-pca/txwtf-full==<version>`, which brings in both packages, and sets
    `TXWTF_WEB_DIR` in the unit's environment to the prefix's `share/txwtf-spa/web`;
  - its rollback covers both, since one prefix holds both.
- `Dockerfile.production`: a build argument `TXWTF_SPA_VERSION` installs `txwtf-spa` into the image
  (`cvcpkg install` or the release tarball) and sets `TXWTF_WEB_DIR`.

**cy-pca/txwtf-fleet:**
- `scripts/deploy-txwtf.sh` builds or loads an image that has both.
- `fleet.yaml` `defaults.release` names the pair, for example `{backend: <ver>, spa: <ver>}`, and
  each site can override it.
- Apache stays as it is: `/` is proxied to the backend, which serves `/app`.

**cy-pca/provisioning:**
- `docs/TXWTF-FLEET.md` describes both packages, the two deploy modes and the redeploy.

**cy-pca/sublevels:** its embedded TX.WTF serves `/app` from the installed `txwtf-spa`.
- The `sublevels` recipe depends on `txwtf-full`.
- `txwtf_service.py` sets `TXWTF_WEB_DIR` when it isn't set already.
- CI installs both packages.

**cy-pca/nicotina:** `tests/e2ee.sh` reads the e2ee scripts from `txwtf-spa`, not from
`~/src/txwtf/txwtf/static/js`.

## Tests that cross the line today

- **jest's `frontend/__tests__/scrip-topup-wiring.test.js` reads `txwtf/core/events.py`.** It gets
  a JSON fixture of the event names, exported by a backend test, so the two sides check the same
  list.
- **Several backend tests fetch SPA pages:**
  - `tests/test_frontend_branding_inject.py`;
  - `tests/test_frontend_no_cache_middleware.py`;
  - `tests/test_api.py:87-110`;
  - `tests/test_social.py:3232-3290`.

  They run against a minimal stub web directory (an `index.html` with the five IDs, one JS and one
  CSS file) kept in `tests/fixtures/web/`.
- **Playwright is nearly self-contained.** Specs stub `window.txwtfApi` or use `page.route`. In
  `cy-pca/txwtf-spa` it runs against a static server with the `/app` fallback and a small stub
  backend, modelled on nicotina's `tests/stub_txwtf.py`. The stub covers the few calls the specs
  make for real: `GET /stats/public`, `/social/site-info` and the injected title.

  A nightly job there also runs the specs against a pinned `txwtf-cp312` release, to catch
  contract drift.

## Phases

1. **In cy-pca/txwtf, with nothing moved yet. Every deploy keeps working.**
   - `TXWTF_WEB_DIR`, defaulting to the package's `static/` for now.
   - `config.json` support in `api.js`, the WebSocket and the link builders.
   - The `public_base` link fix.
   - `txwtf/assets/`, served at the same URLs, for the backend pages' assets.
   - `/app` answering 404 when there's no SPA.
   - The `/app` route contract and the branding IDs written down and tested.
   - The stub web directory for backend tests.
   - The events fixture for the jest test.
2. **`cy-pca/txwtf-spa`, the new repository.**
   - It is carved out of txwtf with its history (`git filter-repo --path txwtf/static --path
     frontend ...`).
   - Its CI runs jest and Playwright against a static server and the stub backend, plus the
     nightly run against a pinned release.
   - The `txwtf-spa` and `txwtf-full` recipes, and publishing to cvcpkg.org on tags.
3. **Packaging.**
   - `txwtf-cp312` without `static/`. The wheel excludes it; a source checkout keeps it until the
     cut-over. `TXWTF_WEB_DIR` defaults to txwtf-spa in the backend's own prefix
     (`<sys.prefix>/share/txwtf-spa/web`), else the source tree's `static/`.
   - `deploy.sh` installs `txwtf-full`, and the unit sets `TXWTF_WEB_DIR`.
     - `TXWTF_DEPLOY_COMPONENT=cy-pca/txwtf-cp312` deploys the backend alone.
     - The first move of a host to `txwtf-full` runs the new release's `deploy.sh` once,
       because the live one installs `txwtf-cp312`.
       See deploy/systemd/README.md, "Moving to txwtf-full", and phase 4's `txwtf-release.sh`.
   - The `Dockerfile.production` build argument, `TXWTF_SPA_VERSION`. `deploy/txwtf-spa.version` pins
     the txwtf-spa release for deploys that build the image from a checkout.
   - `deploy.sh` logs `versions: txwtf-full=… txwtf-cp312=… txwtf-spa=…` for the caller's record.
   - sublevels depends on `txwtf-full`.
   - nicotina's `e2ee.sh` reads from `txwtf-spa`.
4. **Ops:** cy-pca/ops, txwtf-fleet and provisioning, as listed in Ops above.
5. **Cut-over in cy-pca/txwtf.** Remove `txwtf/static/`, `frontend/` and the Node tooling, and drop
   jest and Playwright from CI.
6. **Redeploy every TX.WTF site with `txwtf-full`.** Each site's step is a production deploy and
   needs Joe's OK. The list is every `status: deployed` site in txwtf-fleet `fleet.yaml`:
   - **Ring 0:** tx.wtf, social.sublevels.net, social.thegermfactoryrockclub.com and
     texasdogecoin.com.
   - **Ring 1:** ncviz.com, asilaydating.com and sno-bunny.com.
   - **Ring 2:** social.cyberpcangel.com and cvcpkg.com.
   - **Ring 3:** riveras.net, rivera.rocks, rivera.zone and rivera.world.
   - **Ring 4:** dev.tx.wtf and dev2.tx.wtf.
   - **Outside the fleet:** thistledown.sublevels.net, the embedded TX.WTF in sublevels, through a
     sublevels release.
   - **The order:**
     1. dev.tx.wtf and dev2.tx.wtf first, as the rehearsal;
     2. then one ring at a time, with tx.wtf last;
     3. after each site: `/health`, `/app` loads with the site's branding, sign-in, a post, the
        OIDC pages and `/static/js/embed.js`.
7. **SPA-only mode, documented and tried once.** A static `txwtf-spa` on a test origin, pointed at
   dev.tx.wtf.

## Risks

- **Silent breaks of the `/app` contract.** These are caught by the route list in `FRONTEND.md`,
  tested on both sides, and by the nightly run against a pinned backend.
- **Branding flash in the SPA-only mode.** It is accepted there. The together mode keeps the
  server-side injection.
- **Version skew between the SPA and the backend.** `txwtf-full` pins a compatible range of each.
  The SPA feature-detects newer routes from `/openapi.json` where it matters, as nicotina does.
- **Security posture.** The shell still has no CSP: it uses inline `onclick=` throughout
  `index.html`, CDN scripts and a localStorage token. The split doesn't change this. A CSP is
  follow-up work in `cy-pca/txwtf-spa` once the inline handlers are gone.
