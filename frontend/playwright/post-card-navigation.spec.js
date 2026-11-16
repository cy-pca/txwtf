/**
 * Regression tests for createPostCard()'s click-to-navigate behavior.
 *
 * Covers #support post 130: rendered reply posts (e.g. on a user profile's
 * "Replies" tab, or as inline replies on the post screen) must be clickable
 * to navigate to their own post page. Previously the click handler was
 * gated on `!isReply && !isMainPost`, which silently broke navigation for
 * isReply=true cards.
 *
 * Only the main post on the post detail screen (isMainPost=true) should NOT
 * be re-navigated when clicked.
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
        typeof showPost === 'function' &&
        typeof state !== 'undefined'
    );

    await page.evaluate(() => {
        state.user = { id: 1, username: 'e2e', name: 'E2E', avatar_url: '' };
        state.blockedUserIds = new Set();
        state.postTruncationLength = 0;
        // Stub showPost so we can observe what would have been navigated to.
        window.__navigatedTo = [];
        window.showPost = (postId) => { window.__navigatedTo.push(postId); };
        // Stub helpers createPostCard uses at render time.
        window.renderUserBadges = window.renderUserBadges || (() => '');
        window.renderUserStatusIndicator = window.renderUserStatusIndicator || (() => '');
        window.formatTimeAgo = window.formatTimeAgo || (() => 'now');
        window.processPostContent = window.processPostContent || ((s) => s || '');
    });
}

function samplePost(id, overrides = {}) {
    return {
        id,
        user_id: 99,
        content: `hello from post ${id}`,
        content_html: `hello from post ${id}`,
        visibility: 'public',
        reply_to_id: null,
        repost_id: null,
        reposted_post: null,
        reaction_count: 0,
        reply_count: 0,
        repost_count: 0,
        view_count: 0,
        created_at: new Date().toISOString(),
        author: { id: 99, username: 'someone', name: 'Some One', avatar_url: '' },
        user_has_reacted: false,
        user_has_reposted: false,
        ...overrides,
    };
}

test.describe('createPostCard navigation', () => {
    test('reply card on profile replies tab navigates to the reply post', async ({ page }) => {
        await bootstrap(page);

        await page.evaluate((post) => {
            // Mirrors loadProfileReplies(): isReply=true, isMainPost=false.
            const card = createPostCard(post, true, false);
            card.id = 'test-reply-card';
            document.body.appendChild(card);
        }, samplePost(42, { reply_to_id: 7 }));

        await page.locator('#test-reply-card').click();
        const navigated = await page.evaluate(() => window.__navigatedTo);
        expect(navigated).toEqual([42]);
    });

    test('regular feed card navigates on click', async ({ page }) => {
        await bootstrap(page);

        await page.evaluate((post) => {
            const card = createPostCard(post, false, false);
            card.id = 'test-feed-card';
            document.body.appendChild(card);
        }, samplePost(101));

        await page.locator('#test-feed-card').click();
        const navigated = await page.evaluate(() => window.__navigatedTo);
        expect(navigated).toEqual([101]);
    });

    test('main post on post screen does NOT re-navigate when clicked', async ({ page }) => {
        await bootstrap(page);

        await page.evaluate((post) => {
            const card = createPostCard(post, false, true);
            card.id = 'test-main-card';
            document.body.appendChild(card);
        }, samplePost(202));

        // The main post still has no cursor: pointer and no handler — clicking
        // it should be a no-op as far as navigation is concerned.
        await page.locator('#test-main-card').click();
        const navigated = await page.evaluate(() => window.__navigatedTo);
        expect(navigated).toEqual([]);
    });
});
