/**
 * Regression test for #371: mentions/hashtags clickable but not colored in feed.
 *
 * Embedded (quoted / reposted / parent-context) posts render their content in
 * `<div class="embedded-post-content">` inside `.embedded-post`, while normal
 * cards use `.post-card .post-content`. processPostContent() wraps mentions in
 * `<span class="mention">` and hashtags in `<span class="hashtag">` in BOTH
 * cases, so they are clickable everywhere. But the color rules were scoped to
 * `.post-card .post-content .mention` / `.hashtag`, so embedded content showed
 * mentions clickable-but-not-blue. Opening the standalone post page (a normal
 * `.post-card`) styled them correctly, which is exactly what the report
 * described.
 *
 * This test asserts the CSS now also styles `.embedded-post-content` mentions
 * and hashtags, and that processPostContent emits the span classes the rules
 * target.
 */

const fs = require('fs');
const path = require('path');

const CSS = fs.readFileSync(
    path.join(__dirname, '..', '..', 'txwtf', 'static', 'css', 'app.css'),
    'utf8'
);

// Mirror of processPostContent() mention/hashtag span output (txwtf/static/js/app.js).
function processPostContent(content) {
    if (!content) return '';
    let processed = content;
    processed = processed.replace(/<a\b([^>]*?)>(@[^<]+)<\/a>/g, (match, attrs, label) => {
        const hrefMatch = attrs.match(/href\s*=\s*"\/user\/([^"]+)"/);
        const isMention = /class\s*=\s*"[^"]*\bmention\b[^"]*"/.test(attrs);
        if (!hrefMatch || !isMention) return match;
        return `<span class="mention" onclick="showUserByUsername('${hrefMatch[1]}')">${label}</span>`;
    });
    processed = processed.replace(/(^|[^"\w])@(\w+)/g, '$1<span class="mention" onclick="showUserByUsername(\'$2\')">@$2</span>');
    return processed;
}

function ruleExists(selector) {
    // Crude but sufficient: the selector text appears followed by a `{` block
    // containing a `color:` declaration.
    const idx = CSS.indexOf(selector);
    if (idx === -1) return false;
    const open = CSS.indexOf('{', idx);
    const close = CSS.indexOf('}', open);
    if (open === -1 || close === -1) return false;
    return /color\s*:/.test(CSS.slice(open, close));
}

describe('embedded-post mention/hashtag styling (#371)', () => {
    test('processPostContent wraps backend mention anchor in span.mention', () => {
        const out = processPostContent(
            '<a href="/user/ChadFromJira" class="mention">@ChadFromJira</a> hi'
        );
        expect(out).toContain('<span class="mention"');
        expect(out).toContain("showUserByUsername('ChadFromJira')");
    });

    test('processPostContent wraps plain-text leading mention in span.mention', () => {
        const out = processPostContent('@ChadFromJira hi');
        expect(out.startsWith('<span class="mention"')).toBe(true);
    });

    test('CSS styles mentions inside .embedded-post-content', () => {
        expect(ruleExists('.embedded-post-content .mention')).toBe(true);
    });

    test('CSS styles hashtags inside .embedded-post-content', () => {
        expect(ruleExists('.embedded-post-content .hashtag')).toBe(true);
    });

    test('normal post-card mention styling is still present', () => {
        expect(ruleExists('.post-card .post-content .mention')).toBe(true);
    });
});
