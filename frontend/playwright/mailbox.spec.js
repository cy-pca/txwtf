const { test, expect } = require('./fixtures');

/**
 * Playwright tests for the Mailbox SPA screen (Item 6).
 *
 * Strategy:
 *  - Boot the SPA at /app, wait for the API client and showScreen to load.
 *  - Inject a logged-in state and set up mail-related permission codes.
 *  - Stub every webmail method on window.txwtfApi (the singleton wrapper used
 *    by the frontend) so tests run hermetically without needing a backend.
 *  - Drive the UI by calling showScreen('mailbox') (and clicks) and assert
 *    DOM state.
 */

async function setupLoggedInUser(page, { hasAdminMailPermissions = false } = {}) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(
    () => typeof showScreen === 'function' && !!window.txwtfApi
  );

  await page.evaluate(({ hasAdminMailPermissions }) => {
    state.user = { id: 1001, username: 'mboxer', email: 'mboxer@test.tx.wtf', email_verified: true };
    state.isLoggedIn = true;
    // Permission codes referenced by mail-admin gating in app.js
    state.permissionCodes = {
      'MailMiabAdmin': 1,
      'MailAccountListAll': 2,
      'MailAccountCreateAny': 3,
      'MailAccountListOwn': 4,
      'MailAccountCreateOwn': 5,
      'MailMessageRead': 6,
      'MailMessageSend': 7,
    };
    state.userPermissions = hasAdminMailPermissions
      ? Object.values(state.permissionCodes)
      : [4, 5, 6, 7]; // own-mailbox perms only
    window.showNotification = window.showNotification || (() => {});
    document.getElementById('screen-login').classList.add('is-hidden');
  }, { hasAdminMailPermissions });
}

/**
 * Install fake mailbox API responses on window.txwtfApi.
 *
 * @param {Object} options
 * @param {Array}  options.accounts  list of account rows {id, email, address_type, status}
 * @param {Array}  options.folders   list of folder objects {name, flags, delimiter}
 * @param {Array}  options.messages  message header rows
 * @param {Object} options.messagesByUid  uid -> full MessageOut
 */
async function installMailboxFakes(page, options = {}) {
  await page.evaluate((opts) => {
    const accounts = (opts.accounts || []).map(a => Object.assign({
      address_type: 'primary',
      status: 'active',
      owner_user_id: 1001,
      owner_username: 'mboxer',
      domain: (a.email || '').split('@')[1] || '',
      quota_mb: null,
      quota_used_bytes: null,
      created_at: new Date().toISOString(),
    }, a));
    const folders = opts.folders || [
      { name: 'INBOX', flags: ['\\HasNoChildren'], delimiter: '/' },
      { name: 'Sent', flags: ['\\HasNoChildren'], delimiter: '/' },
      { name: 'Trash', flags: ['\\HasNoChildren'], delimiter: '/' },
      { name: 'Drafts', flags: ['\\HasNoChildren'], delimiter: '/' },
    ];
    const messages = opts.messages || [];
    const messagesByUid = opts.messagesByUid || {};

    window.__mboxFakes = { accounts, folders, messages, messagesByUid };
    window.__mboxCalls = { sent: [], deleted: [], flagged: [], created: [] };

    window.txwtfApi.listMyMailAccounts = async () => ({ accounts });
    // The Add Address modal fills its domain <select> from this
    // (mailbox.js:814). Unstubbed it shows "(failed to load domains)" with an
    // empty value, so the address never assembles and the modal never gets
    // past submit.
    window.txwtfApi.listMyMailDomains = async () => ({
      domains: ['tx.wtf'],
      default_domain: 'tx.wtf',
    });
    window.txwtfApi.createMyMailAccount = async (email, addressType, quotaMb) => {
      const id = (accounts[accounts.length - 1]?.id || 0) + 1;
      const acct = {
        id, email,
        domain: email.split('@')[1] || '',
        address_type: addressType || 'additional',
        status: 'active',
        owner_user_id: 1001,
        owner_username: 'mboxer',
        quota_mb: quotaMb,
        quota_used_bytes: null,
        created_at: new Date().toISOString(),
      };
      accounts.push(acct);
      window.__mboxCalls.created.push({ email, addressType, quotaMb });
      return { account: acct, generated_password: 'pw-generated-once-12345' };
    };
    window.txwtfApi.listMailFolders = async () => ({ folders });
    window.txwtfApi.listMailMessages = async (accountId, folder, opts2 = {}) => {
      const slice = messages.slice(opts2.offset || 0, (opts2.offset || 0) + (opts2.limit || 50));
      return { total: messages.length, limit: opts2.limit || 50, offset: opts2.offset || 0, messages: slice };
    };
    window.txwtfApi.getMailMessage = async (accountId, folder, uid) => {
      return messagesByUid[uid] || {
        uid,
        flags: [],
        headers: { from: 'unknown@example.test', to: '', cc: '', subject: '(no message)', date: '', 'message-id': '' },
        text_body: '',
        html_body: null,
        parts: [],
        raw_size: 0,
      };
    };
    window.txwtfApi.setMailMessageFlags = async (accountId, folder, uid, flags) => {
      window.__mboxCalls.flagged.push({ accountId, folder, uid, flags });
      return { ok: true };
    };
    window.txwtfApi.deleteMailMessage = async (accountId, folder, uid) => {
      window.__mboxCalls.deleted.push({ accountId, folder, uid });
      return { ok: true };
    };
    window.txwtfApi.sendMail = async (accountId, body) => {
      window.__mboxCalls.sent.push({ accountId, ...body });
      return { ok: true, message_id: '<test@local>' };
    };
    window.txwtfApi.moveMailMessage = async () => ({ ok: true });
    window.txwtfApi.rotateMyMailPassword = async () => ({ password: 'rotated-pw' });
  }, options);
}

async function openMailboxScreen(page) {
  await page.evaluate(() => showScreen('mailbox'));
  await page.waitForSelector('#screen-mailbox:not(.is-hidden)');
}

// =====================================================================
// Tests
// =====================================================================

test.describe('Mailbox screen', () => {
  test('renders empty-state when user has no mail accounts', async ({ page }) => {
    await setupLoggedInUser(page);
    await installMailboxFakes(page, { accounts: [] });
    await openMailboxScreen(page);

    // Wait until the loader has resolved — the empty notification is shown.
    await expect(page.locator('#mailbox-empty-state')).not.toHaveClass(/is-hidden/);
    await expect(page.locator('#mailbox-layout')).toHaveClass(/is-hidden/);
    await expect(page.locator('#mailbox-empty-state')).toContainText('No mail accounts');
  });

  test('lists accounts in picker, fetches folders, opens INBOX by default', async ({ page }) => {
    await setupLoggedInUser(page);
    await installMailboxFakes(page, {
      accounts: [
        { id: 11, email: 'a@tx.wtf' },
        { id: 12, email: 'b@tx.wtf' },
      ],
      messages: [{
        uid: 1, flags: [], from: 'sender@example.test', to: 'a@tx.wtf', cc: '',
        subject: 'hello world', date: new Date().toISOString(), size: 1234,
      }],
    });
    await openMailboxScreen(page);

    // Picker populated
    await expect(page.locator('#mailbox-account-picker option')).toHaveCount(2);
    // Folders rail rendered (4 folders + maybe loading replaced)
    await expect(page.locator('#mailbox-folder-list li')).toHaveCount(4);
    // INBOX is highlighted active
    const activeFolder = page.locator('#mailbox-folder-list a.is-active');
    await expect(activeFolder).toContainText('INBOX');
    // Message row rendered
    await expect(page.locator('.mailbox-message-row')).toHaveCount(1);
    await expect(page.locator('.mailbox-message-row')).toContainText('hello world');
  });

  test('opening a message marks it seen and renders body in reading pane', async ({ page }) => {
    await setupLoggedInUser(page);
    await installMailboxFakes(page, {
      accounts: [{ id: 11, email: 'a@tx.wtf' }],
      messages: [{
        uid: 42, flags: [], from: 'alice@example.test', to: 'a@tx.wtf', cc: '',
        subject: 'an email', date: '2026-05-03T12:00:00Z', size: 200,
      }],
      messagesByUid: {
        42: {
          uid: 42, flags: [],
          headers: {
            from: 'alice@example.test', to: 'a@tx.wtf', cc: '',
            subject: 'an email', date: '2026-05-03T12:00:00Z',
            'message-id': '<msg-42@example.test>',
          },
          text_body: 'the message body line',
          html_body: null,
          parts: [],
          raw_size: 200,
        },
      },
    });
    await openMailboxScreen(page);
    await expect(page.locator('.mailbox-message-row')).toHaveCount(1);

    await page.locator('.mailbox-message-row').first().click();

    // Reading pane shows the subject + body.
    await expect(page.locator('#mailbox-reading-pane h3.title')).toContainText('an email');
    await expect(page.locator('#mailbox-reading-pane')).toContainText('the message body line');

    // setMailMessageFlags was called with seen=true.
    const flagged = await page.evaluate(() => window.__mboxCalls.flagged);
    expect(flagged).toHaveLength(1);
    expect(flagged[0].uid).toBe(42);
    expect(flagged[0].flags).toEqual({ seen: true });
  });

  test('compose modal sends mail with parsed recipient list', async ({ page }) => {
    page.on('dialog', d => d.accept());
    await setupLoggedInUser(page);
    await installMailboxFakes(page, {
      accounts: [{ id: 11, email: 'me@tx.wtf' }],
    });
    await openMailboxScreen(page);

    await page.click('button:has-text("Compose")');
    await expect(page.locator('#mail-compose-modal')).toHaveClass(/is-active/);

    await page.fill('#mail-compose-to', 'r1@example.test, r2@example.test');
    await page.fill('#mail-compose-cc', 'cc@example.test');
    await page.fill('#mail-compose-subject', 'hi there');
    // Switch to plain-text mode so the body field is a visible textarea.
    await page.click('#mail-compose-mode-tabs li[data-mode="plain"] a');
    await page.fill('#mail-compose-body-plain', 'how are you?');
    await page.click('#mail-compose-send-btn');

    await page.waitForFunction(() => (window.__mboxCalls.sent || []).length > 0);
    const sent = await page.evaluate(() => window.__mboxCalls.sent);
    expect(sent).toHaveLength(1);
    expect(sent[0].accountId).toBe(11);
    expect(sent[0].to).toEqual(['r1@example.test', 'r2@example.test']);
    expect(sent[0].cc).toEqual(['cc@example.test']);
    expect(sent[0].subject).toBe('hi there');
    expect(sent[0].body_text).toBe('how are you?');

    // Modal closes on success.
    await expect(page.locator('#mail-compose-modal')).not.toHaveClass(/is-active/);
  });

  test('compose blocks send when no recipients are provided', async ({ page }) => {
    await setupLoggedInUser(page);
    await installMailboxFakes(page, {
      accounts: [{ id: 11, email: 'me@tx.wtf' }],
    });
    await openMailboxScreen(page);

    await page.click('button:has-text("Compose")');
    await page.fill('#mail-compose-subject', 's');
    await page.click('#mail-compose-mode-tabs li[data-mode="plain"] a');
    await page.fill('#mail-compose-body-plain', 'b');
    await page.click('#mail-compose-send-btn');

    // sendMail must NOT have been called.
    const sent = await page.evaluate(() => window.__mboxCalls.sent);
    expect(sent).toEqual([]);
  });

  test('Add Address provisions a new mailbox and reveals one-time password', async ({ page }) => {
    await setupLoggedInUser(page);
    await installMailboxFakes(page, {
      accounts: [{ id: 1, email: 'first@tx.wtf' }],
    });
    await openMailboxScreen(page);

    await page.click('button:has-text("Add Address")');
    await expect(page.locator('#create-my-mail-account-modal')).toHaveClass(/is-active/);

    // The single email input was split into local-part + domain <select>
    // (index.html:5845 and :5852). #my-mail-new-email no longer exists.
    await page.fill('#my-mail-new-local', 'newbox');
    await page.selectOption('#my-mail-new-domain', 'tx.wtf');
    await page.selectOption('#my-mail-new-type', 'additional');
    await page.click('#my-mail-new-submit-btn');

    // Result panel reveals the password.
    await expect(page.locator('#my-mail-new-result')).not.toHaveClass(/is-hidden/);
    await expect(page.locator('#my-mail-new-password')).toContainText('pw-generated-once-12345');

    const created = await page.evaluate(() => window.__mboxCalls.created);
    expect(created).toEqual([{ email: 'newbox@tx.wtf', addressType: 'additional', quotaMb: null }]);
  });

  test('reply prefills To with the sender and Re: subject', async ({ page }) => {
    await setupLoggedInUser(page);
    await installMailboxFakes(page, {
      accounts: [{ id: 11, email: 'me@tx.wtf' }],
      messages: [{
        uid: 7, flags: [], from: 'alice@example.test', to: 'me@tx.wtf', cc: '',
        subject: 'first message', date: '2026-05-03T12:00:00Z', size: 100,
      }],
      messagesByUid: {
        7: {
          uid: 7, flags: [],
          headers: {
            from: 'alice@example.test', to: 'me@tx.wtf', cc: '',
            subject: 'first message', date: '2026-05-03T12:00:00Z',
            'message-id': '<m7@example.test>',
          },
          text_body: 'original body',
          html_body: null, parts: [], raw_size: 100,
        },
      },
    });
    await openMailboxScreen(page);

    await page.locator('.mailbox-message-row').first().click();
    await page.click('button[title="Reply"]');

    await expect(page.locator('#mail-compose-modal')).toHaveClass(/is-active/);
    await expect(page.locator('#mail-compose-to')).toHaveValue('alice@example.test');
    await expect(page.locator('#mail-compose-subject')).toHaveValue(/^Re: first message/);
    await expect(page.locator('#mail-compose-in-reply-to')).toHaveValue('<m7@example.test>');
    // Reply/forward populate the plain-text editor.
    const body = await page.locator('#mail-compose-body-plain').inputValue();
    expect(body).toContain('> original body');
  });

  test('routing: navigating to /app/mailbox/{id} selects that account', async ({ page }) => {
    await setupLoggedInUser(page);
    await installMailboxFakes(page, {
      accounts: [
        { id: 100, email: 'first@tx.wtf' },
        { id: 200, email: 'second@tx.wtf' },
      ],
    });

    // urlToScreen should turn /app/mailbox/200 into {screen:'mailbox', data:{accountId:200}}
    const parsed = await page.evaluate(() => urlToScreen('/app/mailbox/200'));
    expect(parsed).toEqual({ screen: 'mailbox', data: { accountId: 200 } });

    // screenToUrl roundtrip
    const url = await page.evaluate(() => screenToUrl('mailbox', { accountId: 200 }));
    expect(url).toBe('/app/mailbox/200');
  });

  test('mailbox menu button is always visible; mail-admin button hidden without admin perms', async ({ page }) => {
    await setupLoggedInUser(page, { hasAdminMailPermissions: false });
    await installMailboxFakes(page, { accounts: [] });

    // Trigger updateSettingsButtonVisibility (called from showLoggedInState normally)
    await page.evaluate(() => {
      if (typeof updateSettingsButtonVisibility === 'function') updateSettingsButtonVisibility();
      showScreen('menu');
    });
    await expect(page.locator('#menu-mailbox-btn')).not.toHaveClass(/is-hidden/);
    await expect(page.locator('#menu-mail-admin-btn')).toHaveClass(/is-hidden/);
  });

  test('mail-admin menu button is shown when user has MailMiabAdmin', async ({ page }) => {
    await setupLoggedInUser(page, { hasAdminMailPermissions: true });
    await installMailboxFakes(page, { accounts: [] });

    await page.evaluate(() => {
      if (typeof updateSettingsButtonVisibility === 'function') updateSettingsButtonVisibility();
      showScreen('menu');
    });
    await expect(page.locator('#menu-mail-admin-btn')).not.toHaveClass(/is-hidden/);
  });
});
