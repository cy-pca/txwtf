/**
 * Regression tests for #357 (notification.message) and #370 (link-preview
 * og_description). Both fields may contain server-rendered HTML markup that
 * must be rendered as plain text in the UI, not as literal tags or escaped
 * entities. The fix in txwtf/static/js/app.js uses a shared stripHtmlTags()
 * helper backed by a detached DOM element. These tests mirror that
 * implementation against jsdom and verify the contract.
 */

function stripHtmlTags(text) {
    if (!text) return '';
    const div = document.createElement('div');
    div.innerHTML = String(text);
    return (div.textContent || div.innerText || '').replace(/\s+/g, ' ').trim();
}

function escapeHtml(text) {
    if (!text) return '';
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

describe('stripHtmlTags (notification + link-preview HTML stripping)', () => {
    test('plain text passes through unchanged', () => {
        expect(stripHtmlTags('hello world')).toBe('hello world');
    });

    test('removes <p> wrapper preserving inner text (#370)', () => {
        expect(stripHtmlTags('<p>atxcf.club -&gt; tx.wtf</p>')).toBe('atxcf.club -> tx.wtf');
    });

    test('removes nested inline tags (#357)', () => {
        expect(stripHtmlTags('<p>hello <strong>world</strong></p>')).toBe('hello world');
    });

    test('returns empty string for null/undefined/empty', () => {
        expect(stripHtmlTags(null)).toBe('');
        expect(stripHtmlTags(undefined)).toBe('');
        expect(stripHtmlTags('')).toBe('');
    });

    test('collapses internal whitespace', () => {
        expect(stripHtmlTags('<p>foo</p>\n<p>bar</p>')).toBe('foo bar');
    });

    test('coerces non-strings', () => {
        expect(stripHtmlTags(123)).toBe('123');
    });
});

describe('escape after strip (the display pipeline)', () => {
    test('HTML input produces no literal markup in the rendered output (#357/#370)', () => {
        const raw = '<p>hello <em>world</em></p>';
        const out = escapeHtml(stripHtmlTags(raw));
        // No raw or escaped tag artifacts.
        expect(out).not.toMatch(/<p>|<em>|&lt;p&gt;|&lt;em&gt;/);
        expect(out).toBe('hello world');
    });

    test('truncation happens after stripping so we never cut mid-tag (#370)', () => {
        const longHtml = '<p>' + 'a'.repeat(200) + '</p>';
        const plain = stripHtmlTags(longHtml);
        const truncated = plain.length > 150 ? plain.substring(0, 150) + '...' : plain;
        expect(truncated.endsWith('...')).toBe(true);
        // Should not contain any partial tag fragments.
        expect(truncated).not.toMatch(/<|>/);
    });
});
