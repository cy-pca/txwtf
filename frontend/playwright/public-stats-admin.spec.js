/**
 * Site Settings -> Public Stats: what /stats/public shows (TA7 of
 * docs/roadmap/TRAFFIC_ANALYTICS.md, section 8), read with
 * TrafficPublicStatsGet and set with TrafficPublicStatsSet. As in
 * traffic-admin.spec.js, window.txwtfApi is stubbed.
 */
const { test, expect } = require('./fixtures');

const CONFIG = {
  enabled: true,
  hidden_sections: ['daily'],
  min_clients: 10,
  max_countries: 12,
  sections: ['rates', 'live', 'countries', 'daily'],
  distinct_clients: 'valkey',
};

async function preparePublicStats(page, { perms = ['get', 'set'], config = CONFIG } = {}) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(
    () => typeof showSettingsTab === 'function' && window.txwtfApi
  );

  await page.evaluate(
    ({ perms, config }) => {
      state.user = { id: 902, username: 'stats_admin', email: 's@test.tx.wtf' };
      state.isLoggedIn = true;
      state.permissionCodes = { TrafficPublicStatsGet: 381, TrafficPublicStatsSet: 382 };
      state.userPermissions = [
        ...(perms.includes('get') ? [381] : []),
        ...(perms.includes('set') ? [382] : []),
      ];
      window.__calls = { get: 0, put: [] };
      window.__config = config;
      window.txwtfApi.getPublicStatsConfig = async () => {
        window.__calls.get += 1;
        return window.__config;
      };
      window.txwtfApi.updatePublicStatsConfig = async (body) => {
        window.__calls.put.push(body);
        if (window.__putError) throw window.__putError;
        window.__config = { ...window.__config, ...body };
        return window.__config;
      };
      document.getElementById('screen-login').classList.add('is-hidden');
      updateSettingsButtonVisibility();
    },
    { perms, config }
  );
}

async function openTab(page) {
  await page.evaluate(() => showSettingsTab('public-stats'));
  await expect(page.locator('#settings-content-public-stats')).not.toHaveClass(/is-hidden/);
}

test.describe('Public stats settings', () => {
  test('the tab is gated on TrafficPublicStatsGet or Set', async ({ page }) => {
    await preparePublicStats(page, { perms: [] });
    await expect(page.locator('#settings-tab-public-stats')).toHaveClass(/is-hidden/);
    await page.evaluate(() => showSettingsTab('public-stats'));
    expect(await page.evaluate(() => window.__calls.get)).toBe(0);

    await page.evaluate(() => {
      state.userPermissions = [381];
      updateSettingsButtonVisibility();
    });
    await expect(page.locator('#settings-tab-public-stats')).not.toHaveClass(/is-hidden/);
  });

  test('the form shows the settings', async ({ page }) => {
    await preparePublicStats(page);
    await openTab(page);

    await expect(page.locator('#public-stats-enabled')).toBeChecked();
    const section = (name) => page.locator(`#public-stats-sections input[data-section="${name}"]`);
    await expect(section('rates')).toBeChecked();
    await expect(section('live')).toBeChecked();
    await expect(section('countries')).toBeChecked();
    await expect(section('daily')).not.toBeChecked();
    await expect(page.locator('#public-stats-min-clients')).toHaveValue('10');
    await expect(page.locator('#public-stats-max-countries')).toHaveValue('12');
    await expect(page.locator('#public-stats-distinct-clients')).toContainText('Valkey');
    await expect(page.locator('#public-stats-save')).toBeEnabled();
  });

  test('saving sends the whole setting', async ({ page }) => {
    await preparePublicStats(page);
    await openTab(page);
    await expect(page.locator('#public-stats-min-clients')).toHaveValue('10');

    await page.locator('#public-stats-enabled').uncheck();
    await page.locator('#public-stats-sections input[data-section="live"]').uncheck();
    await page.locator('#public-stats-sections input[data-section="daily"]').check();
    await page.fill('#public-stats-min-clients', '25');
    await page.fill('#public-stats-max-countries', '5');
    await page.click('#public-stats-save');

    await expect.poll(() => page.evaluate(() => window.__calls.put.length)).toBe(1);
    expect(await page.evaluate(() => window.__calls.put[0])).toEqual({
      enabled: false,
      hidden_sections: ['live'],
      min_clients: 25,
      max_countries: 5,
    });
    // Read back after saving.
    await expect.poll(() => page.evaluate(() => window.__calls.get)).toBe(2);
    await expect(page.locator('#public-stats-enabled')).not.toBeChecked();
  });

  test('read-only without TrafficPublicStatsSet', async ({ page }) => {
    await preparePublicStats(page, {
      perms: ['get'],
      config: { ...CONFIG, distinct_clients: 'local' },
    });
    await openTab(page);
    await expect(page.locator('#public-stats-min-clients')).toHaveValue('10');
    await expect(page.locator('#public-stats-save')).toBeDisabled();
    await expect(page.locator('#public-stats-enabled')).toBeDisabled();
    await expect(page.locator('#public-stats-distinct-clients')).toContainText('memory');
  });
});
