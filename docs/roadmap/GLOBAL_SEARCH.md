# Plan: Global Search

Add a unified search feature that lets users find **everything they have access to** — posts, hashtags, users, profiles, currencies, markets, loans, groups, files, links, direct messages, and API documentation — from a single search bar in the navbar. Public data is searchable by everyone; private data is searchable only by users who have access to it. Results can be scoped and filtered by owner (user or group), category, visibility, and date range.

## TL;DR

Today there is no unified search. A couple of isolated `ILIKE` filters exist (file library, link shortener) but there is no way to search across content types. Users must scroll feeds, manually navigate to hashtag pages, or browse the user list to find content. The search feature adds:

- A **search icon** in the navbar (between News and the notification area)
- A **search modal** with a text input, category filter tabs, **scope/owner filters**, and paginated results
- A **backend API** endpoint `GET /search` that fans out across **all searchable content types** (social, financial, organizational, and documentation) in a single call, returning only what the requesting user is authorized to see
- **Access-aware results** — public records for everyone; private records (DMs, private posts, a user's own financial records, group-owned resources) only for users with access
- **Filtering & scoping** — restrict a search to a specific owner (`mine`, a user, or a group), a category, a visibility level, or a date range
- **Clickable results** that navigate directly to the relevant screen (post detail, user profile, hashtag feed, market view, loan detail, group page, API docs, etc.)

## Scope

### What gets searched

Searchable content is split into **public** data (visible to everyone, including anonymous/unauthenticated users where the endpoint allows) and **access-controlled** data (only returned to users who have access). The search engine enforces the same visibility rules as the rest of the application — search never widens access.

#### Public data (searchable by everyone)

| Category | Searchable Fields | Result Links To |
|----------|------------------|-----------------|
| **Posts** | `Post.content` (raw markdown text) — `PUBLIC`/`UNLISTED` only | `showPostDetail(postId)` → post detail view |
| **Hashtags** | `Tag.name`, `Tag.slug`, `Tag.description` | `showScreen('hashtag')` → hashtag feed |
| **Users** | `User.username`, `User.name` | `showProfileScreen(userId)` → user profile |
| **Profiles** | `User.description` (bio text) | `showProfileScreen(userId)` → user profile |
| **Currencies** | `Currency.symbol`, `Currency.description` | `showScreen('markets')` → currency/asset detail |
| **Markets** | Trading pairs (base/quote `Currency.symbol`), market metadata | `showScreen('markets')` → market/trading view |
| **Loan offers** | `LoanOffer.description` + terms — `OPEN`/public offers in the lending marketplace | `showScreen('loans')` → loan offer detail |
| **Groups** | `Group.name`, `Group.desc` — public groups | `showScreen('group')` → group page |
| **Emoji** | `Emoji.name`, `Emoji.shortcode`, `Emoji.description` — custom/public emoji | emoji picker / detail |
| **Links** | `ShortenedUrl.original_url`, `og_title`, `og_description`, `domain` — public links | external link |
| **API Docs** | OpenAPI operation summaries, descriptions, paths | External link → `/docs#/operation_id` or anchor |

#### Access-controlled data (searchable only by users with access)

| Category | Searchable Fields | Access Rule | Result Links To |
|----------|------------------|-------------|-----------------|
| **Private posts** | `Post.content` for `PRIVATE`/`FOLLOWERS`/`GROUP` posts | Author, follower, or group member per `Post.visibility` | `showPostDetail(postId)` |
| **Direct messages** | `DirectMessage.content` | Sender or a participant in the `Conversation` | open conversation at message |
| **Files** | `UserFile.original_name`, `description`, `alt_text` | Owner, group share (`shared_with_group_id`), or global | media/file view |
| **Bank accounts** | `BankAccount.name` | `user_id` owner (or group-owned) | `showScreen('bank')` |
| **Loans** | `Loan`, `LoanOffer.description` | `borrower_user_id` / `lender_user_id` party | `showScreen('loans')` |
| **Orders** | `LimitOrder` (by pair/account) | `account_id` owner | `showScreen('markets')` |
| **Wallet records** | `DepositAddress.address`, `ExternalDeposit.tx_hash`, `ExternalWithdrawal.to_address`, `currency_symbol` | `user_id` owner | `showScreen('wallet')` |
| **Billing** | `BillingOrder`, `BillingSKU.display_name`/`description`, `QuotaContract` | `customer_user_id` / `owner_user_id` | `showScreen('billing')` |
| **Private groups** | `Group.name`, `Group.desc` | `GroupAssociation` membership | `showScreen('group')` |
| **Email addresses** | `EmailAddress.email`, `domain` | `owner_user_id` / `owner_group_id` | `showScreen('mailbox')` |

> Access-controlled categories are only included when the request is authenticated. The searching user's `user_id` (from the JWT) and their group memberships are used to filter results at the **query level** — never via post-hoc application filtering — so no unauthorized row is ever loaded.

### What is NOT in scope (v1)

- Real-time / streaming search results (live-updating as new content is posted)
- File/attachment **content** search (extracting and indexing text inside PDFs, images via OCR, etc. — file *metadata* like name/description/alt-text IS searchable)
- Searching raw ledger entries / individual transactions (financial search targets named entities — currencies, markets, accounts, orders, loans, wallet records — not every double-entry line)

> **Global vs. local.** "Global search" means finding objects wherever they
> live — **local or federated**. The cross-domain building block already ships:
> `federated_search()` (trust-gated live peer fan-out over the signed S2S
> transport, with an instant local lazy-cache tier) and the peer-facing
> `GET /federation/search` endpoint (see
> [FEDERATION.md](../FEDERATION.md#federated-search) and
> [Federated search — implemented](#federated-search--implemented) below). This
> plan covers the **local** categories (posts, users, files, DMs, finances, …)
> and the user-facing `GET /search` endpoint that **composes** local results
> with the federated fan-out into one ranked, provenance-tagged result set.

## Architecture

### Backend: `GET /search`

A single unified endpoint that fans out to per-category queries and merges results. Access-controlled categories are filtered by the authenticated user's identity and group memberships; the endpoint also accepts **scope** and **filter** parameters to narrow a search to a particular owner, category set, visibility, or time window.

```
GET /search?q=<term>
            &categories=posts,hashtags,users,currencies,markets,loans,groups,emoji,links,files,dms,api_docs
            &scope=all
            &owner_user_id=<id>
            &owner_group_id=<id>
            &visibility=<level>
            &date_from=<iso8601>
            &date_to=<iso8601>
            &sort=relevance
            &limit=10
            &offset=0
```

**Parameters:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `q` | string | required | Search term (min 2 chars) |
| `categories` | string | all categories | Comma-separated list of categories to search. Access-controlled categories are silently dropped for unauthenticated requests. |
| `scope` | string | `all` | Ownership scope: `all` (everything the user may see), `mine` (only records owned by the requesting user), `user:<id>` (records owned by a specific user — public records only unless it's the requester), `group:<id>` (records owned by a group the user belongs to). |
| `owner_user_id` | int | — | Restrict results to a specific owning user. Combined with access checks (you only see that user's private records if it's you). |
| `owner_group_id` | int | — | Restrict results to a specific owning group. Requires membership for that group's private records. |
| `visibility` | string | — | Restrict to a visibility level (`PUBLIC`, `UNLISTED`, `FOLLOWERS`, `GROUP`, `PRIVATE`). Applied to categories that have a visibility concept (posts). |
| `date_from` | ISO 8601 | — | Only results created at/after this timestamp. |
| `date_to` | ISO 8601 | — | Only results created at/before this timestamp. |
| `sort` | string | `relevance` | Result ordering: `relevance` (FTS rank), `recent` (newest first), `popular` (by engagement/usage where available). |
| `limit` | int | `10` | Max results per category (hard cap 50). |
| `offset` | int | `0` | Pagination offset (applied per category). |
| `autocomplete` | bool | `false` | If true, return lightweight suggestions (name/title only, no snippets) for typeahead. |

**Filter & scope semantics:**

- `scope`, `owner_user_id`, and `owner_group_id` are **additive narrowing filters** layered on top of the baseline access check. They can never broaden access — e.g. `owner_user_id=<someone-else>` returns only that user's *public* records (their private posts/DMs/finances stay hidden).
- `scope=mine` is the fast path for "find everything I own" across every category (my posts, my files, my bank accounts, my loans, my orders, my wallet records, my DMs, my groups, etc.).
- `scope=group:<id>` finds everything **owned by or shared with** a group the requester belongs to (group posts, group files, group emoji, group tags, group email addresses, group bank accounts).
- Each ownership convention in the data model is honored: `user_id`, `owner_user_id`, `creator_user_id`, `sender_id`, `lender_user_id`/`borrower_user_id` (user scope) and `owner_group_id`, `shared_with_group_id`, `visible_to_group_id` (group scope).

**Response:**

```json
{
  "query": "bitcoin",
  "results": {
    "posts": {
      "items": [
        {
          "id": 42,
          "type": "post",
          "title": null,
          "snippet": "...just bought some <mark>bitcoin</mark> today...",
          "author": {"id": 5, "username": "alice", "avatar_url": "..."},
          "created_at": "2026-06-01T12:00:00Z",
          "url": "/app/post/42"
        }
      ],
      "total": 37
    },
    "hashtags": {
      "items": [
        {
          "id": 8,
          "type": "hashtag",
          "title": "#bitcoin",
          "snippet": "Discussion about Bitcoin and cryptocurrency",
          "post_count": 124,
          "url": "/app/hashtag/bitcoin"
        }
      ],
      "total": 2
    },
    "users": {
      "items": [
        {
          "id": 5,
          "type": "user",
          "title": "alice",
          "snippet": "Bitcoin maximalist and coffee addict",
          "avatar_url": "...",
          "url": "/app/profile/5"
        }
      ],
      "total": 1
    },
    "currencies": {
      "items": [
        {
          "id": 3,
          "type": "currency",
          "title": "BTC",
          "snippet": "Bitcoin — on-chain settled <mark>bitcoin</mark> balance",
          "url": "/app/markets?currency=BTC"
        }
      ],
      "total": 1
    },
    "markets": {
      "items": [
        {
          "id": null,
          "type": "market",
          "title": "BTC/USD",
          "snippet": "<mark>Bitcoin</mark> / US Dollar trading pair",
          "last_price": "65000.00",
          "url": "/app/markets?pair=BTC-USD"
        }
      ],
      "total": 2
    },
    "loans": {
      "items": [
        {
          "id": 19,
          "type": "loan_offer",
          "title": "Loan offer · 1.5 BTC @ 4.2% / 30d",
          "snippet": "Collateralized <mark>bitcoin</mark> loan, flexible repayment",
          "status": "OPEN",
          "url": "/app/loans/offer/19"
        }
      ],
      "total": 4
    },
    "groups": {
      "items": [
        {
          "id": 6,
          "type": "group",
          "title": "Bitcoin Builders",
          "snippet": "A group for <mark>bitcoin</mark> developers",
          "member_count": 42,
          "url": "/app/group/6"
        }
      ],
      "total": 1
    },
    "dms": {
      "items": [
        {
          "id": 88,
          "type": "direct_message",
          "title": "Conversation with alice",
          "snippet": "...did you send the <mark>bitcoin</mark> yet?...",
          "author": {"id": 5, "username": "alice", "avatar_url": "..."},
          "created_at": "2026-06-03T14:10:00Z",
          "url": "/app/messages/3?message=88"
        }
      ],
      "total": 2
    },
    "files": {
      "items": [
        {
          "id": 31,
          "type": "file",
          "title": "bitcoin-whitepaper.pdf",
          "snippet": "Annotated copy of the <mark>bitcoin</mark> whitepaper",
          "url": "/app/media/31"
        }
      ],
      "total": 1
    },
    "api_docs": {
      "items": [
        {
          "type": "api_doc",
          "title": "GET /social/timeline/public",
          "snippet": "Get the public timeline of posts",
          "url": "/docs#/Social/get_public_timeline_social_timeline_public_get"
        }
      ],
      "total": 3
    }
  },
  "scope": "all",
  "search_id": "a1b2c3"
}
```

> Categories not shown above (`links`, `emoji`, `orders`, `wallet`, `billing`, `bank`, `email`) follow the same `{ "items": [...], "total": N }` envelope. Each item always carries a `type`, a human-readable `title`, an optional `snippet` with `<mark>` highlighting, a `url`, and category-specific metadata (e.g. `status`, `member_count`, `last_price`). Access-controlled categories are omitted entirely from the response when the request is unauthenticated.

### Backend implementation

New file: `txwtf/api/search.py` — search router mounted at `/search`.

**Core search logic** (`txwtf/core/search.py`):

All search functions accept a shared `SearchFilters` object so that scope/owner/visibility/date filters are applied uniformly across every category. The functions that touch access-controlled data also take the requesting user's identity and group memberships and apply them at the query level.

```python
@dataclass
class SearchFilters:
    """Shared narrowing filters applied across every category."""
    scope: str = "all"               # "all" | "mine" | "user:<id>" | "group:<id>"
    owner_user_id: int | None = None
    owner_group_id: int | None = None
    visibility: str | None = None    # PUBLIC | UNLISTED | FOLLOWERS | GROUP | PRIVATE
    date_from: datetime | None = None
    date_to: datetime | None = None
    sort: str = "relevance"          # relevance | recent | popular

@dataclass
class SearchActor:
    """Identity used to scope access-controlled categories."""
    user_id: int | None = None       # None => anonymous (public categories only)
    group_ids: list[int] = field(default_factory=list)
    following_ids: list[int] = field(default_factory=list)

# ---- Public categories (no actor required) ----
async def search_posts(session, query, filters, actor, limit, offset, use_fts=True) -> dict:
    """Search Post.content. Public/unlisted for everyone; PRIVATE/FOLLOWERS/GROUP
    posts included only when the actor is the author, a follower, or a group member.
    PostgreSQL tsvector/tsquery + ts_rank when available, ILIKE fallback for SQLite."""
    ...

async def search_hashtags(session, query, filters, limit, offset) -> dict:
    """FTS on Tag.name, Tag.slug, Tag.description."""
    ...

async def search_users(session, query, filters, limit, offset) -> dict:
    """FTS on User.username, User.name, User.description (enabled users)."""
    ...

async def search_currencies(session, query, filters, limit, offset) -> dict:
    """FTS on Currency.symbol, Currency.description."""
    ...

async def search_markets(session, query, filters, limit, offset) -> dict:
    """Match trading pairs by base/quote Currency.symbol (e.g. 'BTC/USD').
    Joins Candlestick/ExchangeLog for last price + activity metadata."""
    ...

async def search_loan_offers(session, query, filters, limit, offset) -> dict:
    """FTS on LoanOffer.description for OPEN/public offers in the marketplace."""
    ...

async def search_groups(session, query, filters, actor, limit, offset) -> dict:
    """FTS on Group.name, Group.desc. Public groups for everyone;
    private groups only when the actor is a member (GroupAssociation)."""
    ...

async def search_emoji(session, query, filters, actor, limit, offset) -> dict:
    """FTS on Emoji.name, shortcode, description (custom/public + group-owned)."""
    ...

async def search_links(session, query, filters, limit, offset) -> dict:
    """FTS on ShortenedUrl.original_url, og_title, og_description, domain.
    Supersedes the existing ad-hoc ILIKE link search."""
    ...

# ---- Access-controlled categories (actor required) ----
async def search_dms(session, query, filters, actor, limit, offset) -> dict:
    """FTS on DirectMessage.content for conversations the actor participates in
    (sender_id == actor OR participant in Conversation/ConversationParticipant)."""
    ...

async def search_files(session, query, filters, actor, limit, offset) -> dict:
    """FTS on UserFile.original_name, description, alt_text. Owner, group-shared
    (shared_with_group_id), or is_global files. Supersedes the existing ILIKE
    file-library search."""
    ...

async def search_bank_accounts(session, query, filters, actor, limit, offset) -> dict:
    """FTS on BankAccount.name for accounts owned by the actor (or their groups)."""
    ...

async def search_loans(session, query, filters, actor, limit, offset) -> dict:
    """Loan/LoanOffer where the actor is borrower_user_id or lender_user_id."""
    ...

async def search_orders(session, query, filters, actor, limit, offset) -> dict:
    """LimitOrder by trading pair for accounts the actor owns."""
    ...

async def search_wallet_records(session, query, filters, actor, limit, offset) -> dict:
    """Match DepositAddress.address, ExternalDeposit.tx_hash,
    ExternalWithdrawal.to_address, currency_symbol for the actor's records."""
    ...

async def search_billing(session, query, filters, actor, limit, offset) -> dict:
    """BillingOrder / BillingSKU.display_name+description / QuotaContract for the
    actor (customer_user_id / owner_user_id)."""
    ...

async def search_email_addresses(session, query, filters, actor, limit, offset) -> dict:
    """FTS on EmailAddress.email, domain for owner_user_id / owner_group_id."""
    ...

# ---- Documentation + history ----
def search_api_docs(query, filters, limit, offset) -> dict:
    """In-memory search of the cached OpenAPI spec."""
    ...

async def save_search_history(session, user_id, query) -> None:
    """Persist recent search query for the user (capped at 20 entries)."""
    ...

async def get_search_history(session, user_id, limit=10) -> list:
    """Return recent search queries for autocomplete/history."""
    ...
```

**Filter application**: A helper `apply_search_filters(stmt, model, filters, actor)` centralizes the `scope`/`owner_user_id`/`owner_group_id`/`visibility`/`date_from`/`date_to`/`sort` logic. For each category it maps the generic scope onto that model's actual ownership columns (`user_id`, `owner_user_id`, `creator_user_id`, `sender_id`, `lender_user_id`/`borrower_user_id`, `owner_group_id`, `shared_with_group_id`, `visible_to_group_id`). Filters only ever **narrow** the result set; the baseline access predicate is always applied first.

**Access enforcement**: Access-controlled categories build their WHERE clause from `SearchActor` (the JWT `user_id`, the user's `group_ids`, and `following_ids`). Anonymous requests (`actor.user_id is None`) skip every access-controlled category entirely — those categories are never queried, not merely filtered out.

**Full-text search strategy**: Use PostgreSQL `tsvector`/`tsquery` with GIN indexes for ranked results in production. Fall back to `ILIKE` for SQLite in tests. A new Alembic migration adds generated `tsvector` columns + GIN indexes:
- `content_tsvector` on `Post` (`content`)
- `search_tsvector` on `User` (`username`, `name`, `description`)
- `search_tsvector` on `Tag` (`name`, `slug`, `description`)
- `search_tsvector` on `Currency` (`symbol`, `description`)
- `search_tsvector` on `Group` (`name`, `desc`)
- `search_tsvector` on `Emoji` (`name`, `shortcode`, `description`)
- `search_tsvector` on `ShortenedUrl` (`original_url`, `og_title`, `og_description`, `domain`)
- `search_tsvector` on `LoanOffer` (`description`)
- `search_tsvector` on `UserFile` (`original_name`, `description`, `alt_text`)
- `content_tsvector` on `DirectMessage` (`content`)
- `search_tsvector` on `BillingSKU` (`sku_code`, `display_name`, `description`) and `EmailAddress` (`email`, `domain`)
- supporting GIN/btree indexes on ownership columns (`user_id`, `owner_user_id`, `owner_group_id`, `shared_with_group_id`, `created_at`) to keep scope/owner/date filters fast

Markets, orders, bank accounts, and wallet records are matched by symbol/address/pair lookups (already indexed) rather than `tsvector`.

**Result ranking**: `ts_rank()` scores results by relevance for `sort=relevance`; `sort=recent` orders by `created_at`, `sort=popular` by engagement/usage metrics where available. Exact matches (username, hashtag, symbol) get a boost. Categories are ordered by total hit count.

**Visibility & access**: Posts respect `Post.visibility` (PUBLIC/UNLISTED for all; PRIVATE/FOLLOWERS/GROUP only for authorized actors). DMs respect conversation participation. Financial/billing/file/email categories are restricted to records the actor owns or that are shared with a group the actor belongs to. The `visibility` filter further narrows results within what the actor is already allowed to see.

**API docs search**: Load the OpenAPI JSON once on startup (from `/openapi.json`), index operation summaries/descriptions/paths into an in-memory list, filter by substring match. No DB involved.

**Snippet generation**: Use PostgreSQL `ts_headline()` to generate ~150-char snippets with `<mark>` highlighting around matched terms. Fall back to manual window extraction for non-FTS backends.

**Search history**: Store recent searches per user in a `SearchHistory` table (user_id, query, searched_at). Capped at 20 entries per user — oldest evicted on insert. Shown in the search modal when the input is focused but empty.

### Frontend: search modal

**Navbar addition** — add a search icon between the "News" item and the navbar-end section:

```html
<!-- In navbar-start, after News -->
<a class="navbar-item" onclick="openSearchModal()">
    <span class="icon"><i class="fas fa-search"></i></span>
    <span>Search</span>
</a>
```

Also add a mobile-visible search icon in the always-visible navbar area (same pattern as the notification bell).

**Search modal** (`id="search-modal"`) — a Bulma `.modal` overlay:

```
┌──────────────────────────────────────────────┐
│  🔍 [____search term____]  [Search]         │
│  ┌─ Recent searches ──────────────────┐     │  ← shown when input focused + empty
│  │  bitcoin                           │     │
│  │  @alice                            │     │
│  │  #crypto                           │     │
│  └────────────────────────────────────┘     │
│                                              │
│  ┌─ Suggestions (as you type) ────────┐     │  ← autocomplete dropdown
│  │  👤 alice · 🏷 #bitcoin · 📝 3 posts│     │
│  └────────────────────────────────────┘     │
│                                              │
│  Scope: (•) All  ( ) Mine  ( ) Group:[▼ Builders] │  ← ownership scope
│  Owner: [@user…]   Date: [from]–[to]  Sort:[▼ Relevance] │  ← filters
│                                              │
│  [All][Posts][Tags][Users][Markets]          │  ← category tabs (scrollable)
│  [Currencies][Loans][Groups][Files][DMs][API]│
│                                          │
│  ── Posts (37 results) ──────────────    │
│  📝 "...just bought some **bitcoin**..." │  ← clickable card
│     by @alice · 2 hours ago              │
│                                          │
│  ── Hashtags (2 results) ────────────    │
│  #  #bitcoin (124 posts)                 │  ← clickable tag chip
│     "Discussion about Bitcoin..."        │
│                                          │
│  ── Users (1 result) ────────────────    │
│  👤 alice                                │  ← clickable user card
│     "Bitcoin maximalist and coffee..."   │
│                                          │
│  ── Markets (2 results) ─────────────    │
│  📈 BTC/USD · last 65,000.00             │  ← clickable market
│  💱 BTC · Bitcoin balance                │  ← clickable currency
│                                          │
│  ── Loans (4 results) ───────────────    │
│  🏦 1.5 BTC @ 4.2% / 30d · OPEN          │  ← clickable loan offer
│                                          │
│  ── Groups (1 result) ───────────────    │
│  👥 Bitcoin Builders (42 members)        │  ← clickable group
│                                          │

│  ── Direct Messages (2 results) ─────    │  ← only when logged in
│  ✉️ alice · "...send the **bitcoin**?"   │  ← clickable DM
│                                          │
│  ── API Docs (3 results) ────────────    │
│  📄 GET /social/timeline/public          │  ← clickable link
│     "Get the public timeline of posts"   │
│                                          │
│           [Load More]                    │
└──────────────────────────────────────────────┘
```

**Keyboard shortcut**: `Ctrl+K` or `/` (when not focused on an input) opens the search modal.

**Result click behavior:**

| Category | Action |
|----------|--------|
| Post / Private post | Close modal → `showPostDetail(postId)` |
| Hashtag | Close modal → `showScreen('hashtag')` with tag name |
| User / Profile | Close modal → `showProfileScreen(userId)` |
| Currency | Close modal → `showScreen('markets')` with currency selected |
| Market | Close modal → `showScreen('markets')` with trading pair selected |
| Loan / Loan offer | Close modal → `showScreen('loans')` with offer/loan id |
| Group | Close modal → `showScreen('group')` with group id |
| File | Close modal → media/file view |
| Direct message | Close modal → open conversation scrolled to the message |
| Link | Close modal → open original URL |
| API Doc | Close modal → `window.open('/docs#/...', '_blank')` |

### Frontend implementation

New file: `txwtf/static/js/search.js` — search UI logic.

Key functions:
- `openSearchModal()` — show modal, focus input, load search history
- `closeSearchModal()` — hide modal, clear results
- `performSearch(query, category, filters)` — call `GET /search` with scope/owner/visibility/date/sort filters, render results, save to history
- `performAutocomplete(query)` — call `GET /search?autocomplete=true`, render suggestion dropdown
- `getActiveFilters()` — read scope radios, owner input, group selector, date range, and sort dropdown into a filter object
- `renderSearchResults(data)` — build result cards by category
- `renderPostResult(item)` — post snippet card with author avatar (and a lock badge for private posts)
- `renderHashtagResult(item)` — tag chip with post count
- `renderUserResult(item)` — user avatar + name + bio snippet
- `renderCurrencyResult(item)` / `renderMarketResult(item)` — symbol/pair chip with last price
- `renderLoanResult(item)` — loan offer card with terms + status
- `renderGroupResult(item)` — group card with member count
- `renderFileResult(item)` / `renderDmResult(item)` / `renderLinkResult(item)` — access-controlled result cards
- `renderApiDocResult(item)` — method badge + path + description
- `renderSearchHistory(items)` — recent searches dropdown
- `renderAutocompleteSuggestions(data)` — lightweight typeahead list

API client addition in `txwtf/static/js/api.js`:
```javascript
async search(query, options = {}) {
    const { categories, scope, ownerUserId, ownerGroupId, visibility,
            dateFrom, dateTo, sort, limit = 10, offset = 0 } = options;
    const params = new URLSearchParams({ q: query, limit, offset });
    if (categories)   params.set('categories', categories);
    if (scope)        params.set('scope', scope);
    if (ownerUserId)  params.set('owner_user_id', ownerUserId);
    if (ownerGroupId) params.set('owner_group_id', ownerGroupId);
    if (visibility)   params.set('visibility', visibility);
    if (dateFrom)     params.set('date_from', dateFrom);
    if (dateTo)       params.set('date_to', dateTo);
    if (sort)         params.set('sort', sort);
    return this.request('GET', `/search?${params}`, null, true);
}
```

## Steps

### Phase 1 — Backend search endpoint + full-text search

1. Create `txwtf/core/search.py` with the `SearchFilters`/`SearchActor` dataclasses, the `apply_search_filters()` helper, and per-category search functions for **public** categories (posts, hashtags, users, currencies, markets, loan offers, groups, emoji, links) and **access-controlled** categories (private posts, DMs, files, bank accounts, loans, orders, wallet records, billing, email addresses). Plus `search_api_docs()`. Use `tsvector`/`tsquery` for PostgreSQL with `ILIKE` fallback for SQLite tests. Fold the existing ad-hoc `ILIKE` file-library and link-shortener searches into the new functions.
2. Add `SearchHistory` model to `txwtf/core/model.py` (user_id, query, searched_at) with save/retrieve functions.
3. Create Alembic migration: add the generated `tsvector` columns + GIN indexes listed in the full-text strategy (Post, User, Tag, Currency, Group, Emoji, ShortenedUrl, LoanOffer, UserFile, DirectMessage, BillingSKU, EmailAddress) and supporting indexes on ownership/date columns. Add the `searchhistory` table.
4. Create `txwtf/api/search.py` with the `GET /search` endpoint, Pydantic response models, `autocomplete` mode, and validation/parsing for `q`, `categories`, `scope`, `owner_user_id`, `owner_group_id`, `visibility`, `date_from`, `date_to`, `sort`, `limit`, `offset`. Use `JWTBearerOptional` so anonymous callers get public categories only and authenticated callers get access-controlled categories. Resolve the actor's `group_ids`/`following_ids` once and pass them to the search functions.
5. Mount the search router in `txwtf/api/__init__.py`.
6. **Compose the federated tier.** When the caller opts into federation (and this domain has it enabled), the `GET /search` handler also calls `fed_search.federated_search(session, q, obj_types=..., timeout=...)` and merges its `remote` (and instant `cached`) hits into the response, each tagged with `instance` + `trust`. The federated tier is **public-only and trust-gated** — keep it strictly separate from the local access-controlled queries so a federated hit can never bypass a local access check, and a local private row can never leak to a peer. Do not add a Postgres-only dependency on this path (`fed_search` is `ILIKE`-based and SQLite-safe). See [Federated search — implemented](#federated-search--implemented).
7. Add a `SearchAPI` sub-client + `search()` method to the Python client (`txwtf/client/`), including a `federated: bool` opt-in flag.
8. Write unit tests: `tests/test_search.py` — test each category independently, combined search, empty results, pagination, snippet generation, autocomplete mode, search history. **Access control tests are mandatory**: anonymous requests never see private posts/DMs/finances; a user only sees their own private records; `scope=mine` returns only the requester's records; `scope=group:<id>` requires membership; `owner_user_id`/`owner_group_id` never broaden access; visibility and date filters narrow correctly. **Federation composition tests**: a federated `remote` hit is tagged with `instance`/`trust` and never merged into an access-controlled local category; encrypted/private content never appears (the federated tier already enforces this — see `tests/test_federation_search.py`).

### Phase 2 — Frontend search UI

1. Add the search modal HTML to `txwtf/static/index.html` (after the existing modals section), including the **scope/owner/visibility/date/sort filter row** and the expanded category tab strip (Posts, Tags, Users, Markets, Currencies, Loans, Groups, Files, DMs, Links, API).
2. Create `txwtf/static/js/search.js` with modal management, API calls, filter reading (`getActiveFilters()`), result rendering for every category, autocomplete, search history, and keyboard shortcuts.
3. Add `api.search()` (with the filters/options object) to the JS API client (`txwtf/static/js/api.js`).
4. Add the search navbar item (desktop + mobile) to `index.html`.
5. Add CSS for search result cards (per-category variants), match highlighting (`<mark>`), the filter row, autocomplete dropdown, search history list, private/lock badges, and category section headers to `txwtf/static/css/app.css`.
6. Wire up `Ctrl+K` / `/` keyboard shortcut in `app.js`.
7. Add the **"Search federated instances"** opt-in toggle (off by default). When on, pass `federated=true` and render `remote` hits with a `📡 <domain>` provenance badge (reuse `renderOriginBadge` from `txwtf/static/js/federation-badge.js`); local hits show no badge. Paint local results immediately and append remote hits progressively as the fan-out returns.

### Phase 3 — Polish and edge cases

1. Debounce input — 150ms for autocomplete, 300ms for full search.
2. Add loading spinner during search.
3. Handle empty states: "No results found for X" with suggestions.
4. Add "Load More" pagination within each category.
5. Mobile responsiveness: full-screen modal on small screens.
6. Add search to the Menu screen as an additional entry point.
7. Search history: clear individual items or all history.
8. Filter UX: persist the last-used scope/sort in `localStorage`; show active-filter chips with a one-click "clear filters"; auto-populate the group selector from the user's memberships; hide access-controlled tabs (DMs, Files, Bank, etc.) when logged out.
9. Deep-linkable searches: reflect `q`, `categories`, and `scope` in the URL so a search can be shared/bookmarked.

## Future enhancements (not in this PR)

### Advanced Ranking

v1 uses `ts_rank()` which scores results by term frequency within the document. This works well for basic searches but doesn't account for the *importance* of the document itself. Advanced ranking adds multiple scoring signals that are combined into a composite relevance score.

**Scoring signals:**

| Signal | Weight | Description |
|--------|--------|-------------|
| Text relevance | 0.4 | Base `ts_rank()` score from PostgreSQL FTS |
| Recency decay | 0.2 | Exponential decay curve — content from the last 24h scores 1.0, 7 days = 0.7, 30 days = 0.3, older = 0.1 |
| Engagement | 0.2 | Normalized score from reaction_count + like_count + repost_count + reply_count (posts) or follower_count (users) |
| Author authority | 0.1 | Follower count / post count ratio of the content's author — high-follower accounts rank higher |
| Exact match boost | 0.1 | Binary boost if the query exactly matches a username, hashtag name, or appears as a whole word in content |

**Implementation:**
- Add a `rank_results()` function in `txwtf/core/search.py` that takes raw FTS results and applies the composite scoring
- Scoring weights configurable via `GlobalSettings` (admin-tunable)
- Engagement metrics are already denormalized on the Post model (`reaction_count`, `like_count`, `repost_count`, `reply_count`, `view_count`) — no extra queries needed
- Recency decay computed in Python using `(now - created_at).total_seconds()` mapped through an exponential function
- Results re-sorted by composite score after the initial FTS query returns candidates (fetch top N×3, re-rank, return top N)

**Personalization layer (optional):**
- Boost results from users the searcher follows
- Boost results from hashtags the searcher has interacted with
- Demote results from muted/blocked users (already filtered, but relevant for ranking borderline content)

---

### Federated search — implemented

Global search extends across peer domains: a user discovers content on remote
instances without leaving the local UI. **The cross-domain layer is already
built and tested** — it shipped with instance federation (see
[FEDERATION.md](../FEDERATION.md#federated-search)). What remains is the
user-facing `GET /search` endpoint that *composes* the local categories below
with this federated fan-out.

**Architecture (as-built):**

```
User searches "bitcoin"
        │
        ▼
┌─────────────────────────┐
│ Local index (instant)   │  federated_search() tier 1:
│  • local public content │  search_local_public()  (this domain's public objs)
│  • cached remote content│  search_cached_objects() (FederatedObject lazy cache)
└─────────────────────────┘
        │
        ▼ (async, parallel, trust-gated fan-out — never blocks past the deadline)
┌─────────────────┐  ┌─────────────────┐  ┌─────────────────┐
│  Peer (trust≥T) │  │  Peer (trust≥T) │  │  Peer (trust≥T) │
│  GET /federation│  │  /search        │  │  (signed S2S)   │
└─────────────────┘  └─────────────────┘  └─────────────────┘
        │                     │                     │
        └─────────────────────┴─────────────────────┘
                              │
                              ▼            merge + dedup (against cache) + rank by
                    federated_search()     origin-peer trust, then recency
                              │
                              ▼
                    { cached[], remote[], peers_queried, peers_responded, timed_out }
```

**Protocol (implemented in `txwtf/core/fed_search.py`):**
- Each domain exposes `GET /federation/search?q=<term>&types=...` — the
  **signed, rate-limited** peer-facing endpoint (`txwtf/api/federation.py`).
  It returns only this domain's **locally-originated public** objects
  (`search_local_public`).
- `federated_search()` runs the fan-out: an instant local tier
  (`search_cached_objects` over the `FederatedObject` lazy cache +
  `search_local_public`) plus a parallel live fan-out to trusted peers, merged
  and deduped, each result tagged with `instance` (origin domain) and `trust`.

**Constraints (all enforced today — defaults in `txwtf/core/defaults.py`):**
- **Fan-out timeout** — `search_fanout_timeout_seconds` (default **2.0s**).
  Slow peers are dropped so the call never blocks past the deadline; the count
  surfaces as `timed_out`.
- **Trusted peers only** — a peer is queried only when its effective trust ≥
  `search_min_trust` (default **0.25**). No open relay.
- **Per-peer inbound rate limit** — `search_rate_max_per_window` (default
  **10**) per `search_rate_window_seconds` (default **60s**); over-limit peers
  get `429` (`check_search_rate`).
- **Result caps** — `search_max_results_per_peer` (default **10**) and
  `search_max_cached_results` (default **50**).
- **Privacy / access control** — remote instances only return **public**
  content; DMs, follower-only, group, and any audience-restricted objects are
  never federated in search (`is_public_audience`). Encrypted DMs and encrypted
  media are structurally excluded (they are never public `FederatedObject`s).
  Verified by `tests/test_federation_search.py`
  (`test_signed_search_returns_local_public` asserts a private DM is withheld at
  the peer boundary; `test_local_public_only`,
  `test_cached_search_excludes_private_deleted_local`, and the
  `is_public_audience` unit tests cover the rest).

**Remaining glue (this plan):** the user-facing `GET /search` must, when the
caller opts into federation, call `federated_search()` and merge its `remote`
hits into the response under the existing per-category shape — **without
conflating the two access models**. Hard requirements:

1. **Access control is query-level, and the two paths keep separate rules.**
   Local access-controlled categories are filtered by the caller's `user_id` +
   group memberships (never post-hoc); the federated tier is *public-only* and
   trust-gated. A federated result must never bypass a local access check, and a
   local private row must never be exposed to a peer. `scope`/`owner_*` filters
   narrow and never broaden (see [filter & scope semantics](#backend-get-search)).
2. **FTS portability.** Local search uses PostgreSQL `tsvector`/`tsquery` with an
   `ILIKE` fallback for SQLite (the CI path). The federated tier already uses
   `ILIKE` and is portable; the composing endpoint must not introduce a
   Postgres-only dependency that breaks the SQLite test path.
3. **Encrypted content stays opaque.** Search may surface only non-secret
   metadata; it must never index or return plaintext/snippets derived from
   encrypted DMs or encrypted media ciphertext.
4. **Clean provenance.** Remote results carry `instance` + `trust` and link to
   the remote URL (or the local copy when already lazily cached). Local results
   have no instance badge.

**UI (remaining):**
- Remote results show a small instance badge (e.g., `📡 peer.org`) next to the
  result; local results show none.
- "Search federated instances" toggle in the search modal (off by default for
  speed; the user opts in). Progressive rendering: local results paint
  immediately, remote hits append as the fan-out returns.

**Dependencies:** the instance federation / peering system and signed S2S
authentication this once required **now exist** — this is integration work, not
new infrastructure.

---

### Saved Searches

Users should be able to pin important searches and get notified when new content matches. This turns search from a one-shot discovery tool into a persistent monitoring system — useful for tracking topics, mentions of competitors, or niche hashtags.

**Data model:**

```python
class SavedSearch(SystemObject, table=True):
    user_id: int              # FK: user.id
    query: str                # The search term
    categories: str           # Comma-separated categories to monitor (e.g., "posts,hashtags")
    notify: bool = True       # Whether to send notifications on new matches
    last_checked_at: datetime # When the background job last ran for this search
    last_result_count: int    # Total results at last check (to detect new ones)
    created_at: datetime
```

**Backend:**
- `POST /search/saved` — create a saved search (max 10 per user)
- `GET /search/saved` — list user's saved searches
- `DELETE /search/saved/{id}` — remove a saved search
- `GET /search/saved/{id}/results` — run the saved search and return current results

**Background job** (`check_saved_searches`):
- Runs every 15 minutes (configurable via `GlobalSettings`)
- For each saved search, re-run the query and compare `total` against `last_result_count`
- If new results found: send a notification (in-app + optional email) with count and preview of the newest match
- Update `last_checked_at` and `last_result_count`
- Stagger execution to avoid thundering herd (randomize start offset per saved search)

**Frontend:**
- "Save this search" button in search results header (star/pin icon)
- "Saved Searches" section in the search modal when input is empty (below search history)
- Clicking a saved search re-runs it
- Badge on saved search showing "+3 new" when new results detected
- Manage saved searches in user settings (toggle notifications, delete)

**Notifications:**
- In-app notification: "Your saved search 'bitcoin' has 5 new results"
- Clicking the notification opens the search modal pre-filled with the saved query
- Email notification (if user has email notifications enabled): digest of new matches, max 1 email per saved search per day

---

### Search Analytics

Track what users are searching for to power trending topics, identify content gaps, and give admins insight into user behavior.

**Data model:**

```python
class SearchEvent(SystemObject, table=True):
    query: str                    # Normalized search term (lowercased, trimmed)
    user_id: Optional[int]       # Nullable — track even for anonymous if public search is added
    categories: str              # What categories were searched
    result_count: int            # Total results returned
    clicked_result_type: Optional[str]  # "post", "user", "hashtag", etc. (null if no click)
    clicked_result_id: Optional[int]    # ID of clicked result (null if no click)
    searched_at: datetime
```

**Backend:**
- Search events recorded automatically on every `GET /search` call (async, non-blocking — fire-and-forget insert)
- Click tracking: `POST /search/click` — record when a user clicks a search result (for relevance feedback)
- Admin endpoints:
  - `GET /admin/search/analytics/trending` — top search terms over last 24h / 7d / 30d
  - `GET /admin/search/analytics/zero-results` — searches that returned no results (content gap analysis)
  - `GET /admin/search/analytics/volume` — search volume over time (hourly/daily buckets)

**Trending Searches widget:**
- Shown on the feed sidebar or in the search modal as "🔥 Trending"
- Computed hourly by a background job that aggregates `SearchEvent` counts
- Top 10 terms by volume in the last 24h, excluding common/stop words
- Clickable — fills the search modal with that term
- Admin can pin/unpin or suppress specific terms from trending

**Admin dashboard:**
- New section in admin settings: "Search Analytics"
- Charts: search volume over time, top queries, zero-result rate, click-through rate
- Table: top 50 queries with volume, avg results, CTR
- Alert: queries with high volume but zero results → suggests content to create or hashtags to seed

**Privacy:**
- Individual search events are retained for 90 days, then aggregated and deleted (matches existing data retention policy)
- Analytics views show aggregated data only — no per-user search history exposed to admins
- User can delete their own search history (already in v1) which also removes their SearchEvent records

---

### File Content Search

> **Note:** Searching file *metadata* (`original_name`, `description`, `alt_text`) is already in v1 via `search_files()`. This enhancement adds searching the *extracted text content* of uploaded files.

Index the text content of uploaded files so users can find documents, images (via OCR), and other attachments by their content — not just filenames.

**Supported formats:**

| Format | Extraction Method | Library |
|--------|------------------|---------|
| PDF | Text extraction | `pdftotext` (poppler-utils) or `PyPDF2` |
| DOCX | XML parsing | `python-docx` |
| TXT/MD | Direct read | Built-in |
| Images | OCR | `pytesseract` + Tesseract OCR engine |
| HTML | Strip tags | `BeautifulSoup` |

**Architecture:**

```
File uploaded → storage backend
        │
        ▼ (async background task)
┌─────────────────────────┐
│  Text Extraction Worker  │
│  - Detect MIME type      │
│  - Extract text content  │
│  - Truncate to 50KB max  │
│  - Update tsvector col   │
└─────────────────────────┘
        │
        ▼
UserFile.extracted_text = "..."
UserFile.content_tsvector = to_tsvector('english', extracted_text)
```

**Data model changes:**

```python
# Add to UserFile model:
extracted_text: Optional[str] = Field(sa_type=Text())        # Raw extracted text (up to 50KB)
content_tsvector: Optional[...] = ...                         # GIN-indexed tsvector
extraction_status: str = "pending"                            # pending | processing | complete | failed | unsupported
extraction_error: Optional[str] = None                        # Error message if failed
```

**Migration:**
- Add `extracted_text` (TEXT), `content_tsvector` (TSVECTOR + GIN index), `extraction_status`, `extraction_error` columns to `userfile` table
- Backfill job: process existing files (optional, admin-triggered)

**Backend:**
- New search function: `search_files(session, query, user_id, limit, offset)` — searches `content_tsvector` on files the user owns or that are attached to public posts
- Extraction triggered on upload completion (async task via the existing job system)
- Timeout per file: 30 seconds max extraction time
- File size limit for extraction: 10MB (larger files skipped with status "unsupported")

**Search integration:**
- New category `files` in the search endpoint
- Results show: filename, file type icon, snippet from extracted text, link to the post/media where it's attached
- Access control: only files attached to public posts OR owned by the searching user are returned

**Frontend:**
- New "Files" tab in search results
- File result card: 📎 icon, filename, type badge (PDF/DOCX/IMG), content snippet, attached-to link
- Clicking navigates to the post containing the file, or the media gallery

**Dependencies:**
- System packages: `poppler-utils` (pdftotext), `tesseract-ocr` + language packs
- Python packages: `pytesseract`, `python-docx`, `PyPDF2`
- Docker: add packages to `Dockerfile.production`
- Storage: extracted text stored in DB (not S3) for FTS indexing

---

### Search Within DMs

> **Note:** Basic direct-message search (the `dms` category, with participant-only access enforced at the query level) is already in v1 via `search_dms()`. This enhancement adds the incremental pieces below: per-conversation scoping, an in-conversation search box, and the additional privacy/rate-limit hardening.

Private message search lets users find content in their own conversations without scrolling through history. Strict access control ensures no message leaks to unauthorized users.

**Access control model:**

```
User A searches "meeting notes"
        │
        ▼
┌─────────────────────────────────────┐
│  Query: SELECT * FROM message       │
│  WHERE content_tsvector @@ query    │
│  AND (sender_id = A OR              │
│       recipient_id = A OR           │
│       conversation_id IN (          │
│         SELECT id FROM conversation │
│         WHERE A is a participant    │
│       ))                            │
└─────────────────────────────────────┘
```

**Key principle**: A user can ONLY search messages where they are the sender OR a recipient/participant. This is enforced at the query level — not application-level filtering.

**Backend:**
- New search function: `search_messages(session, query, user_id, limit, offset, conversation_id=None)`
- Optional `conversation_id` filter to scope search within a single conversation
- Results include: message snippet, conversation name/partner, timestamp, link to conversation
- Index: `content_tsvector` GIN index on the message table
- Migration: add `content_tsvector` generated column on the messages table

**API:**
- New category `messages` in the search endpoint (only active if user is authenticated)
- If `categories` includes `messages`, the user_id from the JWT is used for access control
- Unauthenticated search requests with `messages` category return empty results (not an error)

**Frontend:**
- New "Messages" tab in search results (only shown when logged in)
- Message result card: 💬 icon, conversation partner avatar + name, message snippet, timestamp
- Clicking navigates to the conversation scrolled to that message
- Optional: "Search within this conversation" input inside the messaging screen itself

**Privacy safeguards:**
- No admin override — admins cannot search other users' DMs via this endpoint
- Search events for DMs are NOT recorded in search analytics
- Rate limited: max 20 DM searches per minute per user (prevent bulk scraping)
- Results never cached in shared caches (marked `Cache-Control: private, no-store`)
- Deletion: when a user deletes a message, the tsvector is also cleared (no ghost results)

## File inventory (new + modified)

| File | Action | Purpose |
|------|--------|---------|
| `txwtf/core/search.py` | **New** | Core search functions (`SearchFilters`/`SearchActor`, `apply_search_filters`, all public + access-controlled category searches, API docs, history) |
| `txwtf/api/search.py` | **New** | FastAPI search router with `GET /search` + autocomplete + scope/owner/visibility/date/sort params (`JWTBearerOptional`) |
| `txwtf/static/js/search.js` | **New** | Frontend search modal, filters, per-category renderers, autocomplete, history |
| `tests/test_search.py` | **New** | Unit tests for search incl. access-control & filter coverage |
| `migrations/versions/x4y5z6_add_search_indexes.py` | **New** | tsvector columns + GIN/ownership indexes across all searchable tables, searchhistory table |
| `txwtf/core/model.py` | Modify | Add `SearchHistory` model |
| `txwtf/api/__init__.py` | Modify | Mount search router |
| `txwtf/api/social.py` | Modify | Fold existing ad-hoc `ILIKE` file/link search into the unified search functions |
| `txwtf/static/index.html` | Modify | Add search modal HTML (filters + category tabs) + navbar icon |
| `txwtf/static/js/api.js` | Modify | Add `search()` API method (filters/options object) |
| `txwtf/static/js/app.js` | Modify | Add `Ctrl+K` keyboard shortcut |
| `txwtf/static/css/app.css` | Modify | Search result card, filter row, lock-badge + autocomplete styles |
| `txwtf/client/txwtf_client.py` | Modify | Add `SearchAPI` sub-client + `search()` method |

## Performance considerations

- **Full-text search indexes**: PostgreSQL `tsvector` columns with GIN indexes provide sub-millisecond search on tables up to millions of rows. The `tsvector` columns are generated/stored (not computed per query), so reads are fast. Index updates happen on INSERT/UPDATE automatically.
- **Fan-out cost**: A single request can touch many categories. Mitigations: only query the categories requested (default-all still skips access-controlled categories for anonymous users); run per-category queries concurrently (`asyncio.gather`); apply the hard 50-row cap per category; short-circuit categories excluded by `scope`/`owner`/`visibility` filters before hitting the DB.
- **Scope/owner/date filters**: Backed by btree indexes on ownership columns (`user_id`, `owner_user_id`, `owner_group_id`, `shared_with_group_id`) and `created_at`, so narrowing is cheap and often *faster* than an unfiltered search.
- **Autocomplete performance**: Autocomplete queries use the same GIN indexes but return only id + title fields (no snippets, no `ts_headline()`), keeping response times under 50ms.
- **API docs search**: Cached in memory on startup (~100KB), no DB cost.
- **Search history**: Capped at 20 entries per user. Uses a simple indexed table with `ON CONFLICT` upsert for deduplication.
- **Rate limiting**: The search endpoint should respect existing API rate limits. No additional throttling needed for v1.
- **Result limit**: Hard cap of 50 results per category per request to prevent expensive queries.
- **SQLite fallback**: Tests use `ILIKE` since SQLite lacks `tsvector`. The search functions auto-detect the backend dialect and switch strategy.
