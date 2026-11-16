/**
 * Regression test: the "Replying to a post" indicator on a reply post
 * must navigate to the parent post. Previously it was a static decoration
 * with no click handler, so there was no way to walk back up the thread
 * from a reply's permalink page.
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
        window.__navigatedTo = [];
        window.showPost = (postId) => { window.__navigatedTo.push(postId); };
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

test.describe('Reply indicator navigation', () => {
    test('clicking the indicator on the reply post page navigates to the parent', async ({ page }) => {
        await bootstrap(page);

        // Mirrors showPost(): the reply rendered as the main post card
        // (isReply=false, isMainPost=true).
        await page.evaluate((post) => {
            const card = createPostCard(post, false, true);
            card.id = 'test-reply-main';
            document.body.appendChild(card);
        }, samplePost(500, { reply_to_id: 123 }));

        const indicator = page.locator('#test-reply-main .reply-indicator');
        await expect(indicator).toBeVisible();
        await expect(indicator).toHaveClass(/is-clickable/);

        await indicator.click();
        const navigated = await page.evaluate(() => window.__navigatedTo);
        // First entry is the parent. The main-post card has no handler
        // so it should not have queued anything itself.
        expect(navigated).toEqual([123]);
    });

    test('clicking the indicator on a feed card navigates to the parent, not the reply', async ({ page }) => {
        await bootstrap(page);

        // Feed card: isReply=false, isMainPost=false. The card itself
        // navigates to the reply (id 600). The indicator should
        // stopPropagation and instead route to the parent (id 99).
        await page.evaluate((post) => {
            const card = createPostCard(post, false, false);
            card.id = 'test-reply-feed';
            document.body.appendChild(card);
        }, samplePost(600, { reply_to_id: 99 }));

        const indicator = page.locator('#test-reply-feed .reply-indicator');
        await expect(indicator).toBeVisible();
        await indicator.click();
        const navigated = await page.evaluate(() => window.__navigatedTo);
        expect(navigated).toEqual([99]);
    });

    test('non-reply posts have no indicator', async ({ page }) => {
        await bootstrap(page);

        await page.evaluate((post) => {
            const card = createPostCard(post, false, true);
            card.id = 'test-non-reply';
            document.body.appendChild(card);
        }, samplePost(700));

        await expect(page.locator('#test-non-reply .reply-indicator')).toHaveCount(0);
    });
});
