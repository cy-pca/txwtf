/**
 * Tests for the Following feed tab (GitHub issue #10).
 *
 * The Following tab (#tab-home) is following-only: GET /social/timeline/home
 * returns posts from accounts the viewer follows plus the viewer's own posts,
 * and nothing else. When the response is empty the SPA shows:
 *   "You're not following anyone yet. Posts from accounts you follow will
 *    show up here."
 *
 * The API is stubbed by replacing api.request (mirrors friends-feed.spec.js).
 */
const { test, expect } = require('./fixtures');

const FOLLOWING_EMPTY_MESSAGE =
    "You're not following anyone yet. Posts from accounts you follow will show up here.";

async function prepareFeedScreen(page) {
    await page.goto('/app');
    await page.waitForSelector('#login-logo');
    await page.waitForFunction(
        () =>
            typeof switchFeedTab === 'function' &&
            typeof loadFeed === 'function' &&
            typeof showScreen === 'function'
    );
    await page.evaluate(() => {
        state.user = state.user || {
            id: 501,
            username: 'playwright',
            avatar_url: '/static/img/atxcf_logo_small.jpg',
        };

        // Install a default stub BEFORE showScreen('feed') runs so the fake
        // (token-less) user never triggers a real request and a 401 logout.
        window.__feedRequests = window.__feedRequests || [];
        api.request = async (method, path) => {
            window.__feedRequests.push(path);
            return { posts: [], has_more: false, next_before_id: null };
        };

        document.getElementById('screen-login').classList.add('is-hidden');
        document.getElementById('screen-feed').classList.remove('is-hidden');
        showScreen('feed', false);
    });
}

// Replace api.request with a deterministic stub so we control feed responses.
async function stubFeed(page, responsesByPath) {
    await page.evaluate((responses) => {
        window.__feedRequests = [];
        api.request = async (method, path) => {
            window.__feedRequests.push(path);
            for (const key of Object.keys(responses)) {
                if (path.indexOf(key) !== -1) {
                    return responses[key];
                }
            }
            return { posts: [], has_more: false, next_before_id: null };
        };
    }, responsesByPath);
}

function fakePost(id, userId, content) {
    return {
        id,
        user_id: userId,
        content,
        content_html: `<p>${content}</p>`,
        visibility: 'public',
        reply_to_id: null,
        repost_id: null,
        reposted_post: null,
        view_count: 0,
        created_at: new Date().toISOString(),
        author: {
            id: userId,
            username: `user${userId}`,
            name: `User ${userId}`,
            avatar_url: '/static/img/atxcf_logo_small.jpg',
        },
        reaction_count: 0,
        reply_count: 0,
        repost_count: 0,
        like_count: 0,
        dislike_count: 0,
        attachments: [],
        link_previews: [],
    };
}

test.describe('Following feed', () => {
    test('shows the not-following-anyone empty message', async ({ page }) => {
        await prepareFeedScreen(page);
        await stubFeed(page, {
            '/social/timeline/home': { posts: [], has_more: false, next_before_id: null },
        });

        await page.evaluate(() => switchFeedTab('home', false));

        const empty = page.locator('#feed-empty');
        await expect(empty).not.toHaveClass(/is-hidden/);
        await expect(page.locator('#feed-empty-message')).toHaveText(
            FOLLOWING_EMPTY_MESSAGE
        );

        // Following tab is marked active.
        await expect(page.locator('#tab-home')).toHaveClass(/\bis-active\b/);
        await expect(page.locator('#tab-public')).not.toHaveClass(/\bis-active\b/);

        // Verify it hit the home endpoint (and not the public one).
        const hits = await page.evaluate(() => window.__feedRequests.slice());
        expect(hits.some((p) => p.indexOf('/social/timeline/home') !== -1)).toBe(true);
        expect(hits.some((p) => p.indexOf('/social/timeline/public') !== -1)).toBe(false);
    });

    test('renders followed posts and hides the empty state', async ({ page }) => {
        await prepareFeedScreen(page);
        await stubFeed(page, {
            '/social/timeline/home': {
                posts: [fakePost(9001, 77, 'Hello from a followed account')],
                has_more: false,
                next_before_id: null,
            },
        });

        await page.evaluate(() => switchFeedTab('home', false));

        await expect(page.locator('#feed-empty')).toHaveClass(/is-hidden/);
        await expect(page.locator('#feed-posts')).toContainText(
            'Hello from a followed account'
        );
    });

    test('does not queue live posts from strangers on the Following tab', async ({ page }) => {
        await prepareFeedScreen(page);
        await stubFeed(page, {
            '/social/timeline/home': {
                posts: [fakePost(9001, 77, 'Hello from a followed account')],
                has_more: false,
                next_before_id: null,
            },
        });
        await page.evaluate(() => switchFeedTab('home', false));
        await expect(page.locator('#feed-posts')).toContainText(
            'Hello from a followed account'
        );

        // A WebSocket post.created event from an account the viewer may not
        // follow must not be queued into the Following tab (issue #10).
        const queued = await page.evaluate((post) => {
            handleNewPostEvent({ data: { post } });
            return feedState.newPostsQueue.length;
        }, fakePost(9002, 999, 'Hello from a stranger'));
        expect(queued).toBe(0);
        await expect(page.locator('#feed-posts')).not.toContainText(
            'Hello from a stranger'
        );

        // The Public tab still queues live public posts.
        await page.evaluate(() => switchFeedTab('public', false));
        const queuedPublic = await page.evaluate((post) => {
            handleNewPostEvent({ data: { post } });
            return feedState.newPostsQueue.length;
        }, fakePost(9003, 999, 'Public firehose post'));
        expect(queuedPublic).toBe(1);
    });

    test('public and friends tabs keep their own empty messages', async ({ page }) => {
        await prepareFeedScreen(page);
        await stubFeed(page, {});

        await page.evaluate(() => switchFeedTab('public', false));
        await expect(page.locator('#feed-empty-message')).toHaveText(
            'No posts yet. Be the first to post!'
        );

        await page.evaluate(() => switchFeedTab('friends', false));
        await expect(page.locator('#feed-empty-message')).toHaveText(
            'Error: what, you dont have any friends??'
        );

        await page.evaluate(() => switchFeedTab('home', false));
        await expect(page.locator('#feed-empty-message')).toHaveText(
            FOLLOWING_EMPTY_MESSAGE
        );
    });
});
