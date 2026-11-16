# Email & Webmail

TX.WTF ships a full per-user mail stack on top of
[Mail-in-a-Box](https://mailinabox.email/) (MiaB): per-user IMAP/SMTP
mailboxes, an SPA webmail UI, alias and quota management, a marketplace
for vanity addresses, and metered storage billing through the internal
banking ledger.

This document describes the **as-built** system. For the historical plan
that shaped it, see the git history of `docs/roadmap/MIAB_WEBMAIL_PLAN.md`
(removed once Item 11 shipped in May 2026).

---

## Table of Contents

- [Architecture](#architecture)
- [Components](#components)
- [Data Model](#data-model)
- [HTTP API](#http-api)
- [Webmail SPA](#webmail-spa)
- [Mail-Admin SPA](#mail-admin-spa)
- [Mailbox Marketplace](#mailbox-marketplace)
- [Billing &amp; Quotas](#billing--quotas)
- [Security &amp; Permissions](#security--permissions)
- [Two-Factor Login](#two-factor-login)
- [Operations](#operations)
- [Testing](#testing)
- [Related Documentation](#related-documentation)

---

## Architecture

```
                       ┌──────────────────────────────┐
                       │       TX.WTF web app          │
                       │  (FastAPI + SPA, single tier) │
                       └───────────┬──────────────────┘
                                   │
        ┌──────────────────────────┼──────────────────────────────┐
        │                          │                              │
┌───────▼────────┐      ┌──────────▼──────────┐        ┌──────────▼─────────┐
│  Webmail SPA   │      │ /mail HTTP router    │        │ /admin/mail router │
│  mailbox.js    │◄────►│  (txwtf.api.mailbox) │        │ (admin_mail.py)    │
│  + Quill, Bulma│      └──────┬──────────────┘        └──────────┬─────────┘
└────────────────┘             │                                  │
                               │ owner creds (mail_crypto)        │ MiaB admin
                               ▼                                  ▼
                     ┌────────────────────┐            ┌────────────────────┐
                     │  MailboxClient     │            │  MailInABoxClient  │
                     │  IMAP4 + SMTP      │            │  /admin/* JSON API │
                     │  (per-user creds)  │            │  (admin email/pw)  │
                     └─────────┬──────────┘            └─────────┬──────────┘
                               │                                  │
                               └────────────┬─────────────────────┘
                                            ▼
                                ┌────────────────────────┐
                                │   Mail-in-a-Box host    │
                                │   IMAP / SMTP / Webmail │
                                │   DNS + DKIM + SPF      │
                                └────────────────────────┘
```

Per-user IMAP/SMTP credentials are encrypted at rest by
[`txwtf/core/mail_crypto.py`](../txwtf/core/mail_crypto.py) using the
platform secret; they are only decrypted on the server inside the request
that needs them and never leave the process.

---

## Components

### Backend core

| File | Role |
|------|------|
| [txwtf/core/mailinabox.py](../txwtf/core/mailinabox.py) | Async client for the MiaB admin JSON API (`/mail/users`, `/mail/aliases`, `/mail/domains`, `/system/status`). |
| [txwtf/core/mailbox.py](../txwtf/core/mailbox.py) | Per-user `MailboxClient` (IMAP fetch/list/parse, message build, SMTP send, attachment fetch, `cid:` inline-image rewrite to `data:` URIs), `MailboxConnectionPool`, models (`OutgoingMessage`, `ParsedMessage`, `MessagePart`). |
| [txwtf/core/mail_crypto.py](../txwtf/core/mail_crypto.py) | Symmetric encryption for stored IMAP/SMTP passwords. |
| [txwtf/core/mail_pricing.py](../txwtf/core/mail_pricing.py) | Quota and add-on pricing in scrip; cost previews surfaced to the SPA. |
| [txwtf/core/mailbox_marketplace.py](../txwtf/core/mailbox_marketplace.py) | Listings, bids, and auto-execute on the vanity address marketplace. |
| [txwtf/core/mailbox_notify.py](../txwtf/core/mailbox_notify.py) | Push notifications for new mail. |
| [txwtf/core/mailbox_retention.py](../txwtf/core/mailbox_retention.py) | Per-folder retention policies (auto-trash / auto-spam expiry). |

### HTTP routers

| File | Mount | Audience |
|------|-------|----------|
| [txwtf/api/mailbox.py](../txwtf/api/mailbox.py) | `/mail` | Caller's own mailboxes — list/read/send/move/flag/delete, attachments, aliases, quota, pricing, export/restore. |
| [txwtf/api/marketplace.py](../txwtf/api/marketplace.py) | `/mail` | Mailbox marketplace (listings, bids). |
| [txwtf/api/admin_mail.py](../txwtf/api/admin_mail.py) | `/admin/mail` | MiaB provisioning, domain stats, alias manager, bulk operations, MiaB ⇄ TX.WTF sync (dry-run + apply). |

Both `/mail` and `/admin/mail` use the standard `JWTBearer` dependency and
the permission-code system documented in
[PERMISSIONS.md](PERMISSIONS.md).

### Frontend

| File | Purpose |
|------|---------|
| [txwtf/static/js/mailbox.js](../txwtf/static/js/mailbox.js) | Webmail SPA: folder pane, message list, reading pane with Quill-rendered HTML + inline images, compose modal with rich text, drag-and-drop attachments, "Attach from my files" picker, recipient autocomplete (recents cache + user search), per-attachment "Save to my files" action. |
| [txwtf/static/js/app.js](../txwtf/static/js/app.js) (mail-admin section) | Admin SPA: account list with status filters, alias manager, domain cards with per-domain account counts, dry-run preview, "Apply sync" button, bulk operations. |
| [txwtf/static/js/api.js](../txwtf/static/js/api.js) | `sendMail`, `saveMailAttachmentToFiles`, `listMyUserFiles`, and other mailbox/admin-mail client methods. |
| [txwtf/static/index.html](../txwtf/static/index.html) | Compose modal, "Attach from my files" picker modal, mail-admin sections. |
| [txwtf/static/css/app.css](../txwtf/static/css/app.css) | Recipient autocomplete, file-picker, reading-pane attachment styles. |

---

## Data Model

All defined in [`txwtf/core/model.py`](../txwtf/core/model.py).

- **`EmailAddress`** — primary table linking a TX.WTF user (or group) to
  a MiaB mailbox. Tracks `email`, owner, status (`ACTIVE`, `SUSPENDED`,
  `PENDING`, `DELETED`), `quota_mb`, MiaB sync flags, and encrypted
  IMAP/SMTP credentials.
- **`EmailAlias`** — alias forwards owned by a user. Optional
  `parent_address_id` ties an alias to its primary mailbox; the
  `r7s8t9u0v1_email_alias_parent_link` migration introduced this column.
- **Mailbox marketplace** rows live in their own tables and are
  documented in [MARKETS.md](MARKETS.md).

---

## HTTP API

### Webmail (`/mail`)

Caller authenticates with JWT and operates against their own mailboxes.

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/mail/accounts` | List the caller's own mailboxes. |
| `POST` | `/mail/accounts` | Create a mailbox (subject to admin policy + billing). |
| `DELETE` | `/mail/accounts/{account_id}` | Delete a mailbox. |
| `POST` | `/mail/accounts/{account_id}/rotate-password` | Rotate IMAP/SMTP password. |
| `POST` | `/mail/accounts/{account_id}/reset` | Owner-initiated reset (purge state, keep address). |
| `GET` | `/mail/accounts/{account_id}/export` | Download a tar of mbox files per folder, persisted as a `UserFile`. |
| `POST` | `/mail/accounts/{account_id}/restore` | Restore from an export via IMAP `APPEND`. |
| `GET` | `/mail/{account_id}/folders/{folder}/messages` | List messages (pagination, search). |
| `GET` | `/mail/{account_id}/folders/{folder}/messages/{uid}` | Fetch a parsed message (HTML inline `cid:` images rewritten to `data:` URIs). |
| `POST` | `/mail/{account_id}/folders/{folder}/messages/{uid}/flags` | Set IMAP flags. |
| `POST` | `/mail/{account_id}/folders/{folder}/messages/{uid}/move` | Move between folders. |
| `DELETE` | `/mail/{account_id}/folders/{folder}/messages/{uid}` | Delete a message. |
| `POST` | `/mail/{account_id}/folders/{folder}/messages/{uid}/attachments/{idx}/save-to-files` | Save a message attachment as a `UserFile` owned by the caller (enforces backend max-file-size and per-user `storage_limit`). |
| `POST` | `/mail/{account_id}/send` | Send a message. Body accepts inline `attachments` (base64) **and** `existing_file_ids` (server hydrates from the caller's `UserFile`s with visibility + 25 MB combined cap). |
| `GET` | `/mail/accounts/{account_id}/aliases` / `POST` / `DELETE` | Per-mailbox alias CRUD. |
| `POST` | `/mail/accounts/{account_id}/quota` | Adjust quota (subject to billing). |
| `GET` | `/mail/pricing` | Current quota + add-on pricing in scrip. |

### Admin (`/admin/mail`)

Operator side, gated by mail-admin permissions.

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/admin/mail/status` | MiaB system status. |
| `GET` | `/admin/mail/domains` | Domains MiaB knows about. |
| `GET` | `/admin/mail/domain-stats` | Per-domain account counts (drives the SPA's domain cards). |
| `POST` | `/admin/mail/domains/import` | Import MiaB domains into TX.WTF. |
| `GET` | `/admin/mail/accounts` | List all TX.WTF-managed accounts with status filters. |
| `POST` | `/admin/mail/accounts` | Provision a mailbox. |
| `POST` | `/admin/mail/accounts/bulk` | Bulk create. |
| `POST` | `/admin/mail/accounts/{id}/suspend` / `…/resume` | Suspend / resume. |
| `DELETE` | `/admin/mail/accounts/{id}` | Tear down a mailbox in MiaB + TX.WTF. |
| `GET` | `/admin/mail/aliases` / `POST` / `DELETE` | Alias manager. |
| `POST` | `/admin/mail/sync` | Compute a MiaB ⇄ TX.WTF diff. Body field `apply` controls dry-run (default) vs commit. |

Routers are wired in [`txwtf/api/__init__.py`](../txwtf/api/__init__.py)
under `/mail`, `/admin/mail`, and the marketplace endpoints sharing `/mail`.

---

## Webmail SPA

The user-facing SPA lives entirely in
[`mailbox.js`](../txwtf/static/js/mailbox.js) and renders inside the main
TX.WTF SPA shell (Bulma + vanilla JS, no framework).

Highlights:

- **Folder pane / message list / reading pane** layout with infinite
  scroll pagination.
- **Compose modal** with a Quill rich-text editor, multi-recipient
  chips, recipient autocomplete (recents cache + user-search debounce),
  drag-and-drop attachments, and an **Attach from my files** picker
  modal that lets the user pull existing `UserFile`s by id.
- **Inline images** referenced by `cid:` are rewritten server-side to
  `data:` URIs and render natively in the reading pane.
- **Per-attachment "Save to my files"** button next to each incoming
  attachment, calling the `save-to-files` endpoint.
- **Quota cards** show used / remaining storage and current scrip
  pricing for the next tier.
- **Aliases** managed inline from the account settings card.

Playwright coverage:

- [frontend/playwright/mailbox.spec.js](../frontend/playwright/mailbox.spec.js)
- [frontend/playwright/mailbox-attachments.spec.js](../frontend/playwright/mailbox-attachments.spec.js)
- [frontend/playwright/mailbox-recipient-autocomplete.spec.js](../frontend/playwright/mailbox-recipient-autocomplete.spec.js)
- [frontend/playwright/mailbox-aliases.spec.js](../frontend/playwright/mailbox-aliases.spec.js)

---

## Mail-Admin SPA

Lives in the mail-admin section of
[`app.js`](../txwtf/static/js/app.js). Provides:

- **Account table** with filters (active / suspended / pending /
  deleted), search, and inline edit actions.
- **Domain cards** above the table show per-domain account counts and
  link to filtered views.
- **Alias manager** modal-driven create / list / delete.
- **Bulk operations** for provisioning multiple accounts in one POST.
- **MiaB ⇄ TX.WTF sync** with a dry-run diff (default) and a
  confirm-then-apply button that re-issues the same request with
  `apply=true` and renders the resulting change set.

Playwright coverage: [frontend/playwright/mail-admin.spec.js](../frontend/playwright/mail-admin.spec.js).

---

## Mailbox Marketplace

Users can list vanity addresses for sale and bid on listings using
scrip. Auto-execute closes matched orders. See:

- [txwtf/core/mailbox_marketplace.py](../txwtf/core/mailbox_marketplace.py)
- [txwtf/api/marketplace.py](../txwtf/api/marketplace.py)
- [MARKETS.md](MARKETS.md) for the underlying matching engine.

---

## Billing & Quotas

- Quota and add-on pricing live in
  [`txwtf/core/mail_pricing.py`](../txwtf/core/mail_pricing.py).
- A `QUOTA_USER_ATTACHMENT` SKU funnels metered cloud-drive style
  billing for the `UserFile` storage that backs both attachments and
  "save to my files". Signup auto-enrolls a free tier; overage rolls
  through the scrip ledger via
  [`txwtf/api/billing.py`](../txwtf/api/billing.py) and
  [`txwtf/api/admin_billing.py`](../txwtf/api/admin_billing.py).
- Daily charge jobs are in
  [`txwtf/core/jobs.py`](../txwtf/core/jobs.py).
- Square catalog sync (admin push + pull) ships with the rest of the
  billing stack — see [DOCKER.md](DOCKER.md) for env vars and
  [API_REFERENCE.md](API_REFERENCE.md) for endpoints.

---

## Security & Permissions

- Per-user IMAP/SMTP credentials are stored encrypted with
  `txwtf.core.mail_crypto`; only the request that needs them decrypts
  them in-process.
- The MiaB admin password is held in `MiaBConfig` and consumed only by
  the admin router.
- All `/mail` operations require the caller to own the addressed mailbox
  (`account_id` ↔ `EmailAddress.owner_user_id`).
- All `/admin/mail` operations require mail-admin permissions; see the
  permission codes in [PERMISSIONS.md](PERMISSIONS.md).
- The 25 MB combined attachment cap applies to inline base64 attachments
  **and** hydrated `existing_file_ids` together.
- The `save-to-files` endpoint enforces the storage backend
  `max_file_size` and the caller's per-user `storage_limit` quota before
  inserting a `UserFile` row.

---

## Two-Factor Login

Issue #16: an opt-in second factor at login that reuses the transactional
email path (the same `send_email` / `get_email_config_from_settings` layer
the password-reset flow uses, not the webmail stack above).

- **Setting**: `User.login_2fa_email_enabled` (default `false`; migration
  `e3f4g5`). Set through `PUT /user/update` (`login_2fa_email_enabled`).
  Only the account owner may enable it, and only while `email_verified` is
  true; the owner or a `UserWrite` admin may disable it. The SPA exposes it
  in **Settings → Email** as *Require an emailed code when signing in*,
  greyed out until the address is verified. Changing the account's email
  address (by the owner or an admin) resets `email_verified` **and turns the
  flag off** — the second factor is never enforced against an unverified
  address, so it is switched off explicitly (logged in the `UserUpdate`
  entry, and the SPA warns the user) rather than left checked but inert.
  Re-verify the new address and turn it back on.
- **Challenge**: when the password is correct, the account is enabled and
  the flag is on (and the email is still verified), `POST /user/login` returns
  `{"two_factor_required": true, "method": "email", "challenge": "<opaque>",
  "expires_in": 300}` and no token. `core._issue_login_2fa_challenge` stores
  an `EmailVerification` row with `purpose=LOGIN_2FA`: the 6-digit code only
  as a keyed/salted hash in `code_hash`, the opaque challenge handle in
  `code`, the requested token lifetime in `related_id`
  (`related_type="login_2fa"`), a 5-minute `expires_at` and
  `max_attempts=5`. Any earlier open challenge for the user is invalidated
  first. The code is sent with `send_login_2fa_email`; if SMTP is not
  configured or the send fails the challenge is burned and the login
  answers `400` — it never claims a code was sent.
- **Verify**: `POST /user/login/2fa` with `{"challenge", "code"}` calls
  `core.verify_login_2fa`, which compares in constant time, counts wrong
  guesses on the row, burns it at 5, consumes it on success, and then runs
  the same tail as a normal login (`_complete_login`: session launch,
  `UserLogin` log entry, status/event side effects). Wrong, expired,
  burned, reused and unknown challenges all get the same generic `400`.
- **OIDC**: the server-rendered `/oauth/authorize/login` page shows a code
  form (`/oauth/authorize/2fa`) for such accounts before the consent page.
- **Clients**: the SPA reveals a code input on the login screen; the Python
  client's `TxwtfClient.login(..., two_factor_code=callback)` completes the
  second step or raises `TwoFactorRequired`; `UserAPI.login_2fa` is the raw
  call. The TUI reports that it cannot complete the code step.
- **Logging**: `SystemLogEventCode.LoginTwoFactorChallenged` whenever the
  password check passed (the entry says whether the code was emailed or the
  send failed and the challenge was burned), `LoginTwoFactorFailed` on a
  rejected code, `UserLogin` on success.
- **Rate limits**: both endpoints are on the `auth_strict` tier and the
  challenge handle is charged as the per-account identifier; see
  [RATE_LIMITING.md](RATE_LIMITING.md).
- **Tests**: [tests/test_login_2fa.py](../tests/test_login_2fa.py),
  `frontend/playwright/login-2fa.spec.js`.

---

## Operations

- The MiaB host is configured via `MiaBConfig` (admin API URL +
  credentials, default + managed domains, default mailbox quota). See
  [PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md).
- Health: `GET /admin/mail/status` proxies the MiaB system status.
- Sync: run `POST /admin/mail/sync` periodically (dry-run) to detect
  drift; click **Apply** in the SPA, or `apply=true` from the API, to
  reconcile.
- Backups: per-mailbox tar exports via
  `GET /mail/accounts/{id}/export` produce a `UserFile` that can be
  posted back via `…/restore`.

---

## Testing

| Suite | Path |
|-------|------|
| MiaB client | [tests/test_mailinabox.py](../tests/test_mailinabox.py) |
| `MailboxClient` IMAP/SMTP | [tests/test_mailbox_client.py](../tests/test_mailbox_client.py) |
| Mailbox API (HTTP) | [tests/test_mailbox_api.py](../tests/test_mailbox_api.py), [tests/test_mailbox_attachment_integration.py](../tests/test_mailbox_attachment_integration.py), [tests/test_mailbox_delete_api.py](../tests/test_mailbox_delete_api.py), [tests/test_mailbox_export_restore_api.py](../tests/test_mailbox_export_restore_api.py), [tests/test_mailbox_reset_api.py](../tests/test_mailbox_reset_api.py) |
| Admin / sync | [tests/test_admin_mail.py](../tests/test_admin_mail.py), [tests/test_mailinabox.py](../tests/test_mailinabox.py) |
| Marketplace | [tests/test_mailbox_marketplace.py](../tests/test_mailbox_marketplace.py), [tests/test_mkt_api.py](../tests/test_mkt_api.py) |
| Notifications / retention | [tests/test_mailbox_notify.py](../tests/test_mailbox_notify.py), [tests/test_mailbox_retention.py](../tests/test_mailbox_retention.py) |
| Pricing / billing | [tests/test_mail_pricing.py](../tests/test_mail_pricing.py), [tests/test_billing.py](../tests/test_billing.py), [tests/test_billing_api.py](../tests/test_billing_api.py) |
| Frontend (Playwright) | `frontend/playwright/mailbox*.spec.js`, `frontend/playwright/mail-admin.spec.js` |

---

## Related Documentation

- [ARCHITECTURE.md](ARCHITECTURE.md) — how the mail stack fits into the platform.
- [PERMISSIONS.md](PERMISSIONS.md) — mail and admin-mail permission codes.
- [MARKETS.md](MARKETS.md) — order-book engine the mailbox marketplace re-uses.
- [API_REFERENCE.md](API_REFERENCE.md) — full request/response schemas.
- [FRONTEND.md](FRONTEND.md) — SPA architecture, screens, and Playwright conventions.
- [PRODUCTION_DEPLOYMENT.md](PRODUCTION_DEPLOYMENT.md) — MiaB host configuration.
