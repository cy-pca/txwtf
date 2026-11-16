/**
 * Regression tests for the mobile navbar mirrors (#support 289 / #290, PR #92).
 *
 * The navbar exposes three indicators that historically only lived inside the
 * collapsible .navbar-menu (desktop): the user's online-status dot, the
 * websocket connection indicator, and the notification bell.
 *
 * On mobile (below Bulma's "tablet" breakpoint, 769px) the burger menu hides
 * the entire .navbar-menu by default, which meant a logged-in user couldn't
 * see their status or get a notification glance without opening the burger.
 *
 * #290 introduced always-visible mirror elements pinned inside .navbar-brand
 * with Bulma's `is-hidden-tablet` so they show only on mobile, and the
 * desktop originals stay inside .navbar-menu without is-hidden-tablet so they
 * show only on tablet+. This spec pins that structural contract.
 */
const { test, expect } = require('./fixtures');

const MOBILE_VIEWPORT = { width: 375, height: 667 };
const DESKTOP_VIEWPORT = { width: 1280, height: 800 };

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
    // Force the navbar visible without going through login.
    await page.evaluate(() => {
        const navbar = document.getElementById('navbar');
        if (navbar) navbar.classList.remove('is-hidden');
    });
}

test.describe('Navbar mobile mirrors (#289 / #290)', () => {
    test('mobile mirror elements live inside .navbar-brand', async ({ page }) => {
        await page.setViewportSize(MOBILE_VIEWPORT);
        await bootstrap(page);

        for (const id of ['header-status-indicator', 'ws-status-indicator-mobile', 'notification-icon-mobile']) {
            const inBrand = await page.evaluate((elId) => {
                const el = document.getElementById(elId);
                return !!(el && el.closest('.navbar-brand'));
            }, id);
            expect(inBrand, `#${id} must live under .navbar-brand so the burger doesn't hide it`).toBe(true);
        }
    });

    test('desktop originals live inside .navbar-menu', async ({ page }) => {
        await bootstrap(page);

        for (const id of ['navbar-status-indicator', 'ws-status-indicator', 'notification-icon']) {
            const inMenu = await page.evaluate((elId) => {
                const el = document.getElementById(elId);
                return !!(el && el.closest('.navbar-menu'));
            }, id);
            expect(inMenu, `#${id} must live under .navbar-menu (desktop dropdown area)`).toBe(true);
        }
    });

    test('mobile mirrors are hidden on tablet+ via is-hidden-tablet', async ({ page }) => {
        await page.setViewportSize(DESKTOP_VIEWPORT);
        await bootstrap(page);

        for (const id of ['header-status-indicator', 'ws-status-indicator-mobile', 'notification-icon-mobile']) {
            // The mirror itself OR its wrapping .navbar-item carries is-hidden-tablet.
            const hasHiddenTablet = await page.evaluate((elId) => {
                const el = document.getElementById(elId);
                if (!el) return false;
                if (el.classList.contains('is-hidden-tablet')) return true;
                const wrap = el.closest('.navbar-item');
                return !!(wrap && wrap.classList.contains('is-hidden-tablet'));
            }, id);
            expect(hasHiddenTablet, `#${id} must be flagged is-hidden-tablet`).toBe(true);
        }
    });

    test('desktop originals do not carry is-hidden-tablet', async ({ page }) => {
        await bootstrap(page);

        for (const id of ['navbar-status-indicator', 'ws-status-indicator', 'notification-icon']) {
            const hidden = await page.evaluate((elId) => {
                const el = document.getElementById(elId);
                if (!el) return null;
                if (el.classList.contains('is-hidden-tablet')) return true;
                const wrap = el.closest('.navbar-item');
                return !!(wrap && wrap.classList.contains('is-hidden-tablet'));
            }, id);
            expect(hidden, `#${id} must not be hidden on tablet+`).toBe(false);
        }
    });
});
