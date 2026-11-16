const { test, expect } = require('./fixtures');

async function visitApp(page) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(() => window.txwtfApi && typeof window.showRegisterModal === 'function');
}

async function openRegisterModal(page, inviteEnabled) {
  await page.evaluate((enabled) => {
    window.txwtfApi.getInviteMode = async () => ({ invite_only: enabled });
  }, inviteEnabled);
  const registerButton = page.locator('#screen-login').getByRole('button', { name: /register/i });
  await registerButton.click();
  const modal = page.locator('#register-modal');
  await expect(modal).toHaveClass(/is-active/);
  return modal;
}

test.describe('Registration modal', () => {
  test('shows base fields and invite code as optional when codes not required', async ({ page }) => {
    await visitApp(page);
    await openRegisterModal(page, false);

    await expect(page.locator('#register-username')).toBeVisible();
    await expect(page.locator('#register-email')).toBeVisible();
    await expect(page.locator('#register-name')).toBeVisible();
    await expect(page.locator('#register-password')).toBeVisible();
    await expect(page.locator('#register-password-verify')).toBeVisible();
    
    // Invite code field is always visible now
    await expect(page.locator('#register-invite-code-field')).toBeVisible();
    await expect(page.locator('#register-invite-code')).toBeVisible();
    
    // When optional, the "(optional)" label should be visible
    await expect(page.locator('#register-invite-code-optional')).toBeVisible();
    await expect(page.locator('#register-invite-code-help')).toContainText('Have an invite code');
  });

  test('marks invite code as required when invite-only mode is on', async ({ page }) => {
    await visitApp(page);
    await openRegisterModal(page, true);

    await expect(page.locator('#register-invite-code-field')).toBeVisible();
    await expect(page.locator('#register-invite-code')).toBeVisible();
    
    // When required, the "(optional)" label should be hidden
    await expect(page.locator('#register-invite-code-optional')).toHaveClass(/is-hidden/);
    await expect(page.locator('#register-invite-code-help')).toContainText('required');
  });
});
