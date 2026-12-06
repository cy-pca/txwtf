/**
 * The SPA's half of the contract with the backend (docs/FRONTEND.md,
 * "Contract with the backend"; docs/roadmap/SPA_SPLIT.md phase 1):
 *
 * - every /app URL the backend emits opens its screen, read from the
 *   app-routes table, using the real urlToScreen/navigateToScreenEntry;
 * - index.html keeps the elements the backend writes the branding into;
 * - config.json (api_base, ws_base, public_base) steers the API client, the
 *   WebSocket and the links people share.
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const APP_JS = fs.readFileSync(path.join(ROOT, 'txwtf', 'static', 'js', 'app.js'), 'utf8');
const INDEX_HTML = fs.readFileSync(path.join(ROOT, 'txwtf', 'static', 'index.html'), 'utf8');
const FRONTEND_MD = fs.readFileSync(path.join(ROOT, 'docs', 'FRONTEND.md'), 'utf8');

const { TxwtfAPI } = require('../../txwtf/static/js/api');
const TxwtfWebSocket = require('../../txwtf/static/js/txwtf-websocket');

/** Rows of a marked table in FRONTEND.md, as arrays of cells without backticks. */
function contractTable(name) {
    const m = new RegExp(`<!-- ${name}:begin -->([\\s\\S]*?)<!-- ${name}:end -->`).exec(FRONTEND_MD);
    if (!m) throw new Error(`${name} table not found in docs/FRONTEND.md`);
    return m[1].split('\n')
        .filter(line => line.startsWith('| `'))
        .map(line => line.split('|').slice(1, -1).map(cell => cell.trim().replace(/^`|`$/g, '')));
}

function extractFunction(source, name) {
    const re = new RegExp(`^(async )?function ${name}\\(`, 'm');
    const match = re.exec(source);
    if (!match) throw new Error(`function ${name} not found in app.js`);
    const end = source.indexOf('\n}\n', match.index);
    if (end < 0) throw new Error(`end of function ${name} not found`);
    return source.slice(match.index, end + 2);
}

function loadAppFunctions(names, globals) {
    const body = names.map(n => extractFunction(APP_JS, n)).join('\n')
        + `\nreturn { ${names.join(', ')} };`;
    const factory = new Function(...Object.keys(globals), body);
    return factory(...Object.values(globals));
}

describe('/app routes the backend emits', () => {
    const routes = contractTable('app-routes');

    test('the table lists the routes', () => {
        expect(routes.length).toBeGreaterThanOrEqual(7);
    });

    const spies = {
        showPost: jest.fn(),
        showHashtag: jest.fn(),
        showEmojiDetail: jest.fn(),
        showProfileScreen: jest.fn(),
        showScreen: jest.fn(),
        switchFeedTab: jest.fn(),
        showSettingsTab: jest.fn(),
        showGroupUsers: jest.fn(),
        selectConversation: jest.fn(),
    };
    const { urlToScreen, navigateToScreenEntry } = loadAppFunctions(
        ['urlToScreen', 'navigateToScreenEntry'],
        { feedState: { currentTab: 'home' }, ...spies }
    );

    test.each(routes)('%s (%s) opens %s', (route, example, screen) => {
        // The SPA routes on location.pathname; the query stays with the page.
        const pathname = new URL(example, 'https://site.test').pathname;
        const entry = urlToScreen(pathname);
        expect(entry.screen).toBe(screen);

        Object.values(spies).forEach(spy => spy.mockClear());
        navigateToScreenEntry(entry.screen, entry.data);
        const called = Object.entries(spies).filter(([, spy]) => spy.mock.calls.length);
        expect(called.length).toBeGreaterThan(0);
    });

    test('ids in the route reach the screen', () => {
        expect(urlToScreen('/app/post/42').data).toEqual({ postId: 42 });
        expect(urlToScreen('/app/profile/7').data).toEqual({ userId: 7 });
        expect(urlToScreen('/app/hashtag/bitcoin').data).toEqual({ tag: 'bitcoin' });
        expect(urlToScreen('/app/group/3').data).toEqual({ groupId: 3 });
        expect(urlToScreen('/app/messages/5').data).toEqual({ conversationId: 5 });

        Object.values(spies).forEach(spy => spy.mockClear());
        navigateToScreenEntry('group-users', { groupId: 3 });
        expect(spies.showGroupUsers).toHaveBeenCalledWith(3, '#3');

        navigateToScreenEntry('messages', { conversationId: 5 });
        expect(spies.showScreen).toHaveBeenCalledWith('messages');
        expect(spies.selectConversation).toHaveBeenCalledWith(5);
    });
});

describe('branding IDs', () => {
    const rows = contractTable('branding-ids');

    test('the table lists the title and the four elements', () => {
        expect(rows.map(r => r[0])).toEqual([
            '<title>',
            '<span id="navbar-site-title">',
            '<h1 id="login-site-title">',
            '<img id="navbar-logo" src="...">',
            '<img id="login-logo" src="...">',
        ]);
    });

    // The backend's patterns (txwtf/api/__init__.py, _rendered_index).
    test.each([
        ['<title>', /<title>.*?<\/title>/s],
        ['navbar-site-title', /<span id="navbar-site-title"[^>]*>.*?<\/span>/s],
        ['login-site-title', /<h1 id="login-site-title"[^>]*>.*?<\/h1>/s],
        ['navbar-logo', /<img id="navbar-logo"[^>]*\bsrc="[^"]*"/],
        ['login-logo', /<img id="login-logo"[^>]*\bsrc="[^"]*"/],
    ])('index.html has %s where the backend looks for it', (_, pattern) => {
        expect(INDEX_HTML).toMatch(pattern);
    });
});

describe('runtime config (config.json)', () => {
    afterEach(() => {
        delete global.fetch;
    });

    function respondWith(body, ok = true) {
        global.fetch = jest.fn(() => Promise.resolve({
            ok,
            json: () => (body === undefined ? Promise.reject(new SyntaxError('empty')) : Promise.resolve(body)),
        }));
    }

    test('an absent file keeps this origin', async () => {
        respondWith({}, false);
        const api = new TxwtfAPI();
        await api.loadRuntimeConfig();
        expect(global.fetch).toHaveBeenCalledWith('/static/config.json', expect.anything());
        expect(api.baseUrl).toBe('');
        expect(api.url('/stats/public')).toBe('/stats/public');
        expect(api.publicUrl('/l/abc')).toBe(`${window.location.origin}/l/abc`);
        expect(new TxwtfWebSocket(api).getWsUrl()).toBe(`ws://${window.location.host}`);
    });

    test('an empty file keeps this origin', async () => {
        respondWith(undefined);
        const api = new TxwtfAPI();
        await api.loadRuntimeConfig();
        expect(api.baseUrl).toBe('');
        expect(api.publicUrl('/social/p/1')).toBe(`${window.location.origin}/social/p/1`);
    });

    test('a network failure keeps this origin', async () => {
        global.fetch = jest.fn(() => Promise.reject(new TypeError('offline')));
        const api = new TxwtfAPI();
        await expect(api.loadRuntimeConfig()).resolves.toEqual({});
        expect(api.baseUrl).toBe('');
    });

    test('api_base, ws_base and public_base point elsewhere', async () => {
        respondWith({
            api_base: 'https://api.site.test/',
            ws_base: 'wss://ws.site.test',
            public_base: 'https://site.test',
        });
        const api = new TxwtfAPI();
        await api.loadRuntimeConfig();
        expect(api.url('/stats/public')).toBe('https://api.site.test/stats/public');
        expect(api.publicUrl('/app/post/1')).toBe('https://site.test/app/post/1');
        expect(new TxwtfWebSocket(api).getWsUrl()).toBe('wss://ws.site.test');
    });

    test('ws_base defaults to api_base', async () => {
        respondWith({ api_base: 'https://api.site.test' });
        const api = new TxwtfAPI();
        await api.loadRuntimeConfig();
        expect(new TxwtfWebSocket(api).getWsUrl()).toBe('wss://api.site.test');
        expect(api.publicUrl('/l/x')).toBe(`${window.location.origin}/l/x`);
    });

    test('requests wait for the config and go to api_base', async () => {
        let release;
        const configResponse = new Promise(resolve => { release = resolve; });
        global.fetch = jest.fn(url => (url === '/static/config.json'
            ? configResponse
            : Promise.resolve({
                ok: true,
                status: 200,
                headers: { get: () => 'application/json' },
                text: () => Promise.resolve('{"ok":1}'),
            })));
        const api = new TxwtfAPI();
        api.loadRuntimeConfig();
        const pending = api.request('GET', '/social/site-info', null, false);
        await Promise.resolve();
        expect(global.fetch).toHaveBeenCalledTimes(1);
        release({ ok: true, json: () => Promise.resolve({ api_base: 'https://api.site.test' }) });
        await pending;
        expect(global.fetch).toHaveBeenLastCalledWith(
            'https://api.site.test/social/site-info', expect.anything());
    });

    test('the config is fetched once', async () => {
        respondWith({});
        const api = new TxwtfAPI();
        await Promise.all([api.loadRuntimeConfig(), api.loadRuntimeConfig()]);
        expect(global.fetch).toHaveBeenCalledTimes(1);
    });

    test('app.js loads it first thing at startup', () => {
        const start = APP_JS.indexOf("document.addEventListener('DOMContentLoaded', async () => {");
        const firstAwait = APP_JS.indexOf('await ', start);
        const load = APP_JS.indexOf('api.loadRuntimeConfig()', start);
        expect(start).toBeGreaterThanOrEqual(0);
        expect(load).toBeGreaterThan(start);
        expect(load).toBeLessThan(firstAwait);
    });

    test('app.js builds no links from window.location.origin', () => {
        expect(APP_JS).not.toMatch(/window\.location\.origin/);
    });

    test('app.js fetches backend paths through api.url', () => {
        expect(APP_JS).not.toMatch(/fetch\(\s*['`]\//);
    });
});
