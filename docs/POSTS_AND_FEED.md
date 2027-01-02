# TX.WTF Posts, Feed & Monetization

This document describes the monetized post system, the ranked feed, and the
paid/ephemeral direct-message features that build on top of the core social
system documented in [SOCIAL_MEDIA_DESIGN.md](SOCIAL_MEDIA_DESIGN.md).

It covers tipping, paid/locked content, disappearing posts and messages, a
dislike/scoring system with per-user content filtering, a ranked feed
algorithm, paid promotions, per-post analytics, a system treasury that collects
platform fees, and account monetization with revenue sharing.

> **History:** These features shipped in **v0.3.0** (PR #166). They evolved
> from the design plan that previously lived at
> `docs/roadmap/POST_TYPES_AND_FEED.md`; the full design rationale, phased
> rollout, and v1-limitation notes are preserved in that file's **git
> history**.

---

## Table of Contents

- [Overview](#overview)
- [Monetization Concepts](#monetization-concepts)
- [Post Types](#post-types)
  - [Tipping](#1-tipping)
  - [Paid / Locked Posts](#2-paid--locked-posts)
  - [Disappearing Posts](#3-disappearing-posts)
  - [Paid-Disappearing Posts](#4-paid-disappearing-posts)
- [Deleted & Expired Posts (Tombstones)](#deleted--expired-posts-tombstones)
- [Dislike & Scoring System](#dislike--scoring-system)
- [Feed Algorithm](#feed-algorithm)
- [Paid Promotions](#paid-promotions)
- [Post Analytics & Revenue](#post-analytics--revenue)
- [Direct Message Features](#direct-message-features)
  - [Paid / Locked Messages](#paid--locked-messages)
  - [Disappearing Messages](#disappearing-messages)
  - [Message Reactions](#message-reactions)
  - [Group Chat Management](#group-chat-management)
- [System Treasury & Platform Fees](#system-treasury--platform-fees)
- [Account Monetization & Revenue Sharing](#account-monetization--revenue-sharing)
- [Content Rendering](#content-rendering)
  - [Custom Emoji Shortcodes](#custom-emoji-shortcodes)
  - [Re-rendering Stored HTML](#re-rendering-stored-html)
  - [Descriptions](#descriptions)
- [API Endpoint Reference](#api-endpoint-reference)
- [Data Models](#data-models)
- [Permissions](#permissions)
- [Configuration Settings](#configuration-settings)

---

## Overview

Posts were originally simple: a user writes markdown content with optional
attachments, and it appears in a purely chronological feed, with emoji
reactions as the only engagement signal.

The monetized post system adds an economy and a ranking layer on top of that
foundation, all denominated in **scrip** (the platform's internal currency,
settled through the double-entry [banking system](BANKING.md)):

- **Tipping** — send scrip directly to a post's author.
- **Paid/locked posts** — author sets a scrip price; content is obscured until
  the viewer pays to unlock.
- **Disappearing posts** — author sets a TTL; the post, its reply thread, and
  attachments auto-delete after expiration.
- **Paid promotions** — author pays the system to boost a post in the ranked
  feed.
- **Dislike/scoring** — a private thumbs-down powers a per-user "read level"
  filter that hides low-quality content.
- **Ranked feed** — a composite-score feed that surfaces promoted, popular, and
  high-scoring posts above pure chronology.
- **Tip & revenue visibility** — authors choose whether tip totals and unlock
  revenue are publicly displayed on their posts.
- **Post analytics** — per-post and per-author engagement and revenue metrics.
- **System treasury & platform fees** — a `__treasury__` account that collects
  admin-configurable fees on tips, unlocks, and DM unlocks, plus 100% of
  promotion spend.
- **Account monetization & revenue sharing** — monetized accounts receive a
  share of treasury revenue, distributed proportionally by engagement score.
- **DM monetization** — paid/locked messages, disappearing messages, message
  reactions, and role-based group chat management.

All amounts move through `Bank.transfer(...)` so every tip, unlock, promotion,
fee, and payout is recorded in the ledger and auditable.

---

## Monetization Concepts

| Concept | Description |
|---------|-------------|
| **Scrip** | The internal currency (`"SCRIP"`). All post/DM economy actions are scrip transfers settled in the ledger. |
| **`__bank__`** | Currency issuer/destroyer. Holds a **negative** balance equal to total scrip in circulation. |
| **`__scrip_reserve__`** | Holds Square-purchased scrip before distribution. **Positive** balance. |
| **`__treasury__`** | Collects platform fee revenue and promotion spend. **Positive** balance; redistributed to monetized accounts. |
| **Platform fee** | Optional percentage cut on tips/unlocks/DM-unlocks, routed to `__treasury__`. Defaults to **0%** (opt-in). |
| **Engagement score** | A cached per-user score (`User.engagement_score`) computed from activity attracted by a user's posts; drives revenue-share proportions. |

Fees are split inside a single logical operation: the fee leg transfers to
`__treasury__` and the net leg transfers to the recipient, both via
`Bank.transfer`.

---

## Post Types

### 1. Tipping

Send a scrip tip to any post's author (you cannot tip your own post).

- `POST /social/posts/{post_id}/tip` with `{ "amount": 50 }`.
- The platform fee (`platform_tip_fee_percent`, default `0.0`) is deducted to
  `__treasury__` with reason `platform_fee_tip`; the remainder transfers to the
  author with reason `post_tip`.
- A `PostTip` row records `amount` (gross), `fee_amount`, and `net_amount`.
  `Post.tip_count` and `Post.tip_total_scrip` are incremented (by `net_amount`).
- The author is notified and a `POST_TIPPED` event is emitted for real-time UI.
- `GET /social/posts/{post_id}/tips` lists tippers and amounts.

**Tip & revenue visibility** is author-controlled via two `Post` flags:

- `show_tip_total` (default `true`) — whether the tip total is shown to others.
- `show_revenue_total` (default `false`) — whether unlock revenue is shown to
  others.

The author always sees both totals on their own posts. The `tip_total_scrip`
and `revenue_scrip` fields are included in API responses only when visibility is
enabled or the viewer is the author.

### 2. Paid / Locked Posts

Authors set a scrip price; viewers who have not paid see a lock placeholder
instead of the content. Once paid, the post stays permanently unlocked for that
user.

- Created via `POST /social/posts` with `is_paid_content=true` and
  `price_scrip` (min 1).
- For a locked viewer, `content` is replaced with
  `🔒 This post is locked. Pay {price} scrip to unlock.`, `content_html` is
  stripped, and attachments are hidden. The author and unlocked viewers always
  see full content. Responses carry `is_locked`.
- `POST /social/posts/{post_id}/unlock` pays the price: the fee
  (`platform_unlock_fee_percent`, default `0.0`) goes to `__treasury__`
  (`platform_fee_unlock`), the net goes to the author (`post_unlock`), and a
  `PostUnlock` row records `amount_paid`/`fee_amount`/`net_amount`.
  `Post.unlock_count` and `Post.revenue_scrip` are incremented.
- `GET /social/posts/{post_id}/unlock/status` reports whether the current user
  has unlocked.

Lock masking is enforced on the feed, post-detail, reply lists
(`/replies`, `/replies/public`), and the embedded original inside a repost card.

### 3. Disappearing Posts

Posts with an expiration timer that auto-delete after the set duration. When the
parent expires, its entire reply thread and all attachments are hard-deleted.

- Created via `POST /social/posts` with `expires_in` (seconds). The post is
  stamped with `expires_at` and `is_ephemeral=true`.
- Responses carry `expires_at` and `time_remaining_seconds`.
- The shared `PostExpirationJob` purges expired posts each cycle and emits
  `POST_EXPIRED`.
- The composer offers preset durations (1h / 6h / 24h / 3d / 7d / 30d); the
  client renders a countdown badge from `time_remaining_seconds`.
- `DELETE /social/posts/{post_id}/expiration` makes the post permanent before it
  expires. The author may, and so may anyone holding `SocialPostUpdate` (a
  super-admin, or a group granted it).

### 4. Paid-Disappearing Posts

A composition of paid/locked and disappearing posts — no new fields. The content
is locked behind a paywall **and** auto-deletes when the timer expires; viewers
must pay before the clock runs out.

- Set both `price_scrip` and `expires_in` on `POST /social/posts`.
- Validation requires `expires_in ≥ 300` seconds when combined with a price, so
  paid content cannot disappear before anyone can reasonably unlock it.
- On expiration the post is hard-deleted for everyone (including those who
  unlocked); `PostUnlock` rows are cascaded and **payments are not refunded**.
- The card renders the lock overlay and the countdown badge together.

---

## Deleted & Expired Posts (Tombstones)

Navigating to a post that no longer exists returns an informative, structured
error rather than a bare 404.

`GET /social/posts/{post_id}` returns:

- **HTTP 410 Gone** for a post that existed but was deleted (by author or admin)
  or expired, with a `detail` body:

  ```json
  {
    "error": "post_gone",
    "reason": "expired",
    "message": "This post has expired and is no longer available.",
    "deleted_at": "2026-06-05T14:30:00Z",
    "author_username": "alice"
  }
  ```

- **HTTP 404 Not Found** for an ID that never existed, or a live post the viewer
  is not allowed to see (existence is not leaked).

`reason` is one of `deleted_by_author`, `deleted_by_admin`, `expired`,
`not_found`. Tombstones are persisted in the existing `SystemLog` table via the
`SocialPostDeleted` / `SocialPostExpired` event codes; `get_post_gone_info()`
reconstructs the reason. The frontend renders a `.post-gone` card with an icon,
headline, reason message, optional author link, and a "Go back to feed" button.

**Who may delete a post.** `DELETE /social/posts/{post_id}` lets the author
delete their own post (`SocialPostDeleteAsUser`, reason `deleted_by_author`).
Anyone holding `SocialPostDelete` (a super-admin, i.e. `User.is_admin`, or a
member of a group granted it) may delete anyone's, recorded as
`deleted_by_admin`. Anyone else gets 403. In the SPA, the post menu on someone
else's post offers "Delete as admin" to such an account.

**Notification cleanup is tombstone-driven and lazy.** Notifications that
reference a now-gone post or conversation are not deleted;
`resolve_gone_notifications()` resolves their staleness at read time against the
tombstone records (`SocialPostDeleted` / `SocialPostExpired` for posts,
`SocialDMDeleted` for whole-conversation deletion). The notifications endpoint
returns `stale: true` and a `gone_reason`, the inbox renders those entries
muted, and a click routes to the friendly gone card instead of dead-linking.

---

## Dislike & Scoring System

A private thumbs-down complements the existing emoji reactions and powers a
per-user content filter.

- The reserved `__dislike__` emoji backs a private dislike stored as a
  `Reaction` plus `Post.dislike_count`. `POST /social/posts/{post_id}/dislike`
  adds it; `DELETE` removes it. Like and dislike are mutually exclusive.
- `like_count` tracks only the explicit heart "like" reaction
  (`LIKE_EMOJI = "heart"`) — the positive axis of sentiment. **Every** reaction
  (heart or otherwise) increments `reaction_count`, the engagement signal, so a
  😢/😡 reaction counts as engagement without inflating the quality score.
- The dislike total is **not** shown publicly (to avoid pile-on); it is used
  silently for filtering and is visible to the post author.

**Score and read level:**

```
post_score = like_count - dislike_count
```

Each user has a `read_level` (default `-3`, clamped to `[-100, 100]`) meaning
"show me posts where `like_count - dislike_count >= my_read_level`". The filter
is applied at the DB level on all five timelines (home, friends, public, user,
hashtag). Promoted posts and the viewer's own posts bypass the filter.

- `GET /social/settings/read-level` returns the current value.
- `PUT /social/settings/read-level` updates it.

A content-filter slider above the feed exposes this ("Show everything" ↔ "Only
top-rated").

---

## Feed Algorithm

### Timelines

The SPA's feed screen has four tabs, each backed by its own endpoint. The
first three show top-level posts only (no replies), drop deleted posts and
posts from blocked users, apply the viewer's read level, and paginate with
`limit` / `before_id` (`has_more` / `next_before_id` in the response). The
fourth, **Network**, lists public posts received from peered servers; they are
not local posts, so it pages by `cursor` / `next_cursor`, has no ranking
modes, and its cards link to the post on its home server instead of offering
likes and replies.

| Tab | Endpoint | Authors | Visibilities |
|-----|----------|---------|--------------|
| Public | `GET /social/timeline/public` | everyone | `public` |
| Following | `GET /social/timeline/home` | accounts the viewer follows + the viewer | followed: `public`, `followers`, and `private` when the follow is mutual; own posts: any |
| Friends | `GET /social/timeline/friends` | mutual follows only | `public`, `followers`, `private` |
| Network | `GET /social/timeline/federated` | accounts on peered servers | `public` (see [FEDERATION.md](FEDERATION.md#subscriptions-and-the-federated-timeline)) |

The Following feed is **following-only** (issue #10): it never falls back
to public posts from accounts the viewer does not follow (promoted posts
included: a stranger's promotion is not injected into it), and a viewer who
follows nobody gets an empty `posts` list. `unlisted` posts from other
accounts are never surfaced in any feed. The SPA shows *"You're not
following anyone yet. Posts from accounts you follow will show up here."*
when the Following tab is empty. Because the SPA has no client-side follow
list, live `post.created` WebSocket events are not queued into the
Following (or Friends) tab; a refresh or tab switch reloads it from the
server.

### Ordering

The home and public timelines support `mode=ranked|latest|trending` (default
`ranked`) and echo the active `feed_mode` in the response. The friends timeline
honors `mode` as well.

`compute_feed_score(post, now)` (in `txwtf/core/social.py`) blends:

| Component | Weight | Notes |
|-----------|--------|-------|
| Recency | 0.4 | Exponential decay, 6-hour half-life |
| Engagement | 0.3 | `log1p(reaction_count + reply_count + repost_count + tip_count)` |
| Net sentiment | 0.2 | `max(like_count - dislike_count, -10) / 10` |
| Tip boost | 0.1 | `min(tip_total_scrip / 100, 1.0)` |

The composite is multiplied by the active promotion-tier multiplier (1.5× /
2.0× / 3.0×, else 1.0×).

**Modes:**

| Mode | Strategy |
|------|----------|
| `ranked` (default) | `compute_feed_score()` descending |
| `latest` | `created_at DESC` (pure chronology) |
| `trending` | Top posts by engagement in the last 24h |

Candidates are over-fetched (3×) and scored in Python; the DB query still
handles heavy filtering (visibility, deleted, blocked, read-level). Up to two
active promoted posts are injected at positions 0 and 4 on the first page of the
home/public feeds, with `PostPromotion.impressions` incremented when shown. On
the home (Following) feed only promotions by followed accounts (or the viewer)
are eligible; impressions are not recorded for promotions that are filtered out.

---

## Paid Promotions

Authors pay scrip to boost a post's ranking. Promotion spend goes **100%** to
`__treasury__` (non-refundable).

| Tier | Default Price | Duration | Score Multiplier |
|------|--------------|----------|------------------|
| basic | 100 scrip | 24 hours | 1.5× |
| standard | 500 scrip | 72 hours | 2.0× |
| premium | 2000 scrip | 168 hours | 3.0× |

Tier prices are admin settings (`promotion_*_price` in the monetization
settings); durations and multipliers live in `PROMOTION_TIER_CONFIG`.

- `GET /social/promotion/tiers` — list tiers, prices, durations, multipliers.
- `POST /social/posts/{post_id}/promote` with `{ "tier": "standard" }` —
  purchase (transfer to treasury, set `is_promoted`/`promoted_until`/
  `promotion_tier`).
- `DELETE /social/posts/{post_id}/promote` — cancel early (no refund).
- `GET /social/posts/{post_id}/promote/stats` — impressions and clicks
  (author-only).
- `POST /social/posts/{post_id}/promote/click` — records a click from a promoted
  slot.

`core/social.py` exposes `promote_post`, `cancel_promotion`,
`get_promotion_stats`, and `expire_promotions` (run by `PostExpirationJob`).
`PostResponse` carries `is_promoted` / `promoted_until` / `promotion_tier`, and
the UI shows a "⚡ Promoted" badge.

---

## Post Analytics & Revenue

Per-post and per-author analytics expose engagement and revenue metrics:

- `GET /social/posts/{post_id}/analytics` — per-post metrics (views, reactions,
  replies, reposts, tips, unlocks, and revenue).
- `GET /social/user/{user_id}/analytics` — per-author aggregate analytics.
- `GET /social/user/{user_id}/analytics/revenue` — per-author revenue
  breakdown.
- `POST /social/posts/views` — records post views (batched) that feed
  view counts and engagement scoring.

---

## Direct Message Features

These extend the conversation/DM system in
[SOCIAL_MEDIA_DESIGN.md](SOCIAL_MEDIA_DESIGN.md) with monetization, ephemerality,
reactions, and group management. All DM endpoints are under
`/social/dm/...`.

### Paid / Locked Messages

Senders attach a scrip price to a DM; recipients see a lock placeholder until
they pay. Works in 1-to-1 and group conversations (each participant unlocks
independently).

- Send with `price_scrip` on
  `POST /social/dm/conversations/{id}/messages`.
- Locked recipients see
  `🔒 Locked message. Pay {price} scrip to reveal.` with attachments hidden.
- `POST /social/dm/messages/{message_id}/unlock` pays: the fee
  (`platform_dm_unlock_fee_percent`, default `0.0`) goes to `__treasury__`
  (`platform_fee_dm_unlock`), the net to the sender (`dm_unlock`), recorded in a
  `DMUnlock` row. `DM_MESSAGE_UNLOCKED` is emitted.
- `GET /social/dm/messages/{message_id}/unlock/status` reports unlock status.

### Disappearing Messages

Messages that auto-delete after a timer; on expiration the message and its
attachments are hard-deleted.

- Send with `expires_in` (seconds); otherwise the conversation's
  `default_message_ttl` applies. The message is stamped `expires_at` /
  `is_ephemeral`.
- `PUT /social/dm/conversations/{id}/settings` sets or clears
  `default_message_ttl` (null disables disappearing mode for future messages).
- The shared `PostExpirationJob` purges expired DMs (deleting `DMAttachment`,
  `DMUnlock`, and backing files) and emits `DM_MESSAGE_EXPIRED`. The message
  list also hides past-due messages immediately.
- DM responses carry `expires_at` / `is_ephemeral` / `time_remaining_seconds`.

### Message Reactions

Emoji reactions on DMs, including a dedicated ❤️ like.

- `POST /social/dm/messages/{message_id}/reactions` with `{ "emoji": "heart" }`.
- `DELETE /social/dm/messages/{message_id}/reactions/{emoji}` removes it.
- `GET /social/dm/messages/{message_id}/reactions` lists reactions grouped by
  emoji.
- Backed by a dedicated `DMReaction` model and `DirectMessage.reaction_count`.
  Emits `DM_REACTION_ADDED` / `DM_REACTION_REMOVED`. The message list embeds a
  grouped `reactions` summary with a per-viewer `me` flag.

### Group Chat Management

Group conversations have roles (`owner` / `admin` / `member`) and full
membership management. The creator is seeded as `owner`. Join/leave/role/rename
events are recorded as system `DirectMessage` rows authored by the system user
(`sender_id == 0`) and surfaced via `DMResponse.is_system`.

| Action | Owner | Admin | Member |
|--------|:-----:|:-----:|:------:|
| Send messages | ✅ | ✅ | ✅ |
| Add participants | ✅ | ✅ | ❌ |
| Remove participants | ✅ | ✅ (not owner) | ❌ |
| Promote to admin | ✅ | ❌ | ❌ |
| Rename group | ✅ | ✅ | ❌ |
| Set disappearing timer | ✅ | ✅ | ❌ |
| Transfer ownership | ✅ | ❌ | ❌ |
| Delete group | ✅ | ❌ | ❌ |
| Leave group | ✅* | ✅ | ✅ |

\* The owner must transfer ownership before leaving.

Endpoints:

- `POST /social/dm/conversations/group` — create a group conversation.
- `GET /social/dm/conversations/{id}/participants` — list participants.
- `POST /social/dm/conversations/{id}/participants` — add user(s)
  (`{ "user_ids": [...] }`).
- `DELETE /social/dm/conversations/{id}/participants/{user_id}` — remove a
  participant.
- `PUT /social/dm/conversations/{id}/participants/{user_id}/role` — change role.
- `POST /social/dm/conversations/{id}/participants/{user_id}/transfer-ownership`
  — transfer ownership.
- `POST /social/dm/conversations/{id}/leave` — leave the group.
- `PUT /social/dm/conversations/{id}` — rename / update.
- `DELETE /social/dm/conversations/{id}` — owner-only hard delete.

Emits `DM_PARTICIPANT_ADDED` / `DM_PARTICIPANT_REMOVED` /
`DM_PARTICIPANT_ROLE_CHANGED`, `DM_CONVERSATION_UPDATED` /
`DM_CONVERSATION_DELETED`, and `GROUP_INVITE` / `GROUP_REMOVED` /
`GROUP_ROLE_CHANGED` notifications.

---

## System Treasury & Platform Fees

`__treasury__` is a system bank account created on startup alongside `__bank__`
and `__scrip_reserve__`. Unlike `__bank__` (a negative liability), the treasury
holds a **positive** balance representing platform revenue available for
redistribution.

**Revenue streams:**

| Source | Setting | Default | Flow |
|--------|---------|---------|------|
| Post tips | `platform_tip_fee_percent` | 0% | `fee = amount × rate` → treasury |
| Post unlocks | `platform_unlock_fee_percent` | 0% | `fee = price × rate` → treasury |
| DM unlocks | `platform_dm_unlock_fee_percent` | 0% | `fee = price × rate` → treasury |
| Promotions | *(no setting — always 100%)* | 100% | full promotion price → treasury |

Fees default to 0% so the platform cut is opt-in; promotions always fund the
treasury (that *is* the product — paying the system for visibility).

**Admin endpoints** (permission `MonetizationAdmin`, under `/admin/billing`):

- `GET /admin/billing/treasury/balance` — current treasury balance.
- `GET /admin/billing/treasury/revenue` — revenue breakdown by source over time.
- `GET /admin/billing/treasury/settings` — current monetization settings.
- `PUT /admin/billing/treasury/settings` — update fee percentages, revenue
  share, payout interval, and defaults.

---

## Account Monetization & Revenue Sharing

Monetized accounts receive a share of treasury revenue, distributed
proportionally by engagement score.

**Engagement score** (`compute_engagement_score`, in
`txwtf/core/monetization.py`) sums weighted activity attracted by a user's
non-deleted posts over a rolling window (`score_window_days`, default 30):
views, reactions, replies (excluding self-replies), tips, unlocks, and posts
authored. Weights are admin settings (`score_weight_*`). The result is cached on
`User.engagement_score` and refreshed each payout cycle. Every user has a score,
shown as a "⭐ {score}" badge on user cards.

**Monetization status** (`set_user_monetization`) is an idempotent admin toggle
that updates `User.is_monetized` and timestamps, writes a `MonetizationEvent`
audit row, grants/revokes the `Monetized` emblem, notifies the user, and emits
`social.account_monetized` / `social.account_demonetized`.

**Payout cycle** (`run_payout_cycle`, run by `MonetizationPayoutJobManager`,
default hourly, firing once per `revenue_share_interval_hours`):

1. **Window revenue** = sum of treasury inflows during the cycle window (not the
   full balance), net of refunds (`BillingRefund` rows in the window).
2. **Pool** = `window_revenue × revenue_share_percent` (default 20%), clamped to
   the treasury balance.
3. **Eligible accounts** = `is_monetized = true`; zero-score accounts are
   skipped.
4. **Share** = `pool × (user_score / total_scores)`; dust below `MIN_PAYOUT`
   (0.01) is skipped.
5. Transfers run treasury → user (`monetization_payout`), write
   `MonetizationPayout` rows, notify recipients, and emit
   `social.monetization_payout_completed`.

**API** (`txwtf/api/monetization.py`):

- Admin (permission `MonetizationAdmin`):
  - `PUT /admin/users/{user_id}/monetization` — toggle a user's status.
  - `GET /admin/monetization/accounts` — list monetized accounts.
  - `GET /admin/monetization/payouts` — payout history.
  - `GET /admin/monetization/analytics` — dashboard data.
  - `GET /admin/monetization/events` — monetization audit log.
  - `PUT /admin/settings/monetization/default` — set `default_monetized`.
  - `POST /admin/monetization/payout/trigger` — manually run a payout cycle.
- Self (permission `SocialMonetizationReadAsUser`):
  - `GET /social/monetization/me` — own monetization status and last payout.
  - `GET /social/monetization/me/score` — own engagement-score breakdown.

`GET /user/list` gains `min_engagement_score` / `max_engagement_score` /
`is_monetized` filters and `order_by=engagement_score`.

---

## Content Rendering

Posts and direct messages store two bodies: `content`, exactly what the
client sent (plain text, or Quill HTML from the SPA composer), and
`content_html`, the rendered HTML every client displays. `content_html` is
produced **once, on create or edit**, by `render_content_html()` in
`txwtf/core/social.py`:

1. **Sanitize** (rich HTML only). Quill output passes through an nh3
   allow-list of tags and attributes; scripts, event handlers and unknown
   attributes are dropped and links get `rel="noopener noreferrer"`. Quill 2
   emits every list as `<ol>` with `data-list="bullet|ordered"` items, so an
   all-bullet `<ol>` is rewritten to a real `<ul>` first; the SPA styles
   `.post-content ul` / `ol` with normal markers.
2. **Link** text nodes: `@mentions` and `#hashtags` become anchors and URLs
   become `<a class="post-link">` (pointing at the `/l/<code>` short link when
   one exists). Text already inside `<a>`, `<pre>` and `<code>` is left alone.
3. **Emoji shortcodes** are replaced last (see below).

Direct messages use the same pipeline without short links. Messages in
end-to-end-encrypted conversations are ciphertext and are never rendered
server-side.

### Custom Emoji Shortcodes

A shortcode is `:name:` where `name` is 1 to 64 characters of
`A-Z a-z 0-9 _ + -`, matched case-insensitively against the emoji table.
Custom image emoji render as `<img class="custom-emoji">` served from
`/social/emojis/{id}/image`; standard emoji render as `<span class="emoji">`
with the glyph. Unknown names are left as typed.

That endpoint serves the instance's own copy of the image, never a redirect to
where it came from, so it carries the instance's CORS headers (the same ones
`/uploads` answers with) and a browser client on another origin can read its
pixels. A custom emoji made from an image URL, including every emoji a Slack
import brings in, keeps that URL as `source_url`; the image is downloaded once
into the storage uploads use (PNG, GIF, JPEG or WebP, at most 2 MiB, through
the same SSRF guard as link previews) and `url` becomes
`/social/emojis/{id}/image`. The Slack import downloads as it imports and
reports an image it can't get in `errors` instead of creating the emoji.
Other emojis are copied on their first image request, and all at once by
the [emoji image copy job](JOBS.md#emojiimagecopyjobmanager) 30 seconds after
every start and hourly (or by hand with
[`txwtf copy-emoji-images`](CLI.md#copy-emoji-images)). A copy that fails is
a 502 with `Retry-After`, and is not tried again for ten minutes.

A shortcode only counts when it **stands on its own**: the opening colon may
not be preceded by a letter, digit or underscore, and the closing colon may
not be followed by one. `:smile:`, `(:smile:)`, `":smile:"` and adjacent
`:a::b:` all render; `14:50:47`, `16:9:`, `abc:def:ghi` and `word:emoji:`
never do (before this rule an emoji named `50` turned every timestamp into an
image). The check is made on the raw text before linking, so a shortcode
glued to a mention or hashtag (`@bob:smile:`) is not one either.

### Re-rendering Stored HTML

Because `content_html` is stored, a renderer change does not touch existing
rows until they are re-rendered. `scripts/rerender_posts.py` re-renders posts
(and, with `--include-dms`, plaintext DMs) with the current renderer,
preserving each post's existing short links; see
[Production Deployment: Re-render Stored Post HTML](PRODUCTION_DEPLOYMENT.md#maintenance-re-render-stored-post-html).

### Descriptions

Profile, hashtag and stream descriptions are Quill HTML too. They go through
the same sanitizer on write (`update_user`, tag and stream updates) and again
in the response models on read, so rows written before the sanitizer existed
are cleaned without a backfill. They are not linkified and do not render
emoji shortcodes.

---

## API Endpoint Reference

All social endpoints are mounted under the `/social` prefix; admin billing under
`/admin/billing`; monetization admin/self routes as shown.

### Posts

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/social/posts` | Create a post (supports `price_scrip`, `expires_in`) |
| GET | `/social/posts/{id}` | Get a post (410 Gone if deleted/expired) |
| GET | `/social/posts/{id}/public` | Public (unauthenticated) post view |
| PUT | `/social/posts/{id}` | Edit a post |
| DELETE | `/social/posts/{id}` | Delete a post (the author, or anyone holding `SocialPostDelete`) |
| GET | `/social/posts/{id}/replies` | List replies |
| GET | `/social/posts/{id}/replies/public` | Public replies |
| GET | `/social/posts/{id}/thread` | Full thread |
| POST | `/social/posts/views` | Record post views (batch) |

### Tipping, Unlocking & Promotion

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/social/posts/{id}/tip` | Tip a post |
| GET | `/social/posts/{id}/tips` | List tips |
| POST | `/social/posts/{id}/unlock` | Pay to unlock a paid post |
| GET | `/social/posts/{id}/unlock/status` | Unlock status |
| GET | `/social/promotion/tiers` | List promotion tiers |
| POST | `/social/posts/{id}/promote` | Promote a post |
| DELETE | `/social/posts/{id}/promote` | Cancel promotion |
| GET | `/social/posts/{id}/promote/stats` | Promotion stats (author) |
| POST | `/social/posts/{id}/promote/click` | Record a promoted-slot click |

### Reactions, Dislikes & Read Level

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/social/posts/{id}/reactions` | Add a reaction |
| GET | `/social/posts/{id}/reactions` | List reactions |
| DELETE | `/social/posts/{id}/reactions` | Remove a reaction |
| POST | `/social/posts/{id}/dislike` | Add a dislike |
| DELETE | `/social/posts/{id}/dislike` | Remove a dislike |
| GET | `/social/settings/read-level` | Get read level |
| PUT | `/social/settings/read-level` | Set read level |

### Feed & Analytics

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/social/timeline/public` | Public timeline (`mode=`) |
| GET | `/social/timeline/home` | Following timeline: followed users + own posts (`mode=`) |
| GET | `/social/timeline/friends` | Friends timeline: mutual follows (`mode=`) |
| GET | `/social/timeline/public/feed` | Public ranked feed (`mode=`) |
| GET | `/social/timeline/federated` | Public posts from peered servers (`limit`, `cursor`, `include_replies`, `origin`); `/social/timeline/federated/feed` without auth |
| GET | `/social/hashtags/{hashtag}/feed` | Hashtag feed |
| GET | `/social/posts/{id}/analytics` | Per-post analytics |
| GET | `/social/user/{id}/analytics` | Per-author analytics |
| GET | `/social/user/{id}/analytics/revenue` | Per-author revenue |

### Direct Messages

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/social/dm/conversations` | List conversations, each with the caller's own `unread_count` and `last_read_at` |
| POST | `/social/dm/conversations` | Start a 1-to-1 conversation |
| POST | `/social/dm/conversations/group` | Create a group |
| GET | `/social/dm/conversations/{id}/messages` | List messages |
| POST | `/social/dm/conversations/{id}/messages` | Send a message (`price_scrip`, `expires_in`); refused into an encrypted conversation (409 `E2EEConversationEncrypted`, ENCRYPTED_MESSAGING.md) |
| POST | `/social/dm/conversations/{id}/read` | Mark read |
| POST | `/social/dm/conversations/{id}/bridged` | Mark it as reaching a Direct Connect hub, so it can't be encrypted (participants; set once) |
| PUT | `/social/dm/conversations/{id}/settings` | Set conversation settings (TTL) |
| PUT | `/social/dm/conversations/{id}` | Rename / update group |
| DELETE | `/social/dm/conversations/{id}` | Delete group (owner) |
| POST | `/social/dm/conversations/{id}/leave` | Leave group |
| GET | `/social/dm/conversations/{id}/participants` | List participants |
| POST | `/social/dm/conversations/{id}/participants` | Add participants (not a guest to an encrypted group: 409 `E2EEConversationHasGuest`) |
| DELETE | `/social/dm/conversations/{id}/participants/{user_id}` | Remove participant |
| PUT | `/social/dm/conversations/{id}/participants/{user_id}/role` | Change role |
| POST | `/social/dm/conversations/{id}/participants/{user_id}/transfer-ownership` | Transfer ownership |
| POST | `/social/dm/messages/{id}/unlock` | Unlock a paid message |
| GET | `/social/dm/messages/{id}/unlock/status` | Unlock status |
| POST | `/social/dm/messages/{id}/reactions` | Add a reaction |
| GET | `/social/dm/messages/{id}/reactions` | List reactions |
| DELETE | `/social/dm/messages/{id}/reactions/{emoji}` | Remove a reaction |

The list carries the caller's own read state only, never another participant's:
`unread_count` is how many messages from others came since it last read the
conversation, and `last_read_at` is when it did (`POST .../read`, which clears the
count). Both are `null` in a conversation's other responses. Guests get theirs too,
since the list is one of their routes.

### Treasury & Monetization (admin / self)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/admin/billing/treasury/balance` | Treasury balance |
| GET | `/admin/billing/treasury/revenue` | Revenue breakdown |
| GET | `/admin/billing/treasury/settings` | Monetization settings |
| PUT | `/admin/billing/treasury/settings` | Update settings |
| PUT | `/admin/users/{id}/monetization` | Toggle a user's monetization |
| GET | `/admin/monetization/accounts` | List monetized accounts |
| GET | `/admin/monetization/payouts` | Payout history |
| GET | `/admin/monetization/analytics` | Analytics dashboard data |
| GET | `/admin/monetization/events` | Monetization audit log |
| PUT | `/admin/settings/monetization/default` | Set default monetization |
| POST | `/admin/monetization/payout/trigger` | Trigger a payout cycle |
| GET | `/social/monetization/me` | Own monetization status |
| GET | `/social/monetization/me/score` | Own engagement score |

---

## Data Models

Defined in `txwtf/core/model.py` (see [ARCHITECTURE.md](ARCHITECTURE.md) for the
broader schema).

**New tables:**

| Model | Purpose |
|-------|---------|
| `PostTip` | A tip on a post (`amount`, `fee_amount`, `net_amount`) |
| `PostUnlock` | A paid unlock of a post |
| `PostPromotion` | A paid promotion (`promotion_tier`, `expires_at`, `impressions`, `clicks`) |
| `DMUnlock` | A paid unlock of a DM |
| `DMReaction` | An emoji reaction on a DM |
| `MonetizationPayout` | A revenue-share payout (`engagement_score`, `window_revenue`, `pool_total`) |
| `MonetizationEvent` | Audit log of monetization status changes |

**Extended `Post` fields:** `is_paid_content`, `price_scrip`, `unlock_count`,
`revenue_scrip`, `tip_count`, `tip_total_scrip`, `show_tip_total`,
`show_revenue_total`, `expires_at`, `is_ephemeral`, `like_count`,
`dislike_count`, `is_promoted`, `promoted_until`, `promotion_tier`.

**Extended `User` fields:** `is_monetized`, `monetized_at`, `demonetized_at`,
`monetization_set_by`, `engagement_score`, `engagement_score_updated_at`,
`read_level`.

**Extended DM fields:** `DirectMessage` gains `is_paid_content`, `price_scrip`,
`unlock_count`, `revenue_scrip`, `expires_at`, `is_ephemeral`,
`reaction_count`; `Conversation` gains `max_participants`,
`default_message_ttl`; `ConversationParticipant` gains `role`, `invited_by_id`.

New enums include `PostGoneReason` and `PromotionTier`.

---

## Permissions

These features add the following [permission codes](PERMISSIONS.md), granted to
the `user` group except where noted:

- **DM unlocks:** `SocialDMUnlockCreate(AsUser)`, `SocialDMUnlockReadAsUser`.
- **DM reactions:** `SocialDMReactionCreate(AsUser)`,
  `SocialDMReactionDelete(AsUser)`, `SocialDMReactionReadAsUser`.
- **Group management:** `SocialConversationManage(AsUser)`.
- **Monetization (self):** `SocialMonetizationReadAsUser`.
- **Monetization (admin):** `MonetizationAdmin`.

---

## Configuration Settings

Monetization settings are the `monetization.*` settings (`state_node`; defaults in
`MONETIZATION_SETTINGS_DEFAULTS`). Percentages are decimals in `0.0–1.0`.

| Key | Default | Purpose |
|-----|---------|---------|
| `monetization/platform_tip_fee_percent` | `0.0` | Fee on tips |
| `monetization/platform_unlock_fee_percent` | `0.0` | Fee on post unlocks |
| `monetization/platform_dm_unlock_fee_percent` | `0.0` | Fee on DM unlocks |
| `monetization/revenue_share_percent` | `0.20` | Treasury share redistributed |
| `monetization/revenue_share_interval_hours` | `24` | Payout cycle interval |
| `monetization/default_monetized` | `false` | New accounts start monetized |
| `monetization/score_weight_views` | `1.0` | Engagement weight: views |
| `monetization/score_weight_reactions` | `3.0` | Engagement weight: reactions |
| `monetization/score_weight_replies` | `5.0` | Engagement weight: replies |
| `monetization/score_weight_tips` | `10.0` | Engagement weight: tips |
| `monetization/score_weight_unlocks` | `10.0` | Engagement weight: unlocks |
| `monetization/score_weight_posts` | `2.0` | Engagement weight: posts authored |
| `monetization/score_window_days` | `30` | Engagement rolling window |
| `monetization/promotion_basic_price` | `100` | Basic promotion price |
| `monetization/promotion_standard_price` | `500` | Standard promotion price |
| `monetization/promotion_premium_price` | `2000` | Premium promotion price |

---

## Related Documentation

- [Social Media Design](SOCIAL_MEDIA_DESIGN.md) — core posts, reactions,
  hashtags, follows, DMs, attachments.
- [Banking](BANKING.md) — double-entry ledger that settles all scrip movement.
- [Messaging](MESSAGING.md) — event bus and WebSocket delivery for real-time
  updates.
- [Permissions](PERMISSIONS.md) — permission codes and groups.
- [API Reference](API_REFERENCE.md) — full REST endpoint catalogue.
- [Architecture](ARCHITECTURE.md) — system overview and data layer.
