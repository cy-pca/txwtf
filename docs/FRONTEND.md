# TX.WTF Frontend

The web app, the single-page app the backend serves at `/app`, is its own project:
**[cy-pca/txwtf-spa](https://github.com/cy-pca/txwtf-spa)**. Its screens, routing, API
client and tests, and its own copy of this contract, are documented in that
repository's `docs/FRONTEND.md`. It was carved out of this repository
([roadmap](roadmap/SPA_SPLIT.md)), and web app changes are made there.

This page covers what stays here: the pages the backend renders itself, and the
contract between the backend and the web app.

## Running the backend with the web app

- **From cvcpkg:** `txwtf-full` installs the backend (`txwtf-cp312`) and the web app
  (`txwtf-spa`) into one prefix. The backend finds the web app there by itself.
- **From a source checkout:** point `TXWTF_WEB_DIR` at a cy-pca/txwtf-spa checkout's
  `web/` directory, or at an installed txwtf-spa's `share/txwtf-spa/web`. Without
  it, `/app` answers 404 and the API works as usual.
- **Docker:** `Dockerfile.production` builds in the txwtf-spa release that
  `deploy/txwtf-spa.version` pins, or the `TXWTF_SPA_VERSION` build argument.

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

## Contract with the backend

The SPA and the backend are deployed together or apart
([roadmap](roadmap/SPA_SPLIT.md)). These are the things each side relies on;
tests on both sides read this section, so keep its tables in this form.

### Where the backend finds the SPA

The backend serves the SPA from `TXWTF_WEB_DIR`, which defaults to txwtf-spa's
web directory in the backend's own prefix, `<prefix>/share/txwtf-spa/web`
(`txwtf-full` installs both there):

- `/app` and `/app/{path}` answer the directory's `index.html`, with the
  site's branding written in (see [Branding](#branding)). Link-unfurling
  crawlers asking for `/app/post/{id}` are redirected to `/social/p/{id}`.
- `/static/...` serves the directory's files, after the backend's own assets.
- With no `index.html` there, `/app` answers 404 with a short note. The API,
  the sign-in pages and permalinks work as usual.

The backend's own pages load a few files from `/static`. They ship with the
backend in `txwtf/assets/` and win over the SPA's copies, so these URLs never
break: `/static/js/embed.js` (third-party embeds) and the default images under
`/static/img/` (`txwtf/core/defaults.py`). The permalink page's background is
a CSS gradient; the WebGL globe it used to load (`/static/js/backgrounds/earth.js`
and `/static/textures/*`) is gone, with the `webgl` background mode.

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
and txwtf-spa's `app-route-contract.test.js` pin these:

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
