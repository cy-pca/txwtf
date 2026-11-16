const { test, expect } = require('./fixtures');

// The emoji screens keep their content in wrappers that start is-hidden
// (#emojis-dir-content at index.html:527, #emoji-detail-content at :567) and
// are only revealed after a successful data load. Faking state.user is not
// enough: there is no token, so the real request 401s, the content stays
// hidden, and the logout cascade can re-hide the whole screen.
//
// So stub the API the way users-directory.spec.js does. That keeps the
// assertions honest -- they still check the app actually renders the screen --
// instead of downgrading them to toBeAttached() against permanently hidden
// markup.
async function prepareEmojisScreen(page, opts = {}) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(
    () => typeof showScreen === 'function' && window.txwtfApi
  );
  await page.evaluate((opts) => {
    state.user = {
      id: 601,
      username: 'pw_emoji_user',
      avatar_url: '/static/img/atxcf_logo_small.jpg',
      is_admin: !!opts.isAdmin,
    };

    window.showNotification = window.showNotification || (() => {});

    // Same object instance backs both `api` and `window.txwtfApi`, so the
    // directory loader's api.request() call goes through this.
    const emoji = {
      id: 42,
      name: 'party_parrot',
      unicode: '',
      url: '',
      description: 'test emoji',
      owner_username: 'pw_emoji_user',
      owner_id: 601,
      can_edit: true,
    };
    window.txwtfApi.request = async (method, endpoint) => {
      if (String(endpoint).includes('/social/emojis/directory')) {
        return { emojis: [emoji], total: 1, limit: 50, offset: 0 };
      }
      if (/\/social\/emojis\/\d+/.test(String(endpoint))) {
        return { ...emoji, history: [] };
      }
      return {};
    };

    document.getElementById('screen-login').classList.add('is-hidden');
  }, opts);
}

test.describe('Emoji directory screen', () => {
  test('shows emojis menu button and navigates to screen', async ({ page }) => {
    await prepareEmojisScreen(page);

    // Scope to the menu screen. Two elements carry this onclick -- the "Back
    // to Emojis" button on the emoji detail screen (index.html:558) and the
    // menu entry (index.html:1297) -- and an unscoped locator matching both
    // is a Playwright strict-mode violation, which is what failed here.
    await page.evaluate(() => showScreen('menu'));
    const emojisBtn = page
      .locator('#screen-menu')
      .locator('button[onclick="showScreen(\'emojis\')"]');
    await expect(emojisBtn).toBeVisible();

    // Click to navigate
    await emojisBtn.click();

    const screen = page.locator('#screen-emojis');
    await expect(screen).not.toHaveClass(/is-hidden/);
  });

  test('emoji directory has search input', async ({ page }) => {
    await prepareEmojisScreen(page);
    await page.evaluate(() => showScreen('emojis'));

    const searchInput = page.locator('#emojis-search');
    await expect(searchInput).toBeVisible();
    await expect(searchInput).toHaveAttribute('placeholder', 'Search emojis...');
  });

  test('emoji directory has table structure', async ({ page }) => {
    await prepareEmojisScreen(page);
    // showScreen reveals #screen-emojis but fires loadEmojisDirectory()
    // without awaiting it, and the table lives inside #emojis-dir-content,
    // which starts is-hidden and is only revealed once the load returns a
    // non-empty list (index.html:527, app.js:20969). Await the loader
    // explicitly so this is deterministic rather than a race.
    await page.evaluate(() => showScreen('emojis'));
    await page.evaluate(() => loadEmojisDirectory());
    await expect(page.locator('#emojis-dir-content')).not.toHaveClass(/is-hidden/);

    const table = page.locator('#screen-emojis table');
    await expect(table).toBeVisible();

    const headers = page.locator('#screen-emojis thead th');
    const headerTexts = await headers.allTextContents();
    expect(headerTexts).toContain('Name');
    expect(headerTexts).toContain('Owner');
  });
});

test.describe('Emoji detail screen', () => {
  test('emoji detail screen has edit form elements', async ({ page }) => {
    await prepareEmojisScreen(page);
    await page.evaluate(() => showScreen('emoji'));

    const screen = page.locator('#screen-emoji');
    await expect(screen).not.toHaveClass(/is-hidden/);

    // Check edit form elements exist (may be hidden)
    const descInput = page.locator('#emoji-detail-edit-description');
    await expect(descInput).toBeAttached();

    const urlInput = page.locator('#emoji-detail-edit-url');
    await expect(urlInput).toBeAttached();

    const saveBtn = page.locator('#emoji-detail-edit-form button:has-text("Save")');
    await expect(saveBtn).toBeAttached();

    const transferBtn = page.locator('#emoji-detail-edit-form button:has-text("Transfer")');
    await expect(transferBtn).toBeAttached();

    const deleteBtn = page.locator('#emoji-detail-edit-form button:has-text("Delete")');
    await expect(deleteBtn).toBeAttached();
  });

  test('emoji detail has permalink button', async ({ page }) => {
    await prepareEmojisScreen(page);
    // showScreen('emoji') only swaps the section in; it loads nothing, so
    // #emoji-detail-content stays is-hidden and every toBeVisible() inside it
    // fails. Drive the real loader, which unhides the content on success
    // (app.js:21111).
    await page.evaluate(() => showEmojiDetail(42));
    await expect(page.locator('#emoji-detail-content')).not.toHaveClass(/is-hidden/);

    const permalinkBtn = page.locator('#screen-emoji button:has-text("Copy Permalink")');
    await expect(permalinkBtn).toBeVisible();

    // Permalink display is initially hidden
    const permalinkDisplay = page.locator('#emoji-permalink-display');
    await expect(permalinkDisplay).toHaveClass(/is-hidden/);
  });

  test('emoji detail has ownership history section', async ({ page }) => {
    await prepareEmojisScreen(page);
    await page.evaluate(() => showEmojiDetail(42));
    await expect(page.locator('#emoji-detail-content')).not.toHaveClass(/is-hidden/);

    const historyHeader = page.locator('#screen-emoji h3:has-text("Ownership History")');
    await expect(historyHeader).toBeVisible();

    const historyTable = page.locator('#emoji-detail-history table');
    await expect(historyTable).toBeAttached();
  });
});

test.describe('URL routing for emojis', () => {
  test('emojis screen URL mapping works', async ({ page }) => {
    await prepareEmojisScreen(page);
    await page.evaluate(() => showScreen('emojis'));

    // Verify URL is set correctly
    const url = page.url();
    expect(url).toContain('/app/emojis');
  });

  test('emoji detail URL mapping works', async ({ page }) => {
    await prepareEmojisScreen(page);

    // Test screenToUrl
    const url = await page.evaluate(() => screenToUrl('emoji', { emojiId: 42 }));
    expect(url).toBe('/app/emoji/42');

    // Test urlToScreen
    const parsed = await page.evaluate(() => urlToScreen('/app/emoji/42'));
    expect(parsed.screen).toBe('emoji');
    expect(parsed.data.emojiId).toBe(42);
  });
});
