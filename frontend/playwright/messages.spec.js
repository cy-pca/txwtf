const { test, expect } = require('./fixtures');

function createMessageFixtures() {
  const timestamp = new Date().toISOString();
  const currentUser = { id: 42, username: 'playwright', avatar_url: '/static/img/atxcf_logo_small.jpg' };
  const ally = { id: 7, username: 'ally', name: 'Ally Ops', avatar_url: '/static/img/avatar.jpg' };
  const bruce = { id: 8, username: 'bruce', name: 'Bruce Wayne', avatar_url: '/static/img/avatar.jpg' };

  return {
    currentUser,
    conversations: [
      { id: 101, is_group: false, participant_1_id: currentUser.id, participant_2_id: ally.id, last_message_at: timestamp },
      { id: 102, is_group: false, participant_1_id: currentUser.id, participant_2_id: bruce.id, last_message_at: timestamp }
    ],
    profiles: {
      [ally.id]: ally,
      [bruce.id]: bruce
    },
    messages: {
      101: [
        { id: 201, sender_id: ally.id, content: 'gm from ally', created_at: timestamp, attachments: [] }
      ],
      102: [
        { id: 202, sender_id: currentUser.id, content: 'Ping from Playwright', created_at: timestamp, attachments: [] }
      ]
    }
  };
}

async function openMessagesWithFixtures(page, fixtures) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(() => typeof showScreen === 'function' && typeof loadMessagesScreen === 'function' && window.txwtfApi);
  await page.evaluate((data) => {
    state.user = data.currentUser;
    window.txwtfApi.getConversations = async () => data.conversations;
    window.txwtfApi.getUserProfile = async (userId) => data.profiles[userId] || data.currentUser;
    window.txwtfApi.getConversationMessages = async (conversationId) => data.messages[conversationId] || [];
    window.txwtfApi.markConversationRead = async () => {};
    document.getElementById('screen-login').classList.add('is-hidden');
    document.querySelectorAll('.screen').forEach(screen => screen.classList.add('is-hidden'));
    const messagesScreen = document.getElementById('screen-messages');
    if (messagesScreen) {
      messagesScreen.classList.remove('is-hidden');
    }
    showScreen('messages', false);
  }, fixtures);
  await page.waitForFunction(() => {
    const loading = document.getElementById('dm-conversations-loading');
    return loading && loading.classList.contains('is-hidden');
  });
  await page.waitForFunction(() => {
    const list = document.getElementById('dm-conversations-list');
    return list && !list.classList.contains('is-hidden');
  });
}

test.describe('Direct messages screen', () => {
  test('renders stubbed conversation and message thread', async ({ page }) => {
    const fixtures = createMessageFixtures();
    await openMessagesWithFixtures(page, fixtures);

    const allyItem = page.locator('#dm-conversations-container .panel-block', { hasText: 'Ally Ops' });
    await expect(allyItem).toBeVisible();
    await allyItem.click();

    await expect(page.locator('#dm-messages-container')).not.toHaveClass(/is-hidden/);
    await expect(page.locator('#dm-messages-content')).toContainText('gm from ally');
  });

  test('filters conversations via the quick search box', async ({ page }) => {
    const fixtures = createMessageFixtures();
    await openMessagesWithFixtures(page, fixtures);

    const searchInput = page.locator('#dm-conversation-search');
    const allyItem = page.locator('#dm-conversations-container .panel-block', { hasText: 'Ally Ops' });
    const bruceItem = page.locator('#dm-conversations-container .panel-block', { hasText: 'Bruce Wayne' });

    await searchInput.fill('Bruce');
    await expect(bruceItem).toBeVisible();
    await expect(allyItem).toBeHidden();

    await searchInput.fill('Ally');
    await expect(allyItem).toBeVisible();
  });
});

test.describe('New conversation creation', () => {
  async function openNewConversationModal(page, fixtures) {
    await openMessagesWithFixtures(page, fixtures);
    // Stub user search + creation endpoints and capture the calls made.
    await page.evaluate((data) => {
      window.__newConvCalls = { startConversation: [], createGroupConversation: [] };
      window.txwtfApi.getUsersPaginated = async ({ username }) => {
        const term = (username || '').toLowerCase();
        const users = Object.values(data.profiles).filter(
          (u) => (u.username || '').toLowerCase().includes(term) || (u.name || '').toLowerCase().includes(term)
        );
        return { users };
      };
      window.txwtfApi.startConversation = async (otherUserId) => {
        window.__newConvCalls.startConversation.push(otherUserId);
        return { id: 900, is_group: false, participant_1_id: data.currentUser.id, participant_2_id: otherUserId };
      };
      window.txwtfApi.createGroupConversation = async (participantIds, name) => {
        window.__newConvCalls.createGroupConversation.push({ participantIds, name });
        return { id: 901, is_group: true, name: name, creator_id: data.currentUser.id };
      };
      // Keep the conversation list/messages stable after creation.
      window.txwtfApi.getConversationParticipants = async () => [];
    }, fixtures);

    await page.locator('#dm-new-conversation-btn').click();
    await expect(page.locator('#new-conversation-modal')).toHaveClass(/is-active/);
  }

  test('starts a 1:1 DM when a single recipient is chosen with no group name', async ({ page }) => {
    const fixtures = createMessageFixtures();
    await openNewConversationModal(page, fixtures);

    await page.locator('#new-conversation-search').fill('Ally');
    const result = page.locator('#new-conversation-results .group-add-result', { hasText: 'Ally Ops' });
    await expect(result).toBeVisible();
    await result.click();

    // A chip appears and the create button is enabled.
    await expect(page.locator('#new-conversation-selected')).toContainText('Ally Ops');
    const createBtn = page.locator('#new-conversation-create-btn');
    await expect(createBtn).toBeEnabled();
    await expect(createBtn).toContainText('Start conversation');
    await createBtn.click();

    const calls = await page.evaluate(() => window.__newConvCalls);
    expect(calls.startConversation).toEqual([7]);
    expect(calls.createGroupConversation).toHaveLength(0);
    await expect(page.locator('#new-conversation-modal')).not.toHaveClass(/is-active/);
  });

  test('creates a group when multiple recipients are chosen', async ({ page }) => {
    const fixtures = createMessageFixtures();
    await openNewConversationModal(page, fixtures);

    await page.locator('#new-conversation-name').fill('Ops crew');

    await page.locator('#new-conversation-search').fill('Ally');
    await page.locator('#new-conversation-results .group-add-result', { hasText: 'Ally Ops' }).click();
    await page.locator('#new-conversation-search').fill('Bruce');
    await page.locator('#new-conversation-results .group-add-result', { hasText: 'Bruce Wayne' }).click();

    await expect(page.locator('#new-conversation-selected')).toContainText('Ally Ops');
    await expect(page.locator('#new-conversation-selected')).toContainText('Bruce Wayne');

    const createBtn = page.locator('#new-conversation-create-btn');
    await expect(createBtn).toContainText('Create group');
    await createBtn.click();

    const calls = await page.evaluate(() => window.__newConvCalls);
    expect(calls.startConversation).toHaveLength(0);
    expect(calls.createGroupConversation).toHaveLength(1);
    expect(calls.createGroupConversation[0].name).toBe('Ops crew');
    expect(calls.createGroupConversation[0].participantIds.sort()).toEqual([7, 8]);
  });
});

