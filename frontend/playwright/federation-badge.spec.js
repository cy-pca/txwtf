/**
 * SPA E2E tests for the federated identity helpers
 * (txwtf/static/js/federation-badge.js).
 *
 * The jest suite (frontend/__tests__/federation-badge.test.js) exercises the
 * helpers through a CommonJS `require`, which takes the module.exports branch
 * of the UMD wrapper. This spec pins the *browser* contract instead: that the
 * <script src="/static/js/federation-badge.js"> tag in index.html actually
 * exposes `window.TxwtfFederation`, and that renderOriginBadge /
 * formatFederatedAddress behave correctly (and XSS-safely) when run in a real
 * page and inserted into the live DOM.
 */
const { test, expect } = require('./fixtures');

async function bootstrap(page) {
    // Stub XHR so app bootstrapping doesn't error; the badge module is a pure
    // <script> global and needs no network.
    await page.route('**/*', async (route) => {
        const req = route.request();
        if (req.resourceType() === 'fetch' || req.resourceType() === 'xhr') {
            await route.fulfill({
                status: 200,
                contentType: 'application/json',
                body: '{}',
            });
        } else {
            await route.continue();
        }
    });

    await page.goto('/app');
    // The UMD wrapper's browser branch must have run during page load.
    await page.waitForFunction(
        () =>
            window.TxwtfFederation &&
            typeof window.TxwtfFederation.renderOriginBadge === 'function'
    );
}

test.describe('federation badge — browser global', () => {
    test('the script tag exposes window.TxwtfFederation with its helpers', async ({ page }) => {
        await bootstrap(page);
        const shape = await page.evaluate(() => {
            const f = window.TxwtfFederation;
            return {
                sigil: f.SIGIL,
                satellite: f.SATELLITE,
                helpers: [
                    'normalizeDomain',
                    'parseFederatedAddress',
                    'isRemoteOrigin',
                    'formatFederatedAddress',
                    'renderOriginBadge',
                    'setLocalDomain',
                    'getLocalDomain',
                ].every((k) => typeof f[k] === 'function'),
            };
        });
        expect(shape.sigil).toBe('@');
        expect(shape.satellite).toBe('📡');
        expect(shape.helpers).toBe(true);
    });
});

test.describe('federation badge — renderOriginBadge in the DOM', () => {
    test('remote origin renders a 📡 badge that mounts into the live DOM', async ({ page }) => {
        await bootstrap(page);
        await page.evaluate(() => {
            const html = window.TxwtfFederation.renderOriginBadge({
                originDomain: 'peer.org',
                localDomain: 'tx.wtf',
            });
            const holder = document.createElement('div');
            holder.id = 'fed-badge-probe';
            holder.innerHTML = html;
            document.body.appendChild(holder);
        });

        const badge = page.locator('#fed-badge-probe .txwtf-origin-badge');
        await expect(badge).toHaveCount(1);
        await expect(badge).toHaveText(/📡\s*peer\.org/);
        await expect(badge).toHaveAttribute('title', 'Remote content from peer.org');
    });

    test('local origin renders nothing', async ({ page }) => {
        await bootstrap(page);
        const html = await page.evaluate(() =>
            window.TxwtfFederation.renderOriginBadge({
                originDomain: 'tx.wtf',
                localDomain: 'tx.wtf',
            })
        );
        expect(html).toBe('');
    });

    test('a malicious origin domain is HTML-escaped, not executed', async ({ page }) => {
        await bootstrap(page);
        await page.evaluate(() => {
            window.__xssFired = false;
            const html = window.TxwtfFederation.renderOriginBadge({
                originDomain: '<img src=x onerror="window.__xssFired=true">evil',
                localDomain: 'tx.wtf',
            });
            const holder = document.createElement('div');
            holder.id = 'fed-xss-probe';
            holder.innerHTML = html;
            document.body.appendChild(holder);
        });
        // Give any (buggy) injected handler a tick to fire.
        await page.waitForTimeout(50);
        const fired = await page.evaluate(() => window.__xssFired);
        expect(fired).toBe(false);
        // No real <img> element was created inside the badge.
        await expect(page.locator('#fed-xss-probe img')).toHaveCount(0);
    });
});

test.describe('federation badge — formatFederatedAddress', () => {
    test('remote actors render as @user@domain, local as @user', async ({ page }) => {
        await bootstrap(page);
        const out = await page.evaluate(() => {
            const f = window.TxwtfFederation;
            return {
                remote: f.formatFederatedAddress('bob', 'peer.org', 'tx.wtf'),
                local: f.formatFederatedAddress('alice', 'tx.wtf', 'tx.wtf'),
                carried: f.formatFederatedAddress('carol@peer.org', null, 'tx.wtf'),
            };
        });
        expect(out.remote).toBe('@bob@peer.org');
        expect(out.local).toBe('@alice');
        expect(out.carried).toBe('@carol@peer.org');
    });

    test('setLocalDomain configures the default used by isRemoteOrigin', async ({ page }) => {
        await bootstrap(page);
        const out = await page.evaluate(() => {
            const f = window.TxwtfFederation;
            f.setLocalDomain('tx.wtf');
            const local = f.getLocalDomain();
            // No explicit localDomain arg → falls back to the configured one.
            const remote = f.isRemoteOrigin('peer.org');
            const same = f.isRemoteOrigin('tx.wtf');
            f.setLocalDomain(null); // restore
            return { local, remote, same };
        });
        expect(out.local).toBe('tx.wtf');
        expect(out.remote).toBe(true);
        expect(out.same).toBe(false);
    });
});
