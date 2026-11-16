const { test, expect } = require('./fixtures');

// Regression test for the profile "Analytics" tab. The JS (loadProfileAnalytics /
// showProfileScreenTab) was fully implemented, but the tab button and table
// container were missing from index.html, leaving the feature unreachable. This
// test exercises the tab content rendering directly against mocked timeline data.

function analyticsFixtures() {
  const now = new Date().toISOString();
  return {
    user: { id: 1, username: 'owner', name: 'Owner User' },
    posts: [
      { id: 11, content: 'First post about coffee', view_count: 42, reply_count: 3, repost_count: 1, reply_to_id: null, created_at: now },
      { id: 12, content: 'A reply to someone', view_count: 7, reply_count: 0, repost_count: 0, reply_to_id: 5, created_at: now },
    ],
  };
}

test.describe('Profile analytics tab', () => {
  test('analytics tab button and table container exist in the DOM', async ({ page }) => {
    await page.goto('/app');
    await page.waitForSelector('#login-logo');
    await expect(page.locator('#profile-screen-tab-analytics')).toHaveCount(1);
    await expect(page.locator('#profile-screen-content-analytics')).toHaveCount(1);
    await expect(page.locator('#profile-analytics-table')).toHaveCount(1);
    await expect(page.locator('#profile-analytics-tbody')).toHaveCount(1);
    await expect(page.locator('#profile-analytics-load-more')).toHaveCount(1);
  });

  test('renders post analytics rows when the tab is opened', async ({ page }) => {
    const fixtures = analyticsFixtures();
    await page.goto('/app');
    await page.waitForSelector('#login-logo');
    await page.waitForFunction(
      () => typeof showProfileScreenTab === 'function' &&
            typeof loadProfileAnalytics === 'function' &&
            window.txwtfApi && typeof profileScreenState !== 'undefined'
    );

    await page.evaluate((data) => {
      state.user = data.user;
      profileScreenState.userId = data.user.id;
      profileScreenState.user = data.user;
      profileScreenState.analyticsLoaded = false;
      // Stub the timeline endpoint used by loadProfileAnalytics.
      window.txwtfApi.request = async (method, path) => {
        if (path.includes(`/social/timeline/user/${data.user.id}`)) {
          return { posts: data.posts };
        }
        return {};
      };
      // Reveal the profile screen + tabs so the analytics content is visible.
      document.querySelectorAll('.screen').forEach((s) => s.classList.add('is-hidden'));
      const profileScreen = document.getElementById('screen-profile');
      if (profileScreen) profileScreen.classList.remove('is-hidden');
      const tabsContainer = document.getElementById('profile-screen-tabs-container');
      if (tabsContainer) tabsContainer.classList.remove('is-hidden');
      document.getElementById('profile-screen-tab-analytics').classList.remove('is-hidden');
      showProfileScreenTab('analytics');
    }, fixtures);

    // The table becomes visible and is populated with one row per post.
    await expect(page.locator('#profile-analytics-table')).not.toHaveClass(/is-hidden/);
    await expect(page.locator('#profile-analytics-tbody tr')).toHaveCount(2);
    await expect(page.locator('#profile-analytics-tbody')).toContainText('First post about coffee');
    await expect(page.locator('#profile-analytics-tbody')).toContainText('42');
    // The reply post is tagged.
    await expect(page.locator('#profile-analytics-tbody')).toContainText('reply');
  });
});
