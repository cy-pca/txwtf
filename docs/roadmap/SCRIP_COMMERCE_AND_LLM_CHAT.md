# SCRIP Commerce and Metered LLM Chat Roadmap

> **Status: proposal, not committed work.** Two linked tracks:
> (A) finish and launch buying SCRIP bundles through Square, and
> (B) a prompt chat window that calls our LLM service (Catamaran AI /
> CremeAPI, `join.tinyhost.xyz`) and charges SCRIP per prompt.
> B depends on A's ledger work (A4) and on users being able to top up.
>
> **Related (as-built):** [SQUARE_SETUP.md](../SQUARE_SETUP.md),
> [BANKING.md](../BANKING.md), [JOBS.md](../JOBS.md),
> [PERMISSIONS.md](../PERMISSIONS.md), [DATA_RETENTION.md](../DATA_RETENTION.md).
> **Related (roadmap):** [ARIADNE_CLIENT.md](ARIADNE_CLIENT.md) (the native and wasm
> client uses both tracks).

## What already exists

Most of track A is built. SCRIP purchases through Square already work end to end
in code:

- **Square client:** `txwtf/core/square.py`, which calls REST v2 over httpx
  (API version `2024-04-17`). It covers `create_payment`, `get_payment`,
  `refund_payment` and `list_locations`, plus catalog push and pull in
  `core/square_catalog.py`.
- **Order state machine:** `core/billing.py` moves an order through DRAFT →
  PENDING_PAYMENT → PAID → CREDITED, with FAILED and REFUNDED as exits.
  `mark_order_paid` is idempotent on `square_payment_id`, and `credit_order` on
  the order. `BillingOrder.idempotency_key` is unique and is sent to Square.
- **Endpoints:**
  - User: `/billing/*` (`api/billing.py`).
  - Admin: `/admin/billing/*` (`api/admin_billing.py`). It covers SKUs, the
    scrip rate, the reserve, the treasury, refunds, Square config and health,
    and catalog sync and import.
  - Webhook: `POST /webhooks/square`, HMAC-checked
    (`api/square_webhook.py`).
- **UI:** the **Top Up SCRIP** screen (`static/js/topup.js`) runs the Square
  Web Payments SDK, so card data never touches tx.wtf.
- **SCRIP:** an ordinary bank currency (`core/scrip.py`). `__bank__` issues it,
  Square packs are paid from `__scrip_reserve__`, and fees land in
  `__treasury__`. The seeded `SCRIP_50` SKU sells 50 SCRIP for $10.
- **Paid-feature precedents:** `tip_post`, `unlock_post`, `promote_post` and
  `unlock_dm` (`core/social.py`). Each one checks the balance and then calls
  `Bank.transfer` to the treasury.

Nothing for track B exists yet. There is no LLM client, no SSE or token
streaming (the only `StreamingResponse` is a mail download), and no chat
screen other than DMs and streams.

---

## Track A: SCRIP bundles through Square

### A1. Fix the drift (one small PR)

*In progress: atx-crypto-club/txwtf#309, which covers everything here except
the rate, D1.*

- **Deep link:** `/app/topup` doesn't route. `urlToScreen` and `screenToUrl` in
  `app.js` have no `topup` case, so the link falls back to the feed.
- **Stale client methods:** remove them from `api.js`.
  - `payScripPack` posts to `/billing/pay`, which doesn't exist.
  - A `DELETE` contract call has no server route.
- **Doc vs. server:** SQUARE_SETUP.md documents `POST /admin/billing/skus`, but
  the server only has `PUT /admin/billing/skus/{code}`. Fix the doc, or add the
  POST.
- **Two scrip rates:** `SCRIP_50` is 5 SCRIP per dollar, while
  `DEFAULT_CENTS_PER_SCRIP = 100` (1 SCRIP per dollar) feeds
  `usd_cents_to_scrip`. Pick one canonical rate (owner decision D1) and derive
  the other from it.
- **Live balance is broken:** the backend emits `bank.balance_changed` on
  `events.bank.<id>`, but the SPA subscribes to `events.user.<id>` and listens
  for `bank.balance_updated`. The header balance therefore never updates after
  a top-up. Track B needs this to work, because every prompt changes the
  balance.

### A2. Reconcile Square against the ledger

Today the webhook is the only way to recover an order stuck in
PENDING_PAYMENT. That happens when the pay request dies after Square charged
the card but before tx.wtf recorded it, and `get_payment` is never called.

- Add a `SquareReconcileJobManager` (`core/jobs.py`; model it on
  `QuotaContractJobManager`).
  - For each order that has been PENDING_PAYMENT for more than N minutes, look
    up its payment and settle it: mark it paid and credit it, or fail it.
    - If the payment id is known, use `get_payment`.
    - If not, list the location's payments in the order's time window and
      match `reference_id == order.id`.
- Run a daily report that compares credited orders with Square's settled
  payments and refunds. Surface any mismatch in the admin system log.

### A3. Bundles and admin UI

- Seed a small ladder of SKUs with a volume bonus. For example, $5 → 25,
  $10 → 50, $25 → 130 and $50 → 275; the owner sets the real numbers (D1).
  Everything is already supported by `BillingSKU` and the catalog sync.
- Add a minimal admin billing screen. Today there is none, although the setup
  doc refers to one. It needs:
  - a SKU list, an enable toggle and Square sync;
  - Square config status and health;
  - recent orders and refunds.

### A4. Ledger provenance and atomic multi-leg postings

Track B is built on this.

- `LedgerEntry` stores only the account, currency, direction, amount and
  counterparty. The `reason` and `related_id` arguments of the scrip helpers
  are logged and then thrown away, so the ledger can't say why money moved.
  - Add provenance: `reason`, `ref_type` and `ref_id`, either as columns or as
    a `LedgerMemo` side table keyed by the debit entry.
  - Thread them through `credit_user_from_reserve`, `debit_user_to_reserve`,
    the paid-feature helpers and the new LLM charges.
- `Bank.transfer` calls `session.commit()` itself, so a fee plus a net payout
  plus a record row can't be posted as one transaction.
  - Add a `commit=False` path, or a small posting-batch helper.
  - Then make multi-leg operations (holds and captures, tips) atomic.
- Add a migration and tests. This also helps the
  [modularization](MODULARIZATION_ROADMAP.md) Phase 3 `txwtf-bank` public API.

### A5. Hosted checkout for non-browser clients

The Web Payments SDK only runs in a browser page. The native
[Ariadne client](ARIADNE_CLIENT.md), and any future mobile client, needs a
Square-hosted checkout instead.

- `POST /billing/orders/{id}/checkout-link` calls Square's Checkout API
  (`CreatePaymentLink`), using the order's idempotency key and `reference_id`.
  It returns the URL.
- The client opens that URL in the system browser and polls the order. The
  existing webhook, with A2 as a backstop, credits the SCRIP.

### A6. Launch: sandbox first, then production

1. Rehearse on **dev.tx.wtf** with Square **sandbox** credentials, using test
   card numbers only. Walk every path: top-up, webhook settle, reconcile, and
   refund with claw-back.
2. Check the reverse proxy in front of `/webhooks/square`. It must pass the
   **raw** request body through unmodified, or the HMAC check fails with 401.
3. Turn it on in production at tx.wtf. The owner enters the production
   credentials and creates the webhook subscription
   (`https://tx.wtf/webhooks/square`), then `SQUARE_ENABLED=true`.

### A7. Policy, before production (owner decisions D2–D3)

- **Closed-loop SCRIP (D2).** SCRIP is a normal bank currency. If purchased
  SCRIP can go to other users, out over federated value transfer, or onto the
  exchange against BTC, LTC or DOGE, then selling it for dollars stops looking
  like selling site credit and starts looking like money transmission.
  - Recommendation: purchased SCRIP stays closed-loop. It is non-redeemable,
    there are no SCRIP/crypto markets, and federated SCRIP transfer is off.
    Alternatively, get advice before launch.
  - Either way, read Square's acceptable-use terms on prepaid credits and
    virtual currency.
- **Terms of service, refunds and tax (D3).** Publish a refund policy that
  matches A2 and `refund_order`'s pro-rated claw-back. The sales-tax treatment
  of digital credits is an accountant's question.

---

## Track B: metered LLM chat

### The upstream: CremeAPI

The public description of CremeAPI is at `cremeapi.tinyhost.xyz/docs`. It
is the control plane for the Catamaran AI fleet, the club's own LLM service.
It runs on the catx cluster (the `catamaran-k8s-app-node-*` and
`tinyhost-public-edge-*` VMs on catx-00).

- **Inference:** OpenAI-compatible, at
  `POST https://cremeapi.tinyhost.xyz/proxy/{model_id}/v1/chat/completions`.
  - With `"stream": true` the reply is standard OpenAI SSE.
  - Models whose catalog entry has a `gateway_url` are also served by the
    APISIX gateway at `llm.tinyhost.xyz`, which adds a slot queue and
    `Retry-After` 503s.
- **Auth:** a Bearer token.
  - You get one either from `POST /signup` from an IP on the allowlist
    (idempotent per IP), or by binding a Keycloak identity
    (`POST /users/bind`).
  - Usage is attributed to the token.
  - There is a per-client usage ledger at `/admin/usage`.
- **Catalog:** `GET /catalog/public` is public. It lists each model's status
  (`running`, `stopped`, …), `proxy_url`, `gateway_url`, `max_context`,
  `vision`, `reasoning` and `tool_calling`.
  - **Users can't start or stop models.** The GPU mutex makes models mutually
    exclusive, and whatever is running is what's available.
- **Reliability:**
  - Requests accept an `Idempotency-Key`. A replay returns 409, and streamed
    bodies aren't replayed.
  - A client disconnect cancels the upstream request.
  - A llama.cpp pod serves **one request at a time**; HA models run about 2
    pods.
  - Reasoning models need `max_tokens >= 2048`, or the `<think>` block uses up
    the budget.

### B1. Server-side LLM gateway (`txwtf/core/llm.py`)

- **The browser never talks to CremeAPI.** tx.wtf holds one **service token**
  and proxies every call.
  - Store it the way the Square credentials are stored: env vars
    `TXWTF_LLM_BASE_URL` and `TXWTF_LLM_TOKEN`, seeded into
    `globalsettings llm/*`, plus an `llm/enabled` kill-switch.
  - It is never sent to clients.
  - `/signup` accepts only the club's allowlisted IP ranges, which include the
    prod net, so cfos-00 can sign up for the token directly. Calls made with
    the token work from anywhere (D5).
  - CremeAPI does no metering or quotas of its own, so all spend control lives
    in tx.wtf.
- **Provider abstraction:** a thin OpenAI-compatible client with
  `base_url + bearer`. CremeAPI is just the first configured provider.
  - Route each model through its catalog `gateway_url` when it has one, and its
    `proxy_url` otherwise.
  - Port the patterns from the club's existing CremeAPI client,
    `atxcf-catx/atxcf/llm.py`: chat, tools and embeddings, a model preference
    list that skips models the catalog doesn't show as `running`, `<think>`
    stripping, and a fallback endpoint. Use httpx, not requests.
- **Attribution without PII:** send the OpenAI `user` field as a stable
  pseudonym, `HMAC(instance_secret, user_id)`. The operator can then see
  per-user abuse in `/admin/usage` without learning who the user is.
- **Catalog sync job:** poll `/catalog/public` about every 60 s and cache each
  model's status.
  - Admins **allowlist** models and set their prices. Only allowlisted
    models that are `running` appear in the picker.
  - Several models live today are "uncensored" variants, so the allowlist
    is a moderation decision (D6).
- **Concurrency:**
  - One in-flight prompt per user.
  - A per-model global semaphore sized to the upstream (about 2 for an HA
    llama.cpp model). Excess requests queue with a visible position or get a
    429.
  - A new `llm` rate-limit tier.

### B2. Metering: hold, then capture

Prices are per model, in SCRIP per 1K input tokens and per 1K output tokens
(D4).

- **New tables:**
  - `LlmModelPolicy`: model_id, enabled, prices, `max_tokens` cap and context
    cap.
  - `LlmConversation` and `LlmMessage`: persisted history owned by the user.
  - `LlmRequest`: uuid, user, conversation, model, status, prompt and
    completion tokens, held, charged, upstream status, and timestamps.
- **Flow:**
  1. **Hold.** Estimate the maximum cost: the prompt tokens (estimated from
     the message size) plus the capped `max_tokens`, at the model's rates. If
     the balance is short, refuse with a "top up" prompt. Otherwise move the
     hold from the user to a `__llm_escrow__` system account, and record the
     `LlmRequest` as `HELD`.
  2. **Call** upstream with `Idempotency-Key = LlmRequest.id` and
     `stream_options.include_usage = true`. Status goes to `STREAMING`.
  3. **Capture.** Compute the actual cost from the reported `usage`, or from
     the model's `/tokenize` if `usage` is missing. Never charge more than the
     hold. Move the actual cost from escrow to `__treasury__` and the rest
     back to the user, in **one** posting (A4). Status goes to `SETTLED`.
  4. **Failure or disconnect.**
     - If upstream fails before the first token, refund in full.
     - After that, charge for the tokens delivered (D4).
     - A sweeper job settles or refunds `LlmRequest`s left in `HELD` or
       `STREAMING` past a timeout, so escrow can't leak.
- **Rounding:** SCRIP has 2 decimals. Round each charge **up** to 0.01, with
  0.01 as the minimum charge. If that's too coarse, accrue usage and settle
  when it reaches 0.01.
- **Records:** each ledger leg carries `ref_type="llm_request"` and
  `ref_id` (A4). The chat UI shows the cost of each reply, and a usage page
  lists `LlmRequest`s.

### B3. Streaming API

- `POST /llm/chat/completions` takes an OpenAI-shaped body, a
  `conversation_id` and a `model_id`. With `stream: true` it returns
  `text/event-stream` and re-emits the upstream deltas. After the content it
  sends a final `txwtf.charge` event with the tokens, the charge and the new
  balance.
- The SPA consumes it with `fetch` and a `ReadableStream`. `EventSource` can't
  POST.
- **Proxy settings:** the reverse proxy must not buffer this path. On Apache,
  set `flushpackets=on` for `/llm/`. On nginx, send `X-Accel-Buffering: no`.
  CremeAPI sends SSE keep-alive comments while it evaluates the prompt;
  pass them through so idle timeouts don't fire.
- Add a non-streaming variant for clients that can't stream yet (the Ariadne
  client's first milestones).
- **Other endpoints:**
  - `GET /llm/models`: the allowlisted models with live status and prices.
  - CRUD on `/llm/conversations`.
  - `GET /llm/usage`.
  - Admin endpoints under `/admin/llm/*`: config, model policy and a usage
    roll-up.

### B4. Prompt chat window (SPA)

- Add a `#screen-chat` section, following the add-a-screen pattern in
  `app.js`: `urlToScreen` and `screenToUrl`, a `showScreen` case,
  `canAccessScreen`, and a menu button behind `data-requires-perm`.
- **Layout:** the conversation list on the left and the thread on the right.
  Reuse the DM message rendering (`renderDMMessage` and friends).
- **Model picker:** live status, context size, vision and reasoning badges,
  and price.
- **Composer:** shows the estimated maximum cost and the current balance, with
  a **Top Up** link to `/app/topup` (fixed in A1).
- **Replies:** stream in as rendered markdown. Run it through the existing
  HTML-escaping path, and add tests for it (there is already an escape-html
  spec). Reasoning `<think>` blocks start collapsed. Show the charge under
  each reply. The header balance updates live (A1's event fix).
- **Later:** image upload for vision models, and attaching a user's own files
  from the blob store.

### B5. Permissions, privacy and retention

- **Permissions:** add `LLMChat` (use the chat) and `LLMAdmin` (configure
  it). Append both **just before `NUM_CODES`** in `core/codes.py`; the codes
  are stored as ordinals.
  - Whether the default user group gets `LLMChat` is D7. The recommendation is
    yes, with `llm/enabled` off until launch.
- **Privacy:** prompts leave tx.wtf for Catamaran hardware. Say so in the UI
  and in the privacy policy.
- **Retention:** keep history under [DATA_RETENTION.md](../DATA_RETENTION.md),
  with delete-a-conversation and delete-all controls.
- **Abuse controls:** per-user daily spend caps, a minimum balance, and an
  admin kill-switch.

### B6. Later

- An AI bot account that answers @-mentions in DMs or streams, paid by the
  person who asks.
- Bot memory ([BOT_MEMORY.md](../BOT_MEMORY.md)) as retrieval context.
- Image and video generation through CremeAPI's `wan-executor` job flow,
  priced per job.
- Tool calling for models that support it.
- Federated users chatting against their local SCRIP balance.

---

## Sequencing

1. **A1 and A4.** These are small, self-contained txwtf PRs, and A4 is the
   base for B.
2. **B1–B3** (backend), then **B4** (SPA). B2 needs A4.
3. **A2** before **A6**. Run the dev.tx.wtf sandbox rehearsal, then turn on
   production with the owner, once the D2/D3 policy calls are made.
4. **A3 and A5** as needed. A5 is required before the Ariadne client's
   top-up milestone.

This work doesn't interrupt the in-flight infrastructure work: the systemd
cvcpkg cutover and the CI fixes in #304 and #306.

## Owner decisions

| # | Decision | Recommendation |
|---|----------|----------------|
| D1 | The canonical SCRIP/USD rate and the bundle ladder | Keep the seeded 5 SCRIP/$, derive the helper from it, and add a small volume bonus |
| D2 | Closed-loop SCRIP: may purchased SCRIP be transferred, federated or traded for crypto? | Closed-loop, or get advice first; check Square's acceptable-use terms |
| D3 | Terms, refund policy and tax | Publish before production |
| D4 | LLM prices per model, and the charge for partial or failed replies | Charge per 1K tokens, round up to 0.01, charge for what was delivered, refund in full on a pre-token failure |
| D5 | Upstream identity: one service token (signed up from the prod net) or a Keycloak-bound account | One dedicated service token for tx.wtf, not shared with atxcf-catx, plus the `user` pseudonym |
| D6 | The model allowlist (uncensored variants are live today) | Allowlist only; start with the general chat models |
| D7 | Default `LLMChat` permission | On for users, behind the `llm/enabled` kill-switch |
| D8 | Access at `join.tinyhost.xyz` is free. What do users get by paying SCRIP on tx.wtf? | Present it as integrated chat with history and priority; decide whether the free tier stays |

## Non-goals (for now)

- Running inference on tx.wtf hardware.
- Letting users start or stop upstream models.
- Exposing CremeAPI tokens to clients.
- Card-on-file subscriptions. Quota contracts already cover recurring charges
  in SCRIP.
