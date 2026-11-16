<!--
Onboarding guide for putting "Sign in with tx.wtf" on WordPress sites.

Written against the provider as deployed on 2026-08-18. The single fact that
shapes everything here: tx.wtf mandates PKCE S256 with no per-client opt-out
(txwtf/api/oidc.py:597), and no released WordPress OIDC plugin sends it. The
shim below is therefore not optional.
-->

# Onboarding "Sign in with tx.wtf" — atxcf.club, 0rb.net, flatcoiners.com

## 0. The PKCE answer, up front

**No released WordPress OIDC plugin sends PKCE, and tx.wtf refuses every authorization request without it.** You must ship a small must-use plugin that adds PKCE. There is no provider-side opt-out: `txwtf/api/oidc.py:596-612` rejects any `/oauth/authorize` where `code_challenge` fails `^[A-Za-z0-9_-]{43}$` **or** `code_challenge_method != "S256"`, and `txwtf/core/oidc_flow.py` re-enforces it at both issue and exchange. Grep finds no `require_pkce`/`skip_pkce`/per-client flag. Without the shim, 100% of logins bounce back to WordPress with `error=invalid_request&error_description=PKCE S256 code_challenge required`.

---

## 1. Plugin choice

**OpenID Connect Generic Client (oidc-wp / daggerhart), pinned `>= 3.11.3`**, plus one shared mu-plugin (`txwtf-sso.php`) providing PKCE + group→role mapping + deny-by-default + profile/avatar sync.

Why: it is the only actively maintained, wordpress.org-distributed generic OIDC *relying party* that does discovery, verifies ID token signatures against JWKS, and exposes the two filters needed to bolt PKCE on without forking. Version floor is security-driven — 3.11.0 was the release that added JWKS signature verification (everything ≤ 3.10.x accepted forgeable ID tokens) and fixed an open redirect; CVE-2025-13730 (stored XSS via shortcode) affects ≤ 3.10.0.

Rejected: **miniOrange OAuth SSO** (PKCE is a paid tier; CVE-2025-9485 was an unauthenticated-signature auth bypass; dynamic callback URL is incompatible with byte-exact matching). **Nextend Social Login** (no generic OIDC provider exists). **WP OAuth Server / miniOrange OAuth Server / Keystone OIDC** (these make WordPress the *provider* — wrong direction). **nicko170/wp-openid** (does PKCE correctly, but ~7 stars, not on wordpress.org, no role mapping — keep as a reference implementation only).

### The mu-plugin PKCE shim (drop in `wp-content/mu-plugins/txwtf-sso.php` on all three sites)

```php
add_filter( 'openid-connect-generic-auth-url', function ( $url ) {
    $verifier  = rtrim( strtr( base64_encode( random_bytes( 32 ) ), '+/', '-_' ), '=' );
    $challenge = rtrim( strtr( base64_encode( hash( 'sha256', $verifier, true ) ), '+/', '-_' ), '=' );
    if ( 43 !== strlen( $challenge ) ) { return $url; }   // fail loudly, not silently
    $q = []; parse_str( (string) parse_url( $url, PHP_URL_QUERY ), $q );
    if ( empty( $q['state'] ) ) { return $url; }
    set_transient( 'txwtf_pkce_' . md5( $q['state'] ), $verifier, 300 );
    return $url . '&code_challenge=' . rawurlencode( $challenge ) . '&code_challenge_method=S256';
}, 10, 1 );

add_filter( 'openid-connect-generic-alter-request', function ( $request, $operation ) {
    // Key off grant_type rather than the $operation string: the literal has
    // moved between plugin releases, grant_type has not.
    if ( ! isset( $request['body']['grant_type'] ) ||
         'authorization_code' !== $request['body']['grant_type'] ) { return $request; }
    $state = isset( $_GET['state'] ) ? sanitize_text_field( wp_unslash( $_GET['state'] ) ) : '';
    $v = $state ? get_transient( 'txwtf_pkce_' . md5( $state ) ) : false;
    if ( $v ) { $request['body']['code_verifier'] = $v; delete_transient( 'txwtf_pkce_' . md5( $state ) ); }
    return $request;
}, 10, 2 );
```

The 43-char assertion is not decoration: a padded/`+//`-flavoured base64 digest fails the provider's shape regex and produces an error identical to sending no PKCE at all. That is the single most likely bug in a hand-written shim.

---

## 2. Redirect URIs — register byte-for-byte, one per site

Default (plugin's "Alternate Redirect URI" checkbox **off**):

```
https://atxcf.club/wp-admin/admin-ajax.php?action=openid-connect-authorize
https://0rb.net/wp-admin/admin-ajax.php?action=openid-connect-authorize
https://flatcoiners.com/wp-admin/admin-ajax.php?action=openid-connect-authorize
```

If you tick "Alternate Redirect URI" instead, the literal becomes `https://<site>/openid-connect-authorize`. You may register both literals on one client (each is a separate exact entry) so you can toggle without re-registering.

Query strings are fine — `validate_redirect_uri` rejects wildcards, fragments, control chars, line breaks and non-loopback `http`, not query strings. There is **no PATCH/PUT on `/admin/oidc/clients`**: a typo means delete + re-register, which revokes every token, withdraws every consent, and issues a new `client_id`/`client_secret`. Get it right the first time.

Before registering, confirm on each host that WP's `siteurl`/`home` are stored as `https` and that the proxy sets `X-Forwarded-Proto` (pin `WP_HOME`/`WP_SITEURL` and set `$_SERVER['HTTPS']` from the header in `wp-config.php`). Behind a TLS terminator WordPress will otherwise build `http://…`, which never matches. Same trap for www vs apex. Read the actual `redirect_uri` off the wire before you commit.

---

## 3. Register the three clients on tx.wtf

Requires an admin JWT for a user holding `PermissionCode.OIDCClientAdmin`. Repeat per site; **save each `client_secret` immediately — it is shown once and only its hash is stored.**

```bash
curl -sX POST https://tx.wtf/admin/oidc/clients \
  -H "Authorization: Bearer $ADMIN_JWT" \
  -H "Content-Type: application/json" \
  -d '{
        "client_name": "atxcf.club",
        "redirect_uris": ["https://atxcf.club/wp-admin/admin-ajax.php?action=openid-connect-authorize"],
        "scopes": "openid profile email groups",
        "is_confidential": true
      }'
```

…and the same for `0rb.net` and `flatcoiners.com` with their own URIs.

- `client_name` is rendered verbatim on the consent screen ("Authorize atxcf.club") — use the domain, never `wp1`.
- **Scopes: exactly `openid profile email groups`. Do not grant `offline_access`.** The WP plugin's need for tx.wtf ends at the code exchange; a refresh token would be a 30-day offline credential sitting in `wp_usermeta`, and rotation-with-reuse-detection will revoke whole token families on any concurrent refresh or restored DB backup. The scope allow-list is absolute, so a fully compromised site asking for `offline_access` gets `invalid_scope` — a control the attacker cannot edit around, unlike a plugin setting.
- **Three separate confidential clients, never one shared.** Every containment lever (rotate-secret, delete, per-user consent withdrawal, scope grant, audit attribution) is client-scoped. A shared client turns each lever into a three-site outage, and makes consent to one site silent consent to all three.
- Omit `backchannel_logout_uri` unless you actually write the receiver (see §6). It is validated for SSRF at registration and re-resolved through `net_guard` at delivery.

Staging gets its own client, never an extra URI on the production one.

---

## 4. Plugin settings, field by field

Settings → OpenID Connect Client, identical on all three except client credentials.

| Field | Value |
|---|---|
| Quick Setup / Import from Discovery | `https://tx.wtf/.well-known/openid-configuration` → Load Configuration |
| Login Type | OpenID Connect button on login form |
| Client ID | from §3, per site |
| Client Secret Key | from §3, per site |
| OpenID Scope | `openid profile email groups` |
| Login Endpoint URL | `https://tx.wtf/oauth/authorize` |
| Userinfo Endpoint URL | `https://tx.wtf/oauth/userinfo` |
| Token Validation Endpoint URL | `https://tx.wtf/oauth/token` |
| End Session Endpoint URL | `https://tx.wtf/oauth/logout` |
| JWKS URI | `https://tx.wtf/.well-known/jwks.json` (must stay populated — 3.12.0 removes the insecure fallback) |
| Issuer | `https://tx.wtf` — no trailing slash |
| Identity Key | `preferred_username` |
| Nickname Key | `preferred_username` |
| Email Formatting | `{email}` |
| Display Name Formatting | `{name}` |
| Identify with User Name | **off** (link by claim, not WP username) |
| Link Existing Users | **off** after the one-time bootstrap — the plugin does not check `email_verified`, and tx.wtf defaults it to `False`, so email-linking is an admin-takeover path |
| Create user if does not exist | **on** (gated by the deny-by-default filter in §5) |
| Redirect Back to Origin Page | on |
| Enable Refresh Token | **off** |
| Alternate Redirect URI | off (unless you registered that literal) |
| Enable Logging | **on** initially — the real `error_description` only appears here |

Also, on each site:
- Settings → General → New User Default Role = **Subscriber** (so a mapping failure fails to the floor).
- `wp-config.php`: `DISALLOW_FILE_EDIT` and `DISALLOW_FILE_MODS` — converts "attacker reached the admin group" from RCE into recoverable vandalism.
- `auth_cookie_expiration` filter → 8 hours. Claims are a snapshot; with no refresh tokens a demoted admin otherwise keeps administrator for the 2-day (or 14-day "remember me") WP session. Re-auth is near-invisible once a tx.wtf session exists.
- Keep **one local break-glass administrator per site**, excluded from SSO sync, long unique password + 2FA. Record it before onboarding, not after the first lockout.
- Exclude the callback URI from full-page/CDN caching, and whitelist it in any security plugin that blocks unauthenticated `admin-ajax.php`.

---

## 5. Groups and role mapping

The `groups` claim is a list of the names of every tx.wtf group the user belongs to (`_user_group_names()` in `oidc_flow.py`). tx.wtf ships **two built-in groups**, defined in `txwtf/core/defaults.py`:

| Built-in group | Who is in it | `defaults.py` |
|---|---|---|
| `user` | **every** registered account — the default group joined at registration | `DEFAULT_USER_GROUP` |
| `root` | tx.wtf administrators | `DEFAULT_ADMIN_GROUP` |

### The default mapping (what the shipped mu-plugin does)

The `txwtf-sso.php` mu-plugin (≥ 1.2.0) maps the two built-in tx.wtf groups out of the box — `root` → WordPress **administrator** and `user` → **subscriber** — plus optional `wp-*` override groups:

```php
function txwtf_sso_role_map(): array {
    return apply_filters( 'txwtf_sso_role_map', array(
        'root'          => 'administrator',
        'wp-admin'      => 'administrator',  // optional override groups, below
        'wp-editor'     => 'editor',
        'wp-author'     => 'author',
        'wp-subscriber' => 'subscriber',
        'user'          => 'subscriber',     // baseline: every registered account
    ) );
}
```

First match wins in map order, so the map itself expresses precedence: `user` is listed last, so a user in both `root` and `user` gets administrator, and a `wp-editor` gets editor rather than being knocked down to subscriber.

**`user` → subscriber is open registration.** `user` is the default group every self-registered tx.wtf account joins, so this mapping admits anyone who can register at tx.wtf onto the site as a subscriber. That is the intended posture for these deployments — tx.wtf identities are the site's membership. Subscriber is a foothold, not a read-only tier (a large share of WP plugin CVEs are gated at subscriber+), so keep the site's plugins patched. If a particular site instead wants **deny-by-default**, drop the `user` row via the `txwtf_sso_role_map` filter so an unmapped account gets no role at all.

**Cross-site coupling of `root`.** Because `root` is a single global group, mapping it to administrator makes every tx.wtf root user an administrator on *every* site running this shim. That is usually what you want — root is the trusted-superuser tier — but it is coupling: there is no "admin on atxcf.club only" among the built-in groups. If you need that, use the optional override groups next.

### Optional: finer-grained override groups

For roles below administrator, or to scope admin to one site, create custom groups on tx.wtf (`POST /group/`, requires `PermissionCode.GroupCreate`) and map them. The shipped map already recognises the unqualified `wp-editor` / `wp-author` / `wp-subscriber`; for per-site scoping, use site-qualified names and extend the map via the filter:

```bash
curl -sX POST https://tx.wtf/group/ \
  -H "Authorization: Bearer $ADMIN_JWT" -H "Content-Type: application/json" \
  -d '{"group_name":"atxcf-club-editor","description":"WordPress editor on atxcf.club",
       "permissions":[],"add_creator_to_group":false}'
```

| Example tx.wtf group | WP role |
|---|---|
| `root` (built-in) | administrator (all sites) |
| `wp-editor` / `atxcf-club-editor` | editor |
| `wp-author` / `atxcf-club-author` | author |
| `wp-subscriber` / `atxcf-club-member` | subscriber |

Grant membership with `POST /group/user` — body `{"group_id": <id>, "user_id": <id>, "is_group_admin": false}`. Leave `permissions` empty: these groups are labels for WordPress, not tx.wtf capability grants. **Do not create a cross-site `staff-admin`** — one grant giving administrator on all three is exactly the coupling the separate-client decision exists to avoid.

### Optional: additive group roles (≥ 1.3.0)

The map above yields **one** primary role and applies it with `set_role()`, which replaces every role the user holds. WordPress users can hold several roles, though (`wp user add-role`), and a site may want an extra role alongside the primary one — a `staff` role that gates a page, a `beta` role that switches a feature on — without disturbing who is an editor or a subscriber. That is what the `txwtf_sso_group_roles` filter is for. It is empty by default; a site opts in by mapping tx.wtf group names to **additional** WordPress roles:

```php
add_filter( 'txwtf_sso_group_roles', function () {
    return array(
        'staff'        => 'staff',  // tx.wtf group => WP role (the role must exist on the site)
        'beta-testers' => 'beta',   // several groups may name the same role
    );
} );
```

On every login, after the primary sync:

| Claim / state | What the sync does |
|---|---|
| A mapped group is in `groups` and the user lacks the role | `add_role()` it, and record it as **sync-granted** in the per-site usermeta key `<prefix>txwtf_sso_group_roles` (`wp_txwtf_sso_group_roles` on a single site) |
| A mapped group is in `groups` and the user already held the role by hand | Nothing — it stays a **hand grant** (the sync never takes over a grant it did not make) |
| No mapped group is left in `groups`, role is sync-granted | `remove_role()` it and drop it from the record |
| No mapped group is left in `groups`, role is hand-granted | Kept. The sync never removes a role an admin gave by hand |
| The primary role changed | If the user holds an additive role, `set_role()` is not used: every other role is `remove_role()`d and then the new primary role is `add_role()`d, so the additive roles are never off the account, even if the login dies halfway (≥ 1.3.1; 1.3.0 wiped them with `set_role()` and put them back afterwards). The rows above then apply. WordPress fires `remove_user_role` / `add_user_role` for this, not `set_user_role`. If the user holds no additive role, `set_role()` runs exactly as in 1.2.0 |
| No group maps to a primary role | The account loses its other roles but never its additive ones: those are left in place rather than wiped and put back, so a steady-state login writes nothing. If it holds no additive role, `set_role('')` runs exactly as in 1.2.0. The rows above still apply: hand-granted additive roles are **kept**; sync-granted ones **follow the claim** (kept or added while a mapped group is present, removed once it is gone). So an additive role can be an account's only role — a deny-by-default site that wants unmapped accounts kept out entirely must enforce that with `openid-connect-generic-user-login-test`, exactly as it must for the primary map |
| The role is `administrator`, or holds `manage_options`, `promote_users`, `edit_users`, `activate_plugins`, `install_plugins`, `install_themes`, `edit_plugins`, `edit_themes` or `unfiltered_html` | Always refused and logged, whatever `txwtf_sso_role_map` names. Each of these is enough to take the site over, so such a role never sits outside the single-primary-role model |
| The role is also a value of `txwtf_sso_role_map` (e.g. `editor`) | Refused and logged. Primary roles are replace-never-add; letting the additive map add one would let privilege ratchet up. Use a dedicated role |
| A role the sync granted is refused **later** (it gained one of the capabilities above, or `txwtf_sso_role_map` now names it) | Never granted again, but the existing grant still follows the claim: once none of the groups that map to it is in `groups`, it is removed and its record dropped, logged as `removed group role <role> (no <groups> group in the claim; role refused for new grants)` (≥ 1.3.1; 1.3.0 kept such a role for good, just when it had become dangerous). It is not removed if it is the user's primary role. While one of its groups is still in `groups` it is kept as it is |
| The role does not exist on the site (`get_role()` is null) | Skipped and logged; its sync-granted record is kept, so a briefly missing role is not later mistaken for a hand grant |
| A role was removed from the filter | Its record is kept for as long as the user still holds the role, so an entry missing for a login or two does not turn sync grants into permanent hand grants: when the entry comes back, the role again follows the claim. Once the user no longer holds the role, the record is dropped (and logged), since a stale record could later make a hand grant of the same role look removable |
| A claim member that is not a string (`true`, `1`, `1.0`, `false`, `null`) | Never matches a group, as in the primary map: `true` does not match a group named `'1'` |
| A map entry with an empty group name, or a list-shaped filter value such as `array( 'staff' )` (a slip for `array( 'staff' => 'staff' )`) | The entry, or for a list the whole filter, is ignored and logged |

Every role change is logged (`txwtf-sso: user <login>: granted|restored|removed group role ...`), and so is every dropped record (`txwtf-sso: user <login>: dropped the sync-granted record of role ...`), so a change in how a grant is classified can be audited. Only the `groups` claim handed to the login hook is read, so the rule is the same whichever issuer produced the claim. With the filter empty, none of this runs: no usermeta is read or written and the primary sync behaves exactly as in 1.2.0.

The record is per site because roles are: WordPress keeps them under the per-site `<prefix>capabilities` key, while plain usermeta is shared by every site of a multisite network (and by installs sharing `CUSTOM_USER_META_TABLE`), and the mu-plugin runs on all of them. A shared record would let one site's grant make another site's hand grant removable, and let the first site to revoke a role clear the record the other sites still need.

Revocation is still claim-driven, which is why this does not break rule 1 below: a role the sync granted is removed as soon as its group leaves the claim. The one thing to remember is that a **hand** grant is invisible to the sync — offboarding someone on tx.wtf does not remove a role an admin added by hand. To hand an existing hand grant over to the sync, remove the role by hand; the next login with the group present re-grants it as sync-granted.

Two things that catch people:
- **Saving a profile drops extra roles.** WordPress's profile screen and the bulk "Change role to…" action keep only one role (core calls `set_role()`), so they strip a hand-granted additive role. Grant and re-grant hand roles with `wp user add-role <login> <role>`; a sync grant simply comes back at the user's next login.
- **A sync grant stays sync-managed.** `wp user add-role` does nothing for a role the user already holds, so a role the sync granted is still in the record and is removed when the group leaves the claim. To keep it for good, also delete the record: `wp user meta delete <login> <prefix>txwtf_sso_group_roles` (e.g. `wp_txwtf_sso_group_roles`).

Mapping rules that carry the security weight, in the same mu-plugin:

1. **Replace, never add** — for the primary role: on every login every other role goes when it is applied, or demotions never propagate and privilege only ratchets up. That is `$user->set_role($role)`, or, while the user holds an additive group role, `remove_role()` of each other role followed by `add_role($role)`, which leaves the account with the same roles. Only the opt-in additive group roles above add a role alongside the others, and only roles outside the primary map that cannot take the site over. The sync revokes them as soon as their group leaves the claim, including a role that was refused only after the sync granted it.
2. **Re-evaluate on every login**, not only at creation.
3. **Unmapped means no role** — a group with no map entry yields no role. These deployments deliberately map `user` → subscriber (open registration; see above), so the effective posture is "any registered tx.wtf account becomes a subscriber." A site that wants **deny-by-default** instead drops the `user` row and additionally enforces it with `openid-connect-generic-user-creation-test` (block creation) and `openid-connect-generic-user-login-test` (block login for existing users); gate on `$user_claim['email_verified']` there too, and return a flat "not authorized for this site" page that does not leak whether the tx.wtf account exists. Either way, remember subscriber is a foothold (a large share of WP plugin CVEs are gated at subscriber+), not a read-only tier — keep plugins patched.
4. Role sync itself goes in `openid-connect-generic-update-user-using-current-claim( $user, $user_claim )`, reading `$user_claim['groups']`, highest-privilege-first, stop at first match.
5. Store `sub` in usermeta at first login and key subsequent logins on it. `sub` is the numeric tx.wtf user id as a string — stable and identical across clients (no pairwise subjects), which makes it the correct linking key, but it makes ugly usernames, so keep it in meta rather than as `identity_key`. It is also a small sequential integer, so never reflect it into page output.
6. Verify all four hook names against the installed 3.11.3 build before shipping — they have moved between releases.

Be aware: the `groups` claim is a **single global list** with no per-client filtering (`_user_group_names()` returns every group the user holds). atxcf.club learns who is `flatcoiners-admin`. Keep group names non-revealing — never encode a codename, customer, or employment status in one.

---

## 5.5 Profile and avatar sync

The same `txwtf-sso.php` mu-plugin (≥ 1.2.0) pulls the tx.wtf identity's profile into WordPress on **every** login, so a changed avatar, bio, or renamed account propagates rather than freezing at first login. What flows, and why each needs the shim:

| tx.wtf → claim | WordPress field | Why the shim is required |
|---|---|---|
| avatar (`picture`) | avatar shown everywhere | WordPress core has no remote-avatar concept — it renders Gravatar from the email hash and ignores `picture`. The shim stores the URL and overrides `get_avatar_data` (the one choke point behind `get_avatar()` and `get_avatar_url()`). |
| `given_name` / `family_name` | first / last name | daggerhart's native mapping has moved between releases; the shim sets them unconditionally and falls back to splitting `name`, so the result doesn't depend on the plugin build. |
| `txwtf_description` | bio (usermeta `description`, the "Biographical Info" field) | Private claim — no OIDC standard claim covers a free-text bio, so nothing reads it without the shim. Only written when tx.wtf has a non-empty bio; an existing WP-authored bio is left alone rather than blanked, matching how first/last name behave. |
| `name` | display name | Handled by the plugin's **Display Name Formatting** `{name}` (§4) — no shim code. |
| `preferred_username` | nickname / username | Handled by the plugin's Nickname/Identity keys (§4). |

Provider-side facts that shape this:

- **The `picture` URL is absolute and resolved like the UI resolves it.** `build_userinfo` calls `resolve_user_avatar_url()` — uploaded avatar (`avatar_file_id` → `UserFile`) first, then legacy `avatar_url`, then the configured default avatars — and rewrites a root-relative `/uploads/...` path to `https://<issuer>/uploads/...` so a cross-origin RP can fetch it. An already-absolute S3/CDN `public_url` is passed through unchanged.
- **The avatar host must serve the image publicly.** tx.wtf serves uploads from a public static mount; `Content-Disposition: attachment` on those responses does **not** stop a browser rendering them inside an `<img>` (that header only governs top-level navigations and `<a download>`), and cross-origin `<img>` display needs no CORS. The proof it works: the same URL renders in the tx.wtf SPA.
- **Only an `https` `picture` is trusted.** The shim runs `esc_url_raw($picture, ['https'])` before storing it — the value is reflected into an `<img src>` for every visitor who sees that user, so a non-https or malformed value is dropped back to Gravatar rather than trusted.
- **`txwtf_description` is truncated to 500 chars provider-side.** `User.description` allows up to 10240 chars; a full bio embedded in an ID token risks blowing past header/URL size limits (an ID token can end up as `id_token_hint` on RP-initiated logout, which travels in a query string). An RP that wants the full bio should read the tx.wtf profile directly. The shim writes it through `sanitize_textarea_field()`, not `sanitize_text_field()`, so line breaks in the bio survive.

After editing `txwtf-sso.php`, redeploy it to `wp-content/mu-plugins/` on every site — must-use plugins are not auto-updated, and there is no admin UI to bump them.

---

## 6. Provider changes required

**No code changes are required for login to work.** The three things below are operator actions on tx.wtf, not patches. (Profile/avatar sync — §5.5 — *did* take one provider change: `build_userinfo` now emits an absolute `picture` resolved from uploaded avatars, `given_name`/`family_name`, and a truncated `txwtf_description` bio claim. That change is in the tree; confirm your deployed build is dated ≥ 2026-08-21.)

1. **Rate-limit exemption — do this before launch, it is a blocker.** `/oauth/token` POST resolves to tier `auth_strict` = 10 requests / 60s, keyed on the **requester's IP**, which for a server-to-server code exchange is the WordPress host's egress address. All logins for a site share one 10/min budget; if the three sites share a box or NAT, all three share it, and `/oauth/revoke`, `/oauth/introspect`, `/user/login` and `/oauth/authorize/login` share the same bucket. The 11th login in a minute gets a 429 JSON body no plugin understands. Add the WP egress IPs to `TXWTF_RATE_LIMIT_EXEMPT_IPS` (this exempts hosts you operate from a credential-stuffing control, and no password check happens at `/oauth/token`), or give the sites distinct egress addresses. Note the startup log warns while that variable is non-empty.
2. **`post_logout_redirect_uris` is write-nowhere via API.** `OIDCClientCreate` has no field for it, `register_oidc_client()` has no parameter, dynamic registration has none — only the read model exposes it. If you want RP-initiated logout to return the user to the site rather than tx.wtf's hardcoded "Signed out" page, you must `UPDATE oidcclient SET post_logout_redirect_uris = '<uri>' WHERE client_id = '…'` directly, per `docs/OIDC.md`. Token revocation at logout additionally needs a signed `id_token_hint`; a bare `client_id` gets the redirect only.
3. **Keep `TXWTF_OIDC_REGISTRATION_TOKEN` unset.** Three known RPs need no dynamic registration, and while unset the endpoint is absent from discovery rather than advertised-and-refusing.

Optional, only if you want single-logout: **back-channel logout requires ~80 lines you write yourself** — daggerhart has no logout-token receiver at all. Note that `propagate_backchannel_logout` fires from exactly one caller, the `/oauth/logout` handler (`txwtf/api/oidc.py:1295`). Disabling an account, deleting a client, rotating a secret and revoking a token emit **nothing**. So off-boarding is: disable at tx.wtf **and** destroy WP sessions per site (`WP_Session_Tokens::get_instance($uid)->destroy_all()`, or `wp config shuffle-salts` for a full compromise). Write that runbook down now; nobody derives it under pressure. The cheap win first is RP-initiated logout: point each site's logout link at `https://tx.wtf/oauth/logout` with `id_token_hint` + `post_logout_redirect_uri` (which needs item 2).

---

## 7. First-login failure modes

| Symptom | Cause | Fix |
|---|---|---|
| Instant bounce to WP with a generic "authentication failed"; log shows `error=invalid_request` / "PKCE S256 code_challenge required" | Shim not loaded, `state` not found in the auth URL, or challenge is 44 chars / contains `+` `/` `=` | Assert `strlen($challenge)===43`; strip padding, `strtr('+/','-_')` |
| Authorize succeeds, then `400 invalid_grant` "PKCE verification failed" at the token step | `code_challenge_method` omitted — `_params_from` defaults it to `S256`, so a plain 43-char challenge passes authorize and dies one endpoint later | Always send `code_challenge_method=S256` explicitly |
| Redirect back with `error=invalid_scope` and **no** `error_description` | Scope box contains anything outside `openid profile email groups` (e.g. `offline_access`, `address`, `roles`) — subset check, any extra fails the whole request | Set the scope field to exactly the registered scopes |
| Raw JSON 400 rendered on a tx.wtf page, no redirect back | Unknown `client_id`, unregistered `redirect_uri`, or an over-length param (state 512, redirect_uri 1024, scope 512, client_id 64) — checked before the client resolves | Compare the wire `redirect_uri` byte-for-byte with what you registered; check www/apex, trailing slash, `http` from proxy |
| Login works from one host, fails from another; or works then breaks after a canonical redirect | `admin_url()` producing `http://` behind TLS termination | Pin `WP_HOME`/`WP_SITEURL`, trust `X-Forwarded-Proto` |
| Intermittent, unreproducible `invalid_grant` | Authorization codes live **60 seconds** (`AUTHORIZATION_CODE_TTL_SECONDS`); slow host, outbound proxy, cached callback, or NTP drift | Check clock sync; exclude the callback from caching. Note plugin `state_time_limit` defaults to 180s, so state outlives the code |
| Works for the first few users, then `429` with `{"detail":"Too many requests…"}` | `auth_strict` on the WP egress IP | §6 item 1 |
| User authenticates but lands on "not authorized for this site" | No mapped group — working as designed. The built-in `user` group is deliberately unmapped, so an ordinary account with no other group gets no role | For an admin, add them to the `root` group on tx.wtf; for a lesser role, add them to (and map) a custom group per §5 |
| A tx.wtf admin isn't a WordPress admin | The `root`→administrator mapping needs `txwtf-sso.php` ≥ 1.2.0; older builds mapped only the (never-created) `wp-*` groups, so nobody matched | Update the mu-plugin to ≥ 1.2.0 and confirm the client requests the `groups` scope |
| An extra role an admin added (`wp user add-role`) vanishes after the user's next login | The primary sync's `set_role()` replaces every role whenever the mapped role changes or no group maps | Ship `txwtf-sso.php` ≥ 1.3.0 and list the role in `txwtf_sso_group_roles` (§5); roles named there survive the primary sync |
| Roles never change after a tx.wtf group edit | Claims are an authorization-time snapshot; no refresh tokens; 2–14 day WP session | 8-hour `auth_cookie_expiration` |
| Confused first-time visitor | tx.wtf's login page says "Sign in to tx.wtf", asks for **Username** (not email), and has **no** create-account and **no** forgot-password link. Consent lists raw scope tokens (`openid`, `profile`, `email`, `groups`) with no descriptions | Pre-create tx.wtf accounts, or put a "you need a tx.wtf account" note next to the login button. Consent is remembered per client per scope set, so this is first-run only |
| Avatars don't appear | The provider now emits an absolute `picture` resolved the same way the tx.wtf UI resolves it (uploaded avatar via `avatar_file_id`, then legacy `avatar_url`, then the configured defaults), but WordPress core renders Gravatar from the email hash and ignores `picture` entirely | Ship `txwtf-sso.php` ≥ 1.1.0 — it stashes `picture` in usermeta and overrides `get_avatar_data`. Confirm the provider is on a build dated ≥ 2026-08-20 (earlier builds read only `avatar_url`, so an uploaded avatar produced no claim). The avatar host must be publicly fetchable and send an `image/*` content-type — it is, since the same URL renders in the tx.wtf SPA |
| First/last name empty | Older provider builds emitted only `name`. Current builds also emit `given_name`/`family_name` (a best-effort split of the single display name: first token → given, remainder → family) and `zoneinfo` (from `User.timezone`). Still absent: `azp`, `sid`, `jti`, `roles`, `updated_at` | `txwtf-sso.php` ≥ 1.1.0 writes first/last from those claims, falling back to splitting `name`; nothing to configure |
| `401 invalid_client` at the token endpoint with a secret you know is right | Basic header takes precedence over body credentials and is `partition(':')`-decoded with no percent-decoding | Switch the plugin to `client_secret_post` |
| Verification fails right after a key rotation | tx.wtf publishes multiple `kid`s during a 24h grace window | Confirm the plugin's JWKS path selects by `kid`; test a rotation before go-live |

Two more, from provider behaviour rather than misconfiguration: the plugin sends no `nonce` and tx.wtf treats it as optional — **do not add one in the shim** unless you also verify the plugin's validation path, or you will trade a working login for a validation mismatch. And `/oauth/userinfo` is GET-only with `Authorization: Bearer` only (no `?access_token=`), and the access token is an opaque `secrets.token_urlsafe(32)`, not a JWT — anything that tries to decode it for claims fails.
