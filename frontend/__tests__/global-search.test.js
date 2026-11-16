/**
 * Tests for the global search UI (docs/roadmap/GLOBAL_SEARCH.md).
 *
 * The frontend adds a navbar search entry that opens a modal which calls the
 * unified `GET /search/search` endpoint and renders access-aware results
 * grouped by category, with the matched term highlighted via <mark>. app.js is
 * not an importable module, so — following the repo convention
 * (custom-emoji-ui.test.js) — we assert the markers are wired into the shipped
 * HTML/CSS/JS and exercise a faithful mirror of the render logic in jsdom.
 */

const fs = require('fs');
const path = require('path');

const HTML = fs.readFileSync(
    path.join(__dirname, '..', '..', 'txwtf', 'static', 'index.html'),
    'utf8'
);
const CSS = fs.readFileSync(
    path.join(__dirname, '..', '..', 'txwtf', 'static', 'css', 'app.css'),
    'utf8'
);
const APP_JS = fs.readFileSync(
    path.join(__dirname, '..', '..', 'txwtf', 'static', 'js', 'app.js'),
    'utf8'
);

describe('global search — navbar + modal markup', () => {
    test('navbar exposes a search entry that opens the modal', () => {
        expect(HTML).toContain("onclick=\"showSearchModal()\"");
        expect(HTML).toContain('fa-search');
    });

    test('search modal and its controls are present', () => {
        expect(HTML).toContain('id="search-modal"');
        expect(HTML).toContain('id="search-input"');
        expect(HTML).toContain('id="search-tabs"');
        expect(HTML).toContain('id="search-results"');
        expect(HTML).toContain('id="search-federated-toggle"');
    });

    test('category tabs cover every searchable category', () => {
        for (const cat of [
            'all',
            'posts',
            'users',
            'hashtags',
            'currencies',
            'groups',
            'emoji',
            'links',
            'files',
            'dms',
        ]) {
            expect(HTML).toContain(`data-cat="${cat}"`);
        }
    });
});

describe('global search — app.js wiring', () => {
    test('core functions are defined', () => {
        for (const fn of [
            'function showSearchModal(',
            'function closeSearchModal(',
            'function performGlobalSearch(',
            'function renderSearchResults(',
            'function renderSearchItem(',
            'function navigateSearchResult(',
        ]) {
            expect(APP_JS).toContain(fn);
        }
    });

    test('search calls the unified /search/search endpoint', () => {
        expect(APP_JS).toContain("api.request('GET', '/search/search'");
    });

    test('short queries (< 2 chars) do not hit the API', () => {
        // The guard clause returns early before building request params.
        expect(APP_JS).toContain('query.length < 2');
    });

    test('federated toggle adds the federated flag', () => {
        expect(APP_JS).toContain('search-federated-toggle');
        expect(APP_JS).toContain('params.federated = true');
    });
});

describe('global search — CSS', () => {
    test('result item and highlight styles exist', () => {
        expect(CSS).toContain('.search-item');
        expect(CSS).toMatch(/\.search-item mark|\.search-snippet mark/);
    });
});

// ---- Faithful mirror of renderSearchItem / renderSearchResults (app.js) ----
// Kept in sync with the shipped implementation; the Playwright E2E suite
// exercises the real code end-to-end.

function escapeHtml(text) {
    if (!text) return '';
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

function renderSearchItem(item) {
    const title = item.title ? escapeHtml(item.title) : '';
    const snippet = item.snippet || '';
    const payload = JSON.stringify(item)
        .replace(/&/g, '&amp;')
        .replace(/"/g, '&quot;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;');
    return `<a class="search-item" data-item="${payload}">
        <span class="search-item-body">
            ${title ? `<strong>${title}</strong>` : ''}
            ${snippet ? `<div class="search-snippet">${snippet}</div>` : ''}
        </span>
    </a>`;
}

function renderSearchResults(container, data, category) {
    const results = (data && data.results) || {};
    const keys =
        category === 'all'
            ? Object.keys(results)
            : Object.keys(results).filter((k) => k === category);
    let html = '';
    let shown = 0;
    for (const key of keys) {
        const bucket = results[key];
        if (!bucket || !bucket.items || bucket.items.length === 0) continue;
        shown += bucket.items.length;
        html += bucket.items.map(renderSearchItem).join('');
    }
    container.innerHTML = html;
    return shown;
}

describe('global search — rendering behavior', () => {
    let container;
    beforeEach(() => {
        container = document.createElement('div');
        document.body.appendChild(container);
    });
    afterEach(() => {
        container.remove();
    });

    const sample = {
        query: 'bitcoin',
        results: {
            posts: {
                items: [
                    {
                        id: 42,
                        type: 'post',
                        title: null,
                        snippet: 'just bought some <mark>bitcoin</mark> today',
                        url: '/app/post/42',
                    },
                ],
                total: 37,
            },
            users: {
                items: [
                    {
                        id: 5,
                        type: 'user',
                        title: 'alice',
                        snippet: '<mark>Bitcoin</mark> maximalist',
                        url: '/app/profile/5',
                    },
                ],
                total: 1,
            },
        },
    };

    test('preserves <mark> highlight from the backend snippet', () => {
        const shown = renderSearchResults(container, sample, 'all');
        expect(shown).toBe(2);
        const marks = container.querySelectorAll('mark');
        expect(marks.length).toBe(2);
        expect(marks[0].textContent.toLowerCase()).toBe('bitcoin');
    });

    test('category filter shows only the selected bucket', () => {
        const shown = renderSearchResults(container, sample, 'users');
        expect(shown).toBe(1);
        expect(container.textContent).toContain('alice');
        expect(container.textContent).not.toContain('bought some');
    });

    test('each result carries a JSON payload for navigation', () => {
        renderSearchResults(container, sample, 'all');
        const first = container.querySelector('.search-item');
        const item = JSON.parse(first.getAttribute('data-item'));
        expect(item.type).toBe('post');
        expect(item.url).toBe('/app/post/42');
    });

    test('empty results render nothing', () => {
        const shown = renderSearchResults(
            container,
            { results: { posts: { items: [], total: 0 } } },
            'all'
        );
        expect(shown).toBe(0);
        expect(container.querySelectorAll('.search-item').length).toBe(0);
    });
});

// ---- Faithful mirror of navigateSearchResult (app.js) ----
// Verifies each result type routes to the right SPA action / URL. Kept in
// sync with the shipped switch; Playwright covers the real integration.

function makeNavigator(spies, win) {
    return function navigateSearchResult(item, isFederated) {
        if (isFederated) {
            if (item.url) win.open(item.url, '_blank', 'noopener');
            return;
        }
        switch (item.type) {
            case 'post':
                spies.openPostDetail(item.id);
                break;
            case 'user':
                spies.showProfileScreen(item.id);
                break;
            case 'hashtag':
                spies.showHashtag((item.title || '').replace(/^#/, ''));
                break;
            case 'direct_message':
                if (item.conversation_id) {
                    spies.showScreen('messages');
                    spies.selectConversation(item.conversation_id);
                }
                break;
            case 'link':
                if (item.url) win.open(item.url, '_blank', 'noopener');
                break;
            default:
                if (item.url) win.location.assign(item.url);
        }
    };
}

describe('global search — result navigation', () => {
    let spies, win, navigate;
    beforeEach(() => {
        spies = {
            openPostDetail: jest.fn(),
            showProfileScreen: jest.fn(),
            showHashtag: jest.fn(),
            showScreen: jest.fn(),
            selectConversation: jest.fn(),
        };
        win = { open: jest.fn(), location: { assign: jest.fn() } };
        navigate = makeNavigator(spies, win);
    });

    test('post -> openPostDetail(id)', () => {
        navigate({ type: 'post', id: 42, url: '/app/post/42' }, false);
        expect(spies.openPostDetail).toHaveBeenCalledWith(42);
    });

    test('user -> showProfileScreen(id)', () => {
        navigate({ type: 'user', id: 5 }, false);
        expect(spies.showProfileScreen).toHaveBeenCalledWith(5);
    });

    test('hashtag -> showHashtag(name) without leading #', () => {
        navigate({ type: 'hashtag', title: '#bitcoin' }, false);
        expect(spies.showHashtag).toHaveBeenCalledWith('bitcoin');
    });

    test('direct_message -> opens messages screen + conversation', () => {
        navigate({ type: 'direct_message', conversation_id: 7 }, false);
        expect(spies.showScreen).toHaveBeenCalledWith('messages');
        expect(spies.selectConversation).toHaveBeenCalledWith(7);
    });

    test('link -> opens the external URL in a new tab', () => {
        navigate({ type: 'link', url: 'https://bitcoin.org' }, false);
        expect(win.open).toHaveBeenCalledWith(
            'https://bitcoin.org',
            '_blank',
            'noopener'
        );
    });

    test('currency (default) -> navigates to canonical URL', () => {
        navigate({ type: 'currency', url: '/app/markets?currency=BTC' }, false);
        expect(win.location.assign).toHaveBeenCalledWith(
            '/app/markets?currency=BTC'
        );
    });

    test('federated item always opens its URL, never in-app nav', () => {
        navigate({ type: 'post', id: 9, url: 'https://peer.example/o/9' }, true);
        expect(spies.openPostDetail).not.toHaveBeenCalled();
        expect(win.open).toHaveBeenCalledWith(
            'https://peer.example/o/9',
            '_blank',
            'noopener'
        );
    });
});
