# TX.WTF Frontend Documentation

This document covers the web-based frontend for TX.WTF, a banking and market trading application.

## Overview

The frontend is a single-page application (SPA) built with:
- **Bulma CSS** - Modern CSS framework for styling
- **Font Awesome** - Icon library
- **Three.js** - WebGL 3D graphics library (for backgrounds)
- **Vanilla JavaScript** - No framework dependencies

All frontend files are located in `txwtf/static/`:
- `index.html` - Main HTML structure
- `js/api.js` - API client for backend communication
- `js/app.js` - Application logic and UI handling
- `js/background-manager.js` - Background mode management
- `js/backgrounds/earth.js` - WebGL Earth background renderer
- `css/app.css` - Custom styles

The SPA is moving to its own repository, `cy-pca/txwtf-spa`
([roadmap](roadmap/SPA_SPLIT.md)). [Contract with the backend](#contract-with-the-backend)
below is what the two sides agree on.

## Site Branding

The site title and description are dynamically loaded from backend settings and displayed in the navigation bar. This allows administrators to rebrand the site without code changes.

### How It Works

1. On page load, the app fetches `/social/site-info` which returns:
   - `title` - Site name (e.g., "tx.wtf")
   - `description` - Site tagline (e.g., "carpe pecuniam")
   - `version` - Application version
   - `logos` - Site logo URLs

2. The navbar displays:
   - Site title in primary color (clickable, returns to menu)
   - Site description in muted italic text

3. The site info is stored globally as `window.siteInfo` for use throughout the app.

### Configuration

Administrators can change the site branding via Site Settings:
- `site.title` - The site name
- `site.description` - The tagline

These settings affect:
- Navigation bar branding
- Post permalink pages (page title, OpenGraph metadata)
- Post embed pages (title, "Open in [Site]" button)
- oEmbed responses

## Background System

The site features a configurable background system with three modes:

### Theme Mode (Default)
Uses CSS gradient colors derived from the current theme. No additional resources loaded.

### WebGL Mode
Renders animated 3D graphics using Three.js. Currently available:

**Earth Background** (`earth.js`)
- Rotating Earth globe with realistic texture mapping
- Atmospheric glow effect using custom GLSL shaders
- Automatic animation pause when browser tab is hidden
- Smooth camera controls with OrbitControls

### Attachment Mode
Displays a static or tiled image from the UserFile system.

### User Preferences
Users can set their own background preference, which is saved in browser localStorage:
- Available from the login screen under "Advanced Options"
- Available from Settings > Background tab
- Options: "Use Site Default", "Theme Colors", or "3D Earth (WebGL)"
- Changes apply immediately without page reload

### WebGL Support
The system automatically detects WebGL support. If a user or administrator selects WebGL mode on a device that doesn't support it, the system gracefully falls back to Theme mode and displays a notification.

## Authentication

### Login
Enter your username and password on the login screen. The application stores an authentication token in `localStorage` for persistent sessions.

#### Emailed sign-in code (optional second factor)
If your account has **Require an emailed code when signing in** turned on, a correct password does not sign you in yet: the server emails a 6-digit code and the login screen reveals a **Sign-in code** field (`#login-2fa-section`) with a **Verify** button. Enter the code (Enter also submits) to finish signing in exactly as usual. The code expires after 5 minutes and is single-use; clicking **Login** again sends a fresh one, and **cancel** hides the field.

The setting lives in **Settings → Email** as the checkbox *Require an emailed code when signing in*, next to the email verification panel. It is disabled with a hint until your email address is verified, is saved with the other email preferences through **Save**, and only you can turn it on for your account (an admin can turn it off for you if you lose access to your inbox). Changing the email address on a profile turns the setting off (the server clears it together with the verified status); the profile editor shows a warning notification when that happens, and the checkbox's hint says so while the new address is unverified.

### Registration
Click "Register" to create a new account. Required fields:
- Username (unique)
- Email
- Name
- Password (must meet site password requirements)

### Logout
Click the "Logout" button in the navigation bar to end your session.

## Navigation

After logging in, you'll see the main menu with access to various features. The navigation bar at the top provides:
- **Menu** - Return to main menu
- **News** - Go to the feed. The feed has three tabs: **Public** (every public
  post), **Following** (only posts from accounts you follow plus your own;
  empty until you follow someone) and **Friends** (mutual follows only)
- **Username** - Click to view/edit your profile
- **Logout** - End session

Menu items are shown/hidden based on your permissions.

### SPA URL Routing

The frontend is a single-page application with full browser History API integration. Every screen has a unique URL path under `/app/`:

| Screen | URL Pattern | Example |
|--------|-------------|---------|
| Feed | `/app/feed/{tab}` | `/app/feed/home` |
| Post | `/app/post/{id}` | `/app/post/42` |
| Hashtag | `/app/tag/{name}` | `/app/tag/bitcoin` |
| Profile | `/app/profile/{id}` | `/app/profile/7` |
| Market | `/app/market/{pair?}` | `/app/market/BTC-USD` |
| Settings | `/app/settings/{tab?}` | `/app/settings/wallet` |
| Other screens | `/app/{screen}` | `/app/wallet`, `/app/messages` |

This means:
- **Browser back/forward buttons** work to navigate between screens
- **URLs are bookmarkable and shareable** — visiting `/app/post/42` directly loads that post
- **Refresh** reloads the current screen (after re-authentication)
- **Keyboard shortcuts** (`Alt+Left`, `Alt+Right`) work automatically
- **Mobile gestures** (Android back button, iOS swipe) work automatically
- **Modal back-close** — pressing back while a modal is open closes it instead of navigating away
- **Scroll position restoration** — returning to a previous screen via back/forward restores scroll position
- **Tab state preservation** — settings tabs and feed tabs are tracked in the URL; back/forward restores the active tab (e.g. `/app/settings/wallet`, `/app/feed/public`)
- **Duplicate suppression** — navigating to the same screen you're already on uses `replaceState` to avoid cluttering the history stack

Old hash-based URLs (`#post/42`, `#tag/foo`, `#feed/home`) are automatically redirected to path-based URLs for backward compatibility.

The backend serves `index.html` for all `/app/*` paths via a catch-all route, allowing the client-side router to handle URL parsing.

## Screens

### My Profile
View and edit your user profile including:
- Avatar URL
- Display name
- Email
- Description
- Password (change)

Click "Edit" to modify your profile, then "Save" to apply changes.

Avatars (profile card, Users directory, DM lists, composer) are rendered
inside a square Bulma figure and cropped to a circle with `object-fit: cover`,
so a non-square upload is centre-cropped rather than stretched or shown as an
ellipse. Animated (mp4) avatars get the same treatment. The login-screen site
logo shares the markup but is shown whole (`object-fit: contain`).

Descriptions are rich text (Quill) and are sanitized server-side; bullet and
numbered lists render with markers in post bodies and profile descriptions.

### Bank Balances
View your current balance for each currency in the system. Shows:
- Currency symbol and description
- Current balance
- Pending balance (funds in escrow)
- Available balance

### Transfer Funds
Send currency to another user:
1. Type the recipient's username (autocomplete available)
2. Select the currency
3. Enter the amount
4. Click "Transfer"

### Transaction Ledger
View your transaction history with:
- Date/time
- Transaction type
- From/To accounts
- Currency and amount
- Running balance

Filter by currency using the dropdown.

### Limit Orders
View your active and historical limit orders:
- Order ID
- Currency pair
- Side (Buy/Sell)
- Amount and price
- Status (Open/Filled/Cancelled)
- Cancel button for open orders

Filter by currency and status.

### Market

The market screen is the primary trading interface.

#### Trading Pair Selector
- Select a trading pair from the dropdown (e.g., BTC/USD)
- Click the **⇄** button to flip the pair view (e.g., view as USD/BTC instead)
- Last traded price is displayed
- **24H Volume** - Shows total trading volume for the pair over the last 24 hours

#### Order Book Options
- **Binned (Histogram)** - Toggle to aggregate orders into price bins
- **Bins** - Number of bins when histogram mode is enabled (5-50)

#### Order Book Tables

Two side-by-side tables show current orders:

**Bids (Buy Orders)** - Left side, green
- Shows buy orders (demand)
- Default sort: Price descending (highest first)

**Asks (Sell Orders)** - Right side, red  
- Shows sell orders (supply)
- Default sort: Price ascending (lowest first)

**Sortable Columns:**
Click any column header to sort by that column:
- **Price** - Sort by order price
- **Amount** - Sort by order quantity
- **Total** - Sort by total value

Click the same column again to reverse sort direction. Icons indicate:
- ↓ Descending (high to low)
- ↑ Ascending (low to high)
- ⇅ Inactive sort column

In binned mode, each row shows aggregated data with order count displayed as a tag.

#### Price Ticker

A scrolling price ticker displays at the top of the market screen showing:
- All active trading pairs with real-time prices
- 24-hour price change percentage (color-coded: green for up, red for down)
- Configurable time window for change calculation
- Click any ticker item to navigate to that market

The ticker auto-refreshes periodically and scrolls continuously to show all pairs.

#### Candlestick Chart

Interactive OHLCV (Open-High-Low-Close-Volume) candlestick chart for the selected trading pair:

**Interval Selection:**
- 1m, 5m, 15m, 30m (minute intervals)
- 1h, 4h (hourly intervals)
- 1d, 1w (daily and weekly intervals)

**Features:**
- Professional candlestick visualization with ApexCharts
- Volume bars displayed below price candles
- Configurable candle limit (number of candles to display)
- Automatic refresh on interval or market pair change
- Candlestick data is cached in the database for fast retrieval

**Chart Colors:**
- Green candles indicate bullish periods (close > open)
- Red candles indicate bearish periods (close < open)
- Volume bars are semi-transparent blue

#### Exchange Log

*(Requires admin permissions)*

View all exchange trades across the platform with pagination:
- **Trade ID** - Unique identifier for each trade
- **From/To Currencies** - Currencies exchanged
- **Amounts** - From and to amounts
- **Fees** - Fees collected on each side
- **Exchange Rate** - Rate at execution
- **Timestamp** - When the trade occurred

**Features:**
- Click any trade row for detailed information
- Pagination controls (limit, offset, next/prev buttons)
- Configurable page size
- Trade highlighting for easy reading

#### Recent Trades
Shows the most recent executed trades with:
- Price
- Amount
- Total value
- Time
- Color indicates direction (green=buy, red=sell)

#### Place Order

Two order types are available via tabs:

**Limit Orders:**
- Set a specific price and amount
- Order remains open until filled or cancelled
- Buy side (green): Enter amount and price to buy
- Sell side (red): Enter amount and price to sell
- **Your Balance** - Shows your available balance for the relevant currency
- **Fee Estimate** - Shows the estimated trading fee
- **You Receive** - Shows the amount you'll receive after fees

**Market Orders:**
- Execute immediately at best available price
- Specify amount and optional slippage tolerance (%)
- Slippage protects against price movement
- **Your Balance** - Shows your available balance for the relevant currency
- **Fee Estimate** - Shows the estimated trading fee based on current order book prices
- **You Receive** - Shows the estimated amount you'll receive after fees

### Groups
View groups you belong to. Click a group to see:
- Group members
- Add/remove users (if admin)
- Group permissions

### Authorized Sessions
View and manage your active login sessions:
- Session ID
- IP address
- User agent
- Created/expires timestamps
- Click a session to deactivate it

### Site Settings

Configure application settings through multiple tabs:

**Theme Tab:**
*(Available to all users)*
- Choose from preset color themes (Dark Cyan, Dark Purple, Dark Red, Dark Blue, Dark Green, Light Blue, Light Tan, Light Grey, Midnight, Ocean)
- Create custom color palettes with color pickers
- Customize: Primary/Secondary colors, Background colors, Surface (box/card) colors, Text colors
- Theme preference is saved in browser localStorage and persists across sessions
- Live preview of color changes

**Main Tab:**
*(Requires admin permissions)*
- Site branding (logos)
- Default images (avatar, card, header)
- Default groups for new users
- Password requirements (length, complexity)
- Email settings

**Background Tab:**

*Your Background Preference (available to all users)*
- Choose your personal background preference:
  - **Use Site Default**: Follow the site administrator's setting
  - **Theme Colors**: Simple CSS gradient background
  - **3D Earth (WebGL)**: Animated rotating globe with atmospheric effects
- Preference is saved in browser localStorage
- Changes take effect immediately
- If WebGL is not supported on your device, it will automatically fall back to Theme mode

*Site Default Background (requires admin permissions)*

Configure the default site background for users who haven't set a personal preference:

- **Theme Mode** - Uses CSS gradient colors from the current theme. No configuration needed.

- **WebGL Mode** - Displays animated 3D graphics rendered with Three.js.
  - *Type*: Select the WebGL animation (currently "Earth" - a rotating globe with atmospheric glow effect)
  - Provides an immersive visual experience
  - Automatically pauses animation when tab is not visible to save resources

- **Attachment Mode** - Uses an uploaded image as background.
  - *Image ID*: Enter the UserFile ID of an uploaded image
  - *Fit Mode*: How the image is sized relative to the viewport:
    - **Cover**: Fill viewport, crop if needed (default)
    - **Contain**: Fit within viewport, may show margins
    - **Fill**: Stretch to fill (may distort)
    - **Tile**: Repeat as pattern

Preview and Reset buttons allow testing changes before saving.

**Other Tab:**
*(Requires admin permissions)*
- Add custom settings (key-value pairs)
- Lookup existing settings
- View recently accessed settings

### System Log
*(Requires admin permissions)*

View application logs with filters:
- User ID
- Message text
- Log level (DEBUG, INFO, WARNING, ERROR, CRITICAL)
- Limit results

Pagination controls for navigating large result sets.

### User Management
*(Requires admin permissions)*

Search and manage all users:
- Filter by ID, username, name, email
- Filter by enabled status
- Pagination support
- Click a user to view/edit their profile

## Currencies Modal

Access via "Currencies" menu button. Features:

**Currency List:**
- View all currencies in the system
- Click a currency for details

**Currency Details:**
- Symbol, description, icon
- Bank balance and negative allowance
- Decimal precision (0-18) - Controls how many decimal places are displayed for amounts
- Issue currency to users (admin)
- Edit decimal precision (requires `BankCurrencySetMaxIssuance` permission)

**Create Currency:**
- Symbol (unique identifier)
- Description
- Icon URL
- Decimal Precision (0-18, default 8) - Number of decimal places for display

## Post Sharing & Embedding

Public and unlisted posts can be shared externally with rich link previews and embeds.

### Permalink Pages

Each public post has a shareable permalink URL:
```
https://tx.wtf/social/p/{post_id}
```

When shared on social media or messaging platforms, these pages provide:
- **OpenGraph metadata** - Rich previews with title, description, and images
- **Twitter Cards** - Optimized display on Twitter/X
- **Schema.org markup** - Structured data for search engines

The page displays:
- Author info with avatar
- Full post content with hashtag links
- Attached images and videos
- Link preview cards for URLs in the post
- Site branding (title and tagline)

### Embed Pages

Posts can be embedded on external websites using iframes:
```html
<iframe 
    src="https://tx.wtf/social/p/{post_id}/embed"
    width="600" 
    height="400" 
    frameborder="0">
</iframe>
```

Embed features:
- Compact, iframe-friendly layout
- Dark theme matching the main app
- Videos display with play button overlay (controls appear on click)
- "Open in [Site Name]" button links to the full app
- Responsive design

### oEmbed Support

The site supports the oEmbed specification, enabling automatic embeds on platforms like Notion, Slack, or custom CMS systems:
```
https://tx.wtf/social/oembed?url=https://tx.wtf/social/p/{post_id}
```

## Notifications

Toast notifications appear in the bottom-right corner:
- **Green** - Success messages
- **Red** - Error messages
- **Blue** - Info messages
- **Yellow** - Warning messages

Notifications auto-dismiss after a few seconds or can be clicked to dismiss.

## Keyboard Shortcuts

- **Enter** on login/register forms submits the form

## Responsive Design

The interface is responsive and works on:
- Desktop browsers
- Tablets
- Mobile devices (hamburger menu for navigation)

## Contract with the backend

The SPA and the backend are deployed together or apart
([roadmap](roadmap/SPA_SPLIT.md)). These are the things each side relies on;
tests on both sides read this section, so keep its tables in this form.

### Where the backend finds the SPA

The backend serves the SPA from `TXWTF_WEB_DIR`, which defaults to the
package's `txwtf/static/` (to the installed `txwtf-spa` once the split lands):

- `/app` and `/app/{path}` answer the directory's `index.html`, with the
  site's branding written in (see [Branding](#branding)). Link-unfurling
  crawlers asking for `/app/post/{id}` are redirected to `/social/p/{id}`.
- `/static/...` serves the directory's files, after the backend's own assets.
- With no `index.html` there, `/app` answers 404 with a short note. The API,
  the sign-in pages and permalinks work as usual.

The backend's own pages load a few files from `/static`. They ship with the
backend in `txwtf/assets/` and win over the SPA's copies, so these URLs never
break: `/static/js/backgrounds/earth.js` and `/static/textures/*` (the
permalink background), `/static/js/embed.js` (third-party embeds) and the
default images under `/static/img/` (`txwtf/core/defaults.py`).

### App routes

The backend emits these `/app` URLs: search results (`txwtf/core/search.py`),
federation actor profiles (`txwtf/core/federation.py`), the permalink and embed
pages' "open in app" links (`txwtf/api/social.py`) and the crawler redirect.
The SPA must route each one to its screen. `tests/test_frontend_web_dir.py`
checks that every `/app` URL the backend builds is listed here, and the SPA's
`frontend/__tests__/app-route-contract.test.js` checks that each example below
opens its screen.

<!-- app-routes:begin -->
| Route | Example | Screen |
|-------|---------|--------|
| `/app/post/{id}` | `/app/post/42` | `post` |
| `/app/profile/{id}` | `/app/profile/7` | `profile` |
| `/app/hashtag/{tag}` | `/app/hashtag/bitcoin` | `hashtag` |
| `/app/markets?currency={symbol}` | `/app/markets?currency=BTC` | `market` |
| `/app/group/{id}` | `/app/group/3` | `group-users` |
| `/app/media/{id}` | `/app/media/12` | `media` |
| `/app/messages/{conversation_id}?message={id}` | `/app/messages/5?message=9` | `messages` |
<!-- app-routes:end -->

The SPA's own links use `/app/tag/{tag}` and `/app/market/{pair}`; it accepts
both spellings.

### Branding

When the backend serves the SPA, it writes the site title and logos into
`index.html` before sending it, so the first paint has the site's branding.
It finds the elements by ID, and the SPA must keep them. The backend's
`tests/test_frontend_branding_inject.py` and `tests/test_frontend_web_dir.py`
and the SPA's `app-route-contract.test.js` pin these:

<!-- branding-ids:begin -->
| Element | What the backend writes |
|---------|-------------------------|
| `<title>` | site title |
| `<span id="navbar-site-title">` | site title |
| `<h1 id="login-site-title">` | site title |
| `<img id="navbar-logo" src="...">` | small logo URL, in `src` |
| `<img id="login-logo" src="...">` | logo URL, in `src` |
<!-- branding-ids:end -->

When the SPA is served on its own, nothing is written in: it loads the branding
from `/social/site-info` after the page loads.

### Runtime config

`config.json`, beside `index.html` (so at `/static/config.json`), tells the SPA
where its backend is. Every key is optional:

| Key | Meaning | When absent |
|-----|---------|-------------|
| `api_base` | The backend's origin, e.g. `https://tx.example.com`. REST calls go there. | This page's origin. |
| `ws_base` | The WebSocket origin, e.g. `wss://tx.example.com`. | Derived from `api_base`, else this page's origin. |
| `public_base` | The origin for links people share or embed: share and copy-link buttons, embed code, `/l/` short links and `/social/p/` permalinks. | This page's origin. |

- **Together with the backend:** leave the file out. The backend answers
  `/static/config.json` with `{}`, and the SPA uses its own origin.
- **SPA only:** set `api_base` (and usually `public_base`) to the backend, and
  list the SPA's origin in the backend's `TXWTF_CORS_ORIGINS`.

`api.js` loads it (`api.loadRuntimeConfig()`, called first thing at startup);
`api.request()` waits for it. Code that calls `fetch` itself builds its URL
with `api.url(path)`, and links people share use `api.publicUrl(path)`.

## API Client

The `api.js` file provides a clean interface to the backend:

```javascript
// Example API calls
await api.login(username, password);
await api.getBalances();
await api.transfer(toAccountName, currency, amount);
await api.getOrderBook(base, quote, limit);
await api.getOrderBookBinned(base, quote, numBins);
await api.placeLimitOrder(currency, exchangeCurrency, amount, exchangeAmount);
await api.marketOrder(side, base, quote, amount, slippage);
await api.createCurrency(symbol, description, maxIssuance, decimalPrecision);
await api.setCurrencyDecimalPrecision(currencySymbol, decimalPrecision);
```

All API methods return promises and handle authentication automatically.

## State Management

Application state is managed in the global `state` object:

```javascript
state = {
    user: null,              // Current user info
    accountId: null,         // User's bank account ID
    currencies: [],          // Available currencies
    currencyDetails: {},     // Cached currency details by symbol
    currentGroup: null,      // Selected group
    permissionCodes: {},     // Permission code mappings
    userPermissions: [],     // Current user's permissions
    marketPair: null,        // Selected trading pair
    marketPairInverted: false, // Pair display inverted
    orderBookBinned: false,  // Histogram mode
    orderBookSort: {         // Sort state for order book
        bids: { column: 'price', desc: true },
        asks: { column: 'price', desc: false }
    }
}
```

## Error Handling

API errors are caught and displayed as notifications. Common errors:
- Authentication failures redirect to login
- Permission errors show access denied message
- Validation errors show field-specific messages

## Browser Support

Tested on modern browsers:
- Chrome/Chromium
- Firefox
- Safari
- Edge

Requires JavaScript enabled.
