/**
 * Tests for the custom emoji feature (#440).
 *
 * Custom emojis are rendered server-side into <img class="custom-emoji"> (or a
 * <span class="custom-emoji"> for unicode glyphs) and displayed verbatim in the
 * feed. Users manage their emojis from a settings tab mirroring the shortlink
 * manager. These tests assert the CSS styling and the management UI markers are
 * present, plus a small mirror of the create-emoji validation logic.
 */

const fs = require('fs');
const path = require('path');

const CSS = fs.readFileSync(
    path.join(__dirname, '..', '..', 'txwtf', 'static', 'css', 'app.css'),
    'utf8'
);
const HTML = fs.readFileSync(
    path.join(__dirname, '..', '..', 'txwtf', 'static', 'index.html'),
    'utf8'
);
const APP_JS = fs.readFileSync(
    path.join(__dirname, '..', '..', 'txwtf', 'static', 'js', 'app.js'),
    'utf8'
);

// Mirror of the client-side guard in submitCreateEmoji() (txwtf/static/js/app.js).
function validateEmojiInput({ name, imageUrl, unicode }) {
    if (!name) return 'Please enter a shortcode name.';
    if (!imageUrl && !unicode) {
        return 'Provide either an image URL or a unicode character.';
    }
    return null;
}

describe('custom emoji styling (#440)', () => {
    test('CSS defines a .custom-emoji rule', () => {
        expect(CSS).toContain('.custom-emoji');
    });

    test('.custom-emoji constrains height for inline display', () => {
        const idx = CSS.indexOf('.custom-emoji {');
        expect(idx).toBeGreaterThan(-1);
        const block = CSS.slice(idx, CSS.indexOf('}', idx));
        expect(/height\s*:/.test(block)).toBe(true);
    });
});

describe('custom emoji management UI (#440)', () => {
    test('settings has an Emojis tab and content section', () => {
        expect(HTML).toContain('profile-tab-emojis');
        expect(HTML).toContain('profile-content-emojis');
    });

    test('create emoji modal is present', () => {
        expect(HTML).toContain('create-emoji-modal');
        expect(HTML).toContain('create-emoji-name');
        expect(HTML).toContain('create-emoji-image-url');
    });

    test('app.js wires up emoji management functions', () => {
        expect(APP_JS).toContain('function loadProfileEmojis');
        expect(APP_JS).toContain('function submitCreateEmoji');
        expect(APP_JS).toContain('function deleteEmoji');
        expect(APP_JS).toContain('function showTransferEmojiPrompt');
    });
});

describe('Slack emoji import UI', () => {
    test('settings has an Import from Slack button and modal', () => {
        expect(HTML).toContain('showImportSlackEmojiModal()');
        expect(HTML).toContain('import-slack-emoji-modal');
        expect(HTML).toContain('import-slack-emoji-json');
    });

    test('app.js wires up the Slack import functions', () => {
        expect(APP_JS).toContain('function showImportSlackEmojiModal');
        expect(APP_JS).toContain('function submitSlackEmojiImport');
        expect(APP_JS).toContain('/social/emojis/import/slack');
    });

    test('CSS defines an .emoji rule for unicode glyphs', () => {
        expect(CSS).toContain('.emoji {');
    });
});

describe('create emoji validation (#440)', () => {
    test('rejects empty name', () => {
        expect(validateEmojiInput({ name: '', imageUrl: 'https://x/y.png' }))
            .toMatch(/shortcode name/);
    });

    test('rejects missing image and unicode', () => {
        expect(validateEmojiInput({ name: 'parrot', imageUrl: '', unicode: '' }))
            .toMatch(/image URL or a unicode/);
    });

    test('accepts a valid image emoji', () => {
        expect(validateEmojiInput({ name: 'parrot', imageUrl: 'https://x/y.png' }))
            .toBeNull();
    });

    test('accepts a valid unicode emoji', () => {
        expect(validateEmojiInput({ name: 'smile', imageUrl: '', unicode: '\u{1F604}' }))
            .toBeNull();
    });
});
