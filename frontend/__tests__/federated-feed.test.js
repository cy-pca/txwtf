/**
 * @jest-environment jsdom
 *
 * Cards for the federated timeline (txwtf/static/js/federated-feed.js) and
 * the Network tab's wiring in the SPA.
 */
const fs = require('fs');
const path = require('path');
const feed = require('../../txwtf/static/js/federated-feed');

const POST = {
    object_id: 'alpha.example/post/1',
    origin_domain: 'alpha.example',
    actor: 'alice@alpha.example',
    author_username: 'alice',
    content: 'hello',
    content_html: 'hello <a class="mention" href="https://alpha.example/user/bob">@bob</a>',
    created_at: '2026-12-05T12:00:00+00:00',
    edited_at: null,
    is_reply: false,
    url: 'https://alpha.example/app/post/1',
};

describe('federated post cards', () => {
    it('shows the author, origin and a link to the post on its home server', () => {
        const html = feed.renderFederatedPostHtml(POST, new Date('2026-12-05T12:00:30Z'));
        expect(html).toContain('@alice@alpha.example');
        expect(html).toContain('📡 alpha.example');
        expect(html).toContain('href="https://alpha.example/app/post/1"');
        expect(html).toContain('just now');
        expect(html).toContain('<div class="post-content">hello <a class="mention"');
        expect(html).not.toContain('(edited)');
    });

    it('escapes every field but the server-rendered body', () => {
        const html = feed.renderFederatedPostHtml({
            ...POST,
            author_username: '<img src=x onerror=alert(1)>',
            origin_domain: 'evil"><script>',
        });
        expect(html).not.toContain('<img src=x');
        expect(html).not.toContain('<script>');
    });

    it('drops links that are not https', () => {
        expect(feed.safeUrl('javascript:alert(1)')).toBeNull();
        expect(feed.safeUrl('http://alpha.example/app/post/1')).toBeNull();
        const html = feed.renderFederatedPostHtml({ ...POST, url: 'javascript:alert(1)' });
        expect(html).not.toContain('javascript:');
    });

    it('marks edits and replies, and falls back to escaped text', () => {
        const html = feed.renderFederatedPostHtml({
            ...POST,
            content_html: '',
            content: '<b>raw</b>',
            edited_at: '2026-12-05T13:00:00+00:00',
            is_reply: true,
        });
        expect(html).toContain('(edited)');
        expect(html).toContain('reply-indicator');
        expect(html).toContain('&lt;b&gt;raw&lt;/b&gt;');
    });

    it('builds a card element with no local post actions', () => {
        const card = feed.createFederatedPostCard(POST, document);
        expect(card.className).toContain('is-federated');
        expect(card.dataset.objectId).toBe('alpha.example/post/1');
        expect(card.querySelector('.post-actions')).toBeNull();
    });
});

describe('Network tab wiring', () => {
    const root = path.join(__dirname, '../../txwtf/static');
    const index = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
    const app = fs.readFileSync(path.join(root, 'js/app.js'), 'utf8');

    it('has a tab button and loads the module before app.js', () => {
        expect(index).toContain('id="tab-federated"');
        expect(index).toContain("switchFeedTab('federated')");
        expect(index.indexOf('/static/js/federated-feed.js')).toBeGreaterThan(-1);
        expect(index.indexOf('/static/js/federated-feed.js')).toBeLessThan(
            index.indexOf('/static/js/app.js')
        );
    });

    it('reads the federated timeline with a cursor', () => {
        expect(app).toContain("'/social/timeline/federated'");
        expect(app).toContain('params.cursor = feedState.nextCursor');
        expect(app).toContain("federated: document.getElementById('tab-federated')");
    });
});
