const { test, expect } = require('./fixtures');

test.describe('Login UX additions', () => {
  test('eye icon toggles password visibility', async ({ page }) => {
    await page.goto('/app');

    const input = page.locator('#login-password');
    const toggle = page.locator('#login-password-toggle');
    const icon = toggle.locator('i');

    await expect(input).toHaveAttribute('type', 'password');
    await expect(icon).toHaveClass(/fa-eye(\s|$)/);

    await toggle.click();
    await expect(input).toHaveAttribute('type', 'text');
    await expect(icon).toHaveClass(/fa-eye-slash/);

    await toggle.click();
    await expect(input).toHaveAttribute('type', 'password');
    await expect(icon).toHaveClass(/fa-eye(\s|$)/);
  });

  test('forgot-password link opens the reset modal in request step', async ({ page }) => {
    await page.goto('/app');

    const modal = page.locator('#forgot-password-modal');
    await expect(modal).not.toHaveClass(/is-active/);

    await page.locator('#forgot-password-link').click();

    await expect(modal).toHaveClass(/is-active/);
    await expect(page.locator('#forgot-password-step-request')).not.toHaveClass(/is-hidden/);
    await expect(page.locator('#forgot-password-step-confirm')).toHaveClass(/is-hidden/);
    await expect(page.locator('#forgot-password-email')).toBeVisible();
  });

  test('forgot-password pre-fills email from login form', async ({ page }) => {
    await page.goto('/app');

    await page.locator('#login-username').fill('someone@example.com');
    await page.locator('#forgot-password-link').click();

    await expect(page.locator('#forgot-password-email')).toHaveValue('someone@example.com');
  });
});
