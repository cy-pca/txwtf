/**
 * Tests for the friends feed and the feed action bar redesign.
 *
 * The news feed selector is now a centered row of icon buttons:
 *   [create post] [public] [following] [friends]
 * replacing the old wide "Create Post" button + boxed tabs.
 *
 * The friends feed shows public + private posts from mutual follows. When the
 * user has no friends, the empty state reads:
 *   "Error: what, you dont have any friends??"
 */
const { test, expect } = require('./fixtures');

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

        // Install a default stub BEFORE showScreen('feed') runs. That call
        // fires loadFeed(), and state.user is faked with no token, so a real
        // request 401s and the app runs its logout cascade -- which puts the
        // login screen back up and leaves every later locator waiting until
        // the test times out.
        //
        // Tests that care about specific responses still call stubFeed()
        // afterwards and overwrite this. The ones that only assert on the
        // static action-bar markup previously stubbed nothing, which is
        // exactly why they were the two failures in this file.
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

test.describe('Feed action bar redesign', () => {
    test('renders create-post + public/following/friends icon buttons', async ({ page }) => {
        await prepareFeedScreen(page);
        await page.waitForSelector('#feed-create-post-btn');

        const create = page.locator('#feed-create-post-btn');
        await expect(create).toHaveClass(/\bbutton\b/);
        await expect(create).toHaveAttribute('aria-label', /create post/i);
        // Icon-only (no visible text label)
        expect((await create.evaluate((el) => el.textContent.trim()))).toBe('');

        for (const id of ['tab-public', 'tab-home', 'tab-friends']) {
            const btn = page.locator(`#${id}`);
            await expect(btn).toHaveClass(/\bbutton\b/);
            await expect(page.locator(`#${id} span.icon`)).toHaveCount(1);
            expect((await btn.evaluate((el) => el.textContent.trim()))).toBe('');
        }

        await expect(page.locator('#tab-friends')).toHaveAttribute(
            'aria-label',
            /friends/i
        );

        // The old wide tabs container should be gone.
        await expect(page.locator('#screen-feed .tabs.is-boxed')).toHaveCount(0);
    });

    test('create post button is the leading element of the action bar', async ({ page }) => {
        await prepareFeedScreen(page);
        await page.waitForSelector('#feed-create-post-btn');
        const firstId = await page.evaluate(() => {
            const bar = document.querySelector('.feed-action-bar .buttons');
            return bar && bar.firstElementChild ? bar.firstElementChild.id : null;
        });
        expect(firstId).toBe('feed-create-post-btn');
    });
});

test.describe('Friends feed', () => {
    test('shows the no-friends empty message', async ({ page }) => {
        await prepareFeedScreen(page);
        await stubFeed(page, { '/social/timeline/friends': { posts: [], has_more: false, next_before_id: null } });

        await page.evaluate(() => switchFeedTab('friends', false));

        const empty = page.locator('#feed-empty');
        await expect(empty).not.toHaveClass(/is-hidden/);
        await expect(page.locator('#feed-empty-message')).toHaveText(
            'Error: what, you dont have any friends??'
        );

        // Friends tab is marked active.
        await expect(page.locator('#tab-friends')).toHaveClass(/\bis-active\b/);
        await expect(page.locator('#tab-public')).not.toHaveClass(/\bis-active\b/);

        // Verify it hit the friends endpoint.
        const hit = await page.evaluate(() =>
            window.__feedRequests.some((p) => p.indexOf('/social/timeline/friends') !== -1)
        );
        expect(hit).toBe(true);
    });

    test('public tab does not show the friends message', async ({ page }) => {
        await prepareFeedScreen(page);
        await stubFeed(page, { '/social/timeline/public': { posts: [], has_more: false, next_before_id: null } });

        await page.evaluate(() => switchFeedTab('public', false));

        await expect(page.locator('#feed-empty-message')).toHaveText(
            'No posts yet. Be the first to post!'
        );
        await expect(page.locator('#tab-public')).toHaveClass(/\bis-active\b/);
    });
});
