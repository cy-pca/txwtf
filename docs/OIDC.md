# OIDC Provider (as-built)

TX.WTF can act as an **OpenID Connect Provider** (OP / identity provider), so
other applications can offer "Sign in with tx.wtf" instead of maintaining their
own accounts. A relying party (RP) gets a signed ID token identifying the user,
an access token for `/oauth/userinfo`, and — if it asks for `offline_access` —
a rotating refresh token.

This is the **operator- and integrator-facing** guide to what is implemented
today. The phased design plan, open questions, and the roadmap for later phases
live in [roadmap/OIDC_PROVIDER_DESIGN.md](roadmap/OIDC_PROVIDER_DESIGN.md).

> **Status: feature-complete and proven against a real external relying
> party.** Every capability the design doc lists for an org IdP is implemented
> — revocation, introspection, RP-initiated logout, persisted consent, key
> rotation — and [`examples/oidc_rp/`](../examples/oidc_rp/) drives the login
> path end to end from a separate process over TLS: discovery, PKCE,
> interactive login and consent, code exchange, ID-token verification against
> the published JWKS, UserInfo, refresh rotation and RP-initiated logout.
> Revocation, introspection and key rotation are covered by the test suite
> rather than by that script. Still outstanding before GA: onboarding the
> first production relying party, and a run of the OIDC conformance suite.
> Read [Gotchas & limitations](#gotchas--limitations) before onboarding a third
> party you do not control.

## Contents

- [What is implemented](#what-is-implemented)
- [Endpoints](#endpoints)
- [Registering a relying party](#registering-a-relying-party)
- [Integration example: confidential server app](#integration-example-confidential-server-app)
- [Integration example: SPA or native app (public client)](#integration-example-spa-or-native-app-public-client)
- [Native, terminal and browser apps: signing in to the API](#native-terminal-and-browser-apps-signing-in-to-the-api)
- [Refresh tokens](#refresh-tokens)
- [Scopes and claims](#scopes-and-claims)
- [Using the `groups` claim for authorization](#using-the-groups-claim-for-authorization)
- [Revocation and introspection](#revocation-and-introspection)
- [Logging out](#logging-out)
- [Consent and the `prompt` parameter](#consent-and-the-prompt-parameter)
- [Rotating the signing key](#rotating-the-signing-key)
- [Administering credentials](#administering-credentials)
- [Security model](#security-model)
- [Gotchas & limitations](#gotchas--limitations)
- [Federated (multi-instance) login](#federated-multi-instance-login)
- [Troubleshooting](#troubleshooting)
- [Testing & verification](#testing--verification)

## What is implemented

| Capability | Status |
| --- | --- |
| Discovery (`/.well-known/openid-configuration`) + JWKS | ✅ |
| Authorization Code flow | ✅ |
| PKCE | ✅ **mandatory**, `S256` only |
| Interactive login + consent in the browser | ✅ |
| Confidential clients (`client_secret_basic`, `client_secret_post`) | ✅ |
| Public clients (`none` — PKCE only) | ✅ |
| ID tokens (RS256) | ✅ |
| UserInfo endpoint | ✅ |
| Refresh tokens (`offline_access`), rotating + reuse detection | ✅ |
| `/oauth/revoke` (RFC 7009) and `/oauth/introspect` (RFC 7662) | ✅ |
| RP-initiated logout (`end_session_endpoint`) | ✅ |
| Persisted consent + `prompt=none\|login\|consent` | ✅ |
| Signing-key rotation with multiple published `kid`s | ✅ |
| `at_hash`, `max_age`, `login_hint` | ✅ |
| Audit logging of OIDC events | ✅ |
| Implicit flow / hybrid flow | ❌ (deliberately not supported) |
| Admin UI for relying parties (SPA + `/admin/oidc/clients`) | ✅ |
| End-user "authorized applications" list + revocation | ✅ |
| Dynamic client registration (RFC 7591) | ✅ (off unless a registration token is set) |
| Back-channel logout propagation (subject-scoped) | ✅ |
| Loopback redirects on any port for native apps (RFC 8252 §7.3) | ✅ |
| Device Authorization Grant (RFC 8628), per-client opt-in | ✅ |
| API sessions from access tokens (`txwtf.api`, first-party clients only) | ✅ |

## Endpoints

All paths are served at the deployment root. The issuer is `https://<domain>`,
where `<domain>` is the federation local domain (`TXWTF_LOCAL_DOMAIN`).

| Endpoint | Method | Purpose |
| --- | --- | --- |
| `/.well-known/openid-configuration` | GET | Provider metadata (anonymous, cached 5 min) |
| `/.well-known/jwks.json` | GET | Public signing keys for ID token verification |
| `/oauth/authorize` | GET | Interactive authorization — renders login or consent |
| `/oauth/authorize/login` | POST | Login form submit (internal to the flow) |
| `/oauth/authorize/decision` | POST | Consent submit; issues the code (internal to the flow) |
| `/oauth/token` | POST | Code exchange, refresh, and device-code grants |
| `/oauth/device_authorization` | POST | Start a device sign-in (RFC 8628); opted-in clients only |
| `/oauth/device` | GET/POST | Verification page where the user enters the device's code |
| `/oauth/device/decision` | POST | Device consent submit (internal to the flow) |
| `/oauth/userinfo` | GET | Scope-gated claims for an access token |
| `/oauth/revoke` | POST | Revoke an access or refresh token (RFC 7009) |
| `/oauth/introspect` | POST | Describe a token to its owning client (RFC 7662) |
| `/oauth/logout` | GET | RP-initiated logout (`end_session_endpoint`) |
| `/oauth/register` | POST | Dynamic client registration (RFC 7591) — only when enabled |
| `/admin/oidc/clients` | GET/POST/PATCH/DELETE | Relying-party administration (`OIDCClientAdmin`) |
| `/user/oidc/consents` | GET/DELETE | A user's own grants — list and revoke |
| `/user/login/oidc` | POST | Exchange a `txwtf.api` access token for an API session |

An RP only ever links to `/oauth/authorize` and calls `/oauth/token` +
`/oauth/userinfo`; the `login` and `decision` endpoints are part of the
browser flow and are not called directly by the RP.

Always **autoconfigure from the discovery document** rather than hardcoding
these paths.

## Registering a relying party

There are three ways, in rough order of convenience.

### 1. Admin panel (recommended)

Sign in as a user holding the `OIDCClientAdmin` permission and open **OIDC
Clients** in the menu. Register, rotate a secret, or delete a relying party
from there. The secret is displayed once at registration or rotation and is
unrecoverable afterwards — only a hash is stored.

Deleting a client revokes every token it holds and withdraws its consents, so
anyone signed in through it is signed out immediately.

To *correct* a registration rather than replace it, PATCH it:

```bash
curl -X PATCH https://tx.wtf/admin/oidc/clients/<client_id> \
    -H "Authorization: Bearer $ADMIN_JWT" \
    -H "Content-Type: application/json" \
    -d '{"redirect_uris": ["https://app.example/callback"]}'
```

PATCH also accepts `subject_format` (`legacy` | `uuid` | `federated`, or `""`
to follow the deployment setting). Use it to move a relying party onto globally
unique subjects without changing what every other RP sees — see
[Federated (multi-instance) login](#federated-multi-instance-login). Changing
it changes this client's `sub`, which unlinks the accounts it has keyed on the
old value, so it is recorded in the audit log.

Only the fields you send are touched. The `client_id` and secret survive, so
the relying party keeps working, and nothing is revoked -- a metadata edit is
not a security event. Passing `backchannel_logout_uri` as an empty string
clears it; omitting it leaves it alone. The secret is deliberately not
editable here: that is `rotate-secret`, which does revoke.

### 2. Dynamic registration (RFC 7591)

**Disabled by default.** A registered client can put this provider's name on a
consent screen and ask users to approve it, so open registration hands out a
phishing primitive. Set an initial access token to enable it:

```bash
TXWTF_OIDC_REGISTRATION_TOKEN=<a long random string>
```

While unset, `/oauth/register` answers `403 access_denied` and
`registration_endpoint` is **omitted** from the discovery document — an
endpoint that always refuses is worse than an absent one, because relying
parties will discover it and try it.

```bash
curl -X POST https://tx.wtf/oauth/register \
    -H "Authorization: Bearer $TXWTF_OIDC_REGISTRATION_TOKEN" \
    -H "Content-Type: application/json" \
    -d '{
          "client_name": "pkg.tx.wtf",
          "redirect_uris": ["https://pkg.tx.wtf/oauth/callback"],
          "token_endpoint_auth_method": "client_secret_basic",
          "scope": "openid profile email groups"
        }'
```

A `201` carries `client_id`, `client_secret` (omitted for
`token_endpoint_auth_method: none`), `client_id_issued_at`, and
`client_secret_expires_at: 0` — secrets here do not expire, they are rotated.

### 3. CLI

Run it on a host with database access:

```bash
txwtf register-oidc-client \
    --db-url postgresql+asyncpg://user:pass@localhost/txwtf \
    --name "pkg.tx.wtf" \
    --redirect-uri https://pkg.tx.wtf/oauth/callback \
    --logo-uri https://pkg.tx.wtf/logo.png
```

Output:

```
client_id:     <32-character client id>
client_secret: <43-character client secret>

Store the client_secret now - it is shown once and only a hash is kept.
```

Key registration rules:

- **Redirect URIs are matched exactly.** No wildcards, no prefix matching, no
  path-suffix tolerance. `https://app.example/cb` will not match
  `https://app.example/cb/` or `https://app.example/cb?x=1`. Register every
  exact URI the app will use (`--redirect-uri` repeats). The one exception is
  RFC 8252 §7.3: for a plain-http **loopback** redirect
  (`127.0.0.1`, `[::1]`, `localhost`) the **port** is not part of the match,
  because a native app picks a free port when it starts listening. Register
  `http://127.0.0.1/callback` and the app may use
  `http://127.0.0.1:53124/callback`; host, path and query still match exactly,
  and the token request must repeat the URI the authorization used, port and
  all.
- **`logo_uri` brands the sign-in.** The authorize-flow login, 2FA and
  consent pages show the client's logo next to "to continue to *name*", so a
  user bounced here from a relying party understands why they are on tx.wtf.
  https only — the value renders into an `<img src>` on the page where users
  type their password, and the page CSP (`img-src https:`) repeats the
  restriction at render time. Optional; without it the pages show name only.
  Also accepted as RFC 7591 `logo_uri` at `/oauth/register` and editable via
  `PATCH /admin/oidc/clients/{client_id}` (empty string clears it).
- **Per-client sign-in theming.** Beyond the logo, a client can carry a
  background and colours so its users get a fully branded sign-in — this is how
  one tx.wtf reproduces a distinct look for many relying-party sites, each its
  own client row:
  - `--background-uri` — an https background **image** (CSS `background`).
  - `--background-video-uri` — an https looping **video** (muted autoplay;
    the image, if any, is its poster). CSP carries `media-src https:`.
  - `--bg-color` / `--accent-color` — page and button/accent colours. Strictly
    a hex (`#rrggbb`) or `rgb()/rgba()` token: **arbitrary CSS is deliberately
    not accepted.** The authorize page takes a password, so a client must never
    be able to restyle it into an impersonation of another site — theming is
    bounded to a logo, a background, and colours, all validated server-side.

  All four are settable at `register-oidc-client`, in the admin API and SPA,
  and via RFC 7591. To brand an **existing** client (the common case — set the
  look after the client is already registered), use `update-oidc-client`:

  ```bash
  txwtf update-oidc-client --client-id <ID> \
      --logo-uri https://site.example/logo.png \
      --background-video-uri https://site.example/bg.mp4 \
      --bg-color '#0a0a24' --accent-color '#ff00ff'
  # pass any flag as '' to clear it; omit a flag to leave it unchanged
  ```
- **Scopes are an allow-list.** A client can never obtain a scope outside
  `--scopes`, even if it asks. `offline_access` must be in the list for the
  client to receive refresh tokens.
- **`--public` means no secret.** Use it for anything that cannot keep a
  secret: browser SPAs, mobile and desktop apps. PKCE is what secures them.
- **`--first-party` and `--device-grant` are administrator decisions.** The
  first lets the client's scopes include `txwtf.api` (an access token that
  becomes a full API session); the second enables the Device Authorization
  Grant. Neither can be set through dynamic registration. Both are also in the
  admin API (`is_first_party`, `allow_device_grant`) and in
  `txwtf update-oidc-client --first-party/--no-first-party
  --device-grant/--no-device-grant`. See
  [Native, terminal and browser apps](#native-terminal-and-browser-apps-signing-in-to-the-api).

## Integration example: confidential server app

A server-side web app that can keep a secret. This is the standard flow.

**1. Discover the endpoints**

```bash
curl -s https://tx.wtf/.well-known/openid-configuration | jq
```

**2. Redirect the user to `/oauth/authorize`**

Generate a PKCE pair, a `state` (CSRF protection for your callback), and a
`nonce` (replay protection for the ID token), store all three in your session,
then redirect the browser:

```
https://tx.wtf/oauth/authorize
  ?response_type=code
  &client_id=<CLIENT_ID>
  &redirect_uri=https%3A%2F%2Fpkg.tx.wtf%2Foauth%2Fcallback
  &scope=openid%20profile%20email%20groups
  &state=<RANDOM_STATE>
  &nonce=<RANDOM_NONCE>
  &code_challenge=<BASE64URL_SHA256_OF_VERIFIER>
  &code_challenge_method=S256
```

The user sees a tx.wtf login form (unless they already have an OIDC browser
session), then a consent screen listing the requested scopes. On approval the
browser is redirected back to your `redirect_uri` with `?code=...&state=...`.

In Python, the PKCE pair is:

```python
import base64, hashlib, secrets

verifier = secrets.token_urlsafe(48)
challenge = base64.urlsafe_b64encode(
    hashlib.sha256(verifier.encode("ascii")).digest()
).rstrip(b"=").decode("ascii")
```

**3. Verify `state`, then exchange the code**

```bash
curl -s -X POST https://tx.wtf/oauth/token \
  -d grant_type=authorization_code \
  -d code=<CODE> \
  -d redirect_uri=https://pkg.tx.wtf/oauth/callback \
  -d code_verifier=<VERIFIER> \
  -d client_id=<CLIENT_ID> \
  -d client_secret=<CLIENT_SECRET>
```

HTTP Basic works too (`client_secret_basic`) and is preferred — it keeps the
secret out of the request body:

```bash
curl -s -X POST https://tx.wtf/oauth/token \
  -u '<CLIENT_ID>:<CLIENT_SECRET>' \
  -d grant_type=authorization_code -d code=<CODE> \
  -d redirect_uri=https://pkg.tx.wtf/oauth/callback \
  -d code_verifier=<VERIFIER>
```

Response:

```json
{
  "access_token": "0pQ…",
  "token_type": "Bearer",
  "expires_in": 3600,
  "scope": "openid profile email groups",
  "id_token": "eyJhbGciOiJSUzI1NiIsImtpZCI6…"
}
```

**4. Verify the ID token — do not skip this**

```python
import json, jwt, requests

meta = requests.get("https://tx.wtf/.well-known/openid-configuration").json()
jwks = requests.get(meta["jwks_uri"]).json()
key = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwks["keys"][0]))

claims = jwt.decode(
    id_token,
    key,
    algorithms=["RS256"],
    audience=CLIENT_ID,          # must equal your client_id
    issuer=meta["issuer"],       # must equal the discovered issuer
)
assert claims["nonce"] == stored_nonce   # replay protection — verify it yourself
user_id = claims["sub"]
```

`aud`, `iss`, `exp`, and signature are checked by `jwt.decode`; **`nonce` is
not** — compare it against the value you stored in step 2 yourself.

**5. Optionally call UserInfo**

```bash
curl -s https://tx.wtf/oauth/userinfo -H "Authorization: Bearer <ACCESS_TOKEN>"
```

Use the ID token for login; use UserInfo when you want claims refreshed later
in the session without a new authorization round-trip.

## Integration example: SPA or native app (public client)

Register with `--public`, then run the identical flow with **no
`client_secret`** anywhere:

```bash
txwtf register-oidc-client --name "Console SPA" \
    --redirect-uri https://console.tx.wtf/callback --public
```

```bash
curl -s -X POST https://tx.wtf/oauth/token \
  -d grant_type=authorization_code \
  -d code=<CODE> \
  -d redirect_uri=https://console.tx.wtf/callback \
  -d code_verifier=<VERIFIER> \
  -d client_id=<CLIENT_ID>
```

For public clients, PKCE is the *only* thing binding the code to your app — the
`code_verifier` must be generated fresh per authorization, kept in memory (or
`sessionStorage`, never `localStorage` if avoidable), and never logged.

Do not attempt to "upgrade" a public client by sending a secret: it has none,
and one is not required. Conversely a confidential client **cannot** omit its
secret to authenticate as public — that is rejected with `invalid_client`.

## Native, terminal and browser apps: signing in to the API

The flows above give a relying party an **identity**. tx.wtf's own apps, such
as the nicotina client running natively, in a terminal (over SSH too) or as a
wasm page, also need to call the **REST API** as the user. The REST API accepts
only its own session JWT (`Authorization: Bearer <token>` from
`POST /user/login`), and a user who signs in **from a peer instance** has no
local password to log in with. So a first-party app signs in with standard
OIDC and then exchanges the access token for an ordinary API session:

1. Get an access token carrying `txwtf.api`, by **authorization code + PKCE**
   (a browser is at hand) or the **device grant** (it is not).
2. `POST /user/login/oidc` with `Authorization: Bearer <access_token>`. The
   response is exactly what a password login returns:
   `{user, expires, token, session_uuid, force_password_change}`. Use `token`
   as the API bearer from then on, as you would after a password login.
3. When the session expires, refresh the OIDC grant (`offline_access`) and
   exchange the new access token.

Both sign-in flows use the same sign-in pages as `/oauth/authorize`: password,
the emailed second factor, sign-up, and **"sign in with your home instance"**
for users of a peer instance, which brokers to their home instance (see
[FEDERATED_AUTH.md](FEDERATED_AUTH.md)). Nothing in steps 1–3 is specific to
where the user's account lives.

The protocol is plain OAuth 2.0 / OIDC (RFC 6749, 7636, 8252, 8628): a generic
OIDC client library works unchanged, and the only tx.wtf-specific step is the
REST call in step 2.

### Registering the app

```bash
txwtf register-oidc-client --name nicotina --public --first-party --device-grant \
    --redirect-uri http://127.0.0.1/callback \
    --redirect-uri https://tx.wtf/apps/nicotina/ \
    --scopes "openid profile offline_access txwtf.api"
```

- `--first-party` is what allows `txwtf.api`. A client without it cannot be
  registered with the scope, cannot be granted it at `/oauth/authorize` or
  `/oauth/device_authorization` (`invalid_scope`), and its tokens are refused
  at the exchange. Withdrawing first-party status later
  (`txwtf update-oidc-client --no-first-party --scopes "openid profile"`)
  signs out every API session the client minted.
- The loopback URI serves the native builds on any port (RFC 8252 §7.3); the
  https URI serves the browser build. Register both on one client.
- `--device-grant` enables the device flow for terminals with no browser.

### Authorization code + PKCE (native app or browser build)

The [public-client flow](#integration-example-spa-or-native-app-public-client)
with `scope=openid profile offline_access txwtf.api`:

- **Native:** listen on `127.0.0.1` on any free port and send
  `redirect_uri=http://127.0.0.1:<port>/callback`. Open the system browser at
  the authorize URL. Exchange the code with the same `redirect_uri`.
- **Browser (wasm):** `redirect_uri=https://tx.wtf/apps/nicotina/` (or wherever
  the page is hosted; register that exact URI). `/oauth/token`,
  `/oauth/device_authorization` and `/user/login/oidc` send CORS headers for
  every origin in `TXWTF_CORS_ORIGINS` (the backend's `--origins`), so a page
  served from another origin can call them. Same-origin hosting needs no CORS.

The consent screen for `txwtf.api` says **"Full access to your account"**.
With a recorded consent and a live browser session, an https redirect is
approved without a prompt the next time, as for any client. A loopback or
private-use redirect never is: any local program can send a public client's
`client_id` with a loopback redirect, so silent approval there would hand a
full session to whichever program asked first (RFC 8252 §8.6). `prompt=none`
answers `consent_required` in that case.

### Device Authorization Grant (terminals, SSH)

```bash
curl -s -X POST https://tx.wtf/oauth/device_authorization \
  -d client_id=<CLIENT_ID> \
  -d scope="openid profile offline_access txwtf.api"
```

```json
{
  "device_code": "Gq…",
  "user_code": "BCDF-GHJK",
  "verification_uri": "https://tx.wtf/oauth/device",
  "verification_uri_complete": "https://tx.wtf/oauth/device?user_code=BCDF-GHJK",
  "expires_in": 600,
  "interval": 5
}
```

Show the user the code and the URI (or a QR code of
`verification_uri_complete`). They open it on any device, enter or confirm the
code, sign in, and see a consent screen that names the app and repeats the
code so they can check it matches. Meanwhile, poll:

```bash
curl -s -X POST https://tx.wtf/oauth/token \
  -d grant_type=urn:ietf:params:oauth:grant-type:device_code \
  -d device_code=<DEVICE_CODE> \
  -d client_id=<CLIENT_ID>
```

| Response (`400` unless noted) | Meaning |
| --- | --- |
| `authorization_pending` | Not approved yet. Poll again after `interval` seconds |
| `slow_down` | You polled sooner than `interval`. It is now 5 seconds longer, for every later poll |
| `access_denied` | The user refused |
| `expired_token` | Ten minutes passed. Start again |
| `invalid_grant` | Unknown code, another client's code, or already redeemed |
| `200` | The usual token response, with a refresh token if `offline_access` was granted |

- Scope defaults to `openid` and must include it. Confidential clients
  authenticate as at `/oauth/token`.
- Codes are single use: the user code stops working once the request is
  approved, denied or expired, and the device code is redeemed once.
- The device grant is the one phishing rides on (an attacker starts a flow and
  sends the victim the link), so it is off per client until an operator turns
  it on, every approval goes through the consent screen with the code shown,
  and approvals and refusals are in the system log
  (`OIDCDeviceAuthorizationApproved` / `Denied`).

### Exchanging the token for an API session

```bash
curl -s -X POST https://tx.wtf/user/login/oidc \
  -H "Authorization: Bearer <ACCESS_TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"expire_delta": 3600}'        # optional; default 1h, at most 30 days
```

| Status | `error` (and `WWW-Authenticate: Bearer error=…`) | Cause |
| --- | --- | --- |
| `200` | | A LoginResponse, as from `POST /user/login` |
| `401` | `invalid_request` | No bearer token |
| `401` | `invalid_token` | Unknown, expired or revoked token; a token from another issuer, an ID token or a session JWT; a disabled user |
| `403` | `insufficient_scope` | The token lacks `txwtf.api`, or its client is no longer first-party |

The session is an ordinary `AuthorizedSession`. It appears on the user's
Authorized Sessions screen labelled with the app's name (`oidc_client_name` in
`/auth/sessions`) and can be deactivated there or with `POST /user/logout`.
It is also signed out when the app's grant is withdrawn: consent revoked under
Authorized Applications, RP-initiated logout for that client, the client
deleted or its secret rotated, first-party status withdrawn, or a stolen
refresh token detected (reuse). Revoking a single token with `/oauth/revoke`
does not touch sessions already minted; call `/user/logout` for those.

**Why a REST endpoint and not RFC 8693 token exchange at `/oauth/token`.**
Token exchange would fit the semantics, but it would put a tx.wtf-specific
`requested_token_type` into the OP protocol, and a generic OIDC client would
have to learn it and learn that the `access_token` it got back is a different
kind of credential for a different audience. Keeping the OP strictly standard
and making the session step a sibling of `/user/login` and `/user/login/2fa`
means the client handles the result with the code path it already has for
password logins.

## Refresh tokens

Add `offline_access` to both the client's allowed scopes (at registration) and
the authorization request:

```
&scope=openid%20profile%20email%20groups%20offline_access
```

The token response then also carries `refresh_token`. To get a new access
token:

```bash
curl -s -X POST https://tx.wtf/oauth/token \
  -d grant_type=refresh_token \
  -d refresh_token=<REFRESH_TOKEN> \
  -d client_id=<CLIENT_ID> \
  -d client_secret=<CLIENT_SECRET>     # omit for public clients
```

**Refresh tokens rotate.** Every refresh returns a *new* `refresh_token` and
invalidates the one you presented. Your client must persist the new value
atomically — if you keep using the old one, you will trip reuse detection.

**Reuse detection kills the whole grant.** Presenting an already-rotated token
(or presenting a token at the wrong client) is treated as theft: every token
descended from that authorization is revoked and the user must sign in again.
This is deliberate — it is what makes a stolen refresh token useless — but it
means a client that races two refreshes concurrently, or restores a stale token
from a backup, will log its users out. Serialize your refreshes.

You may **narrow** scope on refresh (`-d scope="openid email"`); you cannot
widen beyond the original grant. Narrowing affects only that response — the
successor refresh token retains the full original grant.

Refresh tokens last 30 days, renewed on each rotation.

## Revocation and introspection

Cut a token off before it expires:

```bash
curl -s -X POST https://tx.wtf/oauth/revoke   -u '<CLIENT_ID>:<CLIENT_SECRET>'   -d token=<ACCESS_OR_REFRESH_TOKEN>
```

Always returns `200`, even for a token that does not exist — RFC 7009 requires
that, so the endpoint cannot be used to probe for which tokens exist. Revoking
a **refresh** token kills its whole rotation family, not just the one presented.

Check whether a token is still good:

```bash
curl -s -X POST https://tx.wtf/oauth/introspect   -u '<CLIENT_ID>:<CLIENT_SECRET>'   -d token=<TOKEN>
```

```json
{"active": true, "token_type": "Bearer", "scope": "openid profile",
 "client_id": "…", "sub": "42", "exp": 1767225600}
```

A client can only introspect or revoke **its own** tokens. Anything else —
unknown, expired, revoked, or belonging to another client — comes back as a
flat `{"active": false}`, so the endpoint is not an oracle for probing other
clients' tokens.

## Logging out

```
https://tx.wtf/oauth/logout
  ?id_token_hint=<ID_TOKEN>
  &post_logout_redirect_uri=https%3A%2F%2Fpkg.tx.wtf%2Fsigned-out
  &state=<OPAQUE>
```

This ends the tx.wtf browser session and revokes **your client's** tokens for
that user. Register the return URI first — it is an exact-match allow-list, and
an unregistered value is refused (you get a plain "Signed out" page instead of
a redirect):

```sql
UPDATE oidcclient SET post_logout_redirect_uris = 'https://pkg.tx.wtf/signed-out'
WHERE client_id = '…';
```

An **expired** `id_token_hint` is fine — logout is exactly when the ID token
has usually aged out. Its signature and issuer are still verified, so a caller
cannot forge a hint naming someone else's client.

## Consent and the `prompt` parameter

The consent screen appears the first time a user authorizes a client. The grant
is recorded, so later authorizations for the **same or narrower** scopes skip
straight to the redirect. Asking for anything wider re-prompts.

| `prompt` | Behaviour |
| --- | --- |
| *(absent)* | Prompt only if there is no recorded consent covering the scopes |
| `none` | Never show UI. Returns `login_required` or `consent_required` to the RP if it cannot complete silently |
| `login` | Force re-authentication even with a live session |
| `consent` | Force the consent screen even if already consented |

`max_age=<seconds>` forces re-authentication when the session's `auth_time` is
older than that — use it before a sensitive operation. `login_hint=<identifier>`
prefills the username field.

## Rotating the signing key

```bash
txwtf rotate-oidc-key                 # 24h grace by default
txwtf rotate-oidc-key --grace-hours 72
txwtf rotate-oidc-key --prune         # also drop keys past their window
```

The new key signs immediately; the outgoing key keeps being **published in the
JWKS** for the grace window so ID tokens it already signed still verify and
relying parties with a cached JWKS still find it. Choose a window longer than
your ID token lifetime (10 min) plus the discovery cache (5 min) — the 24h
default is comfortably above both.

Relying parties must select the verification key by the token's `kid` rather
than assuming the JWKS holds exactly one key. Any correct JWKS-consuming
library already does this.

## Scopes and claims

| Scope | Claims added |
| --- | --- |
| `openid` | **Required.** `sub` (the tx.wtf user id, as a string) |
| `profile` | `name`, `preferred_username`, `given_name`/`family_name` (best-effort split of `name`), plus `picture` (an absolute URL resolved from an uploaded or legacy avatar), `zoneinfo` when set, and `txwtf_description` (a private claim: the user's bio, truncated to 500 chars) when set |
| `email` | `email`, `email_verified` |
| `groups` | `groups` — the list of the user's group names |
| `offline_access` | No claims; grants a refresh token |
| `txwtf.api` | No claims. The access token can be exchanged for a tx.wtf API session at `POST /user/login/oidc`. **First-party clients only**; the consent screen says "Full access to your account" |

Claims appear in both the ID token and the UserInfo response, gated by the
granted scope. Requesting a scope the client is not registered for fails the
authorization request with `invalid_scope`.

## Using the `groups` claim for authorization

`groups` is the intended authorization signal — the list of the names of every
tx.wtf group the user belongs to, which an RP maps onto its own roles.

tx.wtf ships two **built-in groups** (`txwtf/core/defaults.py`):

| Built-in group | Who is in it |
| --- | --- |
| `user` (`DEFAULT_USER_GROUP`) | every registered account — the default group joined at registration |
| `root` (`DEFAULT_ADMIN_GROUP`) | tx.wtf administrators |

Operators can also create additional groups (`POST /group/`) for finer-grained
authorization. A typical RP mapping:

```python
groups = set(claims.get("groups", []))
if "root" in groups:
    role = "administrator"          # tx.wtf admins -> your top role
elif "some-custom-group" in groups:
    role = "member"
else:
    # `user` alone is NOT a grant: it is the default group every self-registered
    # account holds, so treating it as authorization admits anyone who can
    # register. Deny by default unless you genuinely want open registration.
    raise PermissionError("not authorized for this application")
```

Be aware that **claims are a snapshot taken at authorization time**. If an
operator removes a user from a group, tokens already issued keep asserting the
old membership until they expire (access tokens up to 1 hour; a refreshed ID
token re-reads the claims, so refresh flows do pick up changes). For
authorization decisions that must revoke promptly, re-check membership against
`/oauth/userinfo` rather than trusting a long-lived cached ID token.

## Administering credentials

**Issuing.** Register from the admin panel, dynamic registration, or
`txwtf register-oidc-client` — see [Registering a relying party](#registering-a-relying-party).
Record the `client_secret` at that moment: only a hash is stored, so it is
unrecoverable afterwards.

**Storing.** Treat a client secret like a database password: environment
variable or secret manager on the RP side, never in source control, never in a
frontend bundle. If an app cannot guarantee that, it should be registered
`--public` instead.

**Rotating.** Rotate in place from the admin panel, or:

```bash
curl -X POST https://tx.wtf/admin/oidc/clients/<client_id>/rotate-secret \
    -H "Authorization: Bearer $ADMIN_JWT"
```

The new secret is returned once, along with `revoked_tokens`.

Rotation is a containment action, so it does two things: the old secret stops
working immediately, **and** every token the client holds is revoked. The
relying party cannot authenticate until it is redeployed with the new value,
and its users are signed out and have to authorize again. Plan for that
window.

Revoking the tokens is the part that makes a rotation actually contain a leak.
Replacing the hash alone would block the client-authenticated calls (refresh,
`/oauth/revoke`, `/oauth/introspect`) while leaving access tokens already in
circulation working at `/oauth/userinfo` until they expired — up to an hour in
which whoever holds the leaked secret still has whatever they obtained with
it.

If you want a new secret *without* cutting off access, you do not want a
rotation — register a second client, migrate the RP to it, and delete the
first once traffic has moved.

**Revoking an application.** Delete it from the admin panel, or
`DELETE /admin/oidc/clients/<client_id>`. This revokes every token the client
holds for every user and withdraws its consents, so anyone signed in through
it is signed out immediately — not merely blocked from signing in again.

**Revoking a user.** Disabling a user account (`enabled = False`) cuts off
OIDC immediately: the token endpoint refuses both grants and `/oauth/userinfo`
returns `401` for that user. This is the fastest way to sever a compromised
user's access across every relying party at once.

**Inspecting state.** The relevant tables are `oidcclient`,
`oidc_authorization_code`, `oidc_token`, and `oidc_refresh_token`. Secrets,
codes, and tokens are stored only as hashes — you can audit *that* a grant
exists, never replay it.

```sql
-- Which applications are registered?
SELECT client_id, client_name, is_confidential, allowed_scopes FROM oidcclient;

-- Live refresh grants for a user
SELECT client_id, family_id, created_time, expires_time, used, revoked
FROM oidc_refresh_token WHERE user_id = 42 AND revoked = false;
```

## Security model

- **PKCE is mandatory** (`S256` only) for every client, confidential or public.
  An authorization request without a valid `code_challenge` is rejected.
- **Authorization codes** are single-use, ~60 seconds long, bound to the
  issuing client and the exact redirect URI, and stored only as SHA-256
  digests. The burn is an atomic conditional UPDATE, so two concurrent
  exchanges cannot both succeed. Replaying a code revokes every token the first
  exchange produced (RFC 6749 §4.1.2).
- **Refresh tokens** rotate on every use with family-wide revocation on reuse
  (see [Refresh tokens](#refresh-tokens)).
- **Client secrets** are werkzeug hashes verified in constant time. An unknown
  `client_id` costs the same as a wrong secret, so the endpoint is not a client
  enumeration oracle.
- **Access tokens** are opaque random strings stored as SHA-256 digests and are
  revocable at the database level.
- **ID tokens** are RS256-signed with a per-deployment RSA-2048 key published
  at the JWKS URI.
- **Unregistered redirect URIs never receive a redirect.** An unknown client or
  unregistered `redirect_uri` returns a `400` JSON error rather than bouncing
  the browser, so the endpoint cannot be used as an open redirect or to
  exfiltrate a code.
- **The consent decision is re-validated server-side.** Hidden form fields are
  never trusted; every parameter is re-checked against the registered client on
  submit.
- **The login and consent POSTs are CSRF-protected** with a double-submit token
  (random value in an HttpOnly cookie, echoed in a hidden field, compared in
  constant time) plus a `Sec-Fetch-Site` check. This blocks *login CSRF* — an
  attacker auto-submitting their own credentials to plant their session in your
  browser so that your subsequent sign-ins authorize into their account. That
  attack sends no cookie of yours, so `SameSite` alone would not stop it.
- **Login and consent pages deny framing** (`X-Frame-Options: DENY` +
  `frame-ancestors 'none'`), so the consent screen cannot be clickjacked.
- **The session cookie is `HttpOnly`, `SameSite=Lax`, and `Secure`** everywhere
  except plain-http loopback development. `Secure` is *not* inferred from the
  observed request scheme, because behind a TLS-terminating proxy the app sees
  `http` — see the proxy note under [Gotchas](#gotchas--limitations).
- **Flow parameters are length- and shape-checked.** `state`/`nonce`/`scope`
  are bounded to their column sizes, and `code_challenge` must match the exact
  43-character base64url S256 shape, so oversized or malformed input is a clean
  `400` rather than a database error or a crash at exchange time.
- **Token responses are `no-store`** (RFC 6749 §5.1), as is `/oauth/userinfo`.
- **Disabled users cannot obtain or use tokens** on any path.
- **Theft detection is logged.** Authorization-code replay and refresh-token
  reuse both emit a `WARNING` naming the client, user, and token family, so the
  revocations are visible in the application log.
- **Spent credentials are pruned.** Expired codes and tokens are purged by the
  retention job (`oidc_codes` and `oidc_device_codes` 7 days past expiry,
  `oidc_tokens` and `oidc_refresh_tokens` 30 days), configurable like any
  other retention type.
- **Device codes** (RFC 8628) are stored only as SHA-256 digests. The user code
  is 8 characters from a 20-letter consonant alphabet (~34.6 bits), lives ten
  minutes, and is only ever looked up by `POST /oauth/device`, on the
  `auth_strict` tier (10/min per address). After that the sign-in pages carry
  a 192-bit handle instead, so none of them is a way to guess codes outside
  that budget. A device-code poll is checked before client authentication, so
  polling made-up codes costs no secret hash.
- **`txwtf.api` is first-party only**, checked at registration, at every
  authorization and device request, and again at the exchange, so a client
  whose flag was withdrawn (or a row edited by hand) cannot mint a session.

## Gotchas & limitations

**Access tokens survive until they expire unless explicitly revoked.** A
token belonging to a still-enabled user stops early only on explicit
`/oauth/revoke`, client deletion, or consent withdrawal; otherwise it lasts up
to an hour.

Disabling a user is *not* one of the "survives" cases: access tokens here are
opaque and every path that consumes one re-checks the account, so
`/oauth/userinfo` returns `401 invalid_token` and `/oauth/introspect` reports
`active: false` for a disabled user immediately.

Three things revoke in bulk: deleting a client and rotating its secret (both
take every token it holds, for every user), and a user withdrawing consent
(that client's tokens for that user only).

**Logout propagates only to RPs that asked for it.** `/oauth/logout` ends the
tx.wtf browser session, revokes the *requesting* client's tokens, and then
POSTs a logout token to every other client that has both a live token for that
user and a registered `backchannel_logout_uri`. A relying party with no such
URI is never notified and its session there survives.

Delivery is **best-effort and out-of-band**: it runs as a background task
after the logout response, so a slow or unreachable RP delays nobody. A
failure is logged, not retried.

**Logout is subject-scoped, not session-scoped.** Logout tokens carry `sub`
but no `sid` (`backchannel_logout_session_supported: false`), so an RP that
honours them signs the user out of *all* their sessions with that client, not
just the browser they clicked in. Front-channel logout is not implemented.

**`prompt=none` needs prior consent.** It succeeds only when the user has an
active session AND a recorded consent covering the requested scopes; otherwise
the RP gets `login_required` or `consent_required` as designed.

**Run the app behind a proxy that sets `X-Forwarded-Proto`.** The OIDC session
cookie carries the user's full txwtf JWT, so it is marked `Secure` for every
request except plain-http loopback, and the forwarded header is honored when
present. That is deliberately conservative because uvicorn only rewrites the
request scheme from `X-Forwarded-Proto` when the peer is inside
`forwarded_allow_ips` (default `127.0.0.1`) — which a container behind nginx is
not, so the app would otherwise see `http` on a genuinely HTTPS request. Your
proxy should still set `X-Forwarded-Proto`, and terminating TLS in front of the
app is assumed; serving it over plain HTTP on a public interface exposes that
cookie.

**Authorization codes expire in 60 seconds.** An RP that queues the token
exchange behind a slow job, or whose clock is badly skewed, will see
`invalid_grant`. Exchange the code immediately on callback.

**ID token lifetime is 10 minutes, access token 1 hour.** The ID token is proof
of *authentication at a point in time*, not a session; do not treat its `exp`
as your session length. Establish your own session on top of it.

**`sub` is the numeric tx.wtf user id as a string** and is the same value for
every client (no pairwise subjects). Do not assume it is opaque or unguessable;
do assume it is stable for the life of the account.

**The OIDC login form is rate limited.** This section previously said it was
not, which stopped being true when the general limiter landed (#199) and was
never updated. `/oauth/authorize/login` resolves to the `auth_strict` tier --
10 requests per minute per client identity -- the same budget as `/user/login`,
and so do `/oauth/token`, `/oauth/revoke`, `/oauth/introspect`,
`/oauth/logout`, `/oauth/device_authorization`, `POST /oauth/device` and
`/user/login/oidc`. The exception is a device-code poll at `/oauth/token`,
which gets its own `oauth_device_poll` tier (60/min): a device polls every 5
seconds for up to ten minutes, and `slow_down` is the protocol's throttle for
it. Verify for yourself with:

```python
from txwtf.api.ratelimit import resolve_tier
resolve_tier("POST", "/oauth/authorize/login")   # -> 'auth_strict'
```

That closes what used to be a CPU-exhaustion vector: the password check is a
deliberately expensive scrypt hash, so an unthrottled flood cost real CPU.
Reverse-proxy limiting is still worth having as defence in depth, but it is no
longer load-bearing.

Note `/oauth/authorize` itself (the GET that starts the flow) is unlisted,
so it takes the default GET tier, `read`, rather than `auth_strict` — that is
deliberate, since it performs no credential check. The consent submit
`/oauth/authorize/decision` likewise takes the default `write` tier.

**Users can review and withdraw their own grants.** The Authorized
Applications panel on the Authorized Sessions screen lists every standing
grant (`GET /user/oidc/consents`) and revokes one with
`DELETE /user/oidc/consents/{client_id}`, which also kills that application's
live tokens for that user. The routes are user-scoped rather than admin-gated:
the user id comes from the token, never from the request. Underneath it is
still `oidc_flow.list_consents()` and `oidc_flow.revoke_consent()`.

**Redirect URIs are validated at registration** (all three paths above):
they must be absolute, carry no fragment, and contain no wildcard — matching is exact, so a wildcard would only ever produce a URI no browser sends. `http` is refused except for loopback hosts (`localhost`, `127.0.0.1`, `::1`), where a native app legitimately receives its callback on a locally-bound port (RFC 8252 §7.3). Private-use schemes such as `app.txwtf:/callback` are accepted, provided
they are reverse-DNS named.

## Federated (multi-instance) login

The provider described above authenticates **this instance's** users. To let a
relying party honour identities from *peer* instances as well — without the
relying party becoming multi-issuer aware — see
[FEDERATED_AUTH.md](FEDERATED_AUTH.md). That feature also makes `sub` globally
unique, which matters the moment a relying party trusts more than one txwtf
issuer: the default `legacy` format is a local row id and collides across
instances.

## Troubleshooting

| Symptom | Likely cause |
| --- | --- |
| `400 invalid_client` at authorize | Unknown `client_id` — check for a typo or a deleted client |
| `400 invalid_request` "redirect_uri is not registered" | Exact-match failure: trailing slash, `http` vs `https`, different port, or an extra query string |
| Redirect back with `error=invalid_request` "PKCE S256 code_challenge required" | Missing `code_challenge`, or `code_challenge_method` is not `S256` |
| Redirect back with `error=invalid_scope` | Requested a scope outside the client's allow-list, or omitted `openid` |
| Redirect back with `error=unsupported_response_type` | Only `response_type=code` is supported (no implicit/hybrid) |
| Redirect back with `error=access_denied` | The user clicked **Deny** on the consent screen |
| `401 invalid_client` at token | Wrong/missing secret for a confidential client; or a confidential client tried to authenticate with no secret |
| `400 invalid_grant` at token | Code expired (>60 s), already used, bound to a different `redirect_uri`, or a PKCE verifier mismatch |
| `400 invalid_grant` "reuse detected" | A rotated refresh token was presented again — the grant is revoked; the user must re-authorize |
| `400 invalid_grant` "User no longer exists or is disabled" | The account was disabled or deleted |
| `401 invalid_token` at userinfo | Access token expired (1 h), revoked, or the user was disabled |
| No `refresh_token` in the response | `offline_access` missing from the client's allowed scopes or from the authorization request |
| `400 invalid_request` "redirect_uri is not registered" for a native app | A loopback redirect may use any port, but host, path and query must match the registered one exactly, and `localhost` is not `127.0.0.1` |
| `unauthorized_client` at `/oauth/device_authorization` | The device grant is not enabled for this client (`--device-grant`) |
| `invalid_scope` asking for `txwtf.api` | The client is not first-party (`--first-party`), or the scope is not in its allowed scopes |
| `403 insufficient_scope` at `/user/login/oidc` | The token was issued without `txwtf.api`, or the client lost first-party status |
| Browser build: CORS error on `/oauth/token` or `/user/login/oidc` | The page's origin is not in `TXWTF_CORS_ORIGINS` |

## Testing & verification

### Verify a live deployment

Before pointing a real application at a deployment, run the reference relying
party against it. It exercises the whole integration from outside the process
and reports which step fails:

```bash
python -m examples.oidc_rp.verify_flow     --issuer https://tx.wtf --rp http://localhost:8099     --username you --password '...'
```

Exit status is 0 only if every check passes, so it doubles as a deploy smoke
test. See [`examples/oidc_rp/README.md`](../examples/oidc_rp/README.md) for
setup and for the list of things a relying party has to get right.

### OpenID conformance suite

The certification suite is the external check that the implementation matches
the spec rather than matching its own tests. Use the **Basic OP** and
**Config OP** profiles; the implicit and hybrid profiles do not apply, since
neither flow is supported.

**1. Register a client for the suite.** Its `redirect_uris` are printed by the
suite when you create a test plan; register every one it lists, exactly.

```bash
curl -sX POST https://tx.wtf/admin/oidc/clients \
    -H "Authorization: Bearer $ADMIN_JWT" \
    -H "Content-Type: application/json" \
    -d '{
          "client_name": "OpenID conformance suite",
          "redirect_uris": ["https://www.certification.openid.net/test/a/txwtf/callback"],
          "scopes": "openid profile email groups offline_access"
        }'
```

**2. Exempt the suite from rate limiting.** It issues far more than
`auth_strict`'s 10 requests a minute against `/oauth/token`, and will
otherwise fail tests with `429` that have nothing to do with conformance.
Exempt the address it runs from rather than raising the limit, which would
permanently widen the credential-stuffing budget:

```bash
TXWTF_RATE_LIMIT_EXEMPT_IPS=<suite source address>
```

The startup log warns whenever this is non-empty. **Unset it when the run
finishes** — it is a bypass of a security control, and it is easy to leave on.

**3. Point the suite at the discovery document** (`https://tx.wtf`), not at
hand-entered endpoints, so a metadata mismatch surfaces as a failure rather
than being papered over.

Known deviations to expect in the report:

- `backchannel_logout_session_supported: false` — logout tokens carry `sub`
  but no `sid`, so session-scoped logout tests do not apply.
- No implicit or hybrid response types; `response_types_supported` is `code`
  only, by design.
- `registration_endpoint` is absent unless `TXWTF_OIDC_REGISTRATION_TOKEN` is
  set, so dynamic-registration tests need it configured first.

### Unit and integration tests

The OIDC suite runs on SQLite with no external infrastructure:

```bash
TXWTF_API_DB_URL="sqlite+aiosqlite:///./test_unit.db" \
    python -m pytest tests/test_oidc.py tests/test_oidc_flow.py tests/test_oidc_e2e.py
```

- `tests/test_oidc.py` — signing keys, JWKS, discovery document.
- `tests/test_oidc_flow.py` — the authorize/token/userinfo endpoints: login and
  consent, PKCE enforcement, code binding and replay, public vs confidential
  client auth, refresh rotation and reuse detection, scope gating.
- `tests/test_oidc_e2e.py` — a simulated relying party driving a real browser
  navigation end to end and verifying the ID token against the published JWK.
- `tests/test_oidc_native_clients.py` — the device grant (pending, slow_down,
  approve, deny, expire, single use, 2FA), the API-session exchange (scope,
  first-party, bad and revoked tokens, revoked sessions, shadow users),
  loopback-on-any-port and https redirects, the consent rule for `txwtf.api`,
  CORS preflights and the device-poll rate-limit tier. The federated
  end-to-end cases (a peer's user signing in through the broker with
  code+PKCE and with the device grant) are in `tests/test_federated_auth.py`.
