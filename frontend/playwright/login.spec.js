const { test, expect } = require('./fixtures');

test.describe('Login screen smoke tests', () => {
  test('renders the primary login controls', async ({ page }) => {
    await page.goto('/app');

    await expect(page.locator('#login-logo')).toBeVisible();
    await expect(page.locator('#login-site-title')).toContainText(/tx\.wtf/i);
    await expect(page.locator('#login-username')).toBeVisible();
    await expect(page.locator('#login-password')).toBeVisible();
    await expect(page.locator('#login-btn')).toHaveText(/login/i);
  });

  test('expands the advanced options drawer', async ({ page }) => {
    await page.goto('/app');

    const advancedPane = page.locator('#login-advanced-options');
    await expect(advancedPane).toHaveClass(/is-hidden/);

    await page.locator('#login-advanced-text').click();
    await expect(advancedPane).not.toHaveClass(/is-hidden/);
  });
});
