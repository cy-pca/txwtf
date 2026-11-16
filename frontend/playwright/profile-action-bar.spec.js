/**
 * Regression test for the profile action bar (DM / Follow / Block / Edit).
 *
 * Bug (#regression): the action buttons used to live INSIDE
 * #profile-screen-content. loadProfileScreenContent() overwrites that
 * container via `content.innerHTML = renderProfileCardBody(...)`, which
 * destroyed the buttons. The very next lines did `dmBtn.classList.remove(...)`
 * on the now-null element, throwing:
 *
 *     TypeError: Cannot read properties of null (reading 'classList')
 *
 * That aborted loadProfileScreenContent() entirely, so EVERY profile failed
 * to load. This test loads another user's profile end-to-end and asserts the
 * screen renders without error and the action bar survives the re-render.
 */
const { test, expect } = require('./fixtures');

async function mockApiCalls(page) {
    await page.route('**/*', async (route) => {
        const req = route.request();
        if (req.resourceType() !== 'fetch' && req.resourceType() !== 'xhr') {
            await route.continue();
            return;
        }
        const url = req.url();
        let body = {};
        if (url.includes('/user/profile/')) {
            body = {
                id: 26,
                username: 'OtherUser',
                name: 'Other User',
                description: 'hello',
                enabled: true,
                created_time: new Date().toISOString(),
                post_count: 3,
                view_count: 7,
                groups: [],
                emblems: [],
            };
        } else if (url.includes('/social/follow/check/')) {
            body = { is_following: false };
        } else if (url.includes('/social/block/check/')) {
            body = { is_blocked: false };
        } else if (url.includes('/timeline/') || url.includes('/posts')) {
            body = { posts: [], has_more: false };
        } else if (url.includes('/info')) {
            body = { version: '1.0.0' };
        } else if (url.includes('/background')) {
            body = { mode: 'theme' };
        }
        await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify(body),
        });
    });
}

async function bootstrapLoggedIn(page) {
    await mockApiCalls(page);
    await page.goto('/app');
    await page.waitForURL(/\/app\/login/);
    await page.waitForFunction(() =>
        typeof showScreen === 'function' &&
        typeof showProfileScreen === 'function' &&
        typeof state !== 'undefined'
    );
    await page.evaluate(() => {
        // Viewer is user 1; the profile under test is user 26 (another user).
        state.user = { id: 1, username: 'viewer', name: 'Viewer', avatar_url: '' };
        state.userPermissions = [];
        state.permissionCodes = {};
        document.getElementById('navbar').classList.remove('is-hidden');
        document.getElementById('screen-login').classList.add('is-hidden');
    });
}

test.describe('Profile action bar regression', () => {
    test('action buttons live OUTSIDE #profile-screen-content', async ({ page }) => {
        await bootstrapLoggedIn(page);
        const inside = await page.evaluate(() => {
            const content = document.getElementById('profile-screen-content');
            const ids = [
                'profile-screen-action-bar',
                'profile-screen-dm-btn',
                'profile-screen-edit-btn',
                'profile-screen-follow-btn',
                'profile-screen-block-btn',
            ];
            return ids.filter((id) => {
                const el = document.getElementById(id);
                return el && content && content.contains(el);
            });
        });
        // None of the action elements may be descendants of the container whose
        // innerHTML is overwritten on every profile load.
        expect(inside).toEqual([]);
    });

    test('loading another user profile does not throw and shows the action bar', async ({ page }) => {
        const errors = [];
        page.on('pageerror', (e) => errors.push(e.message));

        await bootstrapLoggedIn(page);

        await page.evaluate(async () => {
            await showProfileScreen(26, false);
        });

        // The profile card rendered.
        await expect(page.locator('#profile-screen-content')).not.toHaveClass(/is-hidden/);

        // The action bar is visible (viewer != profile owner) and its buttons
        // still exist after the card re-render.
        await expect(page.locator('#profile-screen-action-bar')).not.toHaveClass(/is-hidden/);
        await expect(page.locator('#profile-screen-dm-btn')).toHaveCount(1);
        await expect(page.locator('#profile-screen-follow-btn')).toHaveCount(1);
        await expect(page.locator('#profile-screen-block-btn')).toHaveCount(1);

        // DM / follow / block are shown for another user's profile.
        await expect(page.locator('#profile-screen-dm-btn')).not.toHaveClass(/is-hidden/);

        // No "Cannot read properties of null" or any other uncaught error.
        const classListErrors = errors.filter((m) => /classList|null/.test(m));
        expect(classListErrors, classListErrors.join('\n')).toEqual([]);
    });
});
