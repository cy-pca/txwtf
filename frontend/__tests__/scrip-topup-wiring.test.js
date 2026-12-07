/**
 * Wiring tests for the Top Up SCRIP screen (docs/SQUARE_SETUP.md §5).
 *
 * Unlike the mirror-based routing tests, these pull the real function
 * sources out of app.js and run them against stubs, so a drift between the
 * SPA and the backend's event contract fails here:
 *
 * - /app/topup must round-trip through urlToScreen/screenToUrl.
 * - The SPA must subscribe to the channel and event type the backend uses
 *   for balance changes (txwtf/core/events.py: emit_bank_event publishes
 *   EventType.BANK_BALANCE_CHANGED on events.bank.<user_id>). Those come
 *   from frontend/fixtures/events.json, which the backend's
 *   tests/test_events_fixture.py exports and keeps current.
 * - A balance change while on the top-up screen refreshes its balance.
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const APP_JS = fs.readFileSync(path.join(ROOT, 'txwtf', 'static', 'js', 'app.js'), 'utf8');
const TOPUP_JS = fs.readFileSync(path.join(ROOT, 'txwtf', 'static', 'js', 'topup.js'), 'utf8');
const EVENTS = JSON.parse(
    fs.readFileSync(path.join(__dirname, '..', 'fixtures', 'events.json'), 'utf8'));

/**
 * Return the source of a top-level `function name(...)` in app.js. Top-level
 * functions there open at column 0 and close with a `}` alone on a line.
 */
function extractFunction(source, name) {
    const re = new RegExp(`^(async )?function ${name}\\(`, 'm');
    const match = re.exec(source);
    if (!match) throw new Error(`function ${name} not found in app.js`);
    const end = source.indexOf('\n}\n', match.index);
    if (end < 0) throw new Error(`end of function ${name} not found`);
    return source.slice(match.index, end + 2);
}

/**
 * Evaluate the named app.js functions with `globals` in scope and return
 * them by name.
 */
function loadAppFunctions(names, globals) {
    const body = names.map(n => extractFunction(APP_JS, n)).join('\n')
        + `\nreturn { ${names.join(', ')} };`;
    const factory = new Function(...Object.keys(globals), body);
    return factory(...Object.values(globals));
}

function backendEventType(constName) {
    const value = EVENTS.event_types[constName];
    if (!value) throw new Error(`${constName} not found in events.json`);
    return value;
}

function backendBankChannelPrefix() {
    const m = /^(.+)\.\{user_id\}$/.exec(EVENTS.channels.bank || '');
    if (!m) throw new Error('bank channel not found in events.json');
    return m[1];
}

describe('/app/topup deep link', () => {
    const { urlToScreen, screenToUrl } = loadAppFunctions(
        ['urlToScreen', 'screenToUrl'],
        { feedState: { currentTab: 'home' } }
    );

    test('urlToScreen resolves /app/topup to the topup screen', () => {
        expect(urlToScreen('/app/topup')).toEqual({ screen: 'topup', data: null });
        expect(urlToScreen('/app/topup/')).toEqual({ screen: 'topup', data: null });
    });

    test('topup round-trips through screenToUrl', () => {
        const url = screenToUrl('topup');
        expect(url).toBe('/app/topup');
        expect(urlToScreen(url).screen).toBe('topup');
    });

    test('index.html has the screen the route shows', () => {
        const html = fs.readFileSync(path.join(ROOT, 'txwtf', 'static', 'index.html'), 'utf8');
        expect(html).toContain('id="screen-topup"');
    });
});

describe('live SCRIP balance updates', () => {
    function makeHarness(currentScreen) {
        const handlers = {};
        const ws = {
            on: jest.fn((type, cb) => { handlers[type] = cb; }),
            connect: jest.fn(() => Promise.resolve()),
        };
        const stubs = {
            api: { ws, initWebSocket: jest.fn() },
            state: { user: { id: 42 }, currentScreen },
            updateWebSocketStatus: jest.fn(),
            showNotification: jest.fn(),
            loadTransferScreen: jest.fn(),
            loadUserBalances: jest.fn(),
            refreshTopupBalance: jest.fn(),
            console: { log: () => {}, warn: () => {}, error: () => {} },
        };
        const fns = loadAppFunctions(
            ['initWebSocketConnection', 'setupWebSocketHandlers', 'handleBalanceUpdate'],
            stubs
        );
        return { fns, ws, handlers, stubs };
    }

    test('subscribes to the per-user bank channel the backend publishes on', async () => {
        const { fns, ws } = makeHarness('feed');
        await fns.initWebSocketConnection();
        const channels = ws.connect.mock.calls[0][0];
        expect(channels).toContain(`${backendBankChannelPrefix()}.42`);
    });

    test('listens for the backend balance event type', () => {
        const { fns, handlers } = makeHarness('feed');
        fns.setupWebSocketHandlers();
        const eventType = backendEventType('BANK_BALANCE_CHANGED');
        expect(eventType).toBe('bank.balance_changed');
        expect(typeof handlers[eventType]).toBe('function');
    });

    test('a balance change on the top-up screen refreshes its balance', () => {
        const { fns, handlers, stubs } = makeHarness('topup');
        fns.setupWebSocketHandlers();
        handlers['bank.balance_changed']({
            event_type: 'bank.balance_changed',
            channel: 'events.bank.42',
            data: { account_id: 7, currency: 'SCRIP', balance: '50.0000' },
        });
        expect(stubs.refreshTopupBalance).toHaveBeenCalledTimes(1);
        expect(stubs.loadTransferScreen).not.toHaveBeenCalled();
    });

    test('a balance change elsewhere leaves the top-up screen alone', () => {
        const { fns, handlers, stubs } = makeHarness('transfer');
        fns.setupWebSocketHandlers();
        handlers['bank.balance_changed']({ event_type: 'bank.balance_changed', data: {} });
        expect(stubs.loadTransferScreen).toHaveBeenCalledTimes(1);
        expect(stubs.refreshTopupBalance).not.toHaveBeenCalled();
    });
});

describe('topup.js', () => {
    const IDS = [
        'topup-pay-status', 'topup-disabled-msg', 'topup-content', 'topup-pay-block',
        'topup-balance', 'topup-runway', 'topup-sku-list',
    ];

    beforeEach(() => {
        document.body.innerHTML = IDS.map(id => `<div id="${id}"></div>`).join('');
        global.api = {
            getSquarePublicConfig: jest.fn(() => Promise.resolve({ enabled: true, configured: true })),
            getScripBalance: jest.fn(() => Promise.resolve({ balance: '12.5000', runway_days: 3 })),
            listBillingSKUs: jest.fn(() => Promise.resolve({ skus: [] })),
        };
        // topup.js is a browser IIFE that exports onto window.
        new Function(TOPUP_JS)();
    });

    afterEach(() => {
        delete global.api;
        delete window.loadTopupScreen;
        delete window.refreshTopupBalance;
        delete window.topupPay;
    });

    test('loads only SCRIP packs', async () => {
        await window.loadTopupScreen();
        expect(global.api.listBillingSKUs).toHaveBeenCalledWith({ kind: 'scrip_pack' });
        expect(document.getElementById('topup-balance').textContent).toBe('12.5000 SCRIP');
    });

    test('exports refreshTopupBalance for the websocket handler', async () => {
        expect(typeof window.refreshTopupBalance).toBe('function');
        global.api.getScripBalance.mockResolvedValue({ balance: '62.5000', runway_days: null });
        await window.refreshTopupBalance();
        expect(document.getElementById('topup-balance').textContent).toBe('62.5000 SCRIP');
        expect(document.getElementById('topup-runway').textContent).toBe('∞');
    });
});
