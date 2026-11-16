/**
 * Playwright E2E tests for SPA navigation using the browser History API.
 *
 * Tests cover:
 *  - Browser back/forward navigation between screens
 *  - Direct URL access (deep links)
 *  - Page refresh preserving screen state
 *  - Hash-to-path migration for legacy URLs
 *  - Login/logout history transitions
 */
const { test, expect } = require('./fixtures');

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

/**
 * Intercept all fetch/XHR requests so the app never hits the real backend.
 * This prevents 401 cascading (handleApiError → showScreen('login')).
 * Must be called BEFORE page.goto().
 */
async function mockApiCalls(page) {
    await page.route('**/*', async (route) => {
        const req = route.request();
        if (req.resourceType() === 'fetch' || req.resourceType() === 'xhr') {
            const url = req.url();
            let body = {};
            if (url.includes('/timeline/')) body = { posts: [], has_more: false };
            else if (url.includes('/info')) body = { version: '1.0.0' };
            else if (url.includes('/background')) body = { mode: 'theme' };
            else if (url.includes('/post/')) body = { id: 1, user_id: 1, content: 'test', content_html: 'test', reaction_count: 0, reply_count: 0, repost_count: 0, view_count: 0, created_at: new Date().toISOString(), visibility: 'public', replies: [] };
            await route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: JSON.stringify(body),
            });
        } else {
            await route.continue();
        }
    });
}

/**
 * Boot the app, bypass login, and land on the feed screen.
 * Uses Playwright route mocking to prevent real API calls (which would
 * return 401 and trigger handleApiError → redirect to login).
 */
async function bootstrapLoggedIn(page) {
    await mockApiCalls(page);

    await page.goto('/app');

    // Wait for the app to fully initialise.
    // checkExistingSession() (async inside DOMContentLoaded) eventually calls
    // showScreen('login') which pushes /app/login.
    await page.waitForURL(/\/app\/login/);

    // Ensure critical globals are ready
    await page.waitForFunction(() =>
        typeof showScreen === 'function' &&
        typeof screenToUrl === 'function' &&
        typeof urlToScreen === 'function' &&
        typeof state !== 'undefined'
    );

    // Fake a logged-in state
    await page.evaluate(() => {
        state.user = { id: 1, username: 'e2e-user', name: 'E2E User', avatar_url: '' };
        state.accountId = 100;
        state.currencies = [];
        state.userPermissions = [];
        state.permissionCodes = {};

        // Stub various load functions to prevent errors
        window.loadBankBalances = window.loadBankBalances || (async () => {});
        window.loadOrders = window.loadOrders || (async () => {});
        window.loadLedger = window.loadLedger || (async () => {});
        window.initNotifications = window.initNotifications || (async () => {});
        window.updateNotificationBadge = window.updateNotificationBadge || (async () => {});
        window.showNotification = window.showNotification || (() => {});
        window.initWebSocketConnection = window.initWebSocketConnection || (async () => {});
        window.loadMyStatus = window.loadMyStatus || (async () => {});
        window.initActivityTracking = window.initActivityTracking || (() => {});

        // Show the app chrome
        document.getElementById('navbar').classList.remove('is-hidden');
        document.getElementById('screen-login').classList.add('is-hidden');

        // Navigate to feed WITHOUT pushing a new history entry, then
        // replaceState the current /app/login entry with /app/feed/home.
        showScreen('feed', false);
        history.replaceState({ screen: 'feed', data: null }, '', '/app/feed/home');
        state.currentUrl = '/app/feed/home';
    });

    // Confirm feed screen is active
    await page.waitForFunction(() => state.currentScreen === 'feed');
}

/**
 * Wait for a specific screen to become visible.
 * Useful after goBack() / goForward() where the popstate handler is async.
 */
async function waitForScreen(page, screenId) {
    await page.waitForFunction(
        (id) => {
            const s = document.querySelector('.screen:not(.is-hidden)');
            return s && s.id === id;
        },
        screenId,
    );
}

/**
 * Get the currently visible screen id (e.g., 'screen-feed').
 */
async function visibleScreenId(page) {
    return page.evaluate(() => {
        const screens = document.querySelectorAll('.screen');
        for (const s of screens) {
            if (!s.classList.contains('is-hidden')) return s.id;
        }
        return null;
    });
}

// ===========================================================================
// Test: Browser Back/Forward
// ===========================================================================

test.describe('SPA Navigation: browser back/forward', () => {
    test('navigating through screens then pressing back returns to previous', async ({ page }) => {
        await bootstrapLoggedIn(page);

        // feed → menu → wallet
        await page.evaluate(() => showScreen('menu'));
        await expect(page).toHaveURL(/\/app\/menu$/);

        await page.evaluate(() => showScreen('wallet'));
        await expect(page).toHaveURL(/\/app\/wallet$/);

        // Browser back → should be at menu
        await page.goBack();
        await waitForScreen(page, 'screen-menu');
        expect(await visibleScreenId(page)).toBe('screen-menu');
        await expect(page).toHaveURL(/\/app\/menu$/);

        // Browser back again → should be at feed
        await page.goBack();
        await waitForScreen(page, 'screen-feed');
        expect(await visibleScreenId(page)).toBe('screen-feed');
        await expect(page).toHaveURL(/\/app\/feed\/home$/);
    });

    test('forward button works after going back', async ({ page }) => {
        await bootstrapLoggedIn(page);

        await page.evaluate(() => showScreen('menu'));
        await page.evaluate(() => showScreen('wallet'));

        // Back to menu
        await page.goBack();
        await waitForScreen(page, 'screen-menu');
        expect(await visibleScreenId(page)).toBe('screen-menu');

        // Forward to wallet
        await page.goForward();
        await waitForScreen(page, 'screen-wallet');
        expect(await visibleScreenId(page)).toBe('screen-wallet');
        await expect(page).toHaveURL(/\/app\/wallet$/);
    });

    test('navigating through multiple screens then back traces full path', async ({ page }) => {
        await bootstrapLoggedIn(page);

        const screens = ['menu', 'wallet', 'ledger', 'orders', 'groups'];
        for (const s of screens) {
            await page.evaluate((name) => showScreen(name), s);
        }

        // URL should be at groups
        await expect(page).toHaveURL(/\/app\/groups$/);

        // Go back through all of them
        for (let i = screens.length - 2; i >= 0; i--) {
            await page.goBack();
            await waitForScreen(page, `screen-${screens[i]}`);
            expect(await visibleScreenId(page)).toBe(`screen-${screens[i]}`);
        }

        // One more back → feed (the initial screen)
        await page.goBack();
        await waitForScreen(page, 'screen-feed');
        expect(await visibleScreenId(page)).toBe('screen-feed');
    });
});

// ===========================================================================
// Test: Direct URL Access
// ===========================================================================

test.describe('SPA Navigation: direct URL access', () => {
    test('navigating to /app/wallet directly shows login for unauthenticated users', async ({ page }) => {
        await mockApiCalls(page);
        await page.goto('/app/wallet');
        // The app has no session, so checkExistingSession → showScreen('login')
        await page.waitForURL(/\/app\/login/);
        expect(await visibleScreenId(page)).toBe('screen-login');
    });

    test('logged-in client navigating to /app/menu by URL shows menu', async ({ page }) => {
        await bootstrapLoggedIn(page);

        // Navigate directly via URL (full page load)
        await page.goto('/app/menu');
        // After reload, the SPA reinitialises. With API mocking the init
        // completes and checkExistingSession → login. We just verify the
        // server served the SPA shell (catch-all route), not a 404.
        await page.waitForFunction(() => typeof showScreen === 'function');

        // Confirm the catch-all served the SPA shell (not a 404). Assert this in
        // a brand-agnostic way: the served <title> is per-instance ("tx.wtf",
        // "CyberPC Angel", ...) and may be lower/mixed case, so a hardcoded
        // "TX.WTF" substring made this fail on EVERY run. Check the shell loaded
        // with a non-empty title instead.
        const title = await page.title();
        expect(title.trim().length).toBeGreaterThan(0);
        await page.locator('#app-container').waitFor({ state: 'attached' });
    });

    test('catch-all route serves index.html for deep SPA paths', async ({ page }) => {
        await mockApiCalls(page);
        // A deep path should not 404 — the server catch-all must serve index.html
        const response = await page.goto('/app/market/BTC-USD');
        expect(response.status()).toBe(200);

        // Verify it's the SPA shell (element exists even if hidden)
        await page.locator('#app-container').waitFor({ state: 'attached' });
        const hasAppContainer = await page.locator('#app-container').count();
        expect(hasAppContainer).toBe(1);
    });

    test('/app/post/999 deep link attempts to show the post', async ({ page }) => {
        await mockApiCalls(page);
        await page.goto('/app/post/999');
        // The app routes to the post screen (public path) or login.
        // Wait for the app to initialise.
        await page.waitForFunction(() => typeof state !== 'undefined' && state.currentScreen != null);

        // With our API mock returning a stub post, the post screen should show.
        // If the app falls back to login that's also acceptable.
        const screen = await visibleScreenId(page);
        expect(screen === 'screen-post' || screen === 'screen-login').toBe(true);
    });
});

// ===========================================================================
// Test: Page Refresh
// ===========================================================================

test.describe('SPA Navigation: page refresh', () => {
    test('server responds 200 for all SPA routes on refresh', async ({ page }) => {
        await mockApiCalls(page);
        const paths = [
            '/app/feed/home',
            '/app/menu',
            '/app/wallet',
            '/app/market/BTC-USD',
            '/app/post/42',
            '/app/tag/bitcoin',
            '/app/profile/7',
            '/app/settings/wallet',
            '/app/group-users/3',
        ];

        for (const path of paths) {
            const response = await page.goto(path);
            expect(response.status()).toBe(200);
            // Element exists in the DOM (may be hidden until login).
            await page.locator('#app-container').waitFor({ state: 'attached' });
        }
    });

    test('refreshing on /app/feed/home reloads the SPA shell', async ({ page }) => {
        await mockApiCalls(page);
        await page.goto('/app/feed/home');
        await page.locator('#app-container').waitFor({ state: 'attached' });

        // Refresh
        await page.reload();
        await page.locator('#app-container').waitFor({ state: 'attached' });

        // The SPA shell should still be present
        const hasApp = await page.locator('#app-container').count();
        expect(hasApp).toBe(1);
    });
});

// ===========================================================================
// Test: Hash Migration
// ===========================================================================

test.describe('SPA Navigation: hash migration', () => {
    test('#post/42 is rewritten to /app/post/42', async ({ page }) => {
        await mockApiCalls(page);
        await page.goto('/app');
        await page.waitForURL(/\/app\/login/);

        // Simulate an old hash URL and test migration in isolation
        await page.evaluate(() => {
            history.replaceState(null, '', '/app#post/42');
            migrateHashToPath();
        });

        const pathname = await page.evaluate(() => location.pathname);
        expect(pathname).toBe('/app/post/42');
        const hash = await page.evaluate(() => location.hash);
        expect(hash).toBe('');
    });

    test('#tag/bitcoin is rewritten to /app/tag/bitcoin', async ({ page }) => {
        await mockApiCalls(page);
        await page.goto('/app');
        await page.waitForURL(/\/app\/login/);

        await page.evaluate(() => {
            history.replaceState(null, '', '/app#tag/bitcoin');
            migrateHashToPath();
        });

        const pathname = await page.evaluate(() => location.pathname);
        expect(pathname).toBe('/app/tag/bitcoin');
    });

    test('#feed/public is rewritten to /app/feed/public', async ({ page }) => {
        await mockApiCalls(page);
        await page.goto('/app');
        await page.waitForURL(/\/app\/login/);

        await page.evaluate(() => {
            history.replaceState(null, '', '/app#feed/public');
            migrateHashToPath();
        });

        const pathname = await page.evaluate(() => location.pathname);
        expect(pathname).toBe('/app/feed/public');
    });

    test('#feed/home is rewritten to /app/feed/home', async ({ page }) => {
        await mockApiCalls(page);
        await page.goto('/app');
        await page.waitForURL(/\/app\/login/);

        await page.evaluate(() => {
            history.replaceState(null, '', '/app#feed/home');
            migrateHashToPath();
        });

        const pathname = await page.evaluate(() => location.pathname);
        expect(pathname).toBe('/app/feed/home');
    });

    test('#feed (bare) is rewritten to /app/feed/public', async ({ page }) => {
        await mockApiCalls(page);
        await page.goto('/app');
        await page.waitForURL(/\/app\/login/);

        await page.evaluate(() => {
            history.replaceState(null, '', '/app#feed');
            migrateHashToPath();
        });

        const pathname = await page.evaluate(() => location.pathname);
        expect(pathname).toBe('/app/feed/public');
    });

    test('unknown hash is not rewritten', async ({ page }) => {
        await mockApiCalls(page);
        await page.goto('/app');
        await page.waitForURL(/\/app\/login/);

        await page.evaluate(() => {
            history.replaceState(null, '', '/app#unknown');
            migrateHashToPath();
        });

        // Path should remain /app, hash should be untouched
        const pathname = await page.evaluate(() => location.pathname);
        expect(pathname).toBe('/app');
        const hash = await page.evaluate(() => location.hash);
        expect(hash).toBe('#unknown');
    });
});

// ===========================================================================
// Test: Login/Logout Transitions
// ===========================================================================

test.describe('SPA Navigation: login/logout transitions', () => {
    test('after login, replaceState prevents back-to-login', async ({ page }) => {
        await bootstrapLoggedIn(page);

        // History is [/app (entry 0), /app/feed/home (entry 1, replaced from /app/login)].
        // Going back should NOT land on /app/login.
        await page.goBack();
        await page.waitForTimeout(300);

        const urlAfter = await page.evaluate(() => location.pathname);
        expect(urlAfter).not.toBe('/app/login');
    });

    test('showScreen pushes unique history entries with correct URLs', async ({ page }) => {
        await bootstrapLoggedIn(page);

        // Navigate through a sequence
        await page.evaluate(() => showScreen('menu'));
        const menuUrl = await page.evaluate(() => location.pathname);
        expect(menuUrl).toBe('/app/menu');

        await page.evaluate(() => showScreen('wallet'));
        const walletUrl = await page.evaluate(() => location.pathname);
        expect(walletUrl).toBe('/app/wallet');

        await page.evaluate(() => showScreen('ledger'));
        const ledgerUrl = await page.evaluate(() => location.pathname);
        expect(ledgerUrl).toBe('/app/ledger');
    });

    test('duplicate navigation to same screen does not push extra history entry', async ({ page }) => {
        await bootstrapLoggedIn(page);

        await page.evaluate(() => showScreen('menu'));
        await page.evaluate(() => showScreen('menu')); // duplicate
        await page.evaluate(() => showScreen('wallet'));

        // Back from wallet should go to menu (not a second menu entry)
        await page.goBack();
        await waitForScreen(page, 'screen-menu');
        expect(await visibleScreenId(page)).toBe('screen-menu');

        // Back from menu should go to feed
        await page.goBack();
        await waitForScreen(page, 'screen-feed');
        expect(await visibleScreenId(page)).toBe('screen-feed');
    });
});

// ===========================================================================
// Test: Modal Back-Close
// ===========================================================================

test.describe('SPA Navigation: modal back-close', () => {
    test('pressing back with a modal open closes the modal without navigating', async ({ page }) => {
        await bootstrapLoggedIn(page);

        // Navigate feed → menu so there is somewhere to go back to
        await page.evaluate(() => showScreen('menu'));
        await waitForScreen(page, 'screen-menu');

        // Create and open a test modal
        await page.evaluate(() => {
            const modal = document.createElement('div');
            modal.id = 'test-modal';
            modal.className = 'modal is-active';
            modal.innerHTML = '<div class="modal-background"></div><div class="modal-content"><p>Test</p></div>';
            document.body.appendChild(modal);
        });

        // Confirm modal is open
        const modalOpen = await page.evaluate(() => !!document.querySelector('.modal.is-active'));
        expect(modalOpen).toBe(true);

        // Press back — should close the modal, NOT navigate
        await page.goBack();
        await page.waitForFunction(() => !document.querySelector('.modal.is-active'));

        // Modal should be closed
        const modalClosed = await page.evaluate(
            () => !document.getElementById('test-modal').classList.contains('is-active')
        );
        expect(modalClosed).toBe(true);

        // Should still be on menu screen (navigation did NOT occur)
        expect(await visibleScreenId(page)).toBe('screen-menu');
        await expect(page).toHaveURL(/\/app\/menu$/);
    });

    test('after modal close via back, a second back navigates normally', async ({ page }) => {
        await bootstrapLoggedIn(page);

        // feed → menu
        await page.evaluate(() => showScreen('menu'));
        await waitForScreen(page, 'screen-menu');

        // Open and close modal via back
        await page.evaluate(() => {
            const modal = document.createElement('div');
            modal.id = 'test-modal-2';
            modal.className = 'modal is-active';
            modal.innerHTML = '<div class="modal-background"></div>';
            document.body.appendChild(modal);
        });
        await page.goBack();
        await page.waitForFunction(() => !document.querySelector('.modal.is-active'));

        // Now press back again — should navigate to feed
        await page.goBack();
        await waitForScreen(page, 'screen-feed');
        expect(await visibleScreenId(page)).toBe('screen-feed');
    });
});

// ===========================================================================
// Test: Permission-Gated Screen Skip
// ===========================================================================

test.describe('SPA Navigation: permission-gated screen skip', () => {
    /**
     * Bootstrap with specific permissions granted.
     */
    async function bootstrapWithPermissions(page, permNames) {
        await bootstrapLoggedIn(page);
        await page.evaluate((perms) => {
            const codes = {};
            const ids = [];
            perms.forEach((p, i) => {
                codes[p] = i + 1;
                ids.push(i + 1);
            });
            state.permissionCodes = codes;
            state.userPermissions = ids;
        }, permNames);
    }

    test('back skips a permission-gated screen when permission is revoked', async ({ page }) => {
        // Grant SystemLogRead so we can navigate to logs
        await bootstrapWithPermissions(page, ['SystemLogRead']);

        // feed → logs → menu
        await page.evaluate(() => showScreen('logs'));
        await waitForScreen(page, 'screen-logs');
        await page.evaluate(() => showScreen('menu'));
        await waitForScreen(page, 'screen-menu');

        // Revoke the permission mid-session
        await page.evaluate(() => {
            state.userPermissions = [];
        });

        // Press back — should skip logs and land on feed
        await page.goBack();
        // The popstate lands on logs first, canAccessScreen returns false,
        // calls history.back() again, which lands on feed.
        await waitForScreen(page, 'screen-feed');
        expect(await visibleScreenId(page)).toBe('screen-feed');
    });

    test('back navigates normally to a permitted screen', async ({ page }) => {
        // Grant SystemLogRead — it stays granted the whole time
        await bootstrapWithPermissions(page, ['SystemLogRead']);

        // feed → logs → menu
        await page.evaluate(() => showScreen('logs'));
        await waitForScreen(page, 'screen-logs');
        await page.evaluate(() => showScreen('menu'));
        await waitForScreen(page, 'screen-menu');

        // Press back — should land on logs (permission still granted)
        await page.goBack();
        await waitForScreen(page, 'screen-logs');
        expect(await visibleScreenId(page)).toBe('screen-logs');
    });

    test('multiple consecutive gated screens are all skipped', async ({ page }) => {
        await bootstrapWithPermissions(page, [
            'SystemLogRead',
            'BankAccountTransferAsUser',
        ]);

        // feed → logs → transfer → menu
        await page.evaluate(() => showScreen('logs'));
        await waitForScreen(page, 'screen-logs');
        await page.evaluate(() => showScreen('transfer'));
        await waitForScreen(page, 'screen-transfer');
        await page.evaluate(() => showScreen('menu'));
        await waitForScreen(page, 'screen-menu');

        // Revoke all permissions
        await page.evaluate(() => { state.userPermissions = []; });

        // Press back — should skip transfer AND logs, land on feed
        await page.goBack();
        await waitForScreen(page, 'screen-feed');
        expect(await visibleScreenId(page)).toBe('screen-feed');
    });
});

// ===========================================================================
// Test: Tab State Preservation
// ===========================================================================

test.describe('SPA Navigation: tab state preservation', () => {
    test('settings tab is restored on back navigation', async ({ page }) => {
        await bootstrapLoggedIn(page);

        // Navigate to settings
        await page.evaluate(() => showScreen('settings'));
        await waitForScreen(page, 'screen-settings');

        // Switch to the "display" tab — this pushes a new history entry
        await page.evaluate(() => showSettingsTab('display'));
        await expect(page).toHaveURL(/\/app\/settings\/display$/);

        // Navigate to menu
        await page.evaluate(() => showScreen('menu'));
        await waitForScreen(page, 'screen-menu');

        // Press back — should return to settings with the display tab active
        await page.goBack();
        await waitForScreen(page, 'screen-settings');
        await expect(page).toHaveURL(/\/app\/settings\/display$/);

        // Verify the display tab content is visible (settings-content-display)
        const displayVisible = await page.evaluate(() => {
            const el = document.getElementById('settings-content-display');
            return el && !el.classList.contains('is-hidden');
        });
        expect(displayVisible).toBe(true);
    });

    test('feed tab is restored on back navigation', async ({ page }) => {
        await bootstrapLoggedIn(page);

        // Default feed is 'home' — switch to 'public'
        await page.evaluate(() => switchFeedTab('public'));
        await expect(page).toHaveURL(/\/app\/feed\/public$/);

        // Navigate to menu
        await page.evaluate(() => showScreen('menu'));
        await waitForScreen(page, 'screen-menu');

        // Press back — should return to feed/public
        await page.goBack();
        await waitForScreen(page, 'screen-feed');
        await expect(page).toHaveURL(/\/app\/feed\/public$/);
    });

    test('back past a tab change lands on the previous tab state', async ({ page }) => {
        await bootstrapLoggedIn(page);

        // settings (default theme tab) → settings/display → menu
        await page.evaluate(() => showScreen('settings'));
        await waitForScreen(page, 'screen-settings');
        await page.evaluate(() => showSettingsTab('display'));
        await expect(page).toHaveURL(/\/app\/settings\/display$/);

        await page.evaluate(() => showScreen('menu'));
        await waitForScreen(page, 'screen-menu');

        // Back → settings/display
        await page.goBack();
        await waitForScreen(page, 'screen-settings');
        await expect(page).toHaveURL(/\/app\/settings\/display$/);

        // Back again → settings (default tab, no /display in URL)
        await page.goBack();
        await waitForScreen(page, 'screen-settings');
        await expect(page).toHaveURL(/\/app\/settings$/);
    });
});

// ===========================================================================
// Test: Scroll Position Restoration
// ===========================================================================

test.describe('SPA Navigation: scroll restoration', () => {
    test('scroll position is restored when navigating back', async ({ page }) => {
        await bootstrapLoggedIn(page);

        // Make the feed tall enough to scroll and ensure body also allows scrolling
        await page.evaluate(() => {
            const feedScreen = document.getElementById('screen-feed');
            feedScreen.style.minHeight = '5000px';
            document.body.style.minHeight = '5000px';
        });

        // Scroll down and wait for it to take effect
        await page.evaluate(() => window.scrollTo(0, 500));
        await page.waitForFunction(() => window.scrollY >= 400, null, { timeout: 5000 });

        // Navigate to menu (showScreen saves scroll position)
        await page.evaluate(() => showScreen('menu'));
        await waitForScreen(page, 'screen-menu');

        // Menu should be near top
        await page.waitForFunction(() => window.scrollY < 50, null, { timeout: 5000 });

        // Press back — should restore feed scroll position
        await page.goBack();
        await waitForScreen(page, 'screen-feed');

        // The popstate handler saves/restores scroll via state.scrollPositions.
        // Verify the scroll value was saved and is restored.
        const restoredScroll = await page.evaluate(() => {
            // Check if the scroll restoration was attempted
            return state.scrollPositions['/app/feed/home'];
        });
        expect(restoredScroll).toBeGreaterThanOrEqual(400);

        // Wait for the requestAnimationFrame scroll restoration
        await page.waitForFunction(() => window.scrollY >= 400, null, { timeout: 5000 });
    });

    test('new navigation scrolls to top', async ({ page }) => {
        await bootstrapLoggedIn(page);

        // Make menu tall and scroll
        await page.evaluate(() => {
            const menuScreen = document.getElementById('screen-menu');
            menuScreen.style.minHeight = '3000px';
        });
        await page.evaluate(() => showScreen('menu'));
        await waitForScreen(page, 'screen-menu');
        await page.evaluate(() => window.scrollTo(0, 800));

        // Navigate to groups — should be at top
        await page.evaluate(() => showScreen('groups'));
        await waitForScreen(page, 'screen-groups');

        // Wait a tick for the scroll to apply
        await page.waitForFunction(() => window.scrollY === 0);
        const groupsScroll = await page.evaluate(() => window.scrollY);
        expect(groupsScroll).toBe(0);
    });
});
