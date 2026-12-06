/**
 * The feed's Network tab: public posts from peered servers
 * (GET /social/timeline/federated, docs/FEDERATION.md). The API is stubbed.
 */
const { test, expect } = require('./fixtures');

const PAGE_1 = {
    posts: [
        {
            object_id: 'alpha.example/post/1',
            origin_domain: 'alpha.example',
            actor: 'alice@alpha.example',
            author_username: 'alice',
            content: 'hello from alpha',
            content_html: 'hello from alpha',
            created_at: new Date().toISOString(),
            edited_at: null,
            is_reply: false,
            url: 'https://alpha.example/app/post/1',
        },
    ],
    has_more: true,
    next_cursor: 'c1',
};
const PAGE_2 = {
    posts: [
        {
            object_id: 'beta.example/post/9',
            origin_domain: 'beta.example',
            actor: 'bob@beta.example',
            author_username: 'bob',
            content: 'older, edited',
            content_html: 'older, edited',
            created_at: '2026-01-01T00:00:00+00:00',
            edited_at: '2026-01-02T00:00:00+00:00',
            is_reply: false,
            url: 'https://beta.example/app/post/9',
        },
    ],
    has_more: false,
    next_cursor: null,
};

async function prepareFeed(page, handler) {
    await page.goto('/app');
    await page.waitForSelector('#login-logo');
    await page.waitForFunction(
        () =>
            typeof switchFeedTab === 'function' &&
            typeof showScreen === 'function' &&
            typeof window.TxwtfFederatedFeed === 'object'
    );
    await page.evaluate((handlerSrc) => {
        state.user = state.user || {
            id: 501,
            username: 'playwright',
            avatar_url: '/static/img/atxcf_logo_small.jpg',
        };
        window.__feedRequests = [];
        // eslint-disable-next-line no-new-func
        const respond = new Function('path', 'params', handlerSrc);
        api.request = async (method, path, params) => {
            window.__feedRequests.push({ path, params: params || {} });
            return respond(path, params || {});
        };
        document.getElementById('screen-login').classList.add('is-hidden');
        document.getElementById('screen-feed').classList.remove('is-hidden');
        showScreen('feed', false);
    }, handler);
}

const PAGED = `
    if (path.indexOf('/social/timeline/federated') !== -1) {
        return params.cursor === 'c1' ? ${JSON.stringify(PAGE_2)} : ${JSON.stringify(PAGE_1)};
    }
    return { posts: [], has_more: false, next_before_id: null };
`;

test.describe('Network feed tab', () => {
    test('lists peer posts with their origin and pages by cursor', async ({ page }) => {
        await prepareFeed(page, PAGED);
        await expect(page.locator('#tab-federated')).toHaveAttribute('aria-label', /network/i);

        await page.evaluate(() => switchFeedTab('federated', false));
        await expect(page.locator('#tab-federated')).toHaveClass(/\bis-active\b/);
        await expect(page.locator('#tab-public')).not.toHaveClass(/\bis-active\b/);
        // Ranking modes don't apply to peer posts.
        await expect(page.locator('#feed-mode')).toHaveClass(/is-hidden/);

        const cards = page.locator('#feed-posts .post-card.is-federated');
        await expect(cards.first()).toBeVisible();
        await expect(cards.first()).toContainText('@alice@alpha.example');
        await expect(cards.first()).toContainText('alpha.example');
        await expect(cards.first().locator('.post-time a')).toHaveAttribute(
            'href',
            'https://alpha.example/app/post/1'
        );
        await expect(cards.first().locator('.post-actions')).toHaveCount(0);

        // The infinite-scroll observer may already have fetched page 2.
        if ((await cards.count()) === 1) {
            await page.evaluate(() => loadMorePosts());
        }
        await expect(cards).toHaveCount(2);
        await expect(cards.nth(1)).toContainText('(edited)');
        const cursors = await page.evaluate(() =>
            window.__feedRequests
                .filter((r) => r.path.indexOf('/social/timeline/federated') !== -1)
                .map((r) => r.params.cursor || null)
        );
        expect(cursors).toEqual([null, 'c1']);

        // Back on the public tab the ranking modes return.
        await page.evaluate(() => switchFeedTab('public', false));
        await expect(page.locator('#feed-mode')).not.toHaveClass(/is-hidden/);
    });

    test('shows an empty message when no peer has posted', async ({ page }) => {
        await prepareFeed(page, 'return { posts: [], has_more: false, next_cursor: null };');
        await page.evaluate(() => switchFeedTab('federated', false));
        await expect(page.locator('#feed-empty')).not.toHaveClass(/is-hidden/);
        await expect(page.locator('#feed-empty-message')).toContainText(
            'No posts from other servers yet'
        );
    });
});
