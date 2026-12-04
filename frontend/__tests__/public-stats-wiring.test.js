/**
 * Wiring tests for the public traffic figures (TA7 of
 * docs/roadmap/TRAFFIC_ANALYTICS.md, section 8).
 *
 * - /app/public-stats round-trips through urlToScreen/screenToUrl, and a
 *   logged-out visitor is shown it rather than the login screen;
 * - public-stats.js draws a /stats/public response, leaves out hidden
 *   sections, and says so when the figures are turned off.
 */

const fs = require('fs');
const path = require('path');

const ROOT = path.join(__dirname, '..', '..');
const APP_JS = fs.readFileSync(path.join(ROOT, 'txwtf', 'static', 'js', 'app.js'), 'utf8');
const PUBLIC_JS = fs.readFileSync(
    path.join(ROOT, 'txwtf', 'static', 'js', 'public-stats.js'), 'utf8');
const INDEX_HTML = fs.readFileSync(path.join(ROOT, 'txwtf', 'static', 'index.html'), 'utf8');

/** The source of a top-level `function name(...)` in app.js. */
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

describe('/app/public-stats deep link', () => {
    const { urlToScreen, screenToUrl } = loadAppFunctions(
        ['urlToScreen', 'screenToUrl'],
        { feedState: { currentTab: 'home' } }
    );

    test('round-trips through urlToScreen and screenToUrl', () => {
        expect(urlToScreen('/app/public-stats')).toEqual({ screen: 'public-stats', data: null });
        expect(screenToUrl('public-stats')).toBe('/app/public-stats');
    });

    test('is shown to a logged-out visitor', () => {
        const showScreen = jest.fn();
        const showPost = jest.fn();
        const { routeFromCurrentUrl } = loadAppFunctions(
            ['routeFromCurrentUrl', 'urlToScreen'],
            {
                location: { pathname: '/app/public-stats' },
                showScreen,
                showPost,
                feedState: { currentTab: 'home' },
            }
        );
        routeFromCurrentUrl(true);
        expect(showScreen).toHaveBeenCalledWith('public-stats');
        expect(showScreen).not.toHaveBeenCalledWith('login');
    });

    test('index.html has the screen and loads the script', () => {
        expect(INDEX_HTML).toContain('id="screen-public-stats"');
        expect(INDEX_HTML).toContain('id="public-stats-root"');
        expect(INDEX_HTML).toContain('src="/static/js/public-stats.js"');
    });

    test('showScreen loads the figures', () => {
        expect(extractFunction(APP_JS, 'showScreen')).toMatch(
            /case 'public-stats':[\s\S]*?loadPublicStats\(\)/
        );
    });
});

function payload(overrides = {}) {
    const daily = Array.from({ length: 30 }, (_, i) => ({
        date: `2026-11-${String(i + 1).padStart(2, '0')}`,
        requests: i * 10,
    }));
    const window = {
        start: '2026-12-03T13:00:00+00:00',
        end: '2026-12-04T12:30:00+00:00',
        total: 200,
        countries: [
            { country: 'US', requests: 100, share: 0.5 },
            { country: 'FR', requests: 30, share: 0.15 },
        ],
        other: { requests: 70, share: 0.35 },
    };
    return {
        generated_at: '2026-12-04T12:30:00+00:00',
        cache_seconds: 60,
        sections: ['rates', 'live', 'countries', 'daily'],
        rates: {
            end: '2026-12-04T12:29:50+00:00',
            per_second_minute: 1.5,
            per_second_hour: 0.75,
            per_second_day: 0.25,
            today_start: '2026-12-04T00:00:00+00:00',
            peak_minute: { t: '2026-12-04T09:13:00+00:00', requests: 1800, per_second: 30 },
        },
        live: { connections: 7, users_online: 3, online_seconds: 300 },
        countries: { min_clients: 10, day: window, week: window },
        daily,
        ...overrides,
    };
}

describe('public-stats.js', () => {
    let intervals;

    beforeAll(() => {
        new Function(PUBLIC_JS)();
    });

    beforeEach(() => {
        document.body.innerHTML =
            '<section id="screen-public-stats" class="screen">' +
            '<div id="public-stats-root"></div></section>';
        intervals = jest.spyOn(window, 'setInterval').mockReturnValue(1);
    });

    afterEach(() => {
        intervals.mockRestore();
        delete global.fetch;
    });

    async function draw(response) {
        global.fetch = jest.fn(() => Promise.resolve(response));
        window.loadPublicStats();
        await new Promise(resolve => setTimeout(resolve, 0));
        await new Promise(resolve => setTimeout(resolve, 0));
        return document.getElementById('public-stats-root').textContent;
    }

    function ok(body) {
        return { ok: true, status: 200, json: () => Promise.resolve(body) };
    }

    test('draws every section', async () => {
        const text = await draw(ok(payload()));
        expect(global.fetch).toHaveBeenCalledWith('/stats/public', expect.anything());
        expect(text).toContain('Requests per second');
        expect(text).toContain('1.5');
        expect(text).toContain('Users online');
        expect(text).toContain('Other');
        expect(text).toContain('at least 10 different clients');
        expect(text).toContain('Requests per day');
        // Without ApexCharts the days are a table.
        expect(document.querySelectorAll('#public-stats-root tr').length).toBe(30);
        expect(intervals).toHaveBeenCalledWith(expect.any(Function), 60000);
    });

    test('leaves hidden sections out', async () => {
        const text = await draw(ok(payload({
            sections: ['daily'], rates: null, live: null, countries: null,
        })));
        expect(text).not.toContain('Requests per second');
        expect(text).not.toContain('Users online');
        expect(text).not.toContain('Where requests come from');
        expect(text).toContain('Requests per day');
    });

    test('says when the figures are turned off', async () => {
        const text = await draw({ ok: false, status: 404, json: () => Promise.resolve({}) });
        expect(text).toContain('turned off');
    });

    test('country codes are drawn as text', async () => {
        const body = payload();
        body.countries.day.countries = [
            { country: '<img src=x onerror=alert(1)>', requests: 1, share: 1 },
        ];
        await draw(ok(body));
        expect(document.querySelector('#public-stats-root img')).toBeNull();
    });
});
