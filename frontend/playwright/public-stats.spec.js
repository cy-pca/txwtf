/**
 * The public traffic figures page (TA7 of docs/roadmap/TRAFFIC_ANALYTICS.md,
 * section 8): /app/public-stats draws GET /stats/public for a logged-out
 * visitor, and the login screen links to it.
 */
const { test, expect } = require('./fixtures');

test.describe('public traffic figures', () => {
  test('a logged-out visitor sees the figures', async ({ page }) => {
    const response = page.waitForResponse(r => r.url().endsWith('/stats/public'));
    await page.goto('/app/public-stats');
    expect((await response).status()).toBe(200);
    const root = page.locator('#public-stats-root');
    await expect(root).toContainText('Site traffic');
    await expect(root).toContainText('Requests per second');
    await expect(root).toContainText('Users online');
    await expect(root).toContainText('Where requests come from');
    await expect(root).toContainText('Requests per day');
    await expect(page.locator('#screen-login')).toBeHidden();
  });

  test('the login screen links to it', async ({ page }) => {
    await page.goto('/app');
    await page.waitForSelector('#login-logo');
    await page.getByRole('link', { name: 'Site traffic' }).click();
    await expect(page).toHaveURL(/\/app\/public-stats$/);
    await expect(page.locator('#public-stats-root')).toContainText('Requests per second');
  });
});
