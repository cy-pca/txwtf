# TX.WTF Architecture Overview

## Introduction

TX.WTF is a web application for the ATX Crypto Club, providing a comprehensive platform for user management, group-based permissions, banking operations, and currency management. The system is built with a layered architecture separating concerns across core business logic, API, and frontend layers.

## System Architecture

```
┌─────────────────────────────────────────────────────────────────────┐
│                           Frontend                                   │
│  ┌─────────────────┐  ┌─────────────────┐  ┌─────────────────────┐ │
│  │   index.html    │  │    app.js       │  │      api.js         │ │
│  │   (Bulma CSS)   │  │  (App Logic)    │  │  (API Client)       │ │
│  └─────────────────┘  └─────────────────┘  └─────────────────────┘ │
└─────────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼ HTTP/REST
┌─────────────────────────────────────────────────────────────────────┐
│                         API Layer                                    │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │                    FastAPI Application                       │   │
│  │  ┌─────────┐  ┌─────────┐  ┌─────────┐  ┌─────────────────┐ │   │
│  │  │  User   │  │  Group  │  │  Bank   │  │     Market      │ │   │
│  │  │ Router  │  │ Router  │  │ Router  │  │     Router      │ │   │
│  │  └─────────┘  └─────────┘  └─────────┘  └─────────────────┘ │   │
│  └─────────────────────────────────────────────────────────────┘   │
│                              │                                      │
│                    ┌─────────┴─────────┐                           │
│                    │   JWT Auth        │                           │
│                    │   (JWTBearer)     │                           │
│                    └───────────────────┘                           │
└─────────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼
┌─────────────────────────────────────────────────────────────────────┐
│                         Core Layer                                   │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │                   Business Logic                             │   │
│  │  ┌─────────┐  ┌─────────┐  ┌─────────┐  ┌─────────────────┐ │   │
│  │  │  Users  │  │ Groups  │  │  Bank   │  │    Settings     │ │   │
│  │  │         │  │         │  │         │  │                 │ │   │
│  │  └─────────┘  └─────────┘  └─────────┘  └─────────────────┘ │   │
│  └─────────────────────────────────────────────────────────────┘   │
│                              │                                      │
│                    ┌─────────┴─────────┐                           │
│                    │   Authorization   │                           │
│                    │   (Permission     │                           │
│                    │    Checking)      │                           │
│                    └───────────────────┘                           │
└─────────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼
┌─────────────────────────────────────────────────────────────────────┐
│                       Data Layer                                     │
│  ┌─────────────────────────────────────────────────────────────┐   │
│  │                   SQLModel / SQLAlchemy                      │   │
│  │  ┌─────────────────────────────────────────────────────┐    │   │
│  │  │  User │ Group │ BankAccount │ Currency │ LedgerEntry│    │   │
│  │  └─────────────────────────────────────────────────────┘    │   │
│  └─────────────────────────────────────────────────────────────┘   │
│                              │                                      │
│                    ┌─────────┴─────────┐                           │
│                    │  SQLite / Other   │                           │
│                    │    Database       │                           │
│                    └───────────────────┘                           │
└─────────────────────────────────────────────────────────────────────┘
```

## Core Components

### 1. Core Module (`txwtf.core`)

The core module contains all business logic and is database-agnostic in terms of web frameworks.

#### Key Files:
- `__init__.py` - Main business logic functions
- `bank.py` - Bank class for financial operations
- `codes.py` - Permission codes, error codes, and system log event codes
- `errors.py` - Custom exception classes
- `model.py` - SQLModel database models
- `events.py` - Event bus for inter-component communication
- `notification.py` - User notification system

#### Submodules:
- `registry/` - Redis-backed hierarchical key-value store (see [REGISTRY.md](REGISTRY.md))

### 2. API Module (`txwtf.api`)

The API module provides a FastAPI-based REST API.

#### Routers:
- **User Router** - User registration, login, profile management
- **Group Router** - Group management, membership, permissions
- **Bank Router** - Account management, transfers, balances, currencies
- **Market Router** - Limit orders and trading
- **Site Router** - Site-wide settings
- **Auth Router** - Session management
- **Logs Router** - System log access

### 3. Client Module (`txwtf_client`, re-exported as `txwtf.client`)

Python client library for interacting with the API. It is its own
distribution, `txwtf-client`, in `clients/python/`: it depends only on httpx
(plus websockets with the `ws` extra), so other apps can use it without
installing the server. `txwtf.client` re-exports it for existing imports.

#### API Classes:
- `TxwtfClient` - Main client class with HTTP request handling
- `UserAPI` - User-related API methods
- `GroupAPI` - Group-related API methods
- `BankAPI` - Bank-related API methods
- `MarketAPI` - Market-related API methods
- `AuthAPI` - Authentication API methods
- `SiteAPI` - Site settings API methods
- `LogsAPI` - System log API methods

### 4. Frontend (`txwtf.static`)

Single-page application using Bulma CSS with browser History API integration for client-side routing.

#### Key Files:
- `index.html` - Main HTML structure with all screens and modals
- `js/api.js` - JavaScript API client
- `js/app.js` - Application logic, UI handling, and SPA routing (`screenToUrl`, `urlToScreen`, `popstate` handler)
- `css/app.css` - Custom styles

#### SPA Routing:
All screen navigations call `history.pushState()` with path-based URLs under `/app/*`. The backend has a catch-all route (`/app/{path:path}`) that serves `index.html` for direct URL access and page refresh. The `popstate` event listener handles browser back/forward button navigation. Additional behaviours:
- **Modal back-close**: pressing back while a Bulma modal is open closes it instead of navigating.
- **Scroll restoration**: `state.scrollPositions` saves/restores `window.scrollY` per URL pathname on navigate-away/navigate-back.
- **Tab state**: settings tabs and feed tabs are encoded in the URL and history state data, restored on popstate.
- **Duplicate suppression**: navigating to the current URL calls `replaceState` instead of `pushState`.

## Authentication & Authorization

### JWT Authentication

The system uses JWT (JSON Web Tokens) for authentication:

1. User logs in with username/password
2. Server validates credentials and returns JWT token
3. Token stored in browser localStorage
4. Token sent with each API request in Authorization header
5. Server validates token and extracts user ID for permission checks

### Permission System

The permission system uses a hierarchical approach with three levels:

1. **Global Permissions** - Actions on any resource (e.g., `BankAccountTransfer`)
2. **Group Permissions** - Actions within user's groups (e.g., `BankAccountTransferAsGroup`)
3. **User Permissions** - Actions on own resources (e.g., `BankAccountTransferAsUser`)

Permission checks follow this cascade:
1. Check if acting on own resource → require `*AsUser` permission
2. Check if acting on resource in shared group → require `*AsGroup` permission
3. Otherwise → require global permission

### Permission Groups

Predefined permission bundles in `PermissionGroups`:

- **admin** - All permissions (superuser)
- **bank_admin** - Full bank management capabilities
- **group_admin** - Manage users within own groups
- **site_admin** - Site configuration management
- **user** - Basic user permissions for self-service

## Banking System

### Overview

The banking system provides double-entry accounting with support for multiple currencies.

### Key Concepts

#### Bank Accounts
- Each user can have multiple bank accounts
- Accounts are identified by integer IDs
- Accounts can have human-readable names
- Accounts can be enabled/disabled

#### Currencies
- Currencies are identified by symbol (e.g., "USD", "BTC")
- Each currency has a description and owner
- Currencies track issuance limits

#### The `__bank__` Account
The special `__bank__` account is the central issuing authority:
- Holds negative balances representing currency liability
- When currency is issued, it transfers from `__bank__` to recipient
- The `negative_limit` on `__bank__` controls max issuance
- **Invariant**: Sum of all balances for each currency = 0

#### System Accounts: `__scrip_reserve__` and `__treasury__`
Two additional system accounts are created on startup:
- **`__scrip_reserve__`** — holds Square-purchased scrip (real-money-backed)
  before distribution; carries a **positive** balance.
- **`__treasury__`** — collects platform fee revenue (tips, post/DM unlocks) and
  100% of paid-promotion spend; carries a **positive** balance and is
  redistributed to monetized accounts by the revenue-sharing payout cycle. See
  [Posts, Feed & Monetization](POSTS_AND_FEED.md#system-treasury--platform-fees).

#### Ledger Entries
All transactions create ledger entries:
- Credit entry for recipient
- Debit entry for sender
- Tracks counterparty for each transaction

### Transfer Flow

```
1. Validate amount > 0
2. Get/create source and destination accounts
3. Check permissions:
   - Own account → BankAccountTransferAsUser
   - Group member's account → BankAccountTransferAsGroup
   - Any account → BankAccountTransfer
4. Verify accounts are enabled
5. Check balance limits (negative limit if applicable)
6. Create ledger entries (debit + credit)
7. Commit transaction
```

## Group System

### Group Structure

- Groups contain users with membership associations
- Users can belong to multiple groups
- Group admins can manage users within their groups

### Group Administration

Group admins (`is_group_admin = True` in GroupAssociation) can:
- Add/remove users from their groups
- View group members and permissions
- Transfer on behalf of group members (with `*AsGroup` permissions)

## Social Monetization & Feed

Built on top of the banking system, the social system adds a scrip-denominated
economy and a ranking layer over posts and direct messages. Full feature
documentation lives in [Posts, Feed & Monetization](POSTS_AND_FEED.md); the
architectural pieces are:

- **Monetized post actions** settle through `Bank.transfer(...)`: tips, paid
  post/DM unlocks, and promotions. Optional platform fees route to
  `__treasury__`; the remainder goes to the author/sender.
- **Ranked feed** — `compute_feed_score(post, now)` (in `txwtf/core/social.py`)
  blends recency, engagement, net sentiment, and tip boost, scaled by the active
  promotion multiplier. Timelines accept `mode=ranked|latest|trending`.
- **Dislike/scoring** — a private `__dislike__` reaction and per-user
  `read_level` filter low-quality posts at the DB level.
- **Tombstones** — deleted/expired posts return HTTP 410 with structured
  `post_gone` payloads reconstructed from `SystemLog` records.
- **Engagement scoring & payouts** — `txwtf/core/monetization.py` computes
  cached `User.engagement_score` values and runs revenue-share payout cycles
  from `__treasury__`, recorded in `MonetizationPayout` / `MonetizationEvent`.
- **Background jobs** — `PostExpirationJob` purges disappearing posts/DMs and
  expires promotions; `MonetizationPayoutJobManager` runs payout cycles.
- **Routers** — `txwtf/api/social.py` (`/social`), `txwtf/api/monetization.py`
  (`/admin/monetization`, `/social/monetization`), and
  `txwtf/api/admin_billing.py` (`/admin/billing/treasury`).

## Settings System

Hierarchical key-value settings storage:

- Settings use dot notation (e.g., `site.logo.url`)
- Settings can have owners (user_id)
- Supports get/set/list operations
- Permission-controlled access

## Error Handling

### Error Codes

All errors use `ErrorCode` enum for consistent error identification:

```python
ErrorCode.AccessDenied        # Permission denied
ErrorCode.InvalidUser         # User doesn't exist
ErrorCode.BankAccountDisabled # Account is disabled
# ... etc
```

### API Error Response

Errors return HTTP error codes with detail containing:
- Human-readable message
- Error code name (e.g., "AccessDenied")

Format: `"{message} ({ErrorCodeName})"`

Example: `"Permission denied (AccessDenied)"`

## System Logging

All significant events are logged to `SystemLog`:

- User login/logout
- User creation/updates
- Group operations
- Permission changes
- Session management

Events use `SystemLogEventCode` enum for categorization.

## Running the Application

### Backend (API Server)

```bash
txwtf backend
```

Default: `http://localhost:8086`

### Frontend

The frontend is served statically from the API server at `/static/`. The SPA entry point is served at `/app` and all sub-paths (`/app/*`) via a catch-all route for client-side routing.

Access: `http://localhost:8086/app`

## Testing

Run tests with pytest:

```bash
python -m pytest tests/ -v
```

Key test files:
- `tests/test_api.py` - API endpoint tests
- `tests/test_bank.py` - Banking operation tests
