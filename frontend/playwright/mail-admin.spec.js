const { test, expect } = require('./fixtures');

/**
 * Playwright tests for the Mail Admin SPA screen (Item 6).
 *
 * Mocks /admin/mail/* endpoints on window.txwtfApi and drives the UI.
 */

async function setupAdminUser(page, { hasAdminMailPermissions = true } = {}) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(
    () => typeof showScreen === 'function' && !!window.txwtfApi
  );

  await page.evaluate(({ hasAdminMailPermissions }) => {
    state.user = { id: 1, username: 'admin', email: 'admin@tx.wtf', email_verified: true };
    state.isLoggedIn = true;
    state.permissionCodes = {
      'MailMiabAdmin': 1,
      'MailAccountListAll': 2,
      'MailAccountCreateAny': 3,
      'MailAccountDeleteAny': 4,
      'MailAliasManage': 5,
    };
    state.userPermissions = hasAdminMailPermissions
      ? Object.values(state.permissionCodes)
      : [];
    window.showNotification = window.showNotification || (() => {});
    document.getElementById('screen-login').classList.add('is-hidden');
    // Apply permission-gated menu/button visibility now that state.* is set
    // (real login does this in showLoggedInState()).
    if (typeof updateSettingsButtonVisibility === 'function') {
      try { updateSettingsButtonVisibility(); } catch (_) {}
    }
  }, { hasAdminMailPermissions });
}

async function installMailAdminFakes(page, options = {}) {
  await page.evaluate((opts) => {
    const status = Object.assign({
      configured: true,
      base_url: 'https://mx.example.test',
      domains_count: 3,
      users_count: 7,
      aliases_count: 2,
      last_sync_at: '2026-05-03T10:00:00Z',
    }, opts.status || {});
    const accounts = (opts.accounts || []).map(a => Object.assign({
      address_type: 'additional',
      status: 'active',
      owner_user_id: 2,
      owner_username: 'someone',
      domain: (a.email || '').split('@')[1] || '',
      quota_mb: 1024,
      quota_used_bytes: 0,
      created_at: '2026-04-30T12:00:00Z',
    }, a));

    window.__adminFakes = { status, accounts };
    window.__adminCalls = { provisioned: [], deleted: [], synced: [] };

    window.txwtfApi.getMailAdminStatus = async () => status;
    // The provision modal populates its domain <select> from this
    // (mailbox.js:1500). Unstubbed it renders "(failed to load domains)" with
    // an empty value, so the address never assembles.
    window.txwtfApi.listMailAdminDomains = async () => ({ domains: ['tx.wtf'] });
    window.txwtfApi.listMailAdminAccounts = async (q = {}) => {
      let filtered = accounts.slice();
      if (q.status) filtered = filtered.filter(a => a.status === q.status);
      if (q.domain) filtered = filtered.filter(a => a.domain === q.domain);
      if (q.search) {
        const s = q.search.toLowerCase();
        filtered = filtered.filter(a => (a.email || '').toLowerCase().includes(s));
      }
      const offset = q.offset || 0;
      const limit = q.limit || 100;
      return { total: filtered.length, limit, offset, accounts: filtered.slice(offset, offset + limit) };
    };
    window.txwtfApi.provisionMailAdminAccount = async (req) => {
      const id = (accounts[accounts.length - 1]?.id || 0) + 1;
      const acct = Object.assign({
        id,
        domain: (req.email || '').split('@')[1] || '',
        owner_username: 'admin',
        quota_used_bytes: 0,
        created_at: new Date().toISOString(),
        status: 'active',
      }, req);
      accounts.push(acct);
      window.__adminCalls.provisioned.push(req);
      return { account: acct, generated_password: 'admin-generated-pw-1234' };
    };
    window.txwtfApi.deleteMailAdminAccount = async (id) => {
      window.__adminCalls.deleted.push(id);
      const a = accounts.find(x => x.id === id);
      if (a) a.status = 'deleted';
      return { ok: true };
    };
    window.txwtfApi.syncMailAdmin = async (req) => {
      window.__adminCalls.synced.push(req);
      return {
        applied: !!req.apply,
        users_to_create: [],
        users_to_disable: [],
        aliases_to_add: [],
        aliases_to_remove: [],
      };
    };
  }, options);
}

async function openMailAdminScreen(page) {
  await page.evaluate(() => showScreen('mail-admin'));
  await page.waitForSelector('#screen-mail-admin:not(.is-hidden)');
}

// =====================================================================
// Tests
// =====================================================================

test.describe('Mail Admin screen', () => {
  test('renders status panel with MiaB info', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, {
      status: { configured: true, base_url: 'https://mx.example.test', domains_count: 5, users_count: 12, aliases_count: 3 },
      accounts: [],
    });
    await openMailAdminScreen(page);

    const status = page.locator('#mail-admin-status');
    await expect(status).toContainText('Configured');
    await expect(status).toContainText('mx.example.test');
    await expect(status).toContainText('Domains: 5');
    await expect(status).toContainText('Users: 12');
  });

  test('shows warning notification when MiaB is not configured', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, {
      status: { configured: false, base_url: '', domains_count: 0, users_count: 0, aliases_count: 0 },
      accounts: [],
    });
    await openMailAdminScreen(page);

    const status = page.locator('#mail-admin-status');
    await expect(status).toContainText('Not configured');
    await expect(status).toHaveClass(/is-warning/);
  });

  test('renders accounts table with rows', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, {
      accounts: [
        { id: 1, email: 'one@tx.wtf' },
        { id: 2, email: 'two@tx.wtf' },
        { id: 3, email: 'three@tx.wtf', status: 'suspended' },
      ],
    });
    await openMailAdminScreen(page);

    const rows = page.locator('#mail-admin-accounts-tbody tr');
    await expect(rows).toHaveCount(3);
    await expect(rows.nth(0)).toContainText('one@tx.wtf');
    await expect(rows.nth(2)).toContainText('suspended');
  });

  test('search filter narrows the visible rows', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, {
      accounts: [
        { id: 1, email: 'alice@tx.wtf' },
        { id: 2, email: 'bob@tx.wtf' },
        { id: 3, email: 'charlie@tx.wtf' },
      ],
    });
    await openMailAdminScreen(page);
    await expect(page.locator('#mail-admin-accounts-tbody tr')).toHaveCount(3);

    await page.fill('#mail-admin-filter-search', 'bob');
    // Scope to the filter row so we don't match the new "Apply Sync" header
    // button (added with the alias/apply-sync MVP work).
    await page.locator('#mail-admin-filter-search').locator('xpath=ancestor::div[contains(@class,"is-grouped")]').locator('button', { hasText: /^Apply$/ }).click();

    await expect(page.locator('#mail-admin-accounts-tbody tr')).toHaveCount(1);
    await expect(page.locator('#mail-admin-accounts-tbody tr')).toContainText('bob@tx.wtf');
  });

  test('provision modal creates account and reveals one-time password', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, { accounts: [] });
    await openMailAdminScreen(page);

    await page.click('button:has-text("Provision")');
    await expect(page.locator('#provision-mail-admin-modal')).toHaveClass(/is-active/);

    // The single email input was split into local-part + domain <select>
    // (index.html:6209 and :6216). #provision-mail-email no longer exists.
    await page.fill('#provision-mail-local', 'fresh');
    await page.selectOption('#provision-mail-domain', 'tx.wtf');
    await page.fill('#provision-mail-owner', '42');
    await page.selectOption('#provision-mail-type', 'additional');
    await page.click('#provision-mail-submit-btn');

    await expect(page.locator('#provision-mail-result')).not.toHaveClass(/is-hidden/);
    await expect(page.locator('#provision-mail-result-password')).toContainText('admin-generated-pw-1234');

    const provisioned = await page.evaluate(() => window.__adminCalls.provisioned);
    expect(provisioned).toHaveLength(1);
    expect(provisioned[0].email).toBe('fresh@tx.wtf');
    expect(provisioned[0].owner_user_id).toBe(42);
    expect(provisioned[0].address_type).toBe('additional');
  });

  test('provision rejects when required fields are blank', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, { accounts: [] });
    await openMailAdminScreen(page);

    await page.click('button:has-text("Provision")');
    // Owner left blank; submit
    await page.fill('#provision-mail-local', '');
    await page.fill('#provision-mail-owner', '');
    await page.click('#provision-mail-submit-btn');

    const provisioned = await page.evaluate(() => window.__adminCalls.provisioned);
    expect(provisioned).toEqual([]);
  });

  test('delete button removes/marks the row deleted', async ({ page }) => {
    page.on('dialog', d => d.accept());
    await setupAdminUser(page);
    await installMailAdminFakes(page, {
      accounts: [{ id: 99, email: 'doomed@tx.wtf' }],
    });
    await openMailAdminScreen(page);

    await expect(page.locator('#mail-admin-accounts-tbody tr')).toHaveCount(1);
    await page.click('#mail-admin-accounts-tbody button.is-danger');

    await page.waitForFunction(() => (window.__adminCalls.deleted || []).includes(99));
    const deleted = await page.evaluate(() => window.__adminCalls.deleted);
    expect(deleted).toEqual([99]);
  });

  test('sync (dry run) calls API with apply=false and shows JSON output', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, { accounts: [] });
    await openMailAdminScreen(page);

    await page.click('button:has-text("Sync (dry run)")');
    await page.waitForFunction(() => (window.__adminCalls.synced || []).length > 0);

    const synced = await page.evaluate(() => window.__adminCalls.synced);
    expect(synced).toEqual([{ apply: false, prune_local: false }]);

    await expect(page.locator('#mail-admin-sync-result')).not.toHaveClass(/is-hidden/);
    await expect(page.locator('#mail-admin-sync-result-pre')).toContainText('users_to_create');
  });

  test('routing: /app/mail-admin parses to {screen: mail-admin}', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, { accounts: [] });

    const parsed = await page.evaluate(() => urlToScreen('/app/mail-admin'));
    expect(parsed).toEqual({ screen: 'mail-admin', data: null });
    const url = await page.evaluate(() => screenToUrl('mail-admin'));
    expect(url).toBe('/app/mail-admin');
  });

  test('apply sync calls API with apply=true after user confirms', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, { accounts: [] });
    await openMailAdminScreen(page);

    // Accept the confirm() prompt so the apply path runs.
    page.once('dialog', async d => { await d.accept(); });

    await page.click('button:has-text("Apply Sync")');
    await page.waitForFunction(() => (window.__adminCalls.synced || []).length > 0);

    const synced = await page.evaluate(() => window.__adminCalls.synced);
    expect(synced).toEqual([{ apply: true, prune_local: false }]);
  });

  test('apply sync is cancellable from the confirm dialog', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, { accounts: [] });
    await openMailAdminScreen(page);

    // Dismiss the confirm() prompt — no API call should fire.
    page.once('dialog', async d => { await d.dismiss(); });

    await page.click('button:has-text("Apply Sync")');
    // Give the (suppressed) call a chance to land.
    await page.waitForTimeout(200);

    const synced = await page.evaluate(() => window.__adminCalls.synced);
    expect(synced).toEqual([]);
  });

  test('create alias button is hidden without MailAliasManage permission', async ({ page }) => {
    await setupAdminUser(page);
    // Grant generic admin perms but NOT MailAliasManage / MailMiabAdmin.
    await page.evaluate(() => {
      state.permissionCodes = Object.assign({}, state.permissionCodes, {
        MailAccountListAll: 2,
        MailAccountCreateAny: 3,
      });
      state.userPermissions = [
        state.permissionCodes.MailAccountListAll,
        state.permissionCodes.MailAccountCreateAny,
      ];
      // Re-apply menu visibility now that permissions changed.
      if (typeof updateSettingsButtonVisibility === 'function') {
        try { updateSettingsButtonVisibility(); } catch (_) {}
      }
    });
    await installMailAdminFakes(page, { accounts: [] });
    await openMailAdminScreen(page);

    await expect(page.locator('#mail-admin-create-alias-btn')).toHaveClass(/is-hidden/);
  });

  test('create alias modal posts the parsed forwarding list', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, { accounts: [] });

    // Mock the alias-create API.
    await page.evaluate(() => {
      window.__aliasCreates = [];
      window.txwtfApi.createMailAlias = async (req) => {
        window.__aliasCreates.push(req);
        return { address: req.address, forwards_to: req.forwards_to };
      };
    });

    await openMailAdminScreen(page);

    // Permission gate already passed via setupAdminUser (MailMiabAdmin is granted).
    await expect(page.locator('#mail-admin-create-alias-btn')).not.toHaveClass(/is-hidden/);

    await page.click('#mail-admin-create-alias-btn');
    await expect(page.locator('#create-mail-alias-modal')).toHaveClass(/is-active/);

    await page.fill('#create-alias-address', 'hello@tx.wtf');
    // Mix of newlines and commas — both should be parsed.
    await page.fill('#create-alias-forwards', 'one@example.com\ntwo@example.com, three@example.com');
    await page.fill('#create-alias-permitted', 'gatekeeper@example.com');

    await page.click('#create-alias-submit-btn');
    await page.waitForFunction(() => (window.__aliasCreates || []).length > 0);

    const calls = await page.evaluate(() => window.__aliasCreates);
    expect(calls).toEqual([
      {
        address: 'hello@tx.wtf',
        forwards_to: ['one@example.com', 'two@example.com', 'three@example.com'],
        permitted_senders: ['gatekeeper@example.com'],
      },
    ]);

    await expect(page.locator('#create-alias-result')).not.toHaveClass(/is-hidden/);
  });

  test('create alias rejects when required fields are blank', async ({ page }) => {
    await setupAdminUser(page);
    await installMailAdminFakes(page, { accounts: [] });
    await page.evaluate(() => {
      window.__aliasCreates = [];
      window.txwtfApi.createMailAlias = async (req) => {
        window.__aliasCreates.push(req);
        return { address: req.address, forwards_to: req.forwards_to };
      };
    });
    await openMailAdminScreen(page);

    await page.click('#mail-admin-create-alias-btn');
    await expect(page.locator('#create-mail-alias-modal')).toHaveClass(/is-active/);

    // Submit with nothing filled in.
    await page.click('#create-alias-submit-btn');
    await page.waitForTimeout(200);

    const calls = await page.evaluate(() => window.__aliasCreates);
    expect(calls).toEqual([]);
  });
});
