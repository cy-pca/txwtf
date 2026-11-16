/**
 * Regression tests for rich-text list rendering inside post bodies.
 *
 * Covers #support post 2010 (item 2): "rich text list elements are not
 * showing up properly in posts". Bulma's generic reset sets
 * `ul { list-style: none }`, and the only post-body rule app.css had
 * (`.post-content ul, .post-content ol { padding-left: 1.5em }`) never
 * restored the markers. A Quill bullet / numbered list rendered by the
 * backend (`<ul><li>..</li></ul>` / `<ol><li>..</li></ol>`, which is exactly
 * what _normalize_quill_lists emits) therefore computed to
 * `list-style-type: none` and read as plain indented lines.
 *
 * txwtf/static/css/app.css now restores `list-style-type` (disc / decimal),
 * `list-style-position: outside` and `li { display: list-item }` for both
 * `.post-content` (post cards, post screen) and `.embedded-post-content`
 * (quoted / reposted posts).
 *
 * The tests render cards with createPostCard() against stubbed APIs — the
 * same bootstrap post-card-navigation.spec.js uses — and assert the computed
 * styles of the list elements.
 */
const { test, expect } = require('./fixtures');

// Exactly what the backend stores in content_html for a Quill bullet list
// followed by a numbered list.
const LIST_HTML =
    '<p>Todo:</p><ul><li>one</li><li>two</li></ul><ol><li>first</li><li>second</li></ol>';

async function bootstrap(page) {
    await page.route('**/*', async (route) => {
        const req = route.request();
        if (req.resourceType() === 'fetch' || req.resourceType() === 'xhr') {
            await route.fulfill({ status: 200, contentType: 'application/json', body: '{}' });
        } else {
            await route.continue();
        }
    });

    await page.goto('/app');
    await page.waitForFunction(() =>
        typeof createPostCard === 'function' &&
        typeof processPostContent === 'function' &&
        typeof state !== 'undefined'
    );

    await page.evaluate(() => {
        state.user = { id: 1, username: 'e2e', name: 'E2E', avatar_url: '' };
        state.blockedUserIds = new Set();
        // Disable preview truncation so the full content_html is rendered in
        // a single `.post-content` element.
        state.postTruncationLength = 0;
    });
}

function samplePost(id, overrides = {}) {
    return {
        id,
        user_id: 99,
        content: `hello from post ${id}`,
        content_html: `hello from post ${id}`,
        visibility: 'public',
        reply_to_id: null,
        repost_id: null,
        reposted_post: null,
        reaction_count: 0,
        reply_count: 0,
        repost_count: 0,
        view_count: 0,
        created_at: new Date().toISOString(),
        author: { id: 99, username: 'someone', name: 'Some One', avatar_url: '' },
        user_has_reacted: false,
        user_has_reposted: false,
        ...overrides,
    };
}

// Render `post` through createPostCard() and attach it to the document so its
// computed styles can be inspected. Returns the locator for the card.
async function renderCard(page, post, cardId) {
    await page.evaluate(({ postArg, cardIdArg }) => {
        const card = createPostCard(postArg, false, false);
        card.id = cardIdArg;
        document.body.appendChild(card);
    }, { postArg: post, cardIdArg: cardId });
    return page.locator(`#${cardId}`);
}

// Shared assertions for a container (`.post-content` or
// `.embedded-post-content`) that holds LIST_HTML.
async function expectListMarkers(container) {
    await expect(container).toHaveCount(1);

    const ul = container.locator('ul');
    const ol = container.locator('ol');
    await expect(ul).toHaveCount(1);
    await expect(ol).toHaveCount(1);

    // The list markup survived processPostContent() intact.
    await expect(ul.locator('li')).toHaveCount(2);
    await expect(ol.locator('li')).toHaveCount(2);
    await expect(ul).toContainText('one');
    await expect(ol).toContainText('first');

    // Markers are restored (Bulma's reset would compute these to `none`).
    await expect(ul).toHaveCSS('list-style-type', 'disc');
    await expect(ol).toHaveCSS('list-style-type', 'decimal');
    await expect(ul).toHaveCSS('list-style-position', 'outside');
    await expect(ol).toHaveCSS('list-style-position', 'outside');

    // Every item is a real list item (so the marker box is generated).
    const displays = await container
        .locator('li')
        .evaluateAll((els) => els.map((el) => getComputedStyle(el).display));
    expect(displays).toEqual(['list-item', 'list-item', 'list-item', 'list-item']);

    // The lists are indented so an `outside` marker has room to render.
    const paddings = await container
        .locator('ul, ol')
        .evaluateAll((els) => els.map((el) => parseFloat(getComputedStyle(el).paddingLeft)));
    expect(paddings).toHaveLength(2);
    for (const padding of paddings) {
        expect(padding).toBeGreaterThan(0);
    }
}

test.describe('Rich-text lists in posts', () => {
    test('post card renders bullet and numbered lists with markers', async ({ page }) => {
        await bootstrap(page);

        const card = await renderCard(
            page,
            samplePost(2010, { content: 'Todo: one two first second', content_html: LIST_HTML }),
            'test-list-card'
        );

        await expectListMarkers(card.locator('.post-content'));
    });

    test('embedded (quoted) post content renders lists with markers', async ({ page }) => {
        await bootstrap(page);

        // A quote repost: non-empty content + repost_id + reposted_post makes
        // createPostCard() render the original via renderEmbeddedPost(), which
        // wraps it in `.embedded-post-content`.
        const original = samplePost(2011, {
            content: 'Todo: one two first second',
            content_html: LIST_HTML,
        });
        const quote = samplePost(2012, {
            content: 'quoting a list',
            content_html: '<p>quoting a list</p>',
            repost_id: original.id,
            reposted_post: original,
        });

        const card = await renderCard(page, quote, 'test-quote-card');

        // The quote's own body has no list; the embedded one does.
        await expect(card.locator('.post-content ul')).toHaveCount(0);
        await expectListMarkers(card.locator('.embedded-post-content'));
    });
});
