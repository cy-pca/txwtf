/**
 * The "Authorized Applications" panel on the Authorized Sessions screen.
 *
 * Consent is persisted so a returning user is not re-prompted on every
 * authorization -- that is what makes prompt=none possible, but it also means
 * a grant made once keeps working until it is withdrawn. This panel is where
 * it gets withdrawn, so what matters is that it is legible (an application
 * name and plain-English permissions, not a 32-character client_id and raw
 * scope tokens) and that revoking says what it will actually do.
 */
const { test, expect } = require('./fixtures');

const APPS = [
  {
    client_id: 'cvcpkg-client-id-0001',
    client_name: 'cvcpkg.org',
    scopes: ['openid', 'profile', 'email', 'groups'],
    granted_time: '2026-08-01T12:00:00+00:00',
  },
  {
    client_id: 'pkg-client-id-0002',
    client_name: 'pkg.tx.wtf',
    scopes: ['openid', 'offline_access'],
    granted_time: null,
  },
];

async function prepareAuthScreen(page, apps = APPS) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(
    () => typeof showScreen === 'function' && !!window.txwtfApi
  );

  await page.evaluate((rows) => {
    state.user = { id: 7, username: 'someone', email: 's@test.tx.wtf' };
    state.isLoggedIn = true;
    window.showNotification = window.showNotification || (() => {});
    window.__revoked = [];

    window.txwtfApi.listAuthorizedApps = async () => rows;
    window.txwtfApi.revokeAuthorizedApp = async (id) => {
      window.__revoked.push(id);
      return { client_id: id, revoked_tokens: 2 };
    };
    // The sessions table shares this screen and is not under test here.
    window.txwtfApi.getAuthSessions = async () => [];

    document.getElementById('screen-login').classList.add('is-hidden');
  }, apps);

  await page.evaluate(() => showScreen('auth'));
  await page.evaluate(() => loadAuthorizedApps());
}

test.describe('Authorized applications', () => {
  test('lists applications by name, not by client id', async ({ page }) => {
    await prepareAuthScreen(page);

    await expect(page.locator('#authorized-apps-content')).not.toHaveClass(
      /is-hidden/
    );
    const rows = page.locator('#authorized-apps-body tr');
    await expect(rows).toHaveCount(2);
    await expect(rows.nth(0)).toContainText('cvcpkg.org');
    await expect(rows.nth(1)).toContainText('pkg.tx.wtf');
    await expect(page.locator('#authorized-apps-body')).not.toContainText(
      'cvcpkg-client-id-0001'
    );
  });

  test('scopes are shown in plain English', async ({ page }) => {
    // "groups" and "offline_access" tell a user nothing about what they gave
    // away; the point of the panel is to make that decision informed.
    await prepareAuthScreen(page);
    const first = page.locator('#authorized-apps-body tr').nth(0);

    await expect(first).toContainText('Your email address');
    await expect(first).toContainText('Your group memberships');
    await expect(first).not.toContainText('offline_access');

    const second = page.locator('#authorized-apps-body tr').nth(1);
    await expect(second).toContainText('Access while you are away');
  });

  test('an unrecognised scope falls back to its raw name', async ({ page }) => {
    // Better to show something unfamiliar than to silently omit a permission
    // the user has actually granted.
    await prepareAuthScreen(page, [
      {
        client_id: 'x',
        client_name: 'odd app',
        scopes: ['openid', 'some_future_scope'],
        granted_time: null,
      },
    ]);
    await expect(page.locator('#authorized-apps-body')).toContainText(
      'some_future_scope'
    );
  });

  test('shows an empty state when nothing is authorized', async ({ page }) => {
    await prepareAuthScreen(page, []);
    await expect(page.locator('#authorized-apps-empty')).not.toHaveClass(
      /is-hidden/
    );
    await expect(page.locator('#authorized-apps-content')).toHaveClass(
      /is-hidden/
    );
  });

  test('revoking confirms first and says what will happen', async ({ page }) => {
    await prepareAuthScreen(page);
    const first = page.locator('#authorized-apps-body tr').nth(0);

    let message = '';
    page.once('dialog', (d) => {
      message = d.message();
      d.dismiss();
    });
    await first.getByText('Revoke').click();
    expect(await page.evaluate(() => window.__revoked)).toHaveLength(0);
    expect(message).toContain('cvcpkg.org');
    expect(message).toContain('signed out immediately');
  });

  test('confirming revokes that application only', async ({ page }) => {
    await prepareAuthScreen(page);

    page.once('dialog', (d) => d.accept());
    await page
      .locator('#authorized-apps-body tr')
      .nth(1)
      .getByText('Revoke')
      .click();

    expect(await page.evaluate(() => window.__revoked)).toEqual([
      'pkg-client-id-0002',
    ]);
  });

  test('a missing grant date does not render as Invalid Date', async ({ page }) => {
    await prepareAuthScreen(page);
    await expect(page.locator('#authorized-apps-body')).not.toContainText(
      'Invalid Date'
    );
  });

  test('the list refreshes after a revocation', async ({ page }) => {
    // A revoked application that stays on screen reads as a failed revoke.
    await prepareAuthScreen(page);
    await page.evaluate(() => {
      window.txwtfApi.listAuthorizedApps = async () =>
        window.__revoked.length ? [] : [{
          client_id: 'pkg-client-id-0002',
          client_name: 'pkg.tx.wtf',
          scopes: ['openid'],
          granted_time: null,
        }];
    });
    await page.evaluate(() => loadAuthorizedApps());
    await expect(page.locator('#authorized-apps-body tr')).toHaveCount(1);

    page.once('dialog', (d) => d.accept());
    await page.locator('#authorized-apps-body tr').nth(0).getByText('Revoke').click();

    await expect(page.locator('#authorized-apps-empty')).not.toHaveClass(/is-hidden/);
  });

  test('a failed listing surfaces the reason', async ({ page }) => {
    await prepareAuthScreen(page);
    await page.evaluate(() => {
      window.txwtfApi.listAuthorizedApps = async () => {
        throw new Error('service unavailable');
      };
    });
    await page.evaluate(() => loadAuthorizedApps());

    await expect(page.locator('#authorized-apps-loading')).toContainText(
      'service unavailable'
    );
    await expect(page.locator('#authorized-apps-content')).toHaveClass(/is-hidden/);
  });

  test('the panel loads with the sessions screen', async ({ page }) => {
    // It lives on the Authorized Sessions screen rather than behind its own
    // menu entry, so it has to be populated by that screen's loader.
    await page.goto('/app');
    await page.waitForSelector('#login-logo');
    await page.waitForFunction(
      () => typeof showScreen === 'function' && !!window.txwtfApi
    );
    await page.evaluate((rows) => {
      state.user = { id: 7, username: 'someone' };
      state.isLoggedIn = true;
      window.showNotification = window.showNotification || (() => {});
      window.txwtfApi.listAuthorizedApps = async () => rows;
      window.txwtfApi.getAuthSessions = async () => [];
      document.getElementById('screen-login').classList.add('is-hidden');
    }, APPS);

    // showScreen dispatches the loader; loadAuthorizedApps is not called here.
    await page.evaluate(() => showScreen('auth'));
    await expect(page.locator('#authorized-apps-body tr')).toHaveCount(2);
  });
});
