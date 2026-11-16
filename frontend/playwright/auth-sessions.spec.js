const { test, expect } = require('./fixtures');

/**
 * Helper to set up the app in a logged-in state
 */
async function setupLoggedInUser(page, { userId = 1001, username = 'testuser' } = {}) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(() => typeof showScreen === 'function' && window.txwtfApi);
  
  await page.evaluate(({ userId, username }) => {
    // Set up logged-in user state
    state.user = { id: userId, username, email: `${username}@test.tx.wtf`, email_verified: true };
    state.isLoggedIn = true;
    
    // Set up permission codes (basic user permissions)
    state.permissionCodes = {};
    state.userPermissions = [];
    
    window.refreshCurrentUser = async () => state.user;
    window.showNotification = window.showNotification || (() => {});
    
    // Hide login, show the app
    document.getElementById('screen-login').classList.add('is-hidden');
  }, { userId, username });
}

/**
 * Helper to mock auth sessions API with multiple sessions
 */
async function mockAuthSessionsApi(page, sessions = []) {
  await page.evaluate((sessions) => {
    // Track API calls
    window.__authSessionsCalls = [];
    window.__deactivateCalls = [];
    
    // Store sessions for manipulation
    window.__mockSessions = [...sessions];
    
    window.txwtfApi.getAuthSessions = async (verifiedOnly) => {
      window.__authSessionsCalls.push({ verifiedOnly });
      return window.__mockSessions;
    };
    
    window.txwtfApi.deactivateSession = async (uuid) => {
      window.__deactivateCalls.push(uuid);
      const session = window.__mockSessions.find(s => s.uuid === uuid);
      if (session) {
        session.active = false;
      }
      return { success: true };
    };
  }, sessions);
}

/**
 * Create a mock session object
 */
function createMockSession({
  uuid = `sess-${Date.now()}-${Math.random().toString(36).substring(2, 10)}`,
  user_id = 1001,
  created_time = new Date().toISOString(),
  expires_time = new Date(Date.now() + 24 * 60 * 60 * 1000).toISOString(), // 24h from now
  user_agent = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36',
  remote_addr = '192.168.1.100',
  active = true,
  geo_country_code = 'US',
  geo_country_name = 'United States',
  geo_city = 'Austin',
  geo_region = 'Texas',
} = {}) {
  return {
    uuid,
    user_id,
    created_time,
    expires_time,
    user_agent,
    remote_addr,
    active,
    geo_country_code,
    geo_country_name,
    geo_city,
    geo_region,
  };
}

test.describe('Auth Sessions Screen', () => {
  test('displays auth sessions after multiple logins', async ({ page }) => {
    // Over budget on the slower runner even at 180s: it renders and asserts
    // across a full multi-session list. Passes comfortably on the faster box,
    // which is exactly the runner-speed spread this lane has to tolerate --
    // budget for the slowest host, per test rather than globally.
    test.slow();
    await setupLoggedInUser(page);
    
    // Create mock sessions simulating multiple logins from different browsers/locations
    const sessions = [
      createMockSession({
        uuid: 'session-1-chrome-austin',
        user_agent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120.0.0.0',
        remote_addr: '192.168.1.100',
        geo_city: 'Austin',
        geo_country_code: 'US',
        geo_country_name: 'United States',
        created_time: new Date(Date.now() - 3600000).toISOString(), // 1 hour ago
      }),
      createMockSession({
        uuid: 'session-2-firefox-dallas',
        user_agent: 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15) Firefox/121.0',
        remote_addr: '10.0.0.50',
        geo_city: 'Dallas',
        geo_country_code: 'US',
        geo_country_name: 'United States',
        created_time: new Date(Date.now() - 7200000).toISOString(), // 2 hours ago
      }),
      createMockSession({
        uuid: 'session-3-safari-london',
        user_agent: 'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0) Safari/604.1',
        remote_addr: '203.0.113.45',
        geo_city: 'London',
        geo_country_code: 'GB',
        geo_country_name: 'United Kingdom',
        created_time: new Date(Date.now() - 86400000).toISOString(), // 1 day ago
      }),
    ];
    
    await mockAuthSessionsApi(page, sessions);
    
    // Navigate to auth sessions screen
    await page.evaluate(() => {
      showScreen('auth');
    });
    await page.waitForSelector('#screen-auth:not(.is-hidden)');
    
    // Wait for sessions to load
    await page.waitForSelector('#auth-sessions-table-body tr:not(:has-text("Loading"))');
    
    // Verify all sessions are displayed
    const tableBody = page.locator('#auth-sessions-table-body');
    const rows = tableBody.locator('tr');
    await expect(rows).toHaveCount(3);
    
    // Check that session UUIDs are visible
    await expect(tableBody).toContainText('session-1-chrome-austin');
    await expect(tableBody).toContainText('session-2-firefox-dallas');
    await expect(tableBody).toContainText('session-3-safari-london');
    
    // Check that user agents are displayed
    await expect(tableBody).toContainText('Chrome');
    await expect(tableBody).toContainText('Firefox');
    await expect(tableBody).toContainText('Safari');
    
    // Check that locations are displayed
    await expect(tableBody).toContainText('Austin');
    await expect(tableBody).toContainText('Dallas');
    await expect(tableBody).toContainText('London');
    
    // Check that all sessions show as Active
    const activeTags = tableBody.locator('.tag.is-success');
    await expect(activeTags).toHaveCount(3);
  });

  test('shows active and inactive session states', async ({ page }) => {
    await setupLoggedInUser(page);
    
    const sessions = [
      createMockSession({
        uuid: 'active-session',
        active: true,
        expires_time: new Date(Date.now() + 86400000).toISOString(), // Not expired
      }),
      createMockSession({
        uuid: 'deactivated-session',
        active: false,
        expires_time: new Date(Date.now() + 86400000).toISOString(), // Not expired but deactivated
      }),
      createMockSession({
        uuid: 'expired-session',
        active: true,
        expires_time: new Date(Date.now() - 3600000).toISOString(), // Expired 1 hour ago
      }),
    ];
    
    await mockAuthSessionsApi(page, sessions);
    
    await page.evaluate(() => {
      showScreen('auth');
    });
    await page.waitForSelector('#screen-auth:not(.is-hidden)');
    await page.waitForSelector('#auth-sessions-table-body tr:not(:has-text("Loading"))');
    
    const tableBody = page.locator('#auth-sessions-table-body');
    
    // Check for Active tag (green)
    await expect(tableBody.locator('.tag.is-success')).toHaveCount(1);
    
    // Check for Deactivated tag (red)
    await expect(tableBody.locator('.tag.is-danger')).toHaveCount(1);
    
    // Check for Expired tag (yellow/warning)
    await expect(tableBody.locator('.tag.is-warning')).toHaveCount(1);
    
    // Only active+not-expired session should have deactivate button
    const deactivateButtons = tableBody.locator('button:has-text("Deactivate")');
    await expect(deactivateButtons).toHaveCount(1);
  });

  test('shows empty state when no sessions exist', async ({ page }) => {
    await setupLoggedInUser(page);
    
    await mockAuthSessionsApi(page, []);
    
    await page.evaluate(() => {
      showScreen('auth');
    });
    await page.waitForSelector('#screen-auth:not(.is-hidden)');
    
    // Should show "No sessions found" message
    await expect(page.locator('#auth-sessions-table-body')).toContainText('No sessions found');
  });

  test('displays IP addresses correctly', async ({ page }) => {
    await setupLoggedInUser(page);
    
    const sessions = [
      createMockSession({
        uuid: 'session-with-forwarded-ip',
        remote_addr: '192.168.1.1, 10.0.0.1, 172.16.0.1', // X-Forwarded-For style
      }),
      createMockSession({
        uuid: 'session-with-single-ip',
        remote_addr: '203.0.113.50',
      }),
    ];
    
    await mockAuthSessionsApi(page, sessions);
    
    await page.evaluate(() => {
      showScreen('auth');
    });
    await page.waitForSelector('#screen-auth:not(.is-hidden)');
    await page.waitForSelector('#auth-sessions-table-body tr:not(:has-text("Loading"))');
    
    const tableBody = page.locator('#auth-sessions-table-body');
    
    // First IP from X-Forwarded-For chain should be displayed
    await expect(tableBody).toContainText('192.168.1.1');
    await expect(tableBody).toContainText('203.0.113.50');
  });

  test('displays country flags and location info', async ({ page }) => {
    await setupLoggedInUser(page);
    
    const sessions = [
      createMockSession({
        uuid: 'session-us',
        geo_country_code: 'US',
        geo_country_name: 'United States',
        geo_city: 'New York',
      }),
      createMockSession({
        uuid: 'session-de',
        geo_country_code: 'DE',
        geo_country_name: 'Germany',
        geo_city: 'Berlin',
      }),
      createMockSession({
        uuid: 'session-jp',
        geo_country_code: 'JP',
        geo_country_name: 'Japan',
        geo_city: 'Tokyo',
      }),
    ];
    
    await mockAuthSessionsApi(page, sessions);
    
    await page.evaluate(() => {
      showScreen('auth');
    });
    await page.waitForSelector('#screen-auth:not(.is-hidden)');
    await page.waitForSelector('#auth-sessions-table-body tr:not(:has-text("Loading"))');
    
    const tableBody = page.locator('#auth-sessions-table-body');
    
    // Check cities are displayed
    await expect(tableBody).toContainText('New York');
    await expect(tableBody).toContainText('Berlin');
    await expect(tableBody).toContainText('Tokyo');
    
    // Check countries are displayed
    await expect(tableBody).toContainText('United States');
    await expect(tableBody).toContainText('Germany');
    await expect(tableBody).toContainText('Japan');
  });

  test('calls API with correct parameters', async ({ page }) => {
    await setupLoggedInUser(page);
    
    await mockAuthSessionsApi(page, [
      createMockSession({ uuid: 'test-session' }),
    ]);
    
    await page.evaluate(() => {
      showScreen('auth');
    });
    await page.waitForSelector('#screen-auth:not(.is-hidden)');
    await page.waitForSelector('#auth-sessions-table-body tr:not(:has-text("Loading"))');
    
    // Verify API was called with verifiedOnly=false
    const calls = await page.evaluate(() => window.__authSessionsCalls);
    expect(calls.length).toBeGreaterThan(0);
    expect(calls[0].verifiedOnly).toBe(false);
  });

  test('back button returns to menu', async ({ page }) => {
    await setupLoggedInUser(page);
    
    await mockAuthSessionsApi(page, []);
    
    // Navigate to menu first, then auth, so browser back returns to menu
    await page.evaluate(() => { showScreen('menu'); });
    await page.waitForSelector('#screen-menu:not(.is-hidden)');

    await page.evaluate(() => {
      showScreen('auth');
    });
    await page.waitForSelector('#screen-auth:not(.is-hidden)');
    
    // Use browser back (back buttons were removed in favour of History API)
    await page.goBack();
    
    // Should return to menu screen
    await expect(page.locator('#screen-menu')).not.toHaveClass(/is-hidden/);
  });
});

test.describe('Session Deactivation', () => {
  test('deactivate button triggers confirmation and API call', async ({ page }) => {
    await setupLoggedInUser(page);
    
    const sessionUuid = 'session-to-deactivate-12345678';
    await mockAuthSessionsApi(page, [
      createMockSession({
        uuid: sessionUuid,
        active: true,
      }),
    ]);
    
    // Mock the confirm modal
    await page.evaluate(() => {
      window.__confirmModalCalled = false;
      window.__confirmCallback = null;
      window.showConfirmModal = (title, message, callback) => {
        window.__confirmModalCalled = true;
        window.__confirmCallback = callback;
        // Auto-confirm for testing
        callback();
      };
      
      window.showSuccess = window.showSuccess || (() => {});
    });
    
    await page.evaluate(() => {
      showScreen('auth');
    });
    await page.waitForSelector('#screen-auth:not(.is-hidden)');
    await page.waitForSelector('#auth-sessions-table-body button:has-text("Deactivate")');
    
    // Click deactivate button
    await page.click('#auth-sessions-table-body button:has-text("Deactivate")');
    
    // Wait for API call
    await page.waitForFunction(() => window.__deactivateCalls.length > 0);
    
    // Verify confirmation was shown
    const confirmCalled = await page.evaluate(() => window.__confirmModalCalled);
    expect(confirmCalled).toBe(true);
    
    // Verify deactivate API was called with correct UUID
    const deactivateCalls = await page.evaluate(() => window.__deactivateCalls);
    expect(deactivateCalls).toContain(sessionUuid);
  });
});
