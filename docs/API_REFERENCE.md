# TX.WTF API Reference

## Overview

The TX.WTF API is a REST API built with FastAPI. All authenticated endpoints require a JWT token in the Authorization header.

## Base URL

Default: `http://localhost:8086`

## Authentication

### JWT Token

Include in header:
```
Authorization: Bearer <token>
```

### Login

```http
POST /user/login
Content-Type: application/json

{
    "username": "string",
    "password": "string",
    "expire_delta": 3600   // optional, seconds
}
```

Response:
```json
{
    "user": { "id": 1, "username": "string", "...": "..." },
    "token": "eyJ...",
    "expires": "2026-09-06T12:00:00",
    "session_uuid": "...",
    "force_password_change": false
}
```

#### Email second factor (opt-in)

If the account has **Require an emailed code when signing in** turned on
(`login_2fa_email_enabled`, see [Update User](#update-user)) and its email
address is verified, a correct password does **not** return a token. A 6-digit
code is emailed and the response is a challenge instead — no user object, no
token:

```json
{
    "two_factor_required": true,
    "method": "email",
    "challenge": "Q9mUj4Z1x0bR7nVt2LcYw8sDp3HkGfA5",
    "expires_in": 300
}
```

Finish the login with the challenge handle and the emailed code:

```http
POST /user/login/2fa
Content-Type: application/json

{
    "challenge": "Q9mUj4Z1x0bR7nVt2LcYw8sDp3HkGfA5",
    "code": "123456"
}
```

On success the response is identical to a normal login (token, user,
`session_uuid`, ...), and the token lifetime is the `expire_delta` given at
the password step. The code is single-use, expires after 5 minutes and is
burned after 5 wrong guesses; a wrong, expired, burned, reused or unknown
challenge all answer `400` with the same generic message (`Invalid or expired
sign-in code`). Submitting the password again issues (and emails) a fresh
code and invalidates the previous one. If the code email cannot be sent the
password step answers `400` rather than a challenge.

Both `/user/login` and `/user/login/2fa` are on the `auth_strict` rate-limit
tier; see [RATE_LIMITING.md](RATE_LIMITING.md).

#### Signing in with OIDC (no password)

```http
POST /user/login/oidc
Authorization: Bearer <access token from this deployment's OIDC provider>
Content-Type: application/json

{"expire_delta": 3600}   // optional body; at most 30 days
```

For first-party apps (native, terminal, browser) and for users with no local
password, such as people signed in from a peer instance. The access token must
carry the `txwtf.api` scope, which only first-party clients can obtain. The
response is identical to a normal login. `401` for an unknown, expired or
revoked token, `403` for one without the scope or from a client that is not
first-party. See [OIDC.md](OIDC.md#native-terminal-and-browser-apps-signing-in-to-the-api).

#### Signing in as a guest (a device key, no account)

A client with no account signs in by proving it holds an Ed25519 device key
([CALLS_AND_GUESTS.md](roadmap/CALLS_AND_GUESTS.md), C1a):

```http
POST /guest/challenge
```
```json
{"challenge": "<32 random bytes, base64url>", "expires_in": 60}
```

```http
POST /guest/login
Content-Type: application/json

{
    "device_key": "<Ed25519 public key, base64url>",
    "challenge": "<the challenge>",
    "signature": "<Ed25519 signature, base64url>"
}
```

The signature is over `"txwtf-guest-v1\0"`, this instance's base URL (its
OIDC issuer, `https://<home domain>`), a NUL byte, and the challenge text as it
was handed out. The response is identical to a normal login, with
`user.is_guest` true; the session lasts at most 24 hours (the default), and the
client signs a new challenge to renew it. A challenge is good once. A bad,
reused or expired challenge or signature answers `401` (`GuestLoginRefused`),
whichever it was; `403` (`GuestsDisabled`) when the `guests.enabled` setting is
off. The same key is always the same guest on this instance.

A guest session may use only the routes made for guests: its own record,
sessions and status, `/ws/ticket`, the DMs it is in and starting a 1:1 DM, DM
reactions, and blocking. Every other route answers `403` (`GuestNotAllowed`),
and a route with an optional login treats it as anonymous. A guest unused for
`guests.idle_days` (30) is removed with its 1:1 conversations and its messages.

`POST /guest/login/hub {"client_id": "..."}` signs a sublevels hub's NMDC
client in as the guest keyed by `hub:<client_id>`. Only a caller holding
`GuestLoginAsHub` may use it. It isn't charged `guest_create`: its caller is the
hub's own service account, which signs every NMDC client in from one address.

A guest has no wallet: it can't send a paid DM. Usernames starting `guest-`
are reserved for guests.

**Merging a guest into an account.** Send the guest's session token as
`guest_token` in the body of `/user/login`, `/user/login/2fa` or
`/user/login/oidc`. When `guests.offer_merge_on_signin` is on (the default),
the response carries
`"guest_merge": {"guest": {"id", "username", "name"}, "conversations": N, "blocks": N}`.
If the user agrees, the guest's device signs a fresh challenge (exactly as for
`/guest/login`), and under the account's new session:

```http
POST /guest/merge
Authorization: Bearer <account token>
Content-Type: application/json

{"guest_token": "<the guest's token>", "challenge": "...", "signature": "..."}
```

The guest's 1:1 conversations (folded into the account's own conversation with
the same person, where there is one), its group conversations and its blocks
move to the account, a block of the guest becomes a block of the account, and
the guest is removed, all in one transaction. Both sessions must be live, and
the signature is required so that a guest token alone can't make a guest part
of an account. A hub's guest has no device key, so it isn't offered a merge.

### Logout

```http
POST /user/logout
Authorization: Bearer <token>
```

---

## User Endpoints

### Register

```http
POST /user/register
Content-Type: application/json

{
    "username": "string",
    "password": "string",
    "verify_password": "string",
    "name": "string",
    "email": "string"
}
```

### Get Current User

```http
GET /user
Authorization: Bearer <token>
```

### Get User by ID

```http
GET /user?user_id=1
Authorization: Bearer <token>
```

**Permissions**: `UserRead`, `UserReadAsGroup`, or `UserReadSelf`

### Update User

```http
PUT /user?user_id=1
Authorization: Bearer <token>
Content-Type: application/json

{
    "name": "string",
    "email": "string",
    "description": "string",
    "header_text": "string",
    "avatar_url": "string",
    "enabled": true,
    "password": "string"  // optional
}
```

**Permissions**: `UserWrite`, `UserWriteAsGroup`, or `UserWriteSelf`

Other optional fields: `notification_email_enabled` and
`login_2fa_email_enabled` (the emailed second factor at login, #16). Only the
account owner can set `login_2fa_email_enabled` to `true`, and only once
`email_verified` is true (`400` otherwise); an admin may set it to `false` for
another user as a recovery action but gets `401` trying to enable it for
someone else. The current value is returned on `GET /user/` and in the
`/user/update` response. Changing `email` resets `email_verified` and also
sets `login_2fa_email_enabled` to `false` (the second factor is never
enforced against an unverified address, so it is switched off rather than
left on but inert); the response reflects both, and the owner can enable it
again once the new address is verified.

### Get User Permissions

```http
GET /user/perms?user_id=1
Authorization: Bearer <token>
```

### Get User Groups

```http
GET /user/groups?user_id=1
Authorization: Bearer <token>
```

### List Users (Paginated)

```http
GET /user/list?offset=0&limit=20
Authorization: Bearer <token>
```

Optional filters: `username`, `name`, `email`, `email_domain`, `group_id`, `order_by`, `desc`

### Get Current User Status

```http
GET /user/status
Authorization: Bearer <token>
```

Response:
```json
{
    "user_id": 1,
    "username": "alice",
    "status": "online"
}
```

### Set Current User Status

```http
PUT /user/status
Authorization: Bearer <token>
Content-Type: application/json

{
    "status": "busy"
}
```

Valid status values: `online`, `busy`, `dnd`, `invisible`

Response:
```json
{
    "user_id": 1,
    "username": "alice",
    "status": "busy"
}
```

### Get User Status by Username

```http
GET /user/{username}/status
Authorization: Bearer <token>
```

Response:
```json
{
    "user_id": 2,
    "username": "bob",
    "status": "away"
}
```

Note: Returns `offline` for users with `invisible` status.

---

## Group Endpoints

### List All Groups

```http
GET /groups
Authorization: Bearer <token>
```

### Get Group

```http
GET /group?group_id=1
# or
GET /group?group_name=admins
Authorization: Bearer <token>
```

### Create Group

```http
POST /group
Authorization: Bearer <token>
Content-Type: application/json

{
    "group_name": "string",
    "description": "string"
}
```

### Delete Group

```http
DELETE /group?group_id=1
Authorization: Bearer <token>
```

### Get Group Members

```http
GET /group/members?group_id=1
Authorization: Bearer <token>
```

### Get Group Users (IDs only)

```http
GET /group/users?group_id=1
Authorization: Bearer <token>
```

### Add User to Group

```http
POST /group/add_user?group_id=1&user_id=2&is_group_admin=false
Authorization: Bearer <token>
```

### Remove User from Group

```http
DELETE /group/remove_user?group_id=1&user_id=2
Authorization: Bearer <token>
```

### Get Group Permissions

```http
GET /group/perms?group_id=1
Authorization: Bearer <token>
```

### Add Permission to Group

```http
POST /group/perm?group_id=1&perm_code=BankAccountTransfer
Authorization: Bearer <token>
```

### Remove Permission from Group

```http
DELETE /group/perm?group_id=1&perm_code=BankAccountTransfer
Authorization: Bearer <token>
```

---

## Bank Endpoints

### Get/Create Account by Name

```http
GET /bank/account?account_name=my_account
Authorization: Bearer <token>
```

Returns account ID (creates if doesn't exist).

### Get Account Name

```http
GET /bank/accounts/name?account_id=1
Authorization: Bearer <token>
```

### Set Account Name

```http
PUT /bank/accounts/name?account_id=1&account_name=new_name
Authorization: Bearer <token>
```

### Get User's Accounts

```http
GET /bank/accounts?user_id=1
Authorization: Bearer <token>
```

### Count Accounts

```http
GET /bank/accounts/count?user_id=1
Authorization: Bearer <token>
```

### Transfer

```http
POST /bank/transfer
Authorization: Bearer <token>
Content-Type: application/json

{
    "from_account_id": 1,
    "to_account_id": 2,
    "amount": "100.00",
    "currency_symbol": "ATXCC"
}
```

**Permissions**: `BankAccountTransfer`, `BankAccountTransferAsGroup`, or `BankAccountTransferAsUser`

### Get Balance

```http
GET /bank/balance?account_id=1&currency_symbol=ATXCC
Authorization: Bearer <token>
```

### Get Balances

```http
GET /bank/balances?account_id=1
Authorization: Bearer <token>
```

### Get Ledger

```http
GET /bank/ledger?account_id=1&currency_symbol=ATXCC
Authorization: Bearer <token>
```

### List Currencies

```http
GET /bank/currencies
Authorization: Bearer <token>
```

### Get Currency Details

```http
GET /bank/currency/details?currency_symbol=ATXCC
Authorization: Bearer <token>
```

**Permission**: `BankCurrencyGetDetails`

Response:
```json
{
    "symbol": "ATXCC",
    "description": "ATX Crypto Club Coin",
    "bank_balance": "-1000.00",
    "max_issuance": "1000000.00",
    "total_issued": "1000.00",
    "allow_issuance": true
}
```

### Get All Currencies Details

```http
GET /bank/currencies/details
Authorization: Bearer <token>
```

### Set Currency Max Issuance

```http
PUT /bank/currency/max_issuance
Authorization: Bearer <token>
Content-Type: application/json

{
    "currency_symbol": "ATXCC",
    "max_issuance": "5000000.00"
}
```

**Permission**: `BankCurrencySetMaxIssuance`

### Create Currency

```http
POST /bank/currency
Authorization: Bearer <token>
Content-Type: application/json

{
    "symbol": "ATXCC",
    "description": "ATX Crypto Club Coin",
    "max_issuance": "1000000.00"
}
```

**Permission**: `BankCurrencyCreate`

---

## Auth Endpoints

### List Sessions

```http
GET /auth/sessions?user_id=1
Authorization: Bearer <token>
```

### Deactivate Session

```http
PUT /auth/sessions/deactivate?session_uuid=<uuid>
Authorization: Bearer <token>
```

---

## Site Settings Endpoints

### Get Setting

```http
GET /site/setting?key=logo.url
Authorization: Bearer <token>
```

### Set Setting

```http
PUT /site/setting?key=logo.url&value=https://...
Authorization: Bearer <token>
```

### Specific Settings

```http
GET /site/logo
PUT /site/logo?logo_url=https://...

GET /site/logo_small
PUT /site/logo_small?logo_url=https://...

GET /site/default_avatar
PUT /site/default_avatar?avatar_url=https://...

# ... similar for other site settings
```

### Site Title and Description

The site title and description are configurable settings used throughout the application for branding.

**Setting Keys:**
- `site.title` - The site name (default: "tx.wtf")
- `site.description` - Site tagline/description (default: "carpe pecuniam")

```http
# Get site title
GET /site/setting?key=site.title
Authorization: Bearer <token>

# Set site title
PUT /site/setting?key=site.title&value=My%20Site%20Name
Authorization: Bearer <token>

# Get site description  
GET /site/setting?key=site.description
Authorization: Bearer <token>

# Set site description
PUT /site/setting?key=site.description&value=My%20Tagline
Authorization: Bearer <token>
```

**Permission**: `SiteSettingSet` required for modification

These settings are used in:
- Navigation bar (site title and description)
- Post permalink pages (page title, OpenGraph tags)
- Post embed pages (page title, "Open in [Site]" button)
- oEmbed responses (provider_name, title)
- Site info endpoint (`/social/site-info`)

---

## Invite Code Endpoints

Manage invite codes for invite-only registration.

### Get Invite-Only Mode (Public)

```http
GET /invite/mode
```

Response:
```json
{
    "enabled": true
}
```

### Set Invite-Only Mode (Admin)

```http
PUT /invite/mode
Authorization: Bearer <token>
Content-Type: application/json

{
    "enabled": true
}
```

**Permission**: `InviteOnlyModeSet`

### Validate Invite Code (Public)

```http
GET /invite/validate/{code}
```

Response:
```json
{
    "valid": true,
    "message": null
}
```

### List User's Invite Codes

```http
GET /invite/codes?include_inactive=false
Authorization: Bearer <token>
```

Response:
```json
{
    "codes": [
        {
            "id": 1,
            "code": "ABC123XY",
            "creator_user_id": 1,
            "max_uses": 5,
            "use_count": 2,
            "is_active": true,
            "created_at": "2024-01-01T00:00:00Z",
            "expires_at": null,
            "note": "Friends invite"
        }
    ],
    "total": 1
}
```

**Permission**: `InviteCodeRead`

### Create Invite Code

```http
POST /invite/codes
Authorization: Bearer <token>
Content-Type: application/json

{
    "max_uses": 5,
    "expires_at": "2024-12-31T23:59:59Z",
    "note": "Holiday invites"
}
```

All fields are optional. `max_uses: null` means unlimited.

**Permission**: `InviteCodeCreate`

### Get Invite Code Details

```http
GET /invite/codes/{code_id}
Authorization: Bearer <token>
```

**Permission**: `InviteCodeRead` (own codes) or `InviteCodeAdmin` (any code)

### Invalidate Invite Code

```http
DELETE /invite/codes/{code_id}
Authorization: Bearer <token>
```

**Permission**: `InviteCodeInvalidate` (own codes) or `InviteCodeAdmin` (any code)

### Reactivate Invite Code

```http
POST /invite/codes/{code_id}/reactivate
Authorization: Bearer <token>
```

**Permission**: `InviteCodeInvalidate` (own codes) or `InviteCodeAdmin` (any code)

### Get Invite Code Uses

```http
GET /invite/codes/{code_id}/uses
Authorization: Bearer <token>
```

Response:
```json
{
    "uses": [
        {
            "id": 1,
            "invite_code_id": 1,
            "user_id": 5,
            "used_at": "2024-01-15T10:30:00Z"
        }
    ],
    "total": 1
}
```

**Permission**: `InviteCodeRead` (own codes) or `InviteCodeAdmin` (any code)

### Get Invite Statistics

```http
GET /invite/stats
Authorization: Bearer <token>
```

Response:
```json
{
    "total_codes": 10,
    "active_codes": 8,
    "total_uses": 25,
    "codes_with_remaining_uses": 5
}
```

**Permission**: `InviteCodeRead`

### Get User's Invite Chain (Admin)

```http
GET /invite/chain/{user_id}
Authorization: Bearer <token>
```

Returns array of user IDs representing the invite chain (who invited this user, who invited them, etc.).

**Permission**: `InviteCodeAdmin`

### Get Users Invited By User

```http
GET /invite/invited/{user_id}
Authorization: Bearer <token>
```

Returns array of user IDs that were invited by the specified user.

**Permission**: `InviteCodeRead` (own) or `InviteCodeAdmin` (others)

### Registration with Invite Code

When invite-only mode is enabled, include the invite code in registration:

```http
POST /user/register
Content-Type: application/json

{
    "username": "newuser",
    "password": "securepass",
    "verify_password": "securepass",
    "name": "New User",
    "email": "new@example.com",
    "invite_code": "ABC123XY"
}
```

If invite-only mode is enabled and no valid invite code is provided, registration will fail with error code `InviteRequired` or `InvalidInviteCode`.

---

## Background Settings Endpoints

The background settings control the site's visual background. Background settings are publicly readable but require `SiteSettingSet` permission to modify.

### Get All Background Settings

```http
GET /site/background
```

Response:
```json
{
    "mode": "theme",
    "webgl_type": "earth",
    "attachment_id": null,
    "attachment_fit": "cover"
}
```

### Background Mode

Controls how the background is rendered.

**Valid modes:** `theme`, `webgl`, `attachment`

```http
GET /site/background/mode
```

Response: `"theme"` (raw string)

```http
PUT /site/background/mode
Authorization: Bearer <token>
Content-Type: application/json

{
    "mode": "webgl"
}
```

**Permission**: `SiteSettingSet`

### WebGL Type

Controls which WebGL animation is displayed (when mode is `webgl`).

**Valid types:** `earth`

```http
GET /site/background/webgl/type
```

Response: `"earth"` (raw string)

```http
PUT /site/background/webgl/type
Authorization: Bearer <token>
Content-Type: application/json

{
    "type": "earth"
}
```

**Permission**: `SiteSettingSet`

### Attachment ID

Sets the UserFile ID to use as background image (when mode is `attachment`).

```http
GET /site/background/attachment/id
```

Response: `123` or `null` (raw integer or null)

```http
PUT /site/background/attachment/id
Authorization: Bearer <token>
Content-Type: application/json

{
    "attachment_id": 123
}
```

**Permission**: `SiteSettingSet`

### Attachment Fit

Controls how the background image is sized.

**Valid fit modes:** `cover`, `contain`, `fill`, `tile`

```http
GET /site/background/attachment/fit
```

Response: `"cover"` (raw string)

```http
PUT /site/background/attachment/fit
Authorization: Bearer <token>
Content-Type: application/json

{
    "fit": "contain"
}
```

**Permission**: `SiteSettingSet`

---

## System Logs

### Get Logs

```http
GET /logs?offset=0&limit=50
Authorization: Bearer <token>
```

Optional filters: `user_id`, `event_code`

**Permission**: `SystemLogRead` or `SystemLogReadSelf`

---

## Link Endpoints

URL shortening and link preview functionality.

### Create Shortened URL

Shortens a URL and fetches OpenGraph metadata.

```
POST /links?url={url}
Authorization: Bearer <token>
```

**Response**:
```json
{
    "id": 1,
    "short_code": "abc123",
    "short_url": "https://tx.wtf/l/abc123",
    "url": "https://example.com/article",
    "title": "Example Article",
    "description": "An interesting article...",
    "image_url": "https://example.com/image.jpg",
    "site_name": "Example",
    "domain": "example.com"
}
```

### Get Link by ID

```
GET /links/{link_id}
Authorization: Bearer <token>
```

### Get Link by Short Code

```
GET /links/code/{short_code}
Authorization: Bearer <token>
```

### Preview URL (No Shortening)

Fetch OpenGraph metadata without creating a shortened URL.

```
GET /links/preview?url={url}
Authorization: Bearer <token>
```

**Response**:
```json
{
    "url": "https://example.com",
    "title": "Example Domain",
    "description": "This domain is for use in examples.",
    "image_url": null,
    "site_name": "Example"
}
```

### Redirect to Original URL

Public endpoint - no authentication required.

```
GET /l/{short_code}
```

**Response**: HTTP 307 redirect to original URL

---

## Social API Endpoints

The Social API provides endpoints for social media features including posts, profiles, and embeds.

### Site Information

Get public site metadata including title, description, logos, and version.

```http
GET /social/site-info
```

**Authentication**: Not required

**Response**:
```json
{
    "title": "tx.wtf",
    "description": "carpe pecuniam",
    "version": "1.0.0",
    "logos": {
        "logo": "https://example.com/logo.png",
        "logo_small": "https://example.com/logo-small.png"
    }
}
```

The site title and description can be configured via site settings:
- `site.title` - Site name (default: "tx.wtf")
- `site.description` - Site tagline (default: "carpe pecuniam")

### Post Permalink Page

Get an SEO-friendly HTML page for a public post with OpenGraph and Twitter Card metadata.

```http
GET /social/p/{post_id}
```

**Authentication**: Not required (public and unlisted posts only)

**Response**: HTML page with:
- Full post content and author info
- OpenGraph meta tags for link previews
- Twitter Card meta tags
- Embedded media (images, videos)
- Link preview cards
- Schema.org structured data

**Error Codes**:
- 404: Post not found
- 403: Post is not publicly accessible (private visibility)

### Post Embed (iframe)

Get a lightweight HTML page designed for embedding posts in iframes on external sites.

```http
GET /social/p/{post_id}/embed
```

**Authentication**: Not required (public and unlisted posts only)

**Response**: Minimal HTML page with:
- Compact post content and author avatar
- Embedded media with play button overlay (videos)
- Link preview cards
- "Open in [Site Name]" button linking to full app
- Dark theme styling

**Usage**:
```html
<iframe 
    src="https://tx.wtf/social/p/123/embed"
    width="600" 
    height="400" 
    frameborder="0">
</iframe>
```

### oEmbed Endpoint

Provides oEmbed 1.0 compatible responses for embedding posts on external platforms.

```http
GET /social/oembed?url={post_url}
```

**Parameters**:
- `url` (required): Full URL of the post (e.g., `https://tx.wtf/social/p/123`)
- `format` (optional): Response format, only `json` is supported (default: `json`)
- `maxwidth` (optional): Maximum width for embed (default/max: 600)
- `maxheight` (optional): Maximum height for embed (default/max: 400)

**Authentication**: Not required

**Response**:
```json
{
    "version": "1.0",
    "type": "rich",
    "provider_name": "tx.wtf",
    "provider_url": "https://tx.wtf",
    "author_name": "username",
    "author_url": "https://tx.wtf/social/user/123",
    "title": "username on tx.wtf",
    "html": "<iframe src=\"https://tx.wtf/social/p/123/embed\" width=\"600\" height=\"400\" frameborder=\"0\"></iframe>",
    "width": 600,
    "height": 400,
    "thumbnail_url": "https://tx.wtf/path/to/image.jpg",
    "thumbnail_width": 600,
    "thumbnail_height": 450
}
```

The `provider_name` uses the configured site title from site settings.

### Posts, Feed, Direct Messages & Monetization

The social system also exposes a large set of authenticated endpoints under the
`/social` prefix for posts, the ranked feed, tipping, paid/locked content,
disappearing posts, promotions, analytics, direct messages, and account
monetization, plus admin endpoints under `/admin/billing` and
`/admin/monetization` for the system treasury and revenue sharing.

These are documented in full — with request/response shapes, permissions, and
behavior — in **[Posts, Feed & Monetization](POSTS_AND_FEED.md)**. Summary of the
endpoint groups:

| Group | Examples |
|-------|----------|
| Posts | `POST /social/posts`, `GET/PUT/DELETE /social/posts/{id}`, `/replies`, `/thread`, `POST /social/posts/views` |
| Tipping & unlocking | `POST /social/posts/{id}/tip`, `GET /social/posts/{id}/tips`, `POST /social/posts/{id}/unlock`, `GET /social/posts/{id}/unlock/status` |
| Promotions | `GET /social/promotion/tiers`, `POST/DELETE /social/posts/{id}/promote`, `GET /social/posts/{id}/promote/stats`, `POST /social/posts/{id}/promote/click` |
| Reactions, dislikes & read level | `GET/POST/DELETE /social/posts/{id}/reactions`, `POST/DELETE /social/posts/{id}/dislike`, `GET/PUT /social/settings/read-level` |
| Timelines | `GET /social/timeline/public` (all public posts), `GET /social/timeline/home` (Following: followed accounts + own posts only), `GET /social/timeline/friends` (mutual follows); all take `mode=ranked\|latest\|trending`, `limit`, `before_id` |
| Federated timeline | `GET /social/timeline/federated` and, without auth, `GET /social/timeline/federated/feed`: public posts received from peered servers, newest first; `limit`, `cursor` (from `next_cursor`), `include_replies`, `origin` ([FEDERATION.md](FEDERATION.md#subscriptions-and-the-federated-timeline)) |
| Feed & analytics | `GET /social/timeline/public/feed?mode=ranked\|latest\|trending`, `GET /social/hashtags/{hashtag}/feed`, `GET /social/posts/{id}/analytics`, `GET /social/user/{id}/analytics`, `GET /social/user/{id}/analytics/revenue` |
| Direct messages | `GET/POST /social/dm/conversations`, `POST /social/dm/conversations/group`, `GET/POST /social/dm/conversations/{id}/messages`, participants/role/ownership routes, `POST /social/dm/messages/{id}/unlock`, `GET/POST/DELETE /social/dm/messages/{id}/reactions` |
| Treasury & monetization | `GET/PUT /admin/billing/treasury/settings`, `GET /admin/billing/treasury/balance`, `GET /admin/billing/treasury/revenue`, `PUT /admin/users/{id}/monetization`, `GET /admin/monetization/accounts\|payouts\|analytics\|events`, `POST /admin/monetization/payout/trigger`, `GET /social/monetization/me`, `GET /social/monetization/me/score` |

**Blocks and DMs** ([CALLS_AND_GUESTS.md](roadmap/CALLS_AND_GUESTS.md)
section 2). A block (`POST /social/block/{id}`) stops the blocked user from
starting a 1:1 conversation with the user who blocked them, and from sending in
one they already share (plaintext or encrypted); they can still read it. In a
group, someone who has blocked the creator or the inviter isn't added, and
blocks among members don't stop anyone sending. A guest starts a 1:1 DM only
with someone whose `dms.guests` is `allow`, and can be added to a group DM but
can't create one (`403 GuestNotAllowed`). Each refusal of a conversation or a
message is the same `403 ConversationAccessDenied`.

**Call and DM rules.** `GET /calls/policy` and `PUT /calls/policy` (any subset
of the fields) read and set the signed-in user's own rules, guests included:

```json
{
    "from": "everyone",          // everyone | accounts | contacts: who may ring me
    "anonymous": "allow",        // allow | block: guests may ring me
    "countries_mode": "off",     // off | deny | allow
    "countries": [],             // ISO 3166-1 alpha-2, at most 250
    "in_call": "mutuals",        // mutuals | busy: who sees I'm in a call
    "dms": {"guests": "allow"}   // allow | block: guests may start a DM with me
}
```

`dms.guests` is checked now; the call rules are checked when calls are rung
(C1c and C1d).

Deleted or expired posts return **HTTP 410 Gone** with a structured
`post_gone` payload (reason, message, `deleted_at`, `author_username`); see
[Posts, Feed & Monetization](POSTS_AND_FEED.md#deleted--expired-posts-tombstones).

### Files & Blob Storage

The `/social/files` endpoints double as a **durable, organizable blob backend**
for bot memory and general use — stable id/url per artifact, id-addressed byte
reads, in-place updates, arbitrary blob types for private storage, and
searchable metadata (owner, purpose, tags, content-type, created/updated, plus
an open key/value bag). Documented in full in **[Durable Blob Store](BLOB_STORE.md)**.
Summary of the endpoint groups:

| Group | Examples |
|-------|----------|
| Upload | `POST /social/files` (multipart; `is_private`, `purpose`, `tags`, `metadata`), resumable `POST /social/files/resumable` + `PATCH …/{id}` + `POST …/{id}/complete` |
| Bytes by id | `GET /social/files/{id}/content` (raw bytes; `?download=true`), `PUT /social/files/{id}/content` (replace bytes in place, stable id/url) |
| Metadata | `GET /social/files/{id}` (info), `PATCH /social/files/{id}/metadata` (purpose/tags/bag), `PATCH /social/files/{id}/sharing` |
| List & search | `GET /social/files` (filters: `mime_type_prefix`, `purpose`, `tags`, `tag_match`), `GET /social/files/search` (owner-scoped), `GET /social/media` (public grid), `GET /social/files/storage` (usage), `GET /site/storage/config` |
| Delete | `DELETE /social/files/{id}` (soft delete) |

Uploading with `is_private=true` stores durable owner-only storage exempt from
the MIME allow-list (arbitrary blob types); shared/global web media still goes
through the allow-list. Search and per-item organizable metadata are strictly
per-account scoped.

---

## Call Endpoints

Audio and video calls ([CALLS_AND_GUESTS.md](roadmap/CALLS_AND_GUESTS.md)).
A call belongs to a conversation and is rung to its other members' devices
over `/ws/events`. The media goes through the arisrv relay beside the instance
(`relay_url`), end-to-end encrypted by the clients; TX.WTF only rings, and
signs a short-lived token for each member who accepts.

| Route | Does |
|---|---|
| `POST /calls {conversation_id, video}` | Starts a call and rings the conversation's other members; a live call there is returned as it is (`created: false`). `403 CallUnavailable` when refused as a whole, whatever the reason |
| `GET /calls?live=1` | The caller's live calls (without `live`, its recent ones) |
| `GET /calls/{id}` | A call the caller is a member of (`404` otherwise) |
| `POST /calls/{id}/accept {device_key, media}` | Accepts on this device: `{call, token, relay_url, expires}`. `device_key` is the device's key for the relay (libcvc `relay-device-key`), `media` `audio` or `video`. `409 CallFull` past `calls.max_members` |
| `POST /calls/{id}/decline` | Declines on every device |
| `POST /calls/{id}/leave` | Leaves; the call ends when fewer than two members are left in it |
| `POST /calls/{id}/token {device_key}` | A new token for a member still in the call |
| `GET /calls/keys` | The call-signing public keys, a JWK Set. No login |
| `GET /calls/config` | `{enabled, allow_anonymous, relay_url, max_members}`. No login; `/social/site-info` carries the same as `calls` |
| `GET/PUT /calls/policy` | The user's own call and DM rules (see above) |

A call is `ringing` until someone other than the caller accepts, then
`active`, then `ended` with a reason: `hangup`, `no_answer`, `declined` or
`failed`. A conversation has at most one live call: `POST /calls` returns it
to its creator and to members it rings or holds. A member who missed, declined
or left a live group call (or was busy, or joined the group since) may join it
later, if the check passes as if the call's creator rang them and the call
isn't full: `POST /calls` rings them again, or they accept directly, and the
others get `call.updated`. Anyone else gets `403 CallUnavailable`. A member is
in a call on the device (session) that accepted: `/token` works only there,
and an accept from another device is `409 CallBusy`. A member is `ringing`, `accepted`, `declined`, `missed` (no answer
within `calls.ring_seconds`, 45), `left`, `busy` (already in another live call;
not rung) or `refused` (not rung). Blocks either way between caller and member
refuse the member; a 1:1 call with a refused member is `403 CallUnavailable`.

Events (`category: call`), each on the member's own `events.user.<id>`:

- `call.ringing`: `{call, conversation, from: {id, name, username, guest},
  video, group, members, expires_in, blocked_present}`. `blocked_present` is
  true when the member being rung has blocked someone in the call or rung for
  it; warn them before they accept. A member is `{id, name, username, guest}`:
  `name` is the display name and may be `null`, `username` is always set.
- `call.updated`: `{call, state, members: [{id, name, username, guest, state}]}`.
  One that adds a member (a late join: rung again, or accepting straight away)
  also carries `blocked_present`, each recipient's own: whether they have
  blocked someone in the call or rung for it, the newcomer included. So the
  newcomer and anyone who blocked them are both warned; it never refuses.
  Other updates leave it out.
- `call.answered_elsewhere`: `{call, state, session}` to a member's devices
  once the device on session `session` accepted or declined.
- `call.ended`: `{call, reason}`.
- `user.in_call`: `{user_id, username, in_call}` to a user's mutual follows
  when they join or leave a call, if their `in_call` rule is `mutuals`. With
  `busy`, nobody is told, and their status reads `busy` during the call.
  `GET /user/{username}/status` carries `in_call` for a mutual (null otherwise).

### Who gets rung

At `POST /calls`, for each member the caller would ring, in order:

1. calls are on (`calls.enabled`, and `calls.relay_url` set);
2. a guest caller needs `calls.allow_anonymous`, and the member's `anonymous`
   set to `allow` (a guest member isn't rung with `allow_anonymous` off);
3. no block either way between caller and member;
4. the member's `from`: `everyone`; `accounts` (no guests); `contacts` (mutual
   follows, or someone the member has written to, plainly or encrypted, in a
   1:1 conversation);
5. the member's countries against the caller's country at that request:
   under `deny` a listed country is refused, under `allow` anything unlisted
   is, unknown (`ZZ`) included. The country is never stored with the call.

A member who fails is `refused` and never rung. A 1:1 call with a refused
member is `403 CallUnavailable`, the same whatever the reason; a group call
goes ahead without them if anyone is left to ring. Starting calls is limited
per user: 10 a minute for an account and 3 for a guest (`calls_start`), on
top of the per-address tiers.

### Calls and guest settings (admin)

`GET /admin/calls/settings` (`CallSettingsGet`) and `PUT
/admin/calls/settings` (`CallSettingsSet`, any subset by name):

| Setting | Default | |
|---|---|---|
| `calls.enabled` | true | Calls at all |
| `calls.allow_anonymous` | true | Guests may start calls and be rung |
| `calls.max_members` | 8 | 2 to 8 (libcvc's limit) |
| `calls.ring_seconds` | 45 | |
| `calls.relay_url` | none | The arisrv beside this instance (`ws://` or `wss://`); empty turns calls off |
| `calls.history_days` | 90 | Ended calls older than this are deleted |
| `guests.enabled` | true | Guest sign-in at all |
| `guests.offer_merge_on_signin` | true | |
| `guests.idle_days` | 30 | |

An unknown name or a bad value is `400`, and nothing is stored.

## Error Responses

All errors return JSON with a `detail` field:

```json
{
    "detail": "Error message (ErrorCodeName)"
}
```

### Common Error Codes

| HTTP Status | Error Code | Description |
|-------------|------------|-------------|
| 400 | `BankAccountInvalidAmount` | Invalid transfer amount |
| 400 | `BankAccountNegativeBalanceDenied` | Negative balance not allowed |
| 401 | `AccessDenied` | Permission denied |
| 401 | `InvalidUser` | User doesn't exist |
| 401 | `DisabledUser` | User is disabled |
| 401 | `InvalidSession` | Session invalid |
| 401 | `ExpiredSession` | Session expired |
| 404 | `SettingDoesntExist` | Setting not found |
| 410 | `post_gone` | Post was deleted or expired (structured tombstone payload) |

---

## Rate Limiting

Enforced in the application, on by default, with per-tier budgets keyed on the
client address (and additionally on the submitted username for auth endpoints).
Responses carry `X-RateLimit-Limit` / `X-RateLimit-Remaining` /
`X-RateLimit-Policy`; a rejection is `429` with `Retry-After`.

Typical budgets: 10/min per address on password and token endpoints (plus a
separate per-account budget charged only on failed attempts), 5/min on
endpoints that send mail, 300/min on reads, 1800/min on static assets and
media. Health probes are exempt.

📖 [Full Rate Limiting Documentation](RATE_LIMITING.md)

---

## CORS

The API includes CORS middleware allowing requests from any origin. Configure appropriately for production.
