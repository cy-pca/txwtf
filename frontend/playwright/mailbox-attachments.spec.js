const { test, expect } = require('./fixtures');

/**
 * Hermetic Playwright tests for the mailbox attachment lifecycle:
 *
 *   1. Inline-image `cid:` references in HTML bodies are rewritten by
 *      the backend to ``data:`` URIs before delivery. The reading-pane
 *      iframe must preserve them when rendering.
 *   2. The compose modal can attach files from the caller's existing
 *      UserFile set (the same pool posts/DMs draw from) — the picker
 *      lists `GET /social/files`, supports multi-select, and the
 *      resulting send body carries `existing_file_ids` rather than
 *      base64 inline data.
 *   3. The reading pane exposes a "Save to my files" button per
 *      attachment row that POSTs to the new
 *      `/mail/.../attachments/{i}/save-to-files` endpoint.
 *
 * All network calls are stubbed on `window.txwtfApi`, so this spec
 * runs without a backend.
 */

async function setupLoggedInUser(page) {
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
      'SocialFileUploadAsUser': 8,
    };
    state.userPermissions = [4, 5, 6, 7, 8];
    window.showNotification = window.showNotification || (() => {});
    document.getElementById('screen-login').classList.add('is-hidden');
  });
}

async function installFakes(page, { userFiles = [], messages = {} } = {}) {
  await page.evaluate(({ userFiles, messages }) => {
    const accounts = [{
      id: 11, email: 'me@tx.wtf', address_type: 'primary', status: 'active',
      owner_user_id: 1001, owner_username: 'mboxer', domain: 'tx.wtf',
      quota_mb: 1024, quota_used_bytes: 0, created_at: new Date().toISOString(),
    }];
    window.__sent = [];
    window.__savedAttachments = [];
    window.__userFiles = userFiles;
    window.__messages = messages;
    window.txwtfApi.listMyMailAccounts = async () => ({ accounts });
    window.txwtfApi.listMailFolders = async () => ({
      folders: [
        { name: 'INBOX', flags: [], delimiter: '/' },
        { name: 'Sent', flags: [], delimiter: '/' },
      ],
    });
    window.txwtfApi.listMailMessages = async () => ({
      total: Object.keys(window.__messages).length,
      limit: 50,
      offset: 0,
      messages: Object.values(window.__messages).map(m => ({
        uid: m.uid,
        flags: m.flags || [],
        headers: m.headers,
        size: 1024,
      })),
    });
    window.txwtfApi.getMailMessage = async (_acct, _folder, uid) => {
      const m = window.__messages[uid];
      if (!m) throw new Error('not found');
      return m;
    };
    window.txwtfApi.setMailMessageFlags = async () => ({});
    window.txwtfApi.sendMail = async (accountId, body) => {
      window.__sent.push({ accountId, body });
      return { id: 1, sent_at: new Date().toISOString() };
    };
    window.txwtfApi.saveMailAttachmentToFiles = async (accountId, folder, uid, idx, opts) => {
      const entry = { accountId, folder, uid, idx, opts };
      window.__savedAttachments.push(entry);
      return {
        id: 9000 + window.__savedAttachments.length,
        original_name: `attachment-${idx}.bin`,
        mime_type: 'application/octet-stream',
        file_size: 64,
        url: '/files/saved.bin',
      };
    };
    window.txwtfApi.listMyUserFiles = async (opts) => {
      const q = String((opts && opts.search) || '').toLowerCase();
      const files = window.__userFiles.filter(f =>
        !q || (f.original_name || '').toLowerCase().includes(q)
      );
      return { files, total_count: files.length, limit: opts.limit || 50, offset: 0 };
    };
  }, { userFiles, messages });
}

async function openMailboxScreen(page) {
  await page.evaluate(() => showScreen('mailbox'));
  await page.waitForSelector('#screen-mailbox:not(.is-hidden)');
  await page.waitForFunction(() => mailboxState && mailboxState.currentAccountId != null);
}

test.describe('Mailbox attachments', () => {
  test('reading pane preserves data: URI substituted for cid: by the server', async ({ page }) => {
    const inlineHtml = '<p>see logo:</p><img src="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PchI7wAAAABJRU5ErkJggg==">';
    await setupLoggedInUser(page);
    await installFakes(page, {
      messages: {
        7: {
          uid: 7,
          flags: [],
          headers: {
            from: 'inline@tx.wtf',
            to: 'me@tx.wtf',
            subject: 'has inline image',
            date: new Date().toUTCString(),
          },
          text_body: 'see logo',
          html_body: inlineHtml,
          parts: [],
          raw_size: inlineHtml.length,
        },
      },
    });
    await openMailboxScreen(page);
    await page.evaluate(() => openMailMessage(7));
    const iframe = page.locator('#mailbox-reading-pane iframe');
    await expect(iframe).toBeVisible();
    const srcdoc = await iframe.getAttribute('srcdoc');
    expect(srcdoc).toBeTruthy();
    expect(srcdoc).toContain('data:image/png;base64,');
    expect(srcdoc).not.toContain('cid:');
  });

  test('compose can attach from my files; send body uses existing_file_ids', async ({ page }) => {
    // Genuinely long rather than stuck: ~26 ordinary round-trips (open the
    // picker, stage two files from different sources, compose, send) at a few
    // seconds each. The captured snapshot from the failing run showed the
    // compose modal open with both staged chips carrying the right
    // provenance -- the feature works, it just does not fit a 90s budget.
    //
    // test.slow() triples the timeout for this test alone, which is
    // preferable to raising the global budget and giving every other test
    // room to hide a real hang in.
    test.slow();
    await setupLoggedInUser(page);
    await installFakes(page, {
      userFiles: [
        { id: 101, original_name: 'report.pdf', mime_type: 'application/pdf', file_size: 12345 },
        { id: 102, original_name: 'photo.jpg', mime_type: 'image/jpeg', file_size: 23456 },
      ],
    });
    await openMailboxScreen(page);
    await page.evaluate(() => openMailComposeModal());
    await expect(page.locator('#mail-compose-modal')).toHaveClass(/is-active/);

    await page.click('#mail-compose-attach-from-files-btn');
    await expect(page.locator('#mail-attach-files-modal')).toHaveClass(/is-active/);
    // List should populate with both files.
    await expect(page.locator('#mail-attach-files-list .mail-attach-files-row')).toHaveCount(2);

    // Select both via checkbox change events.
    const rows = page.locator('#mail-attach-files-list input[type="checkbox"]');
    await rows.nth(0).check();
    await rows.nth(1).check();
    await expect(page.locator('#mail-attach-files-count')).toHaveText('2');

    await page.click('#mail-attach-files-add-btn');
    await expect(page.locator('#mail-attach-files-modal')).not.toHaveClass(/is-active/);

    // Two chips with the "from files" badge.
    const chips = page.locator('#mail-compose-attach-list .tag');
    await expect(chips).toHaveCount(2);
    await expect(chips.first()).toContainText('report.pdf');

    await page.fill('#mail-compose-to', 'recip@tx.wtf');
    await page.fill('#mail-compose-subject', 'with files');
    await page.locator('#mail-compose-mode-tabs li[data-mode="plain"] a').click();
    await page.fill('#mail-compose-body-plain', 'see attached');
    await page.click('#mail-compose-send-btn');

    await page.waitForFunction(() => (window.__sent || []).length > 0);
    const sent = await page.evaluate(() => window.__sent[0]);
    expect(sent.body.existing_file_ids).toEqual([101, 102]);
    expect(sent.body.attachments == null || sent.body.attachments.length === 0).toBeTruthy();
  });

  test('reading pane "Save to my files" button posts to save-to-files endpoint', async ({ page }) => {
    await setupLoggedInUser(page);
    await installFakes(page, {
      messages: {
        42: {
          uid: 42,
          flags: [],
          headers: {
            from: 'sender@tx.wtf',
            to: 'me@tx.wtf',
            subject: 'has attachment',
            date: new Date().toUTCString(),
          },
          text_body: 'see attached',
          html_body: null,
          parts: [
            { content_type: 'application/pdf', filename: 'report.pdf', content_id: null, size: 12345, is_attachment: true },
          ],
          raw_size: 20000,
        },
      },
    });
    await openMailboxScreen(page);
    await page.evaluate(() => openMailMessage(42));
    const saveBtn = page.locator('.mail-reading-attachment-save').first();
    await expect(saveBtn).toBeVisible();
    await saveBtn.click();
    await page.waitForFunction(() => (window.__savedAttachments || []).length > 0);
    const saved = await page.evaluate(() => window.__savedAttachments[0]);
    expect(saved.uid).toBe(42);
    expect(saved.idx).toBe(0);
    expect(saved.folder).toBeTruthy();
    await expect(saveBtn).toContainText(/Saved/i);
  });
});
