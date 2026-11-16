const { test, expect } = require('./fixtures');

/**
 * Playwright tests for the Federation trust-dashboard admin screen.
 *
 * The screen surfaces the /admin/federation/{settings,dashboard,peers,trust}
 * endpoints (FederationAdmin permission) plus /admin/cluster/nodes so an
 * operator can see the web of trust, peer domains and cluster health without
 * shelling into a container. API calls are stubbed so the specs run headless
 * without a live backend.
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
    state.permissionCodes = { 'FederationAdmin': 42, 'StatsJobView': 43 };
    state.userPermissions = Object.values(state.permissionCodes);
    window.showNotification = window.showNotification || (() => {});
    document.getElementById('screen-login').classList.add('is-hidden');
    if (typeof updateSettingsButtonVisibility === 'function') {
      try { updateSettingsButtonVisibility(); } catch (_) {}
    }
  });
}

async function installFederationFakes(page, overrides = {}) {
  await page.evaluate((ov) => {
    window.txwtfApi.getFederationSettings = async () => ({
      enabled: true,
      local_domain: 'tx.wtf',
      peering_policy: 'open',
      key_id: 'k1',
    });
    window.txwtfApi.getFederationDashboard = async () => ({
      total_peers: 3,
      by_status: { active: 2, pending: 1 },
      trusted_peers: 2,
      average_effective_trust: '0.72',
      trust_edges: 4,
    });
    window.txwtfApi.getFederationPeers = async () => ({
      total: 2,
      peers: [
        {
          domain: 'alpha.example',
          status: 'active',
          effective_trust: '0.90',
          passes_gate: true,
          behavior: { uptime_ratio: '0.99', avg_latency_ms: 120 },
        },
        {
          domain: 'beta.example',
          status: 'pending',
          effective_trust: '0.20',
          passes_gate: false,
          behavior: { uptime_ratio: '0.50', avg_latency_ms: 800 },
        },
      ],
    });
    window.txwtfApi.getFederationTrustEdges = async () => ({
      total: 1,
      edges: [
        { from_domain: 'tx.wtf', to_domain: 'alpha.example', asserted_trust: '0.85' },
      ],
    });
    window.txwtfApi.getClusterNodes = async () => (ov.clusterNodes || {
      cluster_enabled: true,
      this_node: 'node-a',
      nodes: [
        { node_id: 'node-a', region: 'us', version: 'v1', role_flags: 'web', is_leader: true, status: 'online', live: true, last_heartbeat: '2026-07-01T00:00:00Z' },
        { node_id: 'node-b', region: 'eu', version: 'v1', role_flags: 'web', is_leader: false, status: 'online', live: false, last_heartbeat: '2026-07-01T00:00:00Z' },
      ],
    });
  }, overrides);
}

test.describe('Federation admin dashboard', () => {
  test('menu button is visible for FederationAdmin', async ({ page }) => {
    await setupAdminUser(page);
    const btn = page.locator('#menu-federation-admin-btn');
    await expect(btn).not.toHaveClass(/is-hidden/);
  });

  test('menu button is hidden without FederationAdmin', async ({ page }) => {
    await page.goto('/app');
    await page.waitForSelector('#login-logo');
    await page.waitForFunction(() => typeof showScreen === 'function' && !!window.txwtfApi);
    await page.evaluate(() => {
      state.user = { id: 2, username: 'nobody' };
      state.isLoggedIn = true;
      state.permissionCodes = { 'FederationAdmin': 42 };
      state.userPermissions = []; // no permissions granted
      if (typeof updateSettingsButtonVisibility === 'function') {
        try { updateSettingsButtonVisibility(); } catch (_) {}
      }
    });
    await expect(page.locator('#menu-federation-admin-btn')).toHaveClass(/is-hidden/);
  });

  test('renders summary cards and status banner', async ({ page }) => {
    await setupAdminUser(page);
    await installFederationFakes(page);
    await page.evaluate(() => showScreen('federation-admin'));
    await page.waitForSelector('#screen-federation-admin:not(.is-hidden)');

    await expect(page.locator('#federation-admin-status')).toContainText('Federation enabled');
    await expect(page.locator('#federation-admin-status')).toContainText('tx.wtf');

    const cards = page.locator('#federation-admin-summary .box');
    await expect(cards).toHaveCount(4);
    await expect(page.locator('#federation-admin-summary')).toContainText('72.0%');
  });

  test('renders peer rows with status and trust tags', async ({ page }) => {
    await setupAdminUser(page);
    await installFederationFakes(page);
    await page.evaluate(() => showScreen('federation-admin'));
    await page.waitForSelector('#screen-federation-admin:not(.is-hidden)');

    const rows = page.locator('#federation-admin-peers-body tr');
    await expect(rows).toHaveCount(2);
    await expect(page.locator('#federation-admin-peers-body')).toContainText('alpha.example');
    await expect(page.locator('#federation-admin-peers-body')).toContainText('beta.example');
    await expect(page.locator('#federation-admin-peers-body')).toContainText('90.0%');
  });

  test('renders trust edges', async ({ page }) => {
    await setupAdminUser(page);
    await installFederationFakes(page);
    await page.evaluate(() => showScreen('federation-admin'));
    await page.waitForSelector('#screen-federation-admin:not(.is-hidden)');

    const rows = page.locator('#federation-admin-edges-body tr');
    await expect(rows).toHaveCount(1);
    await expect(page.locator('#federation-admin-edges-body')).toContainText('alpha.example');
    await expect(page.locator('#federation-admin-edges-body')).toContainText('85.0%');
  });

  test('renders cluster nodes with leader and this-node markers', async ({ page }) => {
    await setupAdminUser(page);
    await installFederationFakes(page);
    await page.evaluate(() => showScreen('federation-admin'));
    await page.waitForSelector('#screen-federation-admin:not(.is-hidden)');

    const cluster = page.locator('#federation-admin-cluster');
    await expect(cluster).toContainText('node-a');
    await expect(cluster).toContainText('leader');
    await expect(cluster).toContainText('this node');
    await expect(cluster).toContainText('stale'); // node-b is not live
  });

  test('shows single-node notice when cluster mode disabled', async ({ page }) => {
    await setupAdminUser(page);
    await installFederationFakes(page, { clusterNodes: { cluster_enabled: false, this_node: 'node-a', nodes: [] } });
    await page.evaluate(() => showScreen('federation-admin'));
    await page.waitForSelector('#screen-federation-admin:not(.is-hidden)');
    await expect(page.locator('#federation-admin-cluster')).toContainText('single-node');
  });
});
