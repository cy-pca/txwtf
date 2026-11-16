/**
 * Shared Playwright fixtures for the SPA suite.
 *
 * Drop-in replacement for `require('@playwright/test')`: re-exports everything
 * from the base module, but with a `test` whose `page` fixture seeds a
 * non-WebGL background BEFORE any page script runs.
 *
 * Why: the inline bootstrap at the bottom of txwtf/static/index.html boots the
 * three.js "earth" globe whenever WebGL is available and
 * navigator.hardwareConcurrency > 2, and the server's background setting does
 * not override that client choice. On headless CI there is no GPU, so the globe
 * software-renders via SwiftShader and adds a fixed multi-second tax to EVERY
 * step of EVERY test. That fixed cost — not broken assertions — is what pushes
 * tests over the per-test timeout budget on slower runners (see the runner
 * variance discussion in playwright.config.js).
 *
 * Both the inline bootstrap (txwtf_background_settings) and app.js
 * initializeBackgroundManager() (txwtf_background_mode) read localStorage before
 * choosing a mode, so seed both keys. addInitScript runs before page scripts on
 * every navigation, so this applies to the first goto and every reload.
 */
const base = require('@playwright/test');

const test = base.test.extend({
    page: async ({ page }, use) => {
        await page.addInitScript(() => {
            try {
                localStorage.setItem(
                    'txwtf_background_settings',
                    JSON.stringify({ mode: 'theme' }),
                );
                localStorage.setItem('txwtf_background_mode', 'theme');
            } catch (e) {
                // localStorage can throw in private mode; the page still loads.
            }
        });
        await use(page);
    },
});

module.exports = { ...base, test, expect: base.expect };
