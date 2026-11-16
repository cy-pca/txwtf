const { test, expect } = require('./fixtures');

/**
 * Playwright tests for the new "Managed Domains" admin panel on the
 * Mail Admin screen. The panel exposes the previously curl-only
 * ``/admin/mail/managed-domains`` + ``/admin/mail/domains/import``
 * endpoints so admins can populate the new-mailbox dropdown without
 * shelling into a container.
 */

async function setupAdminUser(page) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(
    () => typeof showScreen === 'function' && !!window.txwtfApi
  );

  await page.evaluate(() => {
    state.user = { id: 1, username: 'admin', email: 'admin@tx.wtf', email_verified: true };
    state.isLoggedIn = true;
    state.permissionCodes = {
      'MailMiabAdmin': 1,
      'MailAccountListAll': 2,
      'MailAccountCreateAny': 3,
      'MailAccountDeleteAny': 4,
      'MailAliasManage': 5,
    };
    state.userPermissions = Object.values(state.permissionCodes);
    // Avoid the global toast helper requiring real DOM scaffolding.
    window.showNotification = window.showNotification || (() => {});
    document.getElementById('screen-login').classList.add('is-hidden');
    if (typeof updateSettingsButtonVisibility === 'function') {
      try { updateSettingsButtonVisibility(); } catch (_) {}
    }
    // Bypass the native confirm() used by removeMailAdminManagedDomain.
    window.confirm = () => true;
  });
}

async function installManagedDomainFakes(page, initial = []) {
  await page.evaluate((initialDomains) => {
    window.__managed = (initialDomains || []).slice();
    window.__importCount = 0;
    window.__putCalls = [];

    // No-ops so loadMailAdminScreen()'s siblings don't blow up.
    window.txwtfApi.getMailAdminStatus = async () => ({
      configured: true, base_url: 'https://mx.example.test',
      domains_count: window.__managed.length, users_count: 0, aliases_count: 0,
    });
    window.txwtfApi.getMailAdminDomainStats = async () => ({ stats: [] });
    window.txwtfApi.listMailAdminAccounts = async () => ({
      total: 0, limit: 100, offset: 0, accounts: [],
    });
    window.txwtfApi.listMailDomainPricing = async () => ({
      pricing: [], default: { domain: 'default' },
    });

    window.txwtfApi.getMailAdminManagedDomains = async () => ({
      domains: window.__managed.slice(),
      default_domain: window.__managed[0] || null,
    });
    window.txwtfApi.setMailAdminManagedDomains = async (domains) => {
      const cleaned = Array.from(new Set(
        (domains || []).map(d => String(d || '').trim().toLowerCase()).filter(Boolean)
      )).sort();
      window.__managed = cleaned;
      window.__putCalls.push(cleaned);
      return { domains: cleaned, default_domain: cleaned[0] || null };
    };
    window.txwtfApi.importMailAdminDomains = async () => {
      window.__importCount += 1;
      const imported = ['tx.wtf', 'atxcf.club'];
      window.__managed = imported.slice().sort();
      return { imported, count: imported.length };
    };
  }, initial);
}

async function openMailAdminScreen(page) {
  await page.evaluate(() => showScreen('mail-admin'));
  await page.waitForSelector('#screen-mail-admin:not(.is-hidden)');
}

test.describe('Mail Admin — Managed Domains panel', () => {
  test('shows empty-state hint when no domains are configured', async ({ page }) => {
    await setupAdminUser(page);
    await installManagedDomainFakes(page, []);
    await openMailAdminScreen(page);

    const chips = page.locator('#mail-admin-managed-domains-chips');
    await expect(chips).toContainText('No domains configured');
  });

  test('renders chips for existing managed domains', async ({ page }) => {
    await setupAdminUser(page);
    await installManagedDomainFakes(page, ['tx.wtf', 'atxcf.club']);
    await openMailAdminScreen(page);

    const chips = page.locator('#mail-admin-managed-domains-chips .tag');
    await expect(chips).toHaveCount(2);
    await expect(page.locator('#mail-admin-managed-domains-chips')).toContainText('tx.wtf');
    await expect(page.locator('#mail-admin-managed-domains-chips')).toContainText('atxcf.club');
  });

  test('add button PUTs a new domain and re-renders chips', async ({ page }) => {
    await setupAdminUser(page);
    await installManagedDomainFakes(page, ['tx.wtf']);
    await openMailAdminScreen(page);

    await page.fill('#mail-admin-add-domain-input', 'NewDomain.example');
    await page.locator('#mail-admin-managed-domains-box .field.has-addons .control:last-child button').click();

    await expect(page.locator('#mail-admin-managed-domains-chips .tag')).toHaveCount(2);
    await expect(page.locator('#mail-admin-managed-domains-chips')).toContainText('newdomain.example');

    const lastPut = await page.evaluate(() => window.__putCalls[window.__putCalls.length - 1]);
    expect(lastPut).toEqual(['newdomain.example', 'tx.wtf']);
    // Input is cleared after a successful add.
    await expect(page.locator('#mail-admin-add-domain-input')).toHaveValue('');
  });

  test('remove button on a chip PUTs the trimmed list', async ({ page }) => {
    await setupAdminUser(page);
    await installManagedDomainFakes(page, ['tx.wtf', 'atxcf.club']);
    await openMailAdminScreen(page);

    // Remove tx.wtf via its delete button.
    const txwtfTag = page.locator('#mail-admin-managed-domains-chips .tag', { hasText: 'tx.wtf' });
    await txwtfTag.locator('button.delete').click();

    await expect(page.locator('#mail-admin-managed-domains-chips .tag')).toHaveCount(1);
    await expect(page.locator('#mail-admin-managed-domains-chips')).toContainText('atxcf.club');

    const lastPut = await page.evaluate(() => window.__putCalls[window.__putCalls.length - 1]);
    expect(lastPut).toEqual(['atxcf.club']);
  });

  test('Import from MiaB button populates chips from importMailAdminDomains()', async ({ page }) => {
    await setupAdminUser(page);
    await installManagedDomainFakes(page, []);
    await openMailAdminScreen(page);

    await expect(page.locator('#mail-admin-managed-domains-chips')).toContainText('No domains');
    await page.click('#mail-admin-import-domains-btn');

    await expect(page.locator('#mail-admin-managed-domains-chips .tag')).toHaveCount(2);
    const importCount = await page.evaluate(() => window.__importCount);
    expect(importCount).toBe(1);
  });
});
