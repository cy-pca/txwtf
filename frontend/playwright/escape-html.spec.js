/**
 * escapeHtml() correctness, in the context it is actually used in.
 *
 * The original implementation set textContent and read back innerHTML. That
 * escapes &, < and >, but NOT quotes -- which is fine between tags and wrong
 * inside an attribute value, where an unescaped quote closes the attribute and
 * everything after it is parsed as markup. The function is used in both
 * contexts throughout app.js, including `title="${escapeHtml(user_agent)}"`
 * where the value comes off the wire.
 *
 * These tests are about the escaping itself rather than any one screen, so
 * they call the function directly and then prove the consequence by building
 * real markup with it.
 */
const { test, expect } = require('./fixtures');

async function loadApp(page) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(() => typeof escapeHtml === 'function');
}

test.describe('escapeHtml', () => {
  test('escapes the characters that matter between tags', async ({ page }) => {
    await loadApp(page);
    const out = await page.evaluate(() =>
      escapeHtml('<script>alert(1)</script> & more')
    );
    expect(out).not.toContain('<script>');
    expect(out).toContain('&lt;');
    expect(out).toContain('&amp;');
  });

  test('escapes double and single quotes', async ({ page }) => {
    await loadApp(page);
    const out = await page.evaluate(() => escapeHtml(`he said "hi" and 'bye'`));
    expect(out).not.toContain('"');
    expect(out).not.toContain("'");
    expect(out).toContain('&quot;');
    expect(out).toContain('&#39;');
  });

  test('a quote in a value cannot break out of an attribute', async ({ page }) => {
    // The concrete failure: a title attribute built from an untrusted value.
    // Before quotes were escaped, this injected a real onmouseover handler.
    await loadApp(page);
    const fired = await page.evaluate(() => {
      window.__pwned = false;
      const hostile = '" onmouseover="window.__pwned=true" x="';
      const host = document.createElement('div');
      host.innerHTML = `<span id="probe" title="${escapeHtml(hostile)}">hover</span>`;
      document.body.appendChild(host);
      const probe = host.querySelector('#probe');
      return {
        hasHandler: probe.hasAttribute('onmouseover'),
        // The whole hostile string should survive as the title's TEXT.
        title: probe.getAttribute('title'),
      };
    });
    expect(fired.hasHandler).toBe(false);
    expect(fired.title).toBe('" onmouseover="window.__pwned=true" x="');
  });

  test('an img onerror payload does not execute from an attribute', async ({ page }) => {
    await loadApp(page);
    const pwned = await page.evaluate(async () => {
      window.__pwned2 = false;
      const hostile = '"><img src=x onerror="window.__pwned2=true">';
      const host = document.createElement('div');
      host.innerHTML = `<span title="${escapeHtml(hostile)}">x</span>`;
      document.body.appendChild(host);
      await new Promise((r) => setTimeout(r, 100));
      return { injected: !!host.querySelector('img'), flag: window.__pwned2 };
    });
    expect(pwned.injected).toBe(false);
    expect(pwned.flag).toBe(false);
  });

  test('escaped text still reads normally to a human', async ({ page }) => {
    // Entities are decoded on render, so escaping quotes must not change what
    // the user actually sees.
    await loadApp(page);
    const shown = await page.evaluate(() => {
      const host = document.createElement('div');
      host.innerHTML = `<span id="t">${escapeHtml(`O'Brien said "hi"`)}</span>`;
      document.body.appendChild(host);
      return host.querySelector('#t').textContent;
    });
    expect(shown).toBe(`O'Brien said "hi"`);
  });

  test('falsy input is empty rather than "undefined"', async ({ page }) => {
    await loadApp(page);
    const out = await page.evaluate(() => [
      escapeHtml(''),
      escapeHtml(null),
      escapeHtml(undefined),
    ]);
    expect(out).toEqual(['', '', '']);
  });
});
