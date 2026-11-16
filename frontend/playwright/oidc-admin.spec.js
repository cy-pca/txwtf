/**
 * OIDC relying-party client administration screen.
 *
 * Registration used to be CLI-only, so onboarding a relying party needed shell
 * access to the database host. This screen drives /admin/oidc/clients instead.
 *
 * The behaviour worth pinning is about the secret: it exists in the API
 * response and nowhere else, because only a werkzeug hash is stored. So the UI
 * has to show it once, loudly, and must not pretend a public client has one.
 *
 * Following the house pattern for this suite: stub window.txwtfApi (the same
 * object instance backs `api`) rather than faking state and hoping, because an
 * unstubbed call 401s and the logout cascade re-hides the whole screen.
 */
const { test, expect } = require('./fixtures');

const CONFIDENTIAL = {
  client_id: 'conf-client-id-123',
  client_name: 'cvcpkg.org',
  redirect_uris: ['https://cvcpkg.org/admin/oidc/callback'],
  allowed_scopes: ['openid', 'profile', 'email', 'groups'],
  is_confidential: true,
  post_logout_redirect_uris: [],
  backchannel_logout_uri: 'https://cvcpkg.org/oidc/backchannel-logout',
};

const PUBLIC_CLIENT = {
  client_id: 'public-client-id-456',
  client_name: 'mobile app',
  redirect_uris: ['app.txwtf:/callback'],
  allowed_scopes: ['openid', 'profile'],
  is_confidential: false,
  post_logout_redirect_uris: [],
};

async function prepareOidcAdmin(page, clients = [CONFIDENTIAL, PUBLIC_CLIENT]) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(
    () => typeof showScreen === 'function' && window.txwtfApi
  );

  await page.evaluate((rows) => {
    state.user = { id: 900, username: 'oidc_admin', email: 'a@test.tx.wtf' };
    state.isLoggedIn = true;
    state.permissionCodes = { OIDCClientAdmin: 363 };
    state.userPermissions = [363];
    window.showNotification = window.showNotification || (() => {});
    window.__rotated = [];
    window.__deleted = [];
    window.__registered = [];

    window.txwtfApi.listOidcClients = async () => rows;
    window.txwtfApi.registerOidcClient = async (
      name, uris, scopes, isConfidential, backchannel
    ) => {
      window.__registered.push({
        name, uris, scopes, isConfidential, backchannel: backchannel ?? null,
      });
      return {
        client_id: 'new-client-id',
        client_secret: isConfidential ? 'brand-new-secret-value' : null,
        client_name: name,
        is_confidential: isConfidential,
      };
    };
    window.txwtfApi.rotateOidcClientSecret = async (id) => {
      window.__rotated.push(id);
      return { client_id: id, client_secret: 'rotated-secret-value' };
    };
    window.txwtfApi.deleteOidcClient = async (id) => {
      window.__deleted.push(id);
      return { client_id: id, deleted: true };
    };

    document.getElementById('screen-login').classList.add('is-hidden');
  }, clients);

  await page.evaluate(() => showScreen('oidc-admin'));
  await page.evaluate(() => loadOidcAdminScreen());
}

test.describe('OIDC client admin screen', () => {
  test('the menu entry is gated on OIDCClientAdmin', async ({ page }) => {
    // Registering a relying party lets it ask other users for consent under
    // this provider's name, so it is not an ordinary-user action.
    await page.goto('/app');
    await page.waitForSelector('#login-logo');
    await page.waitForFunction(() => typeof showScreen === 'function');

    await page.evaluate(() => {
      state.user = { id: 2, username: 'nobody' };
      state.isLoggedIn = true;
      state.permissionCodes = { OIDCClientAdmin: 363 };
      state.userPermissions = [];
      updateSettingsButtonVisibility();
    });
    await expect(page.locator('#menu-oidc-admin-btn')).toHaveClass(/is-hidden/);

    await page.evaluate(() => {
      state.userPermissions = [363];
      updateSettingsButtonVisibility();
    });
    await expect(page.locator('#menu-oidc-admin-btn')).not.toHaveClass(/is-hidden/);
  });

  test('lists registered clients', async ({ page }) => {
    await prepareOidcAdmin(page);

    await expect(page.locator('#oidc-admin-content')).not.toHaveClass(/is-hidden/);
    const rows = page.locator('#oidc-admin-body tr');
    await expect(rows).toHaveCount(2);
    await expect(page.locator('#oidc-admin-body')).toContainText('cvcpkg.org');
    await expect(page.locator('#oidc-admin-body')).toContainText(
      'https://cvcpkg.org/admin/oidc/callback'
    );
  });

  test('shows the empty state when nothing is registered', async ({ page }) => {
    await prepareOidcAdmin(page, []);
    await expect(page.locator('#oidc-admin-empty')).not.toHaveClass(/is-hidden/);
    await expect(page.locator('#oidc-admin-content')).toHaveClass(/is-hidden/);
  });

  test('a public client is not offered a secret rotation', async ({ page }) => {
    // A public client has no secret by design -- it authenticates as method
    // "none" and relies on PKCE. Offering a button that can only fail would be
    // worse than not offering one.
    await prepareOidcAdmin(page);
    const rows = page.locator('#oidc-admin-body tr');

    await expect(rows.nth(0)).toContainText('Rotate secret');
    await expect(rows.nth(1)).not.toContainText('Rotate secret');
    await expect(rows.nth(1)).toContainText('public');
  });

  test('registering a confidential client reveals the secret once', async ({ page }) => {
    await prepareOidcAdmin(page);

    await page.click('#oidc-admin-register-btn');
    await expect(page.locator('#register-oidc-client-modal')).toHaveClass(/is-active/);

    await page.fill('#oidc-register-name', 'pkg.tx.wtf');
    await page.fill('#oidc-register-redirect-uris', 'https://pkg.tx.wtf/oauth/callback');
    await page.click('#oidc-register-submit-btn');

    await expect(page.locator('#oidc-secret-modal')).toHaveClass(/is-active/);
    await expect(page.locator('#oidc-secret-value')).toHaveValue('brand-new-secret-value');

    const sent = await page.evaluate(() => window.__registered);
    expect(sent).toHaveLength(1);
    expect(sent[0].name).toBe('pkg.tx.wtf');
    expect(sent[0].uris).toEqual(['https://pkg.tx.wtf/oauth/callback']);
    expect(sent[0].isConfidential).toBe(true);
  });

  test('multiple redirect URIs are split by line', async ({ page }) => {
    await prepareOidcAdmin(page);
    await page.click('#oidc-admin-register-btn');
    await page.fill('#oidc-register-name', 'multi');
    await page.fill(
      '#oidc-register-redirect-uris',
      'https://a.example/cb\nhttps://b.example/cb\n\n'
    );
    await page.click('#oidc-register-submit-btn');

    const sent = await page.evaluate(() => window.__registered);
    expect(sent[0].uris).toEqual([
      'https://a.example/cb',
      'https://b.example/cb',
    ]);
  });

  test('a public client registration shows no secret modal', async ({ page }) => {
    await prepareOidcAdmin(page);
    await page.click('#oidc-admin-register-btn');
    await page.fill('#oidc-register-name', 'spa');
    await page.fill('#oidc-register-redirect-uris', 'https://spa.example/cb');
    await page.check('#oidc-register-public');
    await page.click('#oidc-register-submit-btn');

    const sent = await page.evaluate(() => window.__registered);
    expect(sent[0].isConfidential).toBe(false);
    await expect(page.locator('#oidc-secret-modal')).not.toHaveClass(/is-active/);
  });

  test('registration requires a name and a redirect URI', async ({ page }) => {
    // A client with no redirect_uri could never complete a flow, so this is
    // caught before the round trip.
    await prepareOidcAdmin(page);
    await page.click('#oidc-admin-register-btn');
    await page.click('#oidc-register-submit-btn');

    await expect(page.locator('#oidc-register-error')).not.toHaveClass(/is-hidden/);
    const sent = await page.evaluate(() => window.__registered);
    expect(sent).toHaveLength(0);
  });

  test('dismissing the secret modal clears the secret from the DOM', async ({ page }) => {
    await prepareOidcAdmin(page);
    await page.evaluate(() => showOidcSecretModal('some-id', 'super-secret'));
    await expect(page.locator('#oidc-secret-value')).toHaveValue('super-secret');

    await page.evaluate(() => closeOidcSecretModal());
    await expect(page.locator('#oidc-secret-value')).toHaveValue('');
  });

  test('rotation confirms first, then shows the new secret', async ({ page }) => {
    await prepareOidcAdmin(page);
    const row = page.locator('#oidc-admin-body tr').nth(0);

    // Decline first: rotation breaks the relying party until it is
    // redeployed, so it must not fire on a stray click.
    let message = '';
    page.once('dialog', (d) => {
      message = d.message();
      d.dismiss();
    });
    await row.getByText('Rotate secret').click();
    expect(await page.evaluate(() => window.__rotated)).toHaveLength(0);
    expect(message).toContain('cvcpkg.org');
    expect(message).toContain('stops working immediately');
    // Rotation also revokes, so the dialog has to say so -- an operator who
    // thinks it only swaps the credential will not expect users to be signed
    // out.
    expect(message).toContain('revoked');
    expect(message).toContain('signed out');

    page.once('dialog', (d) => d.accept());
    await row.getByText('Rotate secret').click();
    expect(await page.evaluate(() => window.__rotated)).toEqual([
      CONFIDENTIAL.client_id,
    ]);
    await expect(page.locator('#oidc-secret-value')).toHaveValue('rotated-secret-value');
  });

  test('deletion confirms first and warns that tokens are revoked', async ({ page }) => {
    await prepareOidcAdmin(page);
    const row = page.locator('#oidc-admin-body tr').nth(0);

    let message = '';
    page.once('dialog', (d) => {
      message = d.message();
      d.dismiss();
    });
    await row.getByText('Delete').click();
    expect(await page.evaluate(() => window.__deleted)).toHaveLength(0);
    expect(message).toContain('cvcpkg.org');
    expect(message).toContain('revoked');

    page.once('dialog', (d) => d.accept());
    await row.getByText('Delete').click();
    expect(await page.evaluate(() => window.__deleted)).toEqual([
      CONFIDENTIAL.client_id,
    ]);
  });

  test('deleting the right row when a public client is listed too', async ({ page }) => {
    // The public row has one fewer button, so an index-based handler would
    // delete the wrong client here.
    await prepareOidcAdmin(page);

    page.once('dialog', (d) => d.accept());
    await page.locator('#oidc-admin-body tr').nth(1).getByText('Delete').click();
    expect(await page.evaluate(() => window.__deleted)).toEqual([
      PUBLIC_CLIENT.client_id,
    ]);
  });

  test('the register modal closes without registering anything', async ({ page }) => {
    await prepareOidcAdmin(page);
    await page.click('#oidc-admin-register-btn');
    await expect(page.locator('#register-oidc-client-modal')).toHaveClass(/is-active/);

    await page.evaluate(() => closeRegisterOidcClientModal());
    await expect(page.locator('#register-oidc-client-modal')).not.toHaveClass(/is-active/);
    expect(await page.evaluate(() => window.__registered)).toHaveLength(0);
  });

  test('reopening the register modal does not keep the previous input', async ({ page }) => {
    // Otherwise a half-finished registration is silently carried into the
    // next one, and the operator registers a client they did not intend.
    await prepareOidcAdmin(page);
    await page.click('#oidc-admin-register-btn');
    await page.fill('#oidc-register-name', 'abandoned');
    await page.fill('#oidc-register-redirect-uris', 'https://abandoned.example/cb');
    await page.evaluate(() => closeRegisterOidcClientModal());

    await page.click('#oidc-admin-register-btn');
    await expect(page.locator('#oidc-register-name')).toHaveValue('');
    await expect(page.locator('#oidc-register-redirect-uris')).toHaveValue('');
  });

  test('a back-channel logout URI is sent when given', async ({ page }) => {
    await prepareOidcAdmin(page);
    await page.click('#oidc-admin-register-btn');
    await page.fill('#oidc-register-name', 'cvcpkg.org');
    await page.fill('#oidc-register-redirect-uris', 'https://cvcpkg.org/cb');
    await page.fill(
      '#oidc-register-backchannel',
      'https://cvcpkg.org/oidc/backchannel-logout'
    );
    await page.click('#oidc-register-submit-btn');

    const sent = await page.evaluate(() => window.__registered);
    expect(sent[0].backchannel).toBe(
      'https://cvcpkg.org/oidc/backchannel-logout'
    );
  });

  test('a blank back-channel URI is sent as null, not empty string', async ({ page }) => {
    // An empty string would register an unusable endpoint and every logout
    // would then try to POST to it.
    await prepareOidcAdmin(page);
    await page.click('#oidc-admin-register-btn');
    await page.fill('#oidc-register-name', 'quiet');
    await page.fill('#oidc-register-redirect-uris', 'https://quiet.example/cb');
    await page.click('#oidc-register-submit-btn');

    const sent = await page.evaluate(() => window.__registered);
    expect(sent[0].backchannel).toBeNull();
  });

  test('the listing shows which clients are notified on logout', async ({ page }) => {
    // Whether an RP gets told about a logout is not otherwise discoverable
    // from the admin screen.
    await prepareOidcAdmin(page);
    const rows = page.locator('#oidc-admin-body tr');
    await expect(rows.nth(0)).toContainText('logout notified');
    await expect(rows.nth(1)).not.toContainText('logout notified');
  });

  test('reopening the modal clears the back-channel field too', async ({ page }) => {
    await prepareOidcAdmin(page);
    await page.click('#oidc-admin-register-btn');
    await page.fill('#oidc-register-backchannel', 'https://stale.example/bc');
    await page.evaluate(() => closeRegisterOidcClientModal());
    await page.click('#oidc-admin-register-btn');
    await expect(page.locator('#oidc-register-backchannel')).toHaveValue('');
  });

  test('a failed listing surfaces the reason', async ({ page }) => {
    await prepareOidcAdmin(page);
    await page.evaluate(() => {
      window.txwtfApi.listOidcClients = async () => {
        throw new Error('permission denied');
      };
    });
    await page.evaluate(() => loadOidcAdminScreen());

    await expect(page.locator('#oidc-admin-loading')).toContainText('permission denied');
    await expect(page.locator('#oidc-admin-content')).toHaveClass(/is-hidden/);
  });
});
