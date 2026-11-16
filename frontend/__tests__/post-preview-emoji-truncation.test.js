/**
 * Regression test: custom emojis disappeared from truncated post previews.
 *
 * Posts render `:shortcode:` emojis server-side into `content_html` as
 * `<img class="custom-emoji">` / `<span class="emoji">`. The old preview path
 * stripped ALL HTML from the raw `post.content` and re-processed it, but the
 * client never re-renders shortcodes, so custom emojis vanished from previews
 * until the user clicked "more".
 *
 * The fix truncates the already-rendered HTML via the DOM (truncateHtmlPreview),
 * keeping inline emoji nodes whole. This test mirrors that helper and asserts
 * emojis survive truncation.
 */

// Mirror of truncateHtmlPreview() in txwtf/static/js/app.js.
function truncateHtmlPreview(html, maxLength) {
    const container = document.createElement('div');
    container.innerHTML = html || '';

    let remaining = Math.max(0, maxLength);
    let truncated = false;

    const isEmojiNode = (node) =>
        node.nodeType === Node.ELEMENT_NODE &&
        (node.classList.contains('custom-emoji') || node.classList.contains('emoji'));

    const walk = (node) => {
        const children = Array.from(node.childNodes);
        for (const child of children) {
            if (truncated) {
                node.removeChild(child);
                continue;
            }
            if (isEmojiNode(child)) {
                if (remaining <= 0) {
                    truncated = true;
                    node.removeChild(child);
                    continue;
                }
                remaining -= 1;
            } else if (child.nodeType === Node.TEXT_NODE) {
                const text = child.textContent;
                if (text.length <= remaining) {
                    remaining -= text.length;
                } else {
                    child.textContent = text.substring(0, remaining);
                    remaining = 0;
                    truncated = true;
                }
            } else if (child.nodeType === Node.ELEMENT_NODE) {
                walk(child);
            } else {
                node.removeChild(child);
            }
        }
    };

    walk(container);
    return { html: container.innerHTML, truncated };
}

describe('truncateHtmlPreview emoji preservation', () => {
    test('keeps a custom emoji img within the truncation window', () => {
        const html =
            'hello <img class="custom-emoji" src="/social/emojis/1/image" alt=":party:" title=":party:"> world';
        const { html: out, truncated } = truncateHtmlPreview(html, 50);
        expect(out).toContain('custom-emoji');
        expect(out).toContain('hello');
        expect(out).toContain('world');
        expect(truncated).toBe(false);
    });

    test('keeps a unicode emoji span within the truncation window', () => {
        const html = 'gm <span class="emoji" title=":sun:">\u2600\ufe0f</span> everyone';
        const { html: out } = truncateHtmlPreview(html, 30);
        expect(out).toContain('class="emoji"');
        expect(out).toContain('\u2600');
    });

    test('truncates long text but preserves an emoji before the cut', () => {
        const lead = 'a'.repeat(10);
        const tail = 'b'.repeat(100);
        const html = `${lead}<img class="custom-emoji" src="/x" alt=":x:">${tail}`;
        const { html: out, truncated } = truncateHtmlPreview(html, 15);
        expect(truncated).toBe(true);
        expect(out).toContain('custom-emoji');
        // Tail text beyond the limit is dropped.
        expect(out).not.toContain('b'.repeat(100));
    });

    test('drops an emoji that falls entirely past the truncation window', () => {
        const html = `${'a'.repeat(20)}<img class="custom-emoji" src="/x" alt=":x:">`;
        const { html: out, truncated } = truncateHtmlPreview(html, 5);
        expect(truncated).toBe(true);
        expect(out).not.toContain('custom-emoji');
    });

    test('does not flag short content as truncated', () => {
        const html = 'short <span class="emoji">\u2705</span>';
        const { truncated } = truncateHtmlPreview(html, 256);
        expect(truncated).toBe(false);
    });

    test('preserves hashtag/mention chips alongside emojis', () => {
        const html =
            '<span class="hashtag">#btc</span> ' +
            '<img class="custom-emoji" src="/x" alt=":rocket:"> ' +
            '<span class="mention">@alice</span>';
        const { html: out } = truncateHtmlPreview(html, 256);
        expect(out).toContain('hashtag');
        expect(out).toContain('mention');
        expect(out).toContain('custom-emoji');
    });
});
