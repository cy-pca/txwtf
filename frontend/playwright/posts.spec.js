const { test, expect } = require('./fixtures');

async function prepareFeedScreen(page) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(() => typeof initFeedListeners === 'function' && typeof openPostComposerModal === 'function' && typeof showScreen === 'function');
  await page.evaluate(() => {
    state.user = state.user || { id: 501, username: 'playwright', avatar_url: '/static/img/atxcf_logo_small.jpg' };
    document.getElementById('screen-login').classList.add('is-hidden');
    document.getElementById('screen-feed').classList.remove('is-hidden');
    showScreen('feed', false);
    initFeedListeners();
  });
}

test.describe('Post composer', () => {
  test('tracks character count and submit state', async ({ page }) => {
    await prepareFeedScreen(page);

    await page.evaluate(() => openPostComposerModal());
    const modal = page.locator('#post-composer-modal');
    await expect(modal).toHaveClass(/is-active/);
    await expect(page.locator('#post-visibility')).toHaveValue('public');

    // The post composer now uses a Quill editor backed by a hidden #post-content
    // input. Drive the editor through its public API so the text-change handler
    // updates the char counter and hidden input.
    await page.waitForFunction(
      () => typeof getQuillEditor === 'function' && !!getQuillEditor('post-content')
    );
    await page.evaluate(() => {
      const q = getQuillEditor('post-content');
      q.setText('hello world');
    });
    await expect(page.locator('#post-char-count')).toHaveText('11 / 4096');

    const submitButton = page.locator('#post-submit-btn');
    await expect(submitButton).toBeEnabled();

    await page.evaluate(() => {
      const q = getQuillEditor('post-content');
      q.setText('');
    });
    await expect(page.locator('#post-char-count')).toHaveText('0 / 4096');
    await expect(submitButton).toBeDisabled();
  });
});
