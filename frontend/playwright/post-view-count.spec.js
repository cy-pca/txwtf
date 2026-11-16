/**
 * Regression coverage for #support post 132 — surface unique view counts
 * on every rendered post card.
 *
 * We exercise createPostCard directly in the browser context (the same
 * pattern as post-card-navigation.spec.js) so the test does not depend
 * on the full timeline backend, just on the rendering helper.
 */
const { test, expect } = require('./fixtures');

async function bootstrap(page) {
    await page.route('**/*', async (route) => {
        const req = route.request();
        if (req.resourceType() === 'fetch' || req.resourceType() === 'xhr') {
            await route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
        } else {
            await route.continue();
        }
    });

    await page.goto('/app');
    await page.waitForFunction(() =>
        typeof createPostCard === 'function' &&
        typeof state !== 'undefined'
    );

    await page.evaluate(() => {
        state.user = { id: 1, username: 'e2e', name: 'E2E', avatar_url: '' };
        state.blockedUserIds = new Set();
        state.postTruncationLength = 0;
        window.showPost = () => {};
        window.renderUserBadges = window.renderUserBadges || (() => '');
        window.renderUserStatusIndicator = window.renderUserStatusIndicator || (() => '');
        window.formatTimeAgo = window.formatTimeAgo || (() => 'now');
        window.processPostContent = window.processPostContent || ((s) => s || '');
    });
}

function samplePost(id, view_count, overrides = {}) {
    return {
        id, user_id: 99, content: 'hi',
        content_html: 'hi', visibility: 'public',
        reply_to_id: null, repost_id: null, reposted_post: null,
        reaction_count: 0, reply_count: 0, repost_count: 0,
        view_count,
        created_at: new Date().toISOString(),
        author: { id: 99, username: 'someone', name: 'Some One', avatar_url: '' },
        ...overrides,
    };
}

test.describe('Post card view-count badge (#132)', () => {
    test('renders the unique view count on a post card', async ({ page }) => {
        await bootstrap(page);
        await page.evaluate((post) => {
            const card = createPostCard(post, false, false);
            card.id = 'test-card';
            document.body.appendChild(card);
        }, samplePost(42, 17));

        const viewAction = page.locator('#test-card .post-action.is-views');
        await expect(viewAction).toBeVisible();
        await expect(viewAction).toHaveAttribute('title', /view/i);
        await expect(viewAction.locator('.count')).toHaveText('17');
    });

    test('hides the count when view_count is 0 but still shows the eye icon', async ({ page }) => {
        await bootstrap(page);
        await page.evaluate((post) => {
            const card = createPostCard(post, false, false);
            card.id = 'test-card-zero';
            document.body.appendChild(card);
        }, samplePost(43, 0));

        const viewAction = page.locator('#test-card-zero .post-action.is-views');
        await expect(viewAction).toBeVisible();
        await expect(viewAction.locator('.count')).toHaveText('');
        await expect(viewAction.locator('.fa-eye')).toBeVisible();
    });
});
