/**
 * SPA E2E tests for global search (docs/roadmap/GLOBAL_SEARCH.md).
 *
 * Unlike the jest suite (frontend/__tests__/global-search.test.js), which
 * mirrors the render/routing logic, this spec drives the REAL functions
 * shipped in txwtf/static/js/app.js — showSearchModal(), performGlobalSearch(),
 * renderSearchResults(), switchSearchCategory() and navigateSearchResult() —
 * inside a browser, with the /search/search endpoint stubbed. It pins the
 * navbar wiring, the modal lifecycle, category-aware rendering (including the
 * <mark> highlight and the separate federated envelope), the min-length guard,
 * and click-to-navigate dispatch.
 */
const { test, expect } = require('./fixtures');

// A representative /search/search payload covering several local categories
// plus the federated envelope.
const SEARCH_PAYLOAD = {
    query: 'bitcoin',
    scope: 'all',
    results: {
        posts: {
            items: [
                {
                    id: 42,
                    type: 'post',
                    title: null,
                    snippet: 'just bought some <mark>bitcoin</mark> today',
                    author: { id: 5, username: 'alice', avatar_url: '' },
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
                    snippet: '<mark>bitcoin</mark> maximalist',
                    avatar_url: '',
                    url: '/app/profile/5',
                },
            ],
            total: 1,
        },
        hashtags: {
            items: [
                {
                    id: 8,
                    type: 'hashtag',
                    title: '#bitcoin',
                    snippet: 'all about bitcoin',
                    post_count: 124,
                    url: '/app/hashtag/bitcoin',
                },
            ],
            total: 1,
        },
    },
    federated: {
        items: [
            {
                id: null,
                type: 'post',
                title: null,
                snippet: 'remote <mark>bitcoin</mark> chatter',
                instance: 'peer.example',
                url: 'https://peer.example/o/1',
            },
        ],
        total: 1,
        peers_queried: 1,
        peers_responded: 1,
        timed_out: 0,
    },
};

async function bootstrap(page) {
    // Stub every XHR: the search endpoint returns our fixed payload, all other
    // calls return an empty object so app bootstrapping doesn't error.
    await page.route('**/*', async (route) => {
        const req = route.request();
        if (req.resourceType() === 'fetch' || req.resourceType() === 'xhr') {
            const url = req.url();
            if (url.includes('/search/search')) {
                // The federated envelope is only present when the caller opted
                // in, mirroring the real endpoint.
                const payload = { ...SEARCH_PAYLOAD };
                if (!/[?&]federated=true/.test(url)) {
                    delete payload.federated;
                }
                await route.fulfill({
                    status: 200,
                    contentType: 'application/json',
                    body: JSON.stringify(payload),
                });
            } else {
                await route.fulfill({
                    status: 200,
                    contentType: 'application/json',
                    body: '{}',
                });
            }
        } else {
            await route.continue();
        }
    });

    await page.goto('/app');
    await page.waitForFunction(
        () =>
            typeof showSearchModal === 'function' &&
            typeof performGlobalSearch === 'function' &&
            typeof renderSearchResults === 'function' &&
            typeof navigateSearchResult === 'function'
    );
    // Reveal the navbar without going through a full login.
    await page.evaluate(() => {
        const navbar = document.getElementById('navbar');
        if (navbar) navbar.classList.remove('is-hidden');
    });
}

// Set the query and run the real performGlobalSearch(), awaiting completion.
async function runSearch(page, query, { federated = false } = {}) {
    await page.evaluate(
        async ({ q, fed }) => {
            document.getElementById('search-input').value = q;
            const toggle = document.getElementById('search-federated-toggle');
            if (toggle) toggle.checked = fed;
            await performGlobalSearch();
        },
        { q: query, fed: federated }
    );
}

test.describe('global search — navbar + modal', () => {
    test('navbar exposes a search entry wired to showSearchModal', async ({ page }) => {
        await bootstrap(page);
        const entry = page.locator(
            '.navbar-start a[onclick="showSearchModal()"]'
        );
        await expect(entry).toHaveCount(1);
        await expect(entry.locator('.fa-search')).toHaveCount(1);
    });

    test('showSearchModal opens the modal and closeSearchModal hides it', async ({ page }) => {
        await bootstrap(page);
        await page.evaluate(() => showSearchModal());
        await expect(page.locator('#search-modal')).toHaveClass(/is-active/);
        await page.evaluate(() => closeSearchModal());
        await expect(page.locator('#search-modal')).not.toHaveClass(/is-active/);
    });

    test('clicking the navbar entry opens the modal', async ({ page }) => {
        await bootstrap(page);
        await page.locator('.navbar-start a[onclick="showSearchModal()"]').click();
        await expect(page.locator('#search-modal')).toHaveClass(/is-active/);
    });
});

test.describe('global search — rendering', () => {
    test('renders grouped results with the <mark> highlight preserved', async ({ page }) => {
        await bootstrap(page);
        await page.evaluate(() => showSearchModal());
        await runSearch(page, 'bitcoin');

        const results = page.locator('#search-results');
        // One category header per non-empty bucket (posts, users, hashtags).
        await expect(results.locator('.search-category')).toHaveCount(3);
        // The matched term is highlighted.
        await expect(results.locator('mark').first()).toHaveText(/bitcoin/i);
        // Item content is present.
        await expect(results).toContainText('alice');
        await expect(results).toContainText('#bitcoin');
        // The hint is hidden once results render.
        await expect(page.locator('#search-hint')).toHaveClass(/is-hidden/);
    });

    test('federated results render in their own provenance-tagged block', async ({ page }) => {
        await bootstrap(page);
        await page.evaluate(() => showSearchModal());
        await runSearch(page, 'bitcoin', { federated: true });

        const fed = page.locator('#search-results .search-federated');
        await expect(fed).toHaveCount(1);
        await expect(fed).toContainText('peer.example');
    });

    test('category tab filters to a single bucket', async ({ page }) => {
        await bootstrap(page);
        await page.evaluate(() => showSearchModal());
        await runSearch(page, 'bitcoin');

        await page.evaluate(() => switchSearchCategory('users'));
        const results = page.locator('#search-results');
        await expect(results.locator('.search-category')).toHaveCount(1);
        await expect(results).toContainText('alice');
        await expect(results).not.toContainText('#bitcoin');
    });

    test('a query shorter than 2 chars shows the hint and no results', async ({ page }) => {
        await bootstrap(page);
        await page.evaluate(() => showSearchModal());
        await runSearch(page, 'b');

        await expect(page.locator('#search-hint')).not.toHaveClass(/is-hidden/);
        await expect(
            page.locator('#search-results .search-item')
        ).toHaveCount(0);
    });
});

test.describe('global search — navigation', () => {
    test('clicking a post result opens the post and closes the modal', async ({ page }) => {
        await bootstrap(page);
        // Observe navigation instead of actually routing.
        await page.evaluate(() => {
            window.__opened = [];
            window.openPostDetail = (id) => {
                window.__opened.push(id);
            };
        });
        await page.evaluate(() => showSearchModal());
        await runSearch(page, 'bitcoin');

        // Click the first (post) result.
        await page
            .locator('#search-results .search-item')
            .first()
            .click();

        const opened = await page.evaluate(() => window.__opened);
        expect(opened).toEqual([42]);
        await expect(page.locator('#search-modal')).not.toHaveClass(/is-active/);
    });

    test('a federated result opens its origin URL in a new tab', async ({ page }) => {
        await bootstrap(page);
        await page.evaluate(() => {
            window.__winOpen = [];
            window.open = (url) => {
                window.__winOpen.push(url);
                return null;
            };
        });
        await page.evaluate(() => showSearchModal());
        await runSearch(page, 'bitcoin', { federated: true });

        await page
            .locator('#search-results .search-federated .search-item')
            .first()
            .click();

        const opened = await page.evaluate(() => window.__winOpen);
        expect(opened).toEqual(['https://peer.example/o/1']);
    });
});
