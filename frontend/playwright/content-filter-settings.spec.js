const { test, expect } = require('./fixtures');

// Verifies the content filter (read-level slider) was moved out of the news
// feed screen and into the profile Settings tab (user settings).

test.describe('Content filter location', () => {
  test('content filter is absent from the feed and present in profile settings', async ({ page }) => {
    await page.goto('/app');
    await page.waitForSelector('#login-logo');

    // Removed from the news feed.
    await expect(page.locator('#feed-filter')).toHaveCount(0);
    await expect(page.locator('#feed-read-level')).toHaveCount(0);

    // Present in the profile settings tab.
    await expect(page.locator('#settings-read-level')).toHaveCount(1);
    await expect(page.locator('#settings-read-level-label')).toHaveCount(1);
  });

  test('opening profile settings loads the read level and saving persists it', async ({ page }) => {
    await page.goto('/app');
    await page.waitForSelector('#login-logo');
    await page.waitForFunction(
      () => typeof loadProfileScreenSettings === 'function' &&
            typeof saveReadLevel === 'function' &&
            window.txwtfApi
    );

    await page.evaluate(() => {
      window.__putCalls = [];
      window.txwtfApi.getPreferences = async () => ({});
      window.txwtfApi.getSiteSetting = async () => null;
      window.txwtfApi.request = async (method, path, body) => {
        if (method === 'GET' && path.includes('/social/settings/read-level')) {
          return { read_level: 5 };
        }
        if (method === 'PUT' && path.includes('/social/settings/read-level')) {
          window.__putCalls.push(body);
          return {};
        }
        // loadFeed() may fire after a save; return an empty feed.
        return { posts: [] };
      };
    });

    // Load the settings tab content (populates the slider from the mock).
    await page.evaluate(() => loadProfileScreenSettings());

    const slider = page.locator('#settings-read-level');
    await expect(slider).toHaveValue('5');
    await expect(page.locator('#settings-read-level-label')).toHaveText('Well-received only');

    // Changing the slider persists via PUT /social/settings/read-level.
    await page.evaluate(() => {
      const s = document.getElementById('settings-read-level');
      s.value = '-10';
      s.dispatchEvent(new Event('input', { bubbles: true }));
      s.dispatchEvent(new Event('change', { bubbles: true }));
    });

    await expect(page.locator('#settings-read-level-label')).toHaveText('Show everything');
    await page.waitForFunction(() => window.__putCalls.length === 1);
    const putCalls = await page.evaluate(() => window.__putCalls);
    expect(putCalls[0]).toEqual({ read_level: -10 });
  });
});
