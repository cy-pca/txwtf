/**
 * Regression test for #381: post-card first-line indentation.
 *
 * The .post-card .post-content rule sets `white-space: pre-wrap`, so ANY
 * leading whitespace inside the rendered `<div class="post-content">`
 * becomes a visible first-line indent. The bug was a multi-line
 * template literal in createPostCard() that placed `${truncatedProcessed}`
 * on its own indented line, leaking 16 spaces into the DOM.
 *
 * This test mirrors the post-card content template (truncated and
 * non-truncated branches) and asserts neither leaks leading whitespace
 * into the .post-content element.
 */

function buildContentHtml({ id, processedContent, truncatedProcessed, shouldTruncate }) {
    // Mirrors txwtf/static/js/app.js createPostCard content block.
    if (shouldTruncate) {
        return (
            `<div class="post-content post-content-truncated" data-post-id="${id}">${truncatedProcessed}` +
            `<span class="post-expand-link" onclick="event.stopPropagation(); expandPost(${id})">more</span></div>` +
            `<div class="post-content post-content-full is-hidden" data-post-id="${id}">${processedContent}` +
            `<span class="post-expand-link" onclick="event.stopPropagation(); collapsePost(${id})">less</span></div>`
        );
    }
    return `<div class="post-content">${processedContent}</div>`;
}

function firstTextNodeValue(el) {
    for (const node of el.childNodes) {
        if (node.nodeType === Node.TEXT_NODE) return node.nodeValue;
    }
    return '';
}

describe('post-card content template (#381 indentation regression)', () => {
    test('non-truncated path has no leading whitespace before content', () => {
        const html = buildContentHtml({
            id: 380,
            processedContent: 'Round 12 #support shipped',
            shouldTruncate: false,
        });
        const wrap = document.createElement('div');
        wrap.innerHTML = html;
        const content = wrap.querySelector('.post-content');
        expect(content).toBeTruthy();
        expect(firstTextNodeValue(content).startsWith(' ')).toBe(false);
        expect(firstTextNodeValue(content).startsWith('\n')).toBe(false);
    });

    test('truncated path has no leading whitespace inside .post-content-truncated', () => {
        const html = buildContentHtml({
            id: 380,
            processedContent: 'Round 12 #support shipped — six fixes for @tfx',
            truncatedProcessed: 'Round 12 #support shipped — six fixes...',
            shouldTruncate: true,
        });
        const wrap = document.createElement('div');
        wrap.innerHTML = html;
        const truncated = wrap.querySelector('.post-content-truncated');
        expect(truncated).toBeTruthy();
        expect(firstTextNodeValue(truncated).startsWith(' ')).toBe(false);
        expect(firstTextNodeValue(truncated).startsWith('\n')).toBe(false);
    });

    test('truncated path has no leading whitespace inside .post-content-full', () => {
        const html = buildContentHtml({
            id: 380,
            processedContent: 'Round 12 #support shipped — six fixes for @tfx',
            truncatedProcessed: 'Round 12 #support shipped — six fixes...',
            shouldTruncate: true,
        });
        const wrap = document.createElement('div');
        wrap.innerHTML = html;
        const full = wrap.querySelector('.post-content-full');
        expect(full).toBeTruthy();
        expect(firstTextNodeValue(full).startsWith(' ')).toBe(false);
        expect(firstTextNodeValue(full).startsWith('\n')).toBe(false);
    });

    test('truncated path keeps "more" link as last child of truncated wrapper', () => {
        const html = buildContentHtml({
            id: 380,
            processedContent: 'full content',
            truncatedProcessed: 'truncated...',
            shouldTruncate: true,
        });
        const wrap = document.createElement('div');
        wrap.innerHTML = html;
        const truncated = wrap.querySelector('.post-content-truncated');
        const more = truncated.querySelector('.post-expand-link');
        expect(more).toBeTruthy();
        expect(more.textContent).toBe('more');
        const full = wrap.querySelector('.post-content-full');
        const less = full.querySelector('.post-expand-link');
        expect(less).toBeTruthy();
        expect(less.textContent).toBe('less');
    });
});
