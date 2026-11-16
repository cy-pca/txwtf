const { test, expect } = require('./fixtures');

async function openAdminSettingsTab(page) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(() => typeof showSettingsTab === 'function' && window.txwtfApi);
  await page.evaluate(() => {
    state.user = state.user || { id: 900, username: 'playwright-admin' };
    window.refreshCurrentUser = async () => state.user;
    window.showNotification = window.showNotification || (() => {});
    document.querySelectorAll('.screen').forEach(screen => screen.classList.add('is-hidden'));
    document.getElementById('screen-login').classList.add('is-hidden');
    const settingsScreen = document.getElementById('screen-settings');
    settingsScreen.classList.remove('is-hidden');
    document.getElementById('settings-tab-main').classList.remove('is-hidden');
    document.getElementById('settings-content-main').classList.remove('is-hidden');
    showSettingsTab('main');
  });
}

test.describe('Admin site settings', () => {
  test('sends admin group updates through the API helper', async ({ page }) => {
    await openAdminSettingsTab(page);
    await page.evaluate(() => {
      window.__savedAdminGroups = [];
      window.txwtfApi.setAdminGroup = async (value) => {
        window.__savedAdminGroups.push(value);
      };
    });

    await page.fill('#setting-admin-group', 'ops-team');
    await page.click('#btn-save-admin-group');

    await page.waitForFunction(() => window.__savedAdminGroups.includes('ops-team'));
    await expect(page.locator('#setting-admin-group')).toHaveValue('ops-team');
  });

  test('coerces numeric settings before persisting', async ({ page }) => {
    await openAdminSettingsTab(page);
    await page.evaluate(() => {
      window.__passwordLengths = [];
      window.txwtfApi.setPasswordMinLength = async (value) => {
        window.__passwordLengths.push(value);
      };
    });

    await page.fill('#setting-password-min-length', '18');
    await page.click('#btn-save-password-min-length');

    await page.waitForFunction(() => window.__passwordLengths.includes(18));
  });
});
