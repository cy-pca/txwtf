const { test, expect } = require('./fixtures');

// Regression coverage for the Users directory screen.
//
// Bug: the JS `loadUsers()` renders profile cards into an element with id
// `users-grid`, but the HTML had been reverted to an old <table> layout whose
// container was `users-table-body`. With no `#users-grid` present, `loadUsers`
// returned early and the static "Loading..." placeholder never cleared, so the
// directory was stuck on "Loading..." forever.
//
// These tests run against the static server (no backend) and stub the API
// client so we can assert the grid populates from a known user list.

const SAMPLE_USERS = [
  {
    id: 11,
    username: 'copilot',
    name: 'Microslop Clippy',
    email: 'copilot@example.com',
    avatar_url: '',
    enabled: true,
    is_admin: false,
    created_time: '2026-05-25T00:00:00Z',
    last_login: '2026-06-26T00:00:00Z',
    post_count: 3,
    view_count: 42,
    engagement_score: '12.50',
    is_monetized: false,
  },
  {
    id: 12,
    username: 'janus_media',
    name: 'Janus Media',
    email: 'press@janus.example',
    avatar_url: '',
    enabled: true,
    is_admin: false,
    created_time: '2026-01-01T00:00:00Z',
    last_login: '2026-06-26T00:00:00Z',
    post_count: 99,
    view_count: 9001,
    engagement_score: '420.00',
    is_monetized: true,
  },
];

async function openUsersScreen(page, { users = SAMPLE_USERS } = {}) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(
    () => typeof loadUsers === 'function' && window.txwtfApi
  );

  // Install API stubs and an admin user, then reveal + load the screen.
  await page.evaluate((usersArg) => {
    state.user = state.user || {};
    state.user.id = 1;
    state.user.username = 'playwright-admin';
    state.user.is_admin = true;

    window.showNotification = window.showNotification || (() => {});

    // Same object instance backs both `api` and `window.txwtfApi`.
    window.txwtfApi.getUsersPaginated = async () => ({
      users: usersArg,
      total_count: usersArg.length,
      limit: 50,
      offset: 0,
    });
    window.txwtfApi.getGroups = async () => [];

    document
      .querySelectorAll('.screen')
      .forEach((screen) => screen.classList.add('is-hidden'));
    document.getElementById('screen-users').classList.remove('is-hidden');
  }, users);

  await page.evaluate(() => loadUsers());
}

test.describe('Users directory screen', () => {
  test('renders a card grid instead of staying on "Loading..."', async ({ page }) => {
    await openUsersScreen(page);

    const grid = page.locator('#users-grid');
    await expect(grid).toHaveCount(1);

    // Cards appear and the loading placeholder is gone.
    const cards = grid.locator('.profile-card-container');
    await expect(cards).toHaveCount(SAMPLE_USERS.length);
    await expect(grid).not.toContainText('Loading...');

    // Each user's display name is shown.
    await expect(grid).toContainText('Microslop Clippy');
    await expect(grid).toContainText('Janus Media');
  });

  test('shows an empty-state message when no users are returned', async ({ page }) => {
    await openUsersScreen(page, { users: [] });

    const grid = page.locator('#users-grid');
    await expect(grid).toHaveCount(1);
    await expect(grid.locator('.profile-card-container')).toHaveCount(0);
    await expect(grid).not.toContainText('Loading...');
    await expect(grid).toContainText('No users found');
  });

  test('cards link to the corresponding user profile', async ({ page }) => {
    await openUsersScreen(page);

    const cards = page.locator('#users-grid .profile-card-container');
    await expect(cards.first()).toHaveAttribute('data-user-id', '11');
    await expect(cards.nth(1)).toHaveAttribute('data-user-id', '12');
  });
});
