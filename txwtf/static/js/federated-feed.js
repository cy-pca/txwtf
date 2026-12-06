/**
 * Cards for the federated timeline (the feed's Network tab).
 *
 * Posts from peer domains come from GET /social/timeline/federated
 * (docs/FEDERATION.md#subscriptions-and-the-federated-timeline). They are not
 * local posts: they have no local id, so they get no like, reply or repost
 * buttons, only a link to the post on its home server. `content_html` is
 * rendered and sanitized by this server from the plain text; every other field
 * is escaped here.
 *
 * Exposes `window.TxwtfFederatedFeed` in the browser and a CommonJS export
 * under Node/jest.
 */
(function (root, factory) {
    'use strict';
    const api = factory();
    if (typeof module === 'object' && module.exports) {
        module.exports = api;
    }
    if (root) {
        root.TxwtfFederatedFeed = api;
    }
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    const SATELLITE = '📡';

    function escapeHtml(value) {
        return String(value === null || value === undefined ? '' : value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    // Only https links leave the page; anything else is dropped.
    function safeUrl(url) {
        return typeof url === 'string' && /^https:\/\/[^\s"'<>]+$/i.test(url) ? url : null;
    }

    function timeAgo(timestamp, now) {
        if (!timestamp) return '';
        const date = new Date(timestamp);
        if (isNaN(date.getTime())) return '';
        const secs = Math.floor(((now || new Date()) - date) / 1000);
        if (secs < 60) return 'just now';
        if (secs < 3600) return `${Math.floor(secs / 60)}m ago`;
        if (secs < 86400) return `${Math.floor(secs / 3600)}h ago`;
        return date.toLocaleDateString();
    }

    function renderFederatedPostHtml(post, now) {
        const p = post || {};
        const origin = p.origin_domain || '';
        const username = p.author_username || 'unknown';
        const address = `@${username}@${origin}`;
        const url = safeUrl(p.url);
        const time = escapeHtml(timeAgo(p.created_at, now));
        const timeHtml = url
            ? `<div class="post-time"><a href="${escapeHtml(url)}" target="_blank" rel="noopener noreferrer" title="Open on ${escapeHtml(origin)}">${time}</a></div>`
            : `<div class="post-time">${time}</div>`;
        const edited = p.edited_at ? '<span class="is-size-7 has-text-grey ml-1">(edited)</span>' : '';
        const reply = p.is_reply
            ? '<div class="reply-indicator"><span class="icon"><i class="fas fa-reply"></i></span><span>Reply</span></div>'
            : '';
        // No whitespace between the tag and the body: .post-content is pre-wrap.
        return (
            reply +
            '<div class="post-header">' +
            '<div class="post-author-info">' +
            `<span class="post-author-name">${escapeHtml(username)}</span>` +
            `<span class="tag is-info is-light txwtf-origin-badge ml-1" title="From ${escapeHtml(origin)}">${SATELLITE} ${escapeHtml(origin)}</span>` +
            `<span class="post-author-username">${escapeHtml(address)}</span>` +
            edited +
            timeHtml +
            '</div>' +
            '</div>' +
            `<div class="post-content">${p.content_html || escapeHtml(p.content || '')}</div>`
        );
    }

    function createFederatedPostCard(post, doc) {
        const d = doc || (typeof document !== 'undefined' ? document : null);
        const card = d.createElement('div');
        card.className = 'post-card is-federated';
        card.dataset.objectId = (post && post.object_id) || '';
        card.innerHTML = renderFederatedPostHtml(post);
        return card;
    }

    return {
        escapeHtml,
        safeUrl,
        timeAgo,
        renderFederatedPostHtml,
        createFederatedPostCard,
    };
});
