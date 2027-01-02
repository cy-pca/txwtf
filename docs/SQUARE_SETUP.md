# Square Payments Setup

tx.wtf takes credit-card payments through [Square](https://developer.squareup.com)
in exchange for **SCRIP**, the internal site token that pays for mailboxes,
attachment quota, and other metered features. This document walks through
turning the integration on for a fresh deployment.

> **Default rate:** 5 SCRIP per US dollar — the seeded `SCRIP_50` SKU is
> "50 SCRIP for $10". Admins can rename it, disable it, push it to Square,
> or add additional packs via the admin billing API.

---

## 1. Create a Square application

1. Go to <https://developer.squareup.com/apps> and sign in.
2. Click **"+"** → name the application (e.g. `tx.wtf-prod`).
3. From the new app's **Credentials** tab grab:
   - **Application ID** (public)
   - **Access Token** — pick the **Production** or **Sandbox** token to
     match your `SQUARE_ENVIRONMENT`.
4. From the **Locations** tab grab the **Location ID** of the location
   that should receive payments.

## 2. Create a webhook subscription

In the **Webhooks** tab of your application:

1. Click **Add subscription**.
2. **Notification URL**: `https://<your-domain>/webhooks/square` — note
   the exact path; tx.wtf mounts the webhook receiver there directly on
   the FastAPI app.
3. **API version**: latest (the bundled client targets `2024-04-17`).
4. **Event subscriptions** — subscribe to all four of these:
   - `payment.created`
   - `payment.updated` (settles async-status changes)
   - `refund.created`
   - `refund.updated`
5. Save. Square will show a **Signature Key** — that's the value for
   `SQUARE_WEBHOOK_KEY`. **You only see it once; copy it now.**

The receiver validates the `x-square-hmacsha256-signature` header on
every incoming POST and returns `401` if it doesn't match, so a wrong
signing key shows up immediately in the backend logs.

## 3. Configure tx.wtf

There are three ways to seed credentials, in priority order. Pick **one**:

### Option A — environment variables (recommended for Docker)

Add the following to `.env.production` (sibling of
`docker-compose.production.yml`):

```bash
SQUARE_APPLICATION_ID=sq0idp-XXXXXXXXXXXXXXXXXXXXXX
SQUARE_ACCESS_TOKEN=EAAAExxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
SQUARE_LOCATION_ID=LXXXXXXXXXXXX
SQUARE_WEBHOOK_KEY=whsec_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
SQUARE_ENVIRONMENT=production    # or "sandbox" for testing
SQUARE_ENABLED=true              # master kill-switch
```

The production compose file
([`docker-compose.production.yml`](../docker-compose.production.yml))
already passes these straight into the backend container. Restart the
backend; the values are seeded into the settings (the `square.*` rows of
the database's `state_node` table) on startup.

```bash
docker compose -f docker-compose.production.yml --env-file .env.production \
    up -d --force-recreate backend
```

### Option B — CLI flags

Equivalent flags on the `txwtf backend` command:

```
--square-application-id sq0idp-...
--square-access-token EAAAEx...
--square-location-id LXXXXXX...
--square-webhook-key whsec_...
--square-environment production
--square-enabled true
```

### Option C — admin API

After the backend is running you can write the same settings via:

```
PUT /admin/billing/square/config
```

(see [`txwtf/api/admin_billing.py`](../txwtf/api/admin_billing.py)).
The admin UI surfaces this under **Settings → Billing → Square**.

### Verifying

After restart, hit the admin health endpoint:

```
GET /admin/billing/square/health
```

200 + `{"ok": true, "locations": N}` means tx.wtf can talk to Square.

The user-facing **Top Up SCRIP** screen also fetches
`GET /billing/square/public-config`; if `enabled=false` or
`configured=false` the UI shows a friendly "unavailable" message instead
of the card form.

## 4. SKU setup

Two strategies — you do **not** need to create the SKU in Square first;
tx.wtf is the catalog authority and can push items into Square.

### A. tx.wtf-first (recommended)

A default `SCRIP_50` SKU is seeded on every backend startup:

| Field | Value |
|-------|-------|
| `code` | `SCRIP_50` |
| `kind` | `scrip_pack` |
| `price_cents` | `1000` ($10.00) |
| `scrip_amount` | `50` |
| `currency` | `USD` |

To push it (or any SKU) to Square:

```
POST /admin/billing/skus/SCRIP_50/square/sync
```

This creates a Catalog `ITEM` + `ITEM_VARIATION` in Square on first call
and updates the same objects thereafter. The `square_catalog_object_id`
and `square_variation_id` columns on `billing_sku` record the linkage.

To add more packs (or edit an existing one), upsert by code:

```
PUT /admin/billing/skus/SCRIP_500
{
  "code": "SCRIP_500",
  "kind": "scrip_pack",
  "name": "500 SCRIP",
  "description": "500 SCRIP for $100",
  "price_cents": 10000,
  "scrip_amount": "500",
  "currency": "USD",
  "enabled": true
}
```

`code` in the body must match the path, or the server returns 400.
`code`, `kind` and `name` are required. A `scrip_pack` also needs
`price_cents` and `scrip_amount`; a quota SKU needs `daily_scrip_cost`
instead. `scrip_amount` and `daily_scrip_cost` are decimal strings.
Optional fields are `description`, `currency` (default `USD`), `config`
(a JSON object, for quota SKUs) and `enabled` (default `true`).
`DELETE /admin/billing/skus/{code}` disables a SKU. `GET
/admin/billing/skus` lists all SKUs, including disabled ones.

Then push with `/square/sync`.

### B. Square-first

If you already have items in Square, pull them with:

```
POST /admin/billing/square/import
{ "create_missing": true }
```

This walks Square's catalog and either matches existing local SKUs by
`square_catalog_object_id` or, when `create_missing=true`, inserts the
items locally as **disabled** `SCRIP_PACK` SKUs for an admin to review
and enable.

> **Square is the authority for price**; tx.wtf is the authority for the
> `scrip_amount`, daily-burn rate, and other fields without a Square
> equivalent.

## 5. Frontend payment flow

End users hit **Main Menu → Top Up SCRIP**. The screen
([`txwtf/static/js/topup.js`](../txwtf/static/js/topup.js)):

1. Calls `GET /billing/square/public-config` and bails out if Square is
   disabled / unconfigured.
2. Loads the **Square Web Payments SDK** from
   `sandbox.web.squarecdn.com` or `web.squarecdn.com` based on the
   configured environment.
3. Renders the SCRIP-pack catalog with `GET /billing/skus?kind=scrip_pack`.
4. On pack selection, mounts a Square `card` element into the page.
5. On "Pay" click:
   - `card.tokenize()` → opaque nonce, card data never touches tx.wtf
   - `POST /billing/orders` creates a DRAFT order
   - `POST /billing/orders/{id}/pay` sends the nonce to Square via the
     server-side client and credits SCRIP on success.

The same flow is what the daily-charge job uses for quota contracts;
this UI is just the user-initiated path.

## 6. Refunds

Admins can refund a paid order (with optional SCRIP claw-back) via:

```
POST /admin/billing/refund
{
  "order_id": 1234,
  "amount_cents": 1000,
  "reason": "Customer request",
  "claw_back_scrip": true
}
```

The backend calls Square's `/v2/refunds` and records a `billing_refund`
row.

## 7. Kill-switch

Setting `SQUARE_ENABLED=false` (and restarting) hides the Top-Up UI and
makes `POST /billing/orders/{id}/pay` return `503 "Square payments are
currently disabled"`. Webhooks are still received and validated so that
any in-flight settlements complete cleanly. Use this rather than rotating
credentials when temporarily pausing payments.

## 8. Sandbox testing

Use `SQUARE_ENVIRONMENT=sandbox` with the matching sandbox credentials.
Square's test card numbers are documented at
<https://developer.squareup.com/docs/devtools/sandbox/payments> —
`4111 1111 1111 1111` with any future date / CVV usually works.
