/**
 * Email second factor at login (#16).
 *
 * POST /user/login may answer `{ two_factor_required: true, method: "email",
 * challenge, expires_in }` instead of a token. The SPA must then reveal the
 * sign-in code input (#login-2fa-section), POST the challenge + code to
 * /user/login/2fa, and continue exactly like a normal login once that
 * succeeds. The API is stubbed with page.route (mirroring
 * avatar-circle-clipping.spec.js): documents/scripts/styles are never
 * blocked, only fetch/xhr calls are answered here.
 */
const { test, expect } = require('./fixtures');

const CHALLENGE = 'Q9mUj4Z1x0bR7nVt2LcYw8sDp3HkGfA5';
const GOOD_CODE = '123456';

const USER = {
    id: 7,
    username: 'twofa',
    name: 'Two Factor',
    email: 'twofa@example.com',
    email_verified: true,
    login_2fa_email_enabled: true,
    notification_email_enabled: true,
    enabled: true,
    avatar_url: '',
    groups: [],
    emblems: [],
};

function loginPayload() {
    return {
        user: USER,
        token: 'stub-token-after-2fa',
        expires: new Date(Date.now() + 3600 * 1000).toISOString(),
        session_uuid: 'stub-session-uuid',
        force_password_change: false,
    };
}

async function mockApi(page, seen) {
    await page.route('**/*', async (route) => {
        const req = route.request();
        const url = req.url();

        if (req.resourceType() !== 'fetch' && req.resourceType() !== 'xhr') {
            await route.continue();
            return;
        }

        const path = new URL(url).pathname;
        const method = req.method();

        // Order matters: /user/login and /user/login/2fa share the /user/ prefix.
        if (method === 'POST' && path === '/user/login/2fa') {
            const body = req.postDataJSON() || {};
            seen.twoFactorRequests.push(body);
            if (body.challenge === CHALLENGE && body.code === GOOD_CODE) {
                await route.fulfill({
                    status: 200,
                    contentType: 'application/json',
                    body: JSON.stringify(loginPayload()),
                });
            } else {
                await route.fulfill({
                    status: 400,
                    contentType: 'application/json',
                    body: JSON.stringify({
                        detail: 'Invalid or expired sign-in code (InvalidInput)',
                    }),
                });
            }
            return;
        }

        if (method === 'POST' && path === '/user/login') {
            seen.loginRequests.push(req.postDataJSON() || {});
            await route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: JSON.stringify({
                    two_factor_required: true,
                    method: 'email',
                    challenge: CHALLENGE,
                    expires_in: 300,
                }),
            });
            return;
        }

        let body = {};
        if (method === 'GET' && path === '/user/') {
            body = USER;
        } else if (path.includes('/social/blocks')) {
            body = { blocked_users: [] };
        } else if (path.includes('/timeline/') || path.includes('/posts')) {
            body = { posts: [], has_more: false };
        } else if (path.includes('/background')) {
            body = { mode: 'theme' };
        } else if (path.includes('/currenc')) {
            body = [];
        }
        await route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify(body),
        });
    });
}

test.describe('Email second factor at login', () => {
    test('challenge reveals the code input, the right code signs the user in', async ({ page }) => {
        const seen = { loginRequests: [], twoFactorRequests: [] };
        await mockApi(page, seen);

        await page.goto('/app');
        await page.waitForFunction(() => typeof login === 'function' && typeof verifyLoginTwoFactor === 'function');

        const section = page.locator('#login-2fa-section');
        await expect(section).toHaveClass(/is-hidden/);

        await page.locator('#login-username').fill(USER.username);
        await page.locator('#login-password').fill('correct horse battery staple');
        await page.locator('#login-btn').click();

        // Password accepted -> the code step appears, and nothing is logged in yet.
        await expect(section).not.toHaveClass(/is-hidden/);
        await expect(page.locator('#login-2fa-code')).toBeVisible();
        expect(seen.loginRequests).toHaveLength(1);
        expect(seen.loginRequests[0].username).toBe(USER.username);
        await expect(page.locator('#navbar')).toHaveClass(/is-hidden/);
        expect(await page.evaluate(() => localStorage.getItem('txwtf_token'))).toBeNull();

        // A wrong code is refused and the user stays on the code step.
        await page.locator('#login-2fa-code').fill('999999');
        await page.locator('#login-2fa-verify-btn').click();
        await expect.poll(() => seen.twoFactorRequests.length).toBe(1);
        expect(seen.twoFactorRequests[0]).toEqual({ challenge: CHALLENGE, code: '999999' });
        await expect(section).not.toHaveClass(/is-hidden/);
        await expect(page.locator('#navbar')).toHaveClass(/is-hidden/);

        // The emailed code finishes the login like a normal one.
        await page.locator('#login-2fa-code').fill(GOOD_CODE);
        await page.locator('#login-2fa-code').press('Enter');
        await expect.poll(() => seen.twoFactorRequests.length).toBe(2);
        expect(seen.twoFactorRequests[1]).toEqual({ challenge: CHALLENGE, code: GOOD_CODE });

        // completeLogin() makes four sequential requests (/user/, /bank/account,
        // /bank/currencies, /social/blocks) before showLoggedInState() unhides
        // the navbar. On a loaded CI host each round trip took ~1.5-2s (trace
        // from run 34162088189), so the default 5s expect budget expired before
        // the navbar appeared. Give this transition a generous window; the
        // per-test timeout still bounds it.
        const afterLogin = { timeout: 60_000 };
        await expect(page.locator('#navbar')).not.toHaveClass(/is-hidden/, afterLogin);
        await expect(page.locator('#navbar-username')).toHaveText(USER.username, afterLogin);
        await expect.poll(() => page.evaluate(() => localStorage.getItem('txwtf_token')), afterLogin).toBe('stub-token-after-2fa');
        await expect(section).toHaveClass(/is-hidden/, afterLogin);
        await expect(page.locator('#login-2fa-code')).toHaveValue('', afterLogin);
    });

    test('cancel hides the code step without contacting the API', async ({ page }) => {
        const seen = { loginRequests: [], twoFactorRequests: [] };
        await mockApi(page, seen);

        await page.goto('/app');
        await page.waitForFunction(() => typeof login === 'function');

        await page.locator('#login-username').fill(USER.username);
        await page.locator('#login-password').fill('correct horse battery staple');
        await page.locator('#login-btn').click();
        await expect(page.locator('#login-2fa-section')).not.toHaveClass(/is-hidden/);

        await page.locator('#login-2fa-cancel').click();
        await expect(page.locator('#login-2fa-section')).toHaveClass(/is-hidden/);
        expect(seen.twoFactorRequests).toHaveLength(0);
        await expect(page.locator('#navbar')).toHaveClass(/is-hidden/);
    });
});
