const { test, expect } = require('./fixtures');

/**
 * Hermetic Playwright tests for the compose recipient autocomplete on
 * the Mailbox SPA screen.
 *
 * Sources exercised:
 *   - localStorage cache `mail_recipient_recents_v1` (recent senders /
 *     recipients).
 *   - Live `api.getUsersPaginated(...)` directory lookup (stubbed on
 *     `window.txwtfApi`).
 *
 * Behaviour:
 *   - Recent senders/recipients are pulled in immediately on focus and
 *     filtered by the trailing comma-separated token.
 *   - Directory suggestions are merged in after a short debounce.
 *   - Selecting a suggestion replaces only the trailing token and
 *     appends ", " for the next address.
 */

async function setupLoggedInUser(page) {
  // Disable CSS animations/transitions and emulate reduced motion so
  // ambient page activity (animated background canvas, ticker,
  // notification-pulse) cannot trip Playwright's actionability checks.
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.addInitScript(() => {
    const css = '*, *::before, *::after { animation-duration: 0s !important; animation-delay: 0s !important; transition-duration: 0s !important; transition-delay: 0s !important; }';
    const apply = () => {
      const s = document.createElement('style');
      s.setAttribute('data-test-no-anim', '1');
      s.textContent = css;
      (document.head || document.documentElement).appendChild(s);
    };
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', apply, { once: true });
    } else {
      apply();
    }
  });
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(
    () => typeof showScreen === 'function' && !!window.txwtfApi
  );
  await page.evaluate(() => {
    state.user = { id: 1001, username: 'mboxer', email: 'mboxer@test.tx.wtf', email_verified: true };
    state.isLoggedIn = true;
    state.permissionCodes = {
      'MailAccountListOwn': 4,
      'MailAccountCreateOwn': 5,
      'MailMessageRead': 6,
      'MailMessageSend': 7,
    };
    state.userPermissions = [4, 5, 6, 7];
    window.showNotification = window.showNotification || (() => {});
    document.getElementById('screen-login').classList.add('is-hidden');
  });
}

async function installFakes(page, opts = {}) {
  await page.evaluate((o) => {
    const accounts = [{
      id: 11, email: 'me@tx.wtf', address_type: 'primary', status: 'active',
      owner_user_id: 1001, owner_username: 'mboxer', domain: 'tx.wtf',
      quota_mb: 1024, quota_used_bytes: 0, created_at: new Date().toISOString(),
    }];
    window.__directoryUsers = o.users || [];
    window.__directoryCalls = [];
    window.txwtfApi.listMyMailAccounts = async () => ({ accounts });
    window.txwtfApi.listMailFolders = async () => ({
      folders: [
        { name: 'INBOX', flags: [], delimiter: '/' },
        { name: 'Sent', flags: [], delimiter: '/' },
      ],
    });
    window.txwtfApi.listMailMessages = async () => ({ total: 0, limit: 50, offset: 0, messages: [] });
    window.txwtfApi.getUsersPaginated = async (opts2) => {
      window.__directoryCalls.push(opts2 || {});
      const q = String((opts2 && opts2.username) || '').toLowerCase();
      const users = window.__directoryUsers.filter(u =>
        (u.username || '').toLowerCase().includes(q) ||
        (u.email || '').toLowerCase().includes(q) ||
        (u.name || '').toLowerCase().includes(q)
      );
      return { users, total_count: users.length, limit: opts2.limit || 50, offset: 0 };
    };
  }, opts);
}

async function openMailboxScreen(page) {
  await page.evaluate(() => showScreen('mailbox'));
  await page.waitForSelector('#screen-mailbox:not(.is-hidden)');
  await page.waitForFunction(() => mailboxState && mailboxState.currentAccountId != null);
}

async function openComposeModal(page) {
  await page.evaluate(() => {
    // Clear any recents from previous tests in this run.
    try { localStorage.removeItem('mail_recipient_recents_v1'); } catch (_) {}
    openMailComposeModal();
  });
  await expect(page.locator('#mail-compose-modal')).toHaveClass(/is-active/);
}

test.describe('Mailbox compose recipient autocomplete', () => {
  test('suggests recent senders from localStorage on focus', async ({ page }) => {
    await setupLoggedInUser(page);
    await installFakes(page);
    await openMailboxScreen(page);
    await page.evaluate(() => {
      const recents = [
        { email: 'alice@example.com', name: 'Alice Example', ts: Date.now() },
        { email: 'bob@example.com', name: '', ts: Date.now() - 1 },
      ];
      localStorage.setItem('mail_recipient_recents_v1', JSON.stringify(recents));
    });
    await page.evaluate(() => openMailComposeModal());
    await expect(page.locator('#mail-compose-modal')).toHaveClass(/is-active/);

    await page.focus('#mail-compose-to');
    const sug = page.locator('#mail-compose-to-suggestions');
    await expect(sug).toBeVisible();
    await expect(sug.locator('.mail-recip-item')).toHaveCount(2);
    await expect(sug.locator('.mail-recip-item').first().locator('.mail-recip-email')).toHaveText('alice@example.com');
  });

  test('merges directory hits with recents on >=2 char query', async ({ page }) => {
    await setupLoggedInUser(page);
    await installFakes(page, {
      users: [
        { id: 7, username: 'carol', name: 'Carol Carolson', email: 'carol@tx.wtf' },
      ],
    });
    await openMailboxScreen(page);
    await openComposeModal(page);

    // Pre-seed one recent that won't match the query so we can verify the
    // directory hit comes in alone.
    await page.evaluate(() => {
      localStorage.setItem('mail_recipient_recents_v1', JSON.stringify([
        { email: 'alice@example.com', name: 'Alice', ts: Date.now() },
      ]));
    });

    await page.fill('#mail-compose-to', 'car');
    const sug = page.locator('#mail-compose-to-suggestions');
    await expect(sug.locator('.mail-recip-item .mail-recip-email')).toHaveText(['carol@tx.wtf']);
    await expect(sug.locator('.mail-recip-item').first().locator('.mail-recip-source')).toHaveText(/directory/i);
    // Directory was queried.
    const calls = await page.evaluate(() => window.__directoryCalls.slice());
    expect(calls.some(c => (c.username || '').toLowerCase() === 'car')).toBeTruthy();
  });

  test('selecting a suggestion replaces only the trailing token', async ({ page }) => {
    await setupLoggedInUser(page);
    await installFakes(page);
    await openMailboxScreen(page);
    await page.evaluate(() => {
      localStorage.setItem('mail_recipient_recents_v1', JSON.stringify([
        { email: 'alice@example.com', name: 'Alice', ts: Date.now() },
      ]));
    });
    await page.evaluate(() => openMailComposeModal());
    await expect(page.locator('#mail-compose-modal')).toHaveClass(/is-active/);

    await page.fill('#mail-compose-to', 'first@somewhere.test, al');
    const sug = page.locator('#mail-compose-to-suggestions');
    await expect(sug).toBeVisible();
    // mousedown on the first row (bound via mousedown so blur doesn't fire first).
    await sug.locator('.mail-recip-item').first().dispatchEvent('mousedown');

    const value = await page.locator('#mail-compose-to').inputValue();
    expect(value.startsWith('first@somewhere.test,')).toBeTruthy();
    expect(value).toContain('Alice <alice@example.com>');
    expect(value.endsWith(', ')).toBeTruthy();
  });

  test('records recipients into recents on successful send', async ({ page }) => {
    await setupLoggedInUser(page);
    await installFakes(page);
    await openMailboxScreen(page);
    await page.evaluate(() => {
      window.__sent = [];
      window.txwtfApi.sendMail = async (accountId, body) => {
        window.__sent.push({ accountId, body });
        return { id: 1, sent_at: new Date().toISOString() };
      };
    });
    await page.evaluate(() => openMailComposeModal());
    await expect(page.locator('#mail-compose-modal')).toHaveClass(/is-active/);

    await page.fill('#mail-compose-to', 'dave@tx.wtf');
    await page.fill('#mail-compose-cc', 'erin@tx.wtf, "Frank F" <frank@tx.wtf>');
    await page.fill('#mail-compose-subject', 'hi');
    // Drop into plain mode so the body is unambiguous.
    await page.locator('#mail-compose-mode-tabs li[data-mode="plain"] a').click();
    await page.fill('#mail-compose-body-plain', 'body text');

    await page.click('#mail-compose-send-btn');
    await page.waitForFunction(() => (window.__sent || []).length > 0);
    const recents = await page.evaluate(() => {
      const raw = localStorage.getItem('mail_recipient_recents_v1');
      return raw ? JSON.parse(raw) : [];
    });
    const emails = recents.map(r => r.email).sort();
    expect(emails).toEqual(['dave@tx.wtf', 'erin@tx.wtf', 'frank@tx.wtf']);
    const frank = recents.find(r => r.email === 'frank@tx.wtf');
    expect(frank.name).toBe('Frank F');
  });
});
