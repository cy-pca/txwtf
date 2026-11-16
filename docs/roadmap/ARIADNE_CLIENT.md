# nicotina (Ariadne Client) and Ariadne Apps on TX.WTF

> **Status: proposal, not committed work.** This plan builds **nicotina**, a txwtf client written as
> [Ariadne](https://github.com/transfix/libcvc/blob/master/docs/ARIADNE.md)
> documents. The same `.ari` app runs as a **native desktop** client (arigl on
> Linux, Windows and macOS, packaged with cvcpkg) and as a **WASM** client in
> the browser, served by tx.wtf. Along the way it makes tx.wtf the home and
> identity provider for Ariadne apps in general.
>
> Most of the missing pieces are generic libcvc features, tracked upstream in
> transfix/libcvc. This doc only names them; libcvc owns the design.
>
> **Related:** [SCRIP_COMMERCE_AND_LLM_CHAT.md](SCRIP_COMMERCE_AND_LLM_CHAT.md)
> (top-up and LLM chat, both used by the client),
> [OIDC.md](../OIDC.md), [FEDERATED_AUTH.md](../FEDERATED_AUTH.md),
> libcvc `docs/roadmap/ARIADNE_CONFERENCE_ROADMAP.md`.

## Why

- **For libcvc:** a real, text-heavy, networked app built on libcvc. It
  exercises the parts of Ariadne that the visualization apps don't: HTTP, JSON,
  auth, lists and long text. It is also the second production user of the
  state_exec runtime, alongside the planned
  [retirement of `txwtf.cfos`](#relation-to-the-cfos-retirement).
- **One codebase, two targets:** a desktop app and an in-browser app from the
  same documents.
- **Identity for Ariadne apps:** it settles the open identity question in the
  conference roadmap ("OIDC via SSO vs revocable txwtf-style JWT"). Ariadne apps
  sign in with tx.wtf, and through federated auth, with the whole ring.

## What already exists

**txwtf side**

- **REST API:** documented in `openapi-txwtf.json`. Login is
  `POST /user/login` (plus `/login/2fa`) and returns an HS-signed session JWT
  that `JWTBearer` checks against `AuthorizedSession`. The Python client
  (`clients/python`) uses it.
- **Realtime:** `/ws/events` carries `events.user.<id>` and
  `notifications.user.<id>`. It is authenticated in the query string, with a
  single-use ticket from `POST /ws/ticket` (T6) or, for compatibility, the
  session JWT itself.
- **OIDC provider:**
  - Supports **public PKCE clients** (S256, `token_endpoint_auth_method=none`;
    `txwtf register-oidc-client --public`).
  - Allows RFC 8252 **loopback redirects** for native apps
    (`core/oidc_flow.py`).
  - Federated auth brokers logins across the ring.

**libcvc side (Ariadne)**

- **Documents:** `.ari` YAML holds the windows, widgets, binds and `on:`
  handlers as state_exec s-expressions over a `cvc::state` tree.
- **Hosts:**
  - `arigl`: SDL3, ImGui and VTK. Builds native and to wasm or wasm-mt.
  - `ari`: terminal.
  - `arisrv`: relay.
  - `AriRuntime`: a Python binding with `register_verb`.
- **Networking:**
  - The `cvc::net` HTTP client: libcurl natively, `emscripten_fetch` in wasm.
  - DSL verbs `http-get`, `http-request` and `fetch`, plus `-async` variants.
  - `state_transport_ws` for state replication.
- **Useful features:** `requires:` capability checks, the custom-widget
  registry, `input_text`, scrolling windows that fit their content, and the
  `?doc=` loader in the arigl wasm build.
- **Packaging:** cvcpkg recipes for `ari` and the libcvc stack. The wasm
  gallery is on GitHub Pages and in the `libcvc-examples-web` package.
- **Hosting precedent:** **cyprty** (the conference client) is arigl wasm
  served from an Apache docroot on catx-00, with a WebSocket reverse proxy to
  `arisrv`.

## Distribution model

*Owner direction, 2026-10-29.*

The client is **documents only**. It runs in **unmodified** `ari` and `arigl`
hosts installed from cvcpkg, and there is no txwtf-specific host binary.

- **The cvcpkg recipe** `nicotina` (in cy-pca/nicotina) depends on
  the `ari` and `arigl` packages. It installs:
  - the documents and components under `share/nicotina/`;
  - a launcher script `bin/nicotina` (plus `.cmd` on Windows). The script
    runs the client's main document in `arigl`, or in `ari run` in a terminal
    (`--terminal`, or picked automatically when there's no display). It also
    passes the host flags the client needs, such as the network allowlist for
    the chosen instance.
- **In the browser,** the same documents are served next to the generic arigl
  wasm shell (L8) at `/apps/nicotina/`.

What this means for the plan:

- Everything the client needs has to be a **generic host feature**, reached
  through command-line flags, a policy file shipped in `share/`, or the
  document itself (`requires:`, components and verbs). There is no
  compiled-in custom widget, verb or host patch. Custom UI is built from `.ari`
  components.
- **The terminal is first-class (owner, 2026-10-29), not a fallback.**
  - Every milestone has to work in `ari` with **both** terminal backends
    (FTXUI, tvision) as well as in `arigl` and the browser. It also has to work
    over SSH.
  - A feature is done only when it is covered by an `ari snapshot` test in CI.
  - The widgets in L5 must exist in all three backends.
  - Sign-in must work without a local browser: L7's pairing or device-code
    grant.
  - Where the terminal can't do something the same way, design an equivalent:
    images become half-block renders, and checkout prints a URL or QR code to
    open on another device.
- **Native sessions must survive restarts** without the document ever holding
  the token. The host's credential store (L2) therefore needs optional
  persistence: a 0600 file under the user's config directory, keyed by
  credential name and origin.

## Gaps

### libcvc (generic features, upstream PRs)

| # | Gap | What to build |
|---|-----|---------------|
| L1 | The net verbs and the `http(s)://` URI handler are opt-in, and **no shipping host turns them on** (only the unit tests call `register_net_intrinsics` and `register_http_uri_handler`) | A host flag or document `requires: [net]` that registers them, with an **origin allowlist** (default deny, matching the sandboxed read lane) |
| L2 | No credential handling: headers are verbatim lines, so a token would have to live in the state tree, and **the state tree is what `state_transport_ws` replicates** | **Host-owned credentials**: a request option such as `auth: "txwtf"` that the host turns into a Bearer header. The token never enters state |
| L3 | No JSON: `state-json` reads only the flat path-keyed format, and response bodies are raw bytes; `fetch` can't see `Content-Type` | Builtins `json-parse` (to state_exec dicts and lists) and `json-encode`, and expose the response headers |
| L4 | `-async` HTTP is native-only (it runs on the compute pool), and sync fetch in single-thread wasm needs ASYNCIFY | Async fetch on the single-thread scheduler (an `emscripten_fetch` callback resumes the parked `await`), so the client doesn't need wasm-mt and its COOP/COEP headers |
| L5 | Widgets: no multi-line text input, no scrolling or virtualized list, no wrapped or selectable rich text, no image-from-URL | `InputTextMultiline`, a list or virtualized `repeat`, wrapped text (later, simple markdown), and `Image` from an `https://` source through `uri_http_cache` |
| L6 | No general WebSocket for documents (only state replication); native `wss://` deferred | A `ws-connect` / `ws-send` verb whose incoming text frames arrive as `on_signal` |
| L7 | No sign-in flow | A host-side OAuth2 **auth code + PKCE** client. Natively: open the system browser and listen on a loopback port. In wasm: redirect to `/authorize` and back. The terminal `ari` host uses a pairing grant. The cvcpkg.org SSO design (libcvc-deps `docs/roadmap/txwtf-sso-and-cli-login.md`, loopback and pairing grants) is the precedent |
| L8 | Documents are baked into the wasm build (`--embed-file`, or a preloaded `?doc=`) | A **generic arigl wasm shell** that loads `?src=<same-origin .ari URL>`, so tx.wtf ships documents without rebuilding wasm |
| L9 | No `open-url` | Open the system browser natively, `window.open` in wasm. Needed for checkout and sign-in |
| L10 | Only `ari` has its own cvcpkg package; the native `arigl` binary isn't packaged (`libcvc-examples` ships `.ari` documents but no `bin/arigl`) | An `arigl` cvcpkg recipe like `ari`'s (linux, macos, windows), and the generic wasm shell (L8) as a package that txwtf can serve |

### txwtf side

| # | Gap | What to build |
|---|-----|---------------|
| T1 | The REST API accepts only its own session JWT; OIDC access tokens aren't API credentials. **Federated (shadow) users may have no local password**, so password login doesn't cover them | **Built, not deployed** ([OIDC.md](../OIDC.md#native-terminal-and-browser-apps-signing-in-to-the-api)): `POST /user/login/oidc` turns a `txwtf.api` access token from a first-party client into a LoginResponse-shaped, revocable `AuthorizedSession` named on the sessions screen; the Device Authorization Grant (RFC 8628) at `/oauth/device_authorization` and `/oauth/device` for terminals; loopback redirects on any port (RFC 8252); CORS on the token, device and exchange endpoints. Both flows take the "sign in with your home instance" path, so ring users work. **Still to do per instance:** register the `nicotina` client (`txwtf register-oidc-client --public --first-party --device-grant`, loopback and `https://<instance>/apps/nicotina/` redirects, scopes `openid profile offline_access txwtf.api`). Brokered users join the local `user` group by default ([FEDERATED_AUTH.md](../FEDERATED_AUTH.md#group-policy)), so their sessions can use the API with no further operator step |
| T2 | No place to host wasm apps | Serve `/apps/<app>/` from a cvcpkg-installed bundle (`share/<app>/web`) with correct wasm MIME types and a CSP. **Same origin as the API**, so there's no CORS and auth stays simple. If an app needs wasm-mt, scope COOP/COEP to its path only, because COEP would break the SPA's third-party embeds such as the Square SDK |
| T3 | No app launcher | An **Apps** screen in the SPA listing the instance's Ariadne apps (nicotina, cyprty conference, tf-editor gallery) with a name, icon, URL and required permission. Admins enable them per instance |
| T4 | The client can't pay | Hosted checkout (commerce roadmap **A5**) plus L9 |
| T5 | The client can't consume SSE yet | A non-streaming LLM endpoint (commerce roadmap **B3**) until L4 and L6 land |
| T6 | Live notifications need an authenticated `/ws/events`, which took only `?token=<session JWT>`. A browser can't set headers on a WebSocket, and libcvc's WebSocket verbs (`ws-open`, polled with `ws-poll` from `on_tick`; transfix/libcvc#923) send no headers in the browser and refuse a host credential in a URL | **Built, not deployed** ([MESSAGING.md](../MESSAGING.md#authenticating-a-socket)): `POST /ws/ticket`, authenticated with the host-held Bearer token and open to `TXWTF_CORS_ORIGINS`, returns `{ticket, expires_in}`: a single-use ticket that expires in 30 seconds and is bound to the user, the session and optionally a list of channels. The client then opens `wss://<instance>/ws/events?ticket=...`. The ticket isn't a host credential (it's worthless once the socket opens), so the document may hold it. Tickets are shared across workers through Redis (`GETDEL`). A refused ticket closes the socket with **4001**: get a new ticket and reconnect. Revoking the session refuses its unused tickets but doesn't close a socket that is already open |

## Milestones

The milestones are thin vertical slices. Each one ends with the same documents
running natively and in the browser against **dev.tx.wtf**.

- **M0, "hello tx.wtf"** (needs L1, L2, L3, L8, L10, T2). It ships in `arigl`, in `ari`
  (FTXUI and tvision) and in the browser, with `ari snapshot` tests.
  - Sign in with username, password and 2FA through `POST /user/login`, as the
    Python client does.
  - Show your profile and SCRIP balance.
  - Natively: `nicotina`, the launcher, which runs stock `arigl`, or
    `ari run` in a terminal. In the browser: `https://dev.tx.wtf/apps/nicotina/`.
  - **Measure the wasm bundle size and the time to first paint here.** arigl
    pulls in VTK. If the bundle is too heavy, add an ImGui-only host (no VTK)
    before going further.
- **M1, read** (needs L5, L6, L7, T1, T6)
  - PKCE sign-in, which also covers federated users.
  - Home feed with avatars, a profile view and live notifications over
    `/ws/events`: `http-request` with `auth: "txwtf"` to `POST /ws/ticket`
    (body `{"channels": ["notifications.user.<id>"]}`), then `ws-open` on
    `wss://<instance>/ws/events?ticket=<ticket>`, reconnecting with a fresh
    ticket after a close.
- **M2, write**
  - Compose posts, reply and react.
  - DM list and send for **non-E2EE** conversations. For E2EE threads, show
    "open in browser". X3DH and Double Ratchet in the client is its own
    project.
- **M3, SCRIP** (needs T4, T5, and the commerce roadmap's track B)
  - Live balance.
  - **Top up** through hosted checkout in the system browser.
  - **Prompt chat** against `/llm/*`: non-streaming first, streaming once L4
    and L6 land.
- **M4, ship**
  - Publish the `nicotina` recipe (see [Distribution model](#distribution-model))
    for linux-x86_64, windows and macos.
  - A wasm bundle served at `/apps/nicotina/` by the hermetic cvcpkg deploy.
  - A CI end-to-end smoke test against dev.tx.wtf.
- **M5, Ariadne apps on tx.wtf**
  - Move cyprty under `/apps/conference/` with tx.wtf sign-in (L7 and T1),
    replacing its anonymous name prompt.
  - List it and the gallery in the T3 launcher.

## Where the code lives

*Decided by the owner, 2026-10-29.*

- **Client:** a separate, **public** repo,
  [cy-pca/nicotina](https://github.com/cy-pca/nicotina). It holds
  the `.ari` documents, components, the cvcpkg recipe and the client's CI.
  - It talks to tx.wtf only through the public REST, WebSocket and OIDC
    surface, so it contains nothing from this repo.
- **libcvc:** generic features only (L1–L9). Nothing in libcvc is specific to
  txwtf.
- **txwtf:** T1–T6, in the server and the SPA.

## Relation to the cfos retirement

Retiring `txwtf.cfos` in favour of libcvc's `state_exec` (txwtf workstream,
open item 2) is about the **server's** scripting runtime: whether txwtf takes
pycvc as a native dependency. The client doesn't depend on that decision, and
the server never runs Ariadne. Both efforts sharpen the same DSL, so gaps found
here (JSON, async I/O) also feed the cfos parity analysis.

## Risks

- **The terminal for a social app:** double-width characters and emoji
  break column math. Long threads need scrolling and virtualized lists in
  FTXUI and tvision. Images can only be half-block previews. Plan the layouts
  terminal-first, then let ImGui add to them.
- **ImGui for a social app:** IME and complex-script text input, color emoji
  (tx.wtf ships about 2,000 standard emoji plus custom ones), accessibility and
  screen readers, and fonts. Plan on a FreeType font atlas with an emoji
  fallback. Treat screen readers as a known gap of the native client, not of
  tx.wtf; the SPA stays the accessible client.
- **wasm weight:** the VTK-based arigl is large. M0 measures it before more is
  built on it.
- **Token handling:** L2 exists so that a token can't reach replicated state or
  logs. Natively, store tokens in the OS keychain or a 0600 file; in wasm, keep
  them in memory or `sessionStorage`.

## Decisions for the owner

1. **Start here, or with the commerce track?** They're independent until M3.
   Recommendation: run them in parallel. Do the libcvc L1, L2, L3 and L8 PRs
   and txwtf T2 for M0, alongside commerce A1 and A4.
2. **Repo home:** decided: cy-pca/nicotina, public.
3. **wasm flavour:** single-thread with async fetch (L4, recommended; no
   COOP/COEP needed), or wasm-mt with COOP/COEP scoped to `/apps/<app>/`.
4. **Hosting:** served by txwtf under `/apps/` (recommended; ships with the
   cvcpkg deploy), or Apache docroots as cyprty does today.
