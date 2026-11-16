/**
 * Regression tests for circular avatar clipping.
 *
 * Covers #support post 2010 (item 1): "The user avatars are not clipped by
 * the circle — user avatars without an isotropic aspect ratio are stretched
 * when they should fill/zoom to conform with a 1:1 ratio and stay properly
 * clipped by the circle".
 *
 * Bulma 1.0.0 sizes `.image img` as `width: 100%; height: auto`, so a
 * non-square upload inside a fixed-size figure (`figure.image.is-128x128 >
 * img.is-rounded`) kept its own aspect ratio: the <img> box became
 * 128 x (128 * h / w), the `is-rounded` 9999px radius turned that box into
 * an ellipse, and `object-fit: cover` had nothing to crop.
 *
 * txwtf/static/css/app.css now pins `figure.image > img.is-rounded` (and the
 * <video> variant) to the figure box (`width/height: 100%;
 * aspect-ratio: 1 / 1; object-fit: cover`), so the upload is cropped to a
 * square and the rounded radius clips it to a true circle.
 *
 * Test A uses the login screen logo (76x72 source, no auth needed): it shares
 * the rounded 128px figure markup, so its box must be pinned to 128x128 too,
 * but as a site logo it is shown whole (`#login-logo { object-fit: contain }`)
 * rather than centre-cropped like an avatar. Test B loads a profile whose
 * avatar_url points at a 4x2 PNG fixture served from page.route(), mirroring
 * profile-action-bar.spec.js, and is the real avatar regression test. Test C
 * is a guard for the post-card avatar, which is styled by its own
 * `.post-card .post-avatar` rule rather than by the figure rule.
 */
const { test, expect } = require('./fixtures');

// 4x2 RGB PNG (top row red, bottom row blue). Deliberately non-square so the
// browser reports naturalWidth (4) !== naturalHeight (2). Generated with
// Python's zlib/struct and verified with Pillow: size (4, 2), mode RGB.
const WIDE_AVATAR_PNG_BASE64 =
    'iVBORw0KGgoAAAANSUhEUgAAAAQAAAACCAIAAADwyuo0AAAAEUlEQVR42mP4z8AARwxI7P8AZ7IH+VvXfJEAAAAASUVORK5CYII=';
const WIDE_AVATAR_WIDTH = 4;
const WIDE_AVATAR_HEIGHT = 2;
const WIDE_AVATAR_PATH = '/playwright-fixtures/wide-avatar.png';

const PROFILE_USER_ID = 26;

async function mockApiCalls(page) {
    await page.route('**/*', async (route) => {
        const req = route.request();
        const url = req.url();

        // Serve the non-square avatar fixture for any resource type.
        if (url.includes(WIDE_AVATAR_PATH)) {
            await route.fulfill({
                status: 200,
                contentType: 'image/png',
                body: Buffer.from(WIDE_AVATAR_PNG_BASE64, 'base64'),
            });
            return;
        }

        // Never block documents/scripts/stylesheets/images: Bulma is loaded
        // from cdn.jsdelivr.net and the assertions below depend on it.
        if (req.resourceType() !== 'fetch' && req.resourceType() !== 'xhr') {
            await route.continue();
            return;
        }

        let body = {};
        if (url.includes('/user/profile/')) {
            body = {
                id: PROFILE_USER_ID,
                username: 'WideAvatar',
                name: 'Wide Avatar',
                description: 'hello',
                enabled: true,
                created_time: new Date().toISOString(),
                post_count: 0,
                view_count: 0,
                groups: [],
                emblems: [],
                avatar_url: WIDE_AVATAR_PATH,
            };
        } else if (url.includes('/social/follow/check/')) {
            body = { is_following: false };
        } else if (url.includes('/social/block/check/')) {
            body = { is_blocked: false };
        } else if (url.includes('/timeline/') || url.includes('/posts')) {
            body = { posts: [], has_more: false };
        } else if (url.includes('/background')) {
            body = { mode: 'theme' };
        }
        // Everything else, including /social/site-info, gets `{}`: with no
        // logo / logo_file_url the login logo keeps its default src.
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
        typeof createPostCard === 'function' &&
        typeof state !== 'undefined'
    );
    await page.evaluate(() => {
        // Viewer is user 1; the profile under test is another user.
        state.user = { id: 1, username: 'viewer', name: 'Viewer', avatar_url: '' };
        state.userPermissions = [];
        state.permissionCodes = {};
        state.blockedUserIds = new Set();
        state.postTruncationLength = 0;
        document.getElementById('navbar').classList.remove('is-hidden');
        document.getElementById('screen-login').classList.add('is-hidden');
    });
}

// Wait until the <img> matched by `selector` has finished decoding, so
// naturalWidth/naturalHeight and the laid-out box are final.
async function waitForImageLoad(page, selector) {
    await page.waitForFunction((sel) => {
        const img = document.querySelector(sel);
        return !!img && img.complete && img.naturalWidth > 0;
    }, selector);
}

// Layout facts about an avatar <img> and its parent figure.
async function measureAvatar(locator) {
    return locator.evaluate((img) => {
        const rect = img.getBoundingClientRect();
        const parentRect = img.parentElement.getBoundingClientRect();
        const cs = getComputedStyle(img);
        return {
            width: rect.width,
            height: rect.height,
            parentWidth: parentRect.width,
            parentHeight: parentRect.height,
            naturalWidth: img.naturalWidth,
            naturalHeight: img.naturalHeight,
            objectFit: cs.objectFit,
            borderTopLeftRadius: cs.borderTopLeftRadius,
        };
    });
}

// A radius of at least half the (square) box clips it to a full circle.
// Bulma's `is-rounded` uses `var(--bulma-radius-rounded)` (9999px); the
// post-card avatar uses `border-radius: 50%`.
function expectFullyRounded(radius, boxSize) {
    expect(radius).not.toEqual('0px');
    const value = parseFloat(radius);
    expect(Number.isFinite(value)).toBe(true);
    if (radius.trim().endsWith('%')) {
        expect(value).toBeGreaterThanOrEqual(50);
    } else {
        expect(value).toBeGreaterThanOrEqual(boxSize / 2);
    }
}

test.describe('Avatar circle clipping', () => {
    test('login logo (76x72 source) keeps a 128x128 box and is shown whole', async ({ page }) => {
        await mockApiCalls(page);
        await page.goto('/app');
        await page.waitForSelector('#login-logo');
        await waitForImageLoad(page, '#login-logo');

        const logo = page.locator('#login-logo');
        const m = await measureAvatar(logo);

        // The source really is non-square (static/img/atxcf_logo_small.jpg).
        expect(m.naturalWidth).not.toEqual(m.naturalHeight);

        // The <img> box is pinned to the 128x128 figure instead of
        // 128 x (128 * h / w).
        const box = await logo.boundingBox();
        expect(box).not.toBeNull();
        expect(Math.abs(box.width - 128)).toBeLessThanOrEqual(1);
        expect(Math.abs(box.height - 128)).toBeLessThanOrEqual(1);
        expect(Math.abs(m.width - m.parentWidth)).toBeLessThanOrEqual(1);
        expect(Math.abs(m.height - m.parentHeight)).toBeLessThanOrEqual(1);

        // A site logo is letterboxed, not cropped (see app.css #login-logo).
        await expect(logo).toHaveCSS('object-fit', 'contain');
        expectFullyRounded(m.borderTopLeftRadius, box.width);
    });

    test('profile screen crops a non-square avatar to a circle', async ({ page }) => {
        await bootstrapLoggedIn(page);

        await page.evaluate(async (userId) => {
            await showProfileScreen(userId, false);
        }, PROFILE_USER_ID);

        // The profile card rendered (mirrors profile-action-bar.spec.js).
        await expect(page.locator('#profile-screen-content')).not.toHaveClass(/is-hidden/);

        const avatarSelector = '#profile-screen-content .profile-card-avatar img';
        const avatar = page.locator(avatarSelector);
        await expect(avatar).toHaveCount(1);
        await expect(avatar).toHaveClass(/is-rounded/);
        await expect(avatar).toHaveAttribute('src', /\/playwright-fixtures\/wide-avatar\.png$/);
        await expect(avatar).toBeVisible();
        await waitForImageLoad(page, avatarSelector);

        const m = await measureAvatar(avatar);

        // The fixture served by page.route() really is non-square. (If the
        // request had failed, the inline onerror would have swapped in the
        // square Bulma placeholder and these would not match.)
        expect(m.naturalWidth).toEqual(WIDE_AVATAR_WIDTH);
        expect(m.naturalHeight).toEqual(WIDE_AVATAR_HEIGHT);
        expect(m.naturalWidth).not.toEqual(m.naturalHeight);

        // The <img> box is square, fills the figure.image.is-128x128 and is
        // not stretched to the 2:1 source ratio.
        const box = await avatar.boundingBox();
        expect(box).not.toBeNull();
        expect(Math.abs(box.width - box.height)).toBeLessThanOrEqual(1);
        expect(Math.abs(box.width - 128)).toBeLessThanOrEqual(1);
        expect(Math.abs(m.width - m.parentWidth)).toBeLessThanOrEqual(1);
        expect(Math.abs(m.height - m.parentHeight)).toBeLessThanOrEqual(1);

        await expect(avatar).toHaveCSS('object-fit', 'cover');
        expectFullyRounded(m.borderTopLeftRadius, box.width);
    });

    // Guard, not a regression test for the figure rule: post-card avatars are
    // not inside a `figure.image`; `.post-card .post-avatar` already pins them
    // to 48x48 with `object-fit: cover` and `border-radius: 50%`.
    test('post card avatar stays square for a non-square source', async ({ page }) => {
        await bootstrapLoggedIn(page);

        await page.evaluate((avatarUrl) => {
            const card = createPostCard({
                id: 2013,
                user_id: 99,
                content: 'hello',
                content_html: '<p>hello</p>',
                visibility: 'public',
                reply_to_id: null,
                repost_id: null,
                reposted_post: null,
                reaction_count: 0,
                reply_count: 0,
                repost_count: 0,
                view_count: 0,
                created_at: new Date().toISOString(),
                author: { id: 99, username: 'someone', name: 'Some One', avatar_url: avatarUrl },
                user_has_reacted: false,
                user_has_reposted: false,
            }, false, false);
            card.id = 'test-avatar-card';
            document.body.appendChild(card);
        }, WIDE_AVATAR_PATH);

        const avatarSelector = '#test-avatar-card img.post-avatar';
        const avatar = page.locator(avatarSelector);
        await expect(avatar).toHaveCount(1);
        await expect(avatar).toBeVisible();
        await waitForImageLoad(page, avatarSelector);

        const m = await measureAvatar(avatar);
        expect(m.naturalWidth).toEqual(WIDE_AVATAR_WIDTH);
        expect(m.naturalHeight).toEqual(WIDE_AVATAR_HEIGHT);

        const box = await avatar.boundingBox();
        expect(box).not.toBeNull();
        expect(box.width).toBeGreaterThan(0);
        expect(Math.abs(box.width - box.height)).toBeLessThanOrEqual(1);

        await expect(avatar).toHaveCSS('object-fit', 'cover');
        expectFullyRounded(m.borderTopLeftRadius, box.width);
    });
});
