const { test, expect } = require('./fixtures');

/**
 * Playwright tests for the self-service mailbox alias and quota-upgrade
 * modals on the Mailbox SPA screen.
 *
 * These modals are opened from the mailbox header and consume the
 * SCRIP-priced endpoints:
 *   GET    /mail/pricing
 *   GET    /mail/accounts/{id}/aliases
 *   POST   /mail/accounts/{id}/aliases
 *   DELETE /mail/accounts/{id}/aliases/{aid}
 *   POST   /mail/accounts/{id}/quota
 *
 * All HTTP calls are stubbed on window.txwtfApi for hermetic runs.
 *
 * Load sensitivity. These tests failed twice on 2026-09-07 (PR #235 run
 * 34159530393 attempt 3, PR #238) while a second Playwright lane shared the
 * host, and passed in the same-day runs that had the host to themselves.
 * The trace for the quota test shows nothing wrong with the modal logic:
 * the fakes resolve immediately and closeUpgradeQuotaModal() runs on the
 * next line. What it shows is every step being slow -- a bare page.evaluate
 * 4-6s, a click 16-20s, an expect 5-9s -- so the 180s budget ran out on
 * whatever step happened to be last (the modal-close assertion in one run,
 * the alias-list refresh in the other). The page's main thread was busy
 * because index.html's inline bootstrap defaults the page background to the
 * three.js WebGL earth whenever WebGL is available and the device is not
 * "low power" (hardwareConcurrency <= 2). Headless Chromium in the CI
 * container reports the host's cores and renders WebGL through SwiftShader,
 * so each test page was running a software-rendered globe at up to 60fps
 * while competing with eight other pages and the backend for the CPU.
 * setupLoggedInUser() therefore pins the background to the static theme
 * before the page loads, stubs the bootstrap API calls so setup never waits
 * on the shared backend, and waits for the bootstrap to finish routing
 * before injecting the logged-in state.
 */

async function setupLoggedInUser(page) {
  // Reduce motion + kill all CSS animations/transitions so Playwright's
  // "stable" actionability check doesn't get tripped by ambient animations
  // (ticker, notification pulse, etc.).
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.addInitScript(() => {
    // Both the inline bootstrap in index.html (txwtf_background_settings)
    // and app.js initializeBackgroundManager() (txwtf_background_mode) read
    // localStorage before choosing a background mode. Seeding both with the
    // static theme means no three.js, textures or requestAnimationFrame
    // render loop ever load -- see the file header for why that matters.
    try {
      localStorage.setItem('txwtf_background_settings', JSON.stringify({ mode: 'theme' }));
      localStorage.setItem('txwtf_background_mode', 'theme');
    } catch (e) {
      // localStorage can throw in private mode; the page still loads.
    }
    const css = '*, *::before, *::after { animation-duration: 0s !important; animation-delay: 0s !important; transition-duration: 0s !important; transition-delay: 0s !important; }';
    const apply = () => {
      const s = document.createElement('style');
      s.setAttribute('data-test-no-anim', '1');
      s.textContent = css;
      (document.head || document.documentElement).appendChild(s);
    };
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', apply, { once: true });
    } else {
      apply();
    }
  });
  // Stub every API call the SPA makes while bootstrapping (/social/site-info,
  // /site/storage/config, /site/setting, /site/background) so setup does not
  // wait on the shared backend container, which is the other thing that
  // slows down when a second lane runs on the host. Scripts, CSS and images
  // continue: Bulma comes from a CDN and without it is-hidden stops applying
  // (see playwright.config.js). The mailbox endpoints themselves are stubbed
  // at the txwtfApi layer in installFakes(), so no /mail request should ever
  // reach here; anything unexpected gets `{}` so it fails visibly in the UI
  // instead of hanging on the network. Same pattern as search.spec.js.
  await page.route('**/*', async (route) => {
    const req = route.request();
    if (req.resourceType() !== 'fetch' && req.resourceType() !== 'xhr') {
      await route.continue();
      return;
    }
    const body = req.url().includes('/site/background') ? { mode: 'theme' } : {};
    await route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(body),
    });
  });

  await page.goto('/app');
  // checkExistingSession() ends the DOMContentLoaded chain by routing an
  // unauthenticated /app to the login screen. Waiting for that URL means the
  // bootstrap has finished before the test injects its logged-in state, so a
  // late showScreen('login') can never land after showScreen('mailbox').
  await page.waitForURL(/\/app\/login/);
  await page.waitForFunction(
    () => typeof showScreen === 'function' && !!window.txwtfApi
  );

  await page.evaluate(() => {
    state.user = { id: 1001, username: 'mboxer', email: 'mboxer@test.tx.wtf', email_verified: true };
    state.isLoggedIn = true;
    state.permissionCodes = {
      'MailAccountListOwn': 4,
      'MailAccountCreateOwn': 5,
      'MailMessageRead': 6,
      'MailMessageSend': 7,
      'MailAliasManageOwn': 8,
      'MailQuotaUpgradeOwn': 9,
    };
    state.userPermissions = [4, 5, 6, 7, 8, 9];
    window.showNotification = window.showNotification || (() => {});
    document.getElementById('screen-login').classList.add('is-hidden');
  });
}

async function installFakes(page, opts = {}) {
  await page.evaluate((o) => {
    const accounts = (o.accounts || []).map(a => Object.assign({
      address_type: 'primary',
      status: 'active',
      owner_user_id: 1001,
      owner_username: 'mboxer',
      domain: (a.email || '').split('@')[1] || '',
      quota_mb: 1024,
      quota_used_bytes: 0,
      created_at: new Date().toISOString(),
    }, a));
    const aliases = (o.aliases || []).slice();
    let nextAliasId = (aliases.reduce((m, a) => Math.max(m, a.id || 0), 0)) + 1;

    window.__aliasFakes = { accounts, aliases };
    window.__aliasCalls = { created: [], deleted: [], upgraded: [] };

    // Minimum mailbox-screen surface needed to land on it
    window.txwtfApi.listMyMailAccounts = async () => ({ accounts });
    window.txwtfApi.listMailFolders = async () => ({
      folders: [
        { name: 'INBOX', flags: [], delimiter: '/' },
        { name: 'Sent', flags: [], delimiter: '/' },
      ],
    });
    window.txwtfApi.listMailMessages = async () => ({ total: 0, limit: 50, offset: 0, messages: [] });

    // Pricing
    window.txwtfApi.getMailPricing = async () => ({
      alias_create_scrip: '500',
      quota_upgrade_per_gb_scrip: '200',
    });

    // Aliases CRUD
    window.txwtfApi.listMyMailboxAliases = async () => ({ aliases });
    window.txwtfApi.createMyMailboxAlias = async (accountId, body) => {
      const row = {
        id: nextAliasId++,
        address: body.address,
        forwards_to: body.forwards_to || [],
      };
      aliases.push(row);
      window.__aliasCalls.created.push({ accountId, ...body });
      return { alias: row };
    };
    window.txwtfApi.deleteMyMailboxAlias = async (accountId, aliasId) => {
      const idx = aliases.findIndex(a => a.id === aliasId);
      if (idx >= 0) aliases.splice(idx, 1);
      window.__aliasCalls.deleted.push({ accountId, aliasId });
      return { ok: true };
    };

    // Quota upgrade
    window.txwtfApi.upgradeMyMailboxQuota = async (accountId, additionalGb) => {
      window.__aliasCalls.upgraded.push({ accountId, additionalGb });
      const acct = accounts.find(a => a.id === accountId);
      if (acct) acct.quota_mb = (acct.quota_mb || 0) + additionalGb * 1024;
      return {
        account: acct,
        scrip_charged: String(additionalGb * 200),
      };
    };
  }, opts);
}

async function openMailboxScreen(page) {
  await page.evaluate(() => showScreen('mailbox'));
  await page.waitForSelector('#screen-mailbox:not(.is-hidden)');
  // Wait until the picker has populated so currentAccountId is set.
  await page.waitForFunction(() => mailboxState && mailboxState.currentAccountId != null);
}

test.describe('Mailbox self-service alias modal', () => {
  test('opens, shows pricing, lists existing aliases, creates new one', async ({ page }) => {
    await setupLoggedInUser(page);
    await installFakes(page, {
      accounts: [{ id: 11, email: 'me@tx.wtf' }],
      aliases: [
        { id: 1, address: 'old@tx.wtf', forwards_to: ['me@tx.wtf'] },
      ],
    });
    await openMailboxScreen(page);

    await page.click('#mailbox-aliases-btn');
    await expect(page.locator('#my-aliases-modal')).toHaveClass(/is-active/);
    await expect(page.locator('#my-aliases-mailbox-email')).toHaveText('me@tx.wtf');

    // Pricing populated
    await expect(page.locator('#my-aliases-price')).toHaveText('500');

    // Existing alias rendered
    await expect(page.locator('#my-aliases-list table tbody tr')).toHaveCount(1);
    await expect(page.locator('#my-aliases-list')).toContainText('old@tx.wtf');

    // Create a new alias
    await page.fill('#my-aliases-new-address', 'fresh@tx.wtf');
    await page.fill('#my-aliases-new-forwards', 'extra@somewhere.test');
    await page.click('#my-aliases-create-btn');

    await page.waitForFunction(() => (window.__aliasCalls.created || []).length > 0);
    const created = await page.evaluate(() => window.__aliasCalls.created);
    expect(created).toHaveLength(1);
    expect(created[0].accountId).toBe(11);
    expect(created[0].address).toBe('fresh@tx.wtf');
    expect(created[0].forwards_to).toEqual(['extra@somewhere.test']);

    // List now shows two rows.
    await expect(page.locator('#my-aliases-list table tbody tr')).toHaveCount(2);
    await expect(page.locator('#my-aliases-list')).toContainText('fresh@tx.wtf');
  });

  test('deletes an alias after confirmation', async ({ page }) => {
    page.on('dialog', d => d.accept());
    await setupLoggedInUser(page);
    await installFakes(page, {
      accounts: [{ id: 11, email: 'me@tx.wtf' }],
      aliases: [
        { id: 1, address: 'doomed@tx.wtf', forwards_to: ['me@tx.wtf'] },
      ],
    });
    await openMailboxScreen(page);

    await page.click('#mailbox-aliases-btn');
    await expect(page.locator('#my-aliases-modal')).toHaveClass(/is-active/);
    await expect(page.locator('#my-aliases-list table tbody tr')).toHaveCount(1);

    await page.click('#my-aliases-list table tbody tr button.is-danger');

    await page.waitForFunction(() => (window.__aliasCalls.deleted || []).length > 0);
    const deleted = await page.evaluate(() => window.__aliasCalls.deleted);
    expect(deleted).toEqual([{ accountId: 11, aliasId: 1 }]);

    // List goes to empty-state.
    await expect(page.locator('#my-aliases-list')).toContainText('No aliases yet');
  });

  test('blocks create when address is empty', async ({ page }) => {
    await setupLoggedInUser(page);
    await installFakes(page, {
      accounts: [{ id: 11, email: 'me@tx.wtf' }],
    });
    await openMailboxScreen(page);

    await page.click('#mailbox-aliases-btn');
    await expect(page.locator('#my-aliases-modal')).toHaveClass(/is-active/);

    await page.click('#my-aliases-create-btn');

    const created = await page.evaluate(() => window.__aliasCalls.created);
    expect(created).toEqual([]);
  });
});

test.describe('Mailbox self-service quota upgrade modal', () => {
  test('opens, shows pricing, updates total live, purchases upgrade', async ({ page }) => {
    await setupLoggedInUser(page);
    await installFakes(page, {
      accounts: [{ id: 11, email: 'me@tx.wtf', quota_mb: 2048 }],
    });
    await openMailboxScreen(page);

    // Use locator + scrollIntoViewIfNeeded + force-click as belt-and-suspenders
    // against ambient page activity that can otherwise trip Playwright's
    // actionability checks in CI (seen on PR #30 first run).
    const quotaBtn = page.locator('#mailbox-quota-btn');
    await quotaBtn.waitFor({ state: 'visible' });
    await quotaBtn.scrollIntoViewIfNeeded();
    await quotaBtn.click({ force: true });
    await expect(page.locator('#upgrade-quota-modal')).toHaveClass(/is-active/);
    await expect(page.locator('#upgrade-quota-email')).toHaveText('me@tx.wtf');
    await expect(page.locator('#upgrade-quota-price-per-gb')).toHaveText('200');

    // Default gb=1 => total 200
    await expect(page.locator('#upgrade-quota-total-cost')).toHaveText('200');

    // Bump to 5 GB => total 1000
    await page.fill('#upgrade-quota-gb', '5');
    await page.dispatchEvent('#upgrade-quota-gb', 'input');
    await expect(page.locator('#upgrade-quota-total-cost')).toHaveText('1000');

    await page.click('#upgrade-quota-submit-btn');
    await page.waitForFunction(() => (window.__aliasCalls.upgraded || []).length > 0);
    const upgraded = await page.evaluate(() => window.__aliasCalls.upgraded);
    expect(upgraded).toEqual([{ accountId: 11, additionalGb: 5 }]);

    // Modal closes after success.
    await expect(page.locator('#upgrade-quota-modal')).not.toHaveClass(/is-active/);
  });
});
