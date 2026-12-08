/**
 * Site Settings -> Traffic tab (TA4 of docs/roadmap/TRAFFIC_ANALYTICS.md).
 *
 * The tab reads /admin/traffic/live, /series and /top, all behind
 * StatsTrafficView. As in the other admin specs, window.txwtfApi (the same
 * object as `api`) is stubbed rather than run against real traffic: the
 * backend in this lane has had almost none, and an unstubbed call would 401
 * and log the page out. With `socket: true` the events socket is a stub too:
 * window.__ws.push(live) delivers a traffic.live push to the tab, and
 * window.__ws.send(message) any other server message.
 *
 * Nothing here depends on the wall clock: times come from what the tab
 * asked for or drew, so a test can't straddle a minute boundary.
 */
const { test, expect } = require('./fixtures');

const LIVE = {
  start: '2026-12-04T12:00:00+00:00',
  end: '2026-12-04T12:01:00+00:00',
  window_seconds: 60,
  requests: 150,
  requests_per_second: 2.5,
  requests_by_status_class: { '2xx': 140, '4xx': 8, '5xx': 2 },
  latency_ms_avg: 12.34,
  latency_ms_max: 480.2,
  latency_ms_p50: 4.2,
  latency_ms_p95: 88.6,
  latency_ms_p99: 412,
  bytes_in_per_second: 2048,
  bytes_out_per_second: 1048576,
  logins: { ok: 3, failed: 1 },
  refusals: { rate_limit: 5, country: 2 },
  ws_sessions: { accepted: 4, refused: 1 },
  clients: { browser: 120, nicotina: 20, bot: 10 },
  connections_live: 7,
  connections_live_by_node: { 'node-a': 3, 'node-b': 4 },
  sessions_active: 12,
};

const STEP_MS = { '10s': 10000, '1m': 60000, '1h': 3600000 };

// One label set per series the tab groups by.
const SERIES_LABELS = {
  requests: [{ status_class: '2xx' }, { status_class: '5xx' }],
  logins: [{ result: 'ok' }, { result: 'fail' }],
  refusals: [{ reason: 'rate_limit' }],
  'ws.sessions': [{ result: 'accepted' }],
  'ws.messages': [{ direction: 'in' }, { direction: 'out' }],
  'federation.activities': [
    { direction: 'in', result: 'accepted' },
    { direction: 'out', result: 'delivered' },
  ],
  'connections.live': [{ node: 'node-a' }, { node: 'node-b' }],
};

async function prepareTraffic(page, { live = LIVE, perms = true, socket = false } = {}) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(
    () => typeof showSettingsTab === 'function' && window.txwtfApi
  );

  await page.evaluate(
    ({ live, perms, socket, stepMs, seriesLabels }) => {
      state.user = { id: 901, username: 'traffic_admin', email: 't@test.tx.wtf' };
      state.isLoggedIn = true;
      state.permissionCodes = { StatsTrafficView: 371 };
      state.userPermissions = perms ? [371] : [];
      window.showNotification = window.showNotification || (() => {});
      window.__calls = { live: 0, series: [], top: [] };
      window.__live = live;
      window.__STEP_MS = stepMs;
      window.__SERIES_LABELS = seriesLabels;

      window.txwtfApi.getTrafficLive = async () => {
        window.__calls.live += 1;
        if (window.__liveError) throw window.__liveError;
        if (live === null) throw new Error('boom');
        return live;
      };
      window.txwtfApi.getTrafficSeries = async (name, params) => {
        window.__calls.series.push({ name, ...params });
        if (window.__seriesError) throw window.__seriesError;
        // Points two steps before the end the tab asked for, at the step it
        // asked for, like the server's buckets.
        const step = params.step || '1m';
        const t = (stepsAgo) =>
          new Date(Date.parse(params.to) - stepsAgo * window.__STEP_MS[step]).toISOString();
        const base = { name, step, start: params.from, end: params.to };
        if (name === 'latency_ms') {
          return {
            ...base,
            kind: 'mean',
            points: [{
              t: t(2), labels: {}, value: 20, count: 4, sum: 80, min: 5, max: 50,
              p50: 10, p95: 40, p99: 48,
            }],
          };
        }
        if (name === 'sessions.active' || name === 'federation.peers.live') {
          return { ...base, kind: 'gauge', points: [{ t: t(2), labels: {}, value: 5, count: 1, sum: 5 }] };
        }
        if (name === 'connections.live') {
          return {
            ...base,
            kind: 'node_gauge',
            points: window.__SERIES_LABELS[name].map((labels, i) => ({ t: t(2), labels, value: 3 + i })),
          };
        }
        if (window.__SERIES_LABELS[name]) {
          return {
            ...base,
            kind: 'count',
            points: window.__SERIES_LABELS[name].map((labels, i) => ({
              t: t(2), labels, value: 120 / (i + 1), count: 120 / (i + 1),
            })),
          };
        }
        return {
          ...base,
          kind: 'sum',
          points: [{ t: t(2), labels: {}, value: 6000, count: 10, sum: 6000 }],
        };
      };
      window.txwtfApi.getTrafficTop = async (by, hours, limit) => {
        window.__calls.top.push({ by, hours, limit });
        const entries = {
          country: [
            { value: 'US', count: 60, share: 0.6 },
            { value: 'DE', count: 40, share: 0.4 },
          ],
          region: [{ value: 'US-TX', count: 30, share: 0.3 }],
          client: [
            { value: 'browser', count: 80, share: 0.8 },
            { value: 'nicotina', count: 20, share: 0.2 },
          ],
          group: [{ value: '<b>user</b>', count: 10, share: 1 }],
          status_class: [{ value: '2xx', count: 95, share: 0.95 }],
          refusal_reason: [],
          login_method: [{ value: 'password', count: 3, share: 0.75 }, { value: 'oidc', count: 1, share: 0.25 }],
        }[by];
        return { by, hours, start: '', end: '', total: 100, entries };
      };

      if (socket) {
        const handlers = {};
        window.__ws = {
          sent: [],
          handlers,
          push: (data) =>
            (handlers['traffic.live'] || []).forEach((cb) => cb({ type: 'traffic.live', data })),
          send: (message) => (handlers[message.type] || []).forEach((cb) => cb(message)),
        };
        window.txwtfApi.ws = {
          isConnected: () => true,
          subscribe: (channel) => window.__ws.sent.push(['subscribe', channel]),
          unsubscribe: (channel) => window.__ws.sent.push(['unsubscribe', channel]),
          on: (type, cb) => {
            handlers[type] = [...(handlers[type] || []), cb];
          },
          off: (type, cb) => {
            handlers[type] = (handlers[type] || []).filter((f) => f !== cb);
          },
        };
      }

      document.getElementById('screen-login').classList.add('is-hidden');
      updateSettingsButtonVisibility();
    },
    { live, perms, socket, stepMs: STEP_MS, seriesLabels: SERIES_LABELS }
  );
}

async function openTrafficTab(page) {
  await page.evaluate(() => showSettingsTab('traffic'));
  await expect(page.locator('#settings-content-traffic')).not.toHaveClass(/is-hidden/);
}

test.describe('Traffic admin tab', () => {
  test('the tab is gated on StatsTrafficView', async ({ page }) => {
    await prepareTraffic(page, { perms: false });
    await expect(page.locator('#settings-tab-traffic')).toHaveClass(/is-hidden/);

    await page.evaluate(() => {
      state.userPermissions = [371];
      updateSettingsButtonVisibility();
    });
    await expect(page.locator('#settings-tab-traffic')).not.toHaveClass(/is-hidden/);
  });

  test('without the permission nothing is requested', async ({ page }) => {
    // Reaching /settings/traffic by URL still shows the panel; it must not
    // fire calls the server will refuse.
    await prepareTraffic(page, { perms: false });
    await page.evaluate(() => showSettingsTab('traffic'));
    const calls = await page.evaluate(() => window.__calls);
    expect(calls.live).toBe(0);
    expect(calls.series).toHaveLength(0);
    expect(calls.top).toHaveLength(0);
  });

  test('live tiles show the last minute', async ({ page }) => {
    await prepareTraffic(page);
    await openTrafficTab(page);

    await expect(page.locator('#traffic-live-rps')).toHaveText('2.50');
    await expect(page.locator('#traffic-live-requests')).toHaveText('150 in 60 s');
    await expect(page.locator('#traffic-live-status')).toHaveText('2xx 140 · 4xx 8 · 5xx 2');
    await expect(page.locator('#traffic-live-latency')).toHaveText('12.3 / 480 ms');
    await expect(page.locator('#traffic-live-latency-pct')).toHaveText('4.2 / 89 / 412 ms');
    await expect(page.locator('#traffic-live-clients')).toHaveText('150');
    await expect(page.locator('#traffic-live-clients-detail')).toHaveText('browser 120 · nicotina 20 · bot 10');
    await expect(page.locator('#traffic-live-ws-sessions')).toHaveText('5');
    await expect(page.locator('#traffic-live-ws-sessions-detail')).toHaveText('accepted 4 · refused 1');
    await expect(page.locator('#traffic-live-bytes')).toHaveText('2 KB/s / 1 MB/s');
    await expect(page.locator('#traffic-live-logins')).toHaveText('4');
    await expect(page.locator('#traffic-live-logins-detail')).toHaveText('ok 3 · failed 1');
    await expect(page.locator('#traffic-live-refusals')).toHaveText('7');
    await expect(page.locator('#traffic-live-refusals-detail')).toHaveText('rate_limit 5 · country 2');
    await expect(page.locator('#traffic-live-connections')).toHaveText('7');
    await expect(page.locator('#traffic-live-connections-nodes')).toHaveText('node-b 4 · node-a 3');
    await expect(page.locator('#traffic-live-sessions')).toHaveText('12');
  });

  test('an idle minute shows dashes, not NaN', async ({ page }) => {
    await prepareTraffic(page, {
      live: {
        ...LIVE,
        requests: 0,
        requests_per_second: 0,
        requests_by_status_class: {},
        latency_ms_avg: null,
        latency_ms_max: null,
        latency_ms_p50: null,
        latency_ms_p95: null,
        latency_ms_p99: null,
        bytes_in_per_second: 0,
        bytes_out_per_second: 0,
        logins: {},
        refusals: {},
        ws_sessions: {},
        clients: {},
        connections_live: 0,
        connections_live_by_node: {},
        sessions_active: null,
      },
    });
    await openTrafficTab(page);

    await expect(page.locator('#traffic-live-rps')).toHaveText('0.00');
    await expect(page.locator('#traffic-live-status')).toHaveText('none');
    await expect(page.locator('#traffic-live-latency')).toHaveText('-');
    await expect(page.locator('#traffic-live-latency-pct')).toHaveText('-');
    await expect(page.locator('#traffic-live-clients')).toHaveText('0');
    await expect(page.locator('#traffic-live-ws-sessions')).toHaveText('0');
    await expect(page.locator('#traffic-live-bytes')).toHaveText('0 Bytes/s / 0 Bytes/s');
    await expect(page.locator('#traffic-live-logins')).toHaveText('0');
    await expect(page.locator('#traffic-live-sessions')).toHaveText('-');
  });

  test('a failed live read says so', async ({ page }) => {
    await prepareTraffic(page, { live: null });
    await openTrafficTab(page);
    await expect(page.locator('#traffic-live-window')).toContainText('Could not load');
  });

  test('live tiles refresh every 10 s, and stop when the tab is left', async ({ page }) => {
    await page.clock.install();
    await prepareTraffic(page);
    await openTrafficTab(page);
    await expect.poll(() => page.evaluate(() => window.__calls.live)).toBe(1);

    await page.clock.runFor(10000);
    await expect.poll(() => page.evaluate(() => window.__calls.live)).toBe(2);
    await page.clock.runFor(10000);
    await expect.poll(() => page.evaluate(() => window.__calls.live)).toBe(3);

    await page.evaluate(() => showSettingsTab('theme'));
    await page.clock.runFor(30000);
    expect(await page.evaluate(() => window.__calls.live)).toBe(3);
  });

  test('charts read every series over whole steps of the chosen range', async ({ page }) => {
    await prepareTraffic(page);
    await openTrafficTab(page);
    const ALL = [
      'bytes.in', 'bytes.out', 'connections.live', 'federation.activities', 'federation.peers.live',
      'latency_ms', 'logins', 'refusals', 'requests', 'sessions.active', 'ws.messages', 'ws.sessions',
    ];
    await expect.poll(() => page.evaluate(() => window.__calls.series.length)).toBe(ALL.length);

    const series = await page.evaluate(() => window.__calls.series);
    const byName = Object.fromEntries(series.map((s) => [s.name, s]));
    expect(Object.keys(byName).sort()).toEqual(ALL);
    expect(byName.requests.group_by).toBe('status_class');
    expect(byName['connections.live'].group_by).toBe('node');
    expect(byName.logins.group_by).toBe('result');
    expect(byName.refusals.group_by).toBe('reason');
    expect(byName['ws.sessions'].group_by).toBe('result');
    expect(byName['ws.messages'].group_by).toBe('direction');
    expect(byName['federation.activities'].group_by).toBe('direction,result');
    // 24 hours at one-minute steps, from and to on minute boundaries.
    for (const s of series) {
      expect(s.step).toBe('1m');
      expect(Date.parse(s.to) - Date.parse(s.from)).toBe(24 * 3600 * 1000);
      expect(Date.parse(s.from) % 60000).toBe(0);
      expect(Date.parse(s.to) % 60000).toBe(0);
    }

    // Range 30 d: hourly steps on hour boundaries, and the top tables' hours follow it.
    await page.selectOption('#traffic-range', '720');
    await expect.poll(() => page.evaluate(() => window.__calls.series.length)).toBe(2 * ALL.length);
    const later = await page.evaluate(() => window.__calls.series.slice(12));
    for (const s of later) {
      expect(s.step).toBe('1h');
      expect(Date.parse(s.to) - Date.parse(s.from)).toBe(720 * 3600 * 1000);
      expect(Date.parse(s.from) % 3600000).toBe(0);
    }
    const top = await page.evaluate(() => window.__calls.top);
    expect(top.slice(-7).map((t) => t.hours)).toEqual([720, 720, 720, 720, 720, 720, 720]);

    // Range 1 h: 10 s steps.
    await page.selectOption('#traffic-range', '1');
    await expect.poll(() => page.evaluate(() => window.__calls.series.length)).toBe(3 * ALL.length);
    const hour = await page.evaluate(() => window.__calls.series.slice(24));
    expect(hour.every((s) => s.step === '10s' && Date.parse(s.from) % 10000 === 0)).toBe(true);
  });

  test('the range ends with the last complete bucket', async ({ page }) => {
    await prepareTraffic(page);
    const ranges = await page.evaluate(() => {
      const now = Date.parse('2026-12-04T12:00:05Z');
      const iso = ({ from, to }) => [new Date(from).toISOString(), new Date(to).toISOString()];
      return {
        minute: iso(trafficHistoryRange(24, '1m', now)),
        // 12:00:05 less the 10 s flush lag is still in 11:59:50-12:00:00.
        tenSeconds: iso(trafficHistoryRange(1, '10s', now)),
        hour: iso(trafficHistoryRange(168, '1h', now)),
        steps: [1, 2, 3, 24, 72, 73, 168, 720].map(trafficStepFor),
      };
    });
    expect(ranges.minute).toEqual(['2026-12-03T11:59:00.000Z', '2026-12-04T11:59:00.000Z']);
    expect(ranges.tenSeconds).toEqual(['2026-12-04T10:59:50.000Z', '2026-12-04T11:59:50.000Z']);
    expect(ranges.hour).toEqual(['2026-11-27T11:00:00.000Z', '2026-12-04T11:00:00.000Z']);
    expect(ranges.steps).toEqual(['10s', '10s', '1m', '1m', '1m', '1h', '1h', '1h']);
  });

  test('counts become rates with zeros in the empty buckets', async ({ page }) => {
    await prepareTraffic(page);
    const result = await page.evaluate(() => {
      const response = {
        name: 'requests',
        kind: 'count',
        step: '1m',
        start: '2026-12-04T12:00:00+00:00',
        end: '2026-12-04T12:03:00+00:00',
        points: [
          { t: '2026-12-04T12:01:00+00:00', labels: { status_class: '2xx' }, value: 120 },
          { t: '2026-12-04T12:02:00+00:00', labels: { status_class: '5xx' }, value: 6 },
        ],
      };
      const values = (series) => series.map((s) => ({ name: s.name, values: s.data.map((d) => d[1]) }));
      const rates = trafficChartSeries(response, { label: 'status_class', per: 1, fillZero: true });
      const perMinute = trafficChartSeries(response, { label: 'status_class', per: 60, fillZero: true });
      const means = trafficChartSeries(
        { ...response, kind: 'mean' },
        { name: 'avg' }
      );
      // A range that starts and ends mid-minute: neither part is drawn.
      const ragged = trafficChartSeries(
        {
          ...response,
          start: '2026-12-04T11:59:30+00:00',
          end: '2026-12-04T12:02:20+00:00',
          points: [
            { t: '2026-12-04T11:59:00+00:00', labels: { status_class: '2xx' }, value: 1 },
            ...response.points,
          ],
        },
        { label: 'status_class', per: 1, fillZero: true }
      );
      // Several labels make one series per combination.
      const pairs = trafficChartSeries(
        {
          ...response,
          points: [
            { t: '2026-12-04T12:00:00+00:00', labels: { direction: 'in', result: 'accepted' }, value: 2 },
            { t: '2026-12-04T12:00:00+00:00', labels: { direction: 'out', result: 'failed' }, value: 1 },
          ],
        },
        { label: ['direction', 'result'], per: 60, fillZero: true }
      );
      return {
        rates: values(rates),
        perMinute: values(perMinute),
        means: means.map((s) => s.data.length),
        ragged: ragged.map((s) => ({ name: s.name, times: s.data.map((d) => new Date(d[0]).toISOString()) })),
        pairs: values(pairs),
      };
    });
    expect(result.rates).toEqual([
      { name: '2xx', values: [0, 2, 0] },
      { name: '5xx', values: [0, 0, 0.1] },
    ]);
    expect(result.perMinute).toEqual([
      { name: '2xx', values: [0, 120, 0] },
      { name: '5xx', values: [0, 0, 6] },
    ]);
    // An average has no zero to fill: its gaps stay gaps.
    expect(result.means).toEqual([2]);
    // 11:59 starts before the range and 12:02 ends after it, so 5xx, whose
    // only point is at 12:02, has no series.
    expect(result.ragged).toEqual([
      { name: '2xx', times: ['2026-12-04T12:00:00.000Z', '2026-12-04T12:01:00.000Z'] },
    ]);
    expect(result.pairs).toEqual([
      { name: 'in accepted', values: [2, 0, 0] },
      { name: 'out failed', values: [1, 0, 0] },
    ]);
  });

  test('the new charts are drawn from their series', async ({ page }) => {
    await prepareTraffic(page);
    await openTrafficTab(page);
    await expect.poll(() => page.evaluate(() => Object.keys(trafficState.charts).length)).toBe(11);
    const names = await page.evaluate(() =>
      Object.fromEntries(
        Object.entries(trafficState.charts).map(([id, c]) => [id, c.series.map((s) => s.name)])
      )
    );
    expect(names['traffic-chart-latency']).toEqual(['avg', 'max', 'p50', 'p95', 'p99']);
    expect(names['traffic-chart-logins']).toEqual(['fail', 'ok']);
    expect(names['traffic-chart-refusals']).toEqual(['rate_limit']);
    expect(names['traffic-chart-sessions']).toEqual(['sessions']);
    expect(names['traffic-chart-ws-sessions']).toEqual(['accepted']);
    expect(names['traffic-chart-ws-messages']).toEqual(['in', 'out']);
    expect(names['traffic-chart-federation']).toEqual(['in accepted', 'out delivered']);
    expect(names['traffic-chart-federation-peers']).toEqual(['peers']);

    // The stub's point is two steps before the end: as a per-minute rate
    // at one-minute steps it is the count itself.
    const logins = await page.evaluate(() => {
      const ok = trafficState.charts['traffic-chart-logins'].series.find((s) => s.name === 'ok');
      return ok.data.filter((d) => d[1] !== 0).map((d) => d[1]);
    });
    expect(logins).toEqual([120]);
    const p95 = await page.evaluate(() =>
      trafficState.charts['traffic-chart-latency'].series.find((s) => s.name === 'p95').data.map((d) => d[1])
    );
    expect(p95).toEqual([40]);
  });

  test('top tables list each ranking with its share', async ({ page }) => {
    await prepareTraffic(page);
    await openTrafficTab(page);

    const country = page.locator('#traffic-top-country tr');
    await expect(country).toHaveCount(2);
    await expect(country.nth(0)).toContainText('US');
    await expect(country.nth(0)).toContainText('60.0%');
    await expect(page.locator('#traffic-top-login_method')).toContainText('password');
    await expect(page.locator('#traffic-top-refusal_reason')).toContainText('No data');
    // Label values come from requests; they are text, never markup.
    await expect(page.locator('#traffic-top-group')).toContainText('<b>user</b>');
    await expect(page.locator('#traffic-top-group b')).toHaveCount(0);

    await expect(page.locator('#traffic-top-region')).toContainText('US-TX');
    await expect(page.locator('#traffic-top-client tr')).toHaveCount(2);
    await expect(page.locator('#traffic-top-client tr').nth(0)).toContainText('80.0%');
    await expect(page.locator('#traffic-top-status_class')).toContainText('2xx');

    const top = await page.evaluate(() => window.__calls.top);
    expect(top.map((t) => t.by).sort()).toEqual(
      ['client', 'country', 'group', 'login_method', 'refusal_reason', 'region', 'status_class']
    );
    expect(top.every((t) => t.hours === 24)).toBe(true);
  });

  test('pushes over the events socket update the tiles and stand in for the poll', async ({ page }) => {
    await page.clock.install();
    await prepareTraffic(page, { socket: true });
    await openTrafficTab(page);
    await expect.poll(() => page.evaluate(() => window.__ws.sent)).toEqual([
      ['subscribe', 'traffic.live'],
    ]);
    await expect.poll(() => page.evaluate(() => window.__calls.live)).toBe(1);

    const pushed = {
      ...LIVE,
      requests: 600,
      requests_per_second: 10,
      connections_live: 9,
      connections_live_by_node: { 'node-a': 9 },
    };
    await page.evaluate((live) => window.__ws.push(live), pushed);
    await expect(page.locator('#traffic-live-rps')).toHaveText('10.00');
    await expect(page.locator('#traffic-live-requests')).toHaveText('600 in 60 s');
    await expect(page.locator('#traffic-live-connections')).toHaveText('9');
    await expect(page.locator('#traffic-live-connections-nodes')).toHaveText('node-a 9');

    // While pushes come, the poll reads nothing.
    await page.clock.runFor(10000);
    await page.evaluate((live) => window.__ws.push(live), pushed);
    await page.clock.runFor(10000);
    expect(await page.evaluate(() => window.__calls.live)).toBe(1);

    // No push for longer than that (the socket dropped): the poll reads again.
    await page.clock.runFor(20000);
    await expect.poll(() => page.evaluate(() => window.__calls.live)).toBeGreaterThan(1);

    // Leaving the tab unsubscribes, and a late push changes nothing.
    await page.evaluate(() => showSettingsTab('theme'));
    expect(await page.evaluate(() => window.__ws.sent)).toEqual([
      ['subscribe', 'traffic.live'],
      ['unsubscribe', 'traffic.live'],
    ]);
    expect(await page.evaluate(() => (window.__ws.handlers['traffic.live'] || []).length)).toBe(0);
  });

  test('without the permission nothing is subscribed', async ({ page }) => {
    await prepareTraffic(page, { perms: false, socket: true });
    await page.evaluate(() => showSettingsTab('traffic'));
    expect(await page.evaluate(() => window.__ws.sent)).toEqual([]);
  });

  test('a push adds its minute to each chart at one-minute steps', async ({ page }) => {
    await prepareTraffic(page, { socket: true });
    await openTrafficTab(page);
    await expect.poll(() => page.evaluate(() => Object.keys(trafficState.charts).length)).toBe(11);

    const lastPoints = () =>
      page.evaluate(() => {
        const out = {};
        for (const [id, chart] of Object.entries(trafficState.charts)) {
          out[id] = Object.fromEntries(
            chart.series.map((s) => [s.name, { n: s.data.length, last: s.data[s.data.length - 1] }])
          );
        }
        return out;
      });
    const before = await lastPoints();

    const start = await page.evaluate(() => {
      // The minute after the last one the history drew (the history ends
      // with the last complete minute): from what was drawn, not the clock.
      const last = Math.max(
        ...Object.values(trafficState.charts).flatMap((c) => c.series.flatMap((s) => s.data.map((d) => d[0])))
      );
      const start = last + 60000;
      window.__lastPush = {
        ...window.__live,
        start: new Date(start).toISOString(),
        end: new Date(start + 60000).toISOString(),
        window_seconds: 60,
        requests_by_status_class: { '2xx': 120, '4xx': 6 },
        latency_ms_avg: 30,
        latency_ms_max: 90,
        latency_ms_p50: 20,
        latency_ms_p95: 70,
        latency_ms_p99: 85,
        bytes_in_per_second: 100,
        bytes_out_per_second: 200,
        logins: { ok: 3 },
        refusals: { country: 2 },
        ws_sessions: { accepted: 4 },
        sessions_active: 9,
        connections_live_by_node: { 'node-a': 5 },
      };
      window.__ws.push(window.__lastPush);
      return start;
    });
    const t = start;
    const after = await lastPoints();

    const requests = after['traffic-chart-requests'];
    expect(requests['2xx'].last).toEqual([t, 2]);
    expect(requests['4xx']).toEqual({ n: 1, last: [t, 0.1] });
    // A class with no requests in the minute gets a zero, as in the history.
    expect(requests['5xx'].last).toEqual([t, 0]);
    const latency = after['traffic-chart-latency'];
    expect([latency.avg.last, latency.max.last, latency.p50.last, latency.p95.last, latency.p99.last]).toEqual([
      [t, 30], [t, 90], [t, 20], [t, 70], [t, 85],
    ]);
    expect(after['traffic-chart-bytes'].in.last).toEqual([t, 100]);
    expect(after['traffic-chart-bytes'].out.last).toEqual([t, 200]);
    // Per-minute rates over a minute are the counts.
    expect(after['traffic-chart-logins'].ok.last).toEqual([t, 3]);
    expect(after['traffic-chart-logins'].fail.last).toEqual([t, 0]);
    expect(after['traffic-chart-refusals'].country).toEqual({ n: 1, last: [t, 2] });
    expect(after['traffic-chart-ws-sessions'].accepted.last).toEqual([t, 4]);
    expect(after['traffic-chart-sessions'].sessions.last).toEqual([t, 9]);
    expect(after['traffic-chart-connections']['node-a'].last).toEqual([t, 5]);
    // A gauge with no reading in the minute gets no point.
    expect(after['traffic-chart-connections']['node-b']).toEqual(before['traffic-chart-connections']['node-b']);
    // Series the push doesn't carry are left alone.
    expect(after['traffic-chart-ws-messages']).toEqual(before['traffic-chart-ws-messages']);
    expect(after['traffic-chart-federation']).toEqual(before['traffic-chart-federation']);

    // The same minute pushed again adds nothing.
    await page.evaluate(() => window.__ws.push(window.__lastPush));
    expect(await lastPoints()).toEqual(after);

    // A minute that doesn't start on a minute (pushes come every 10 s) adds nothing.
    await page.evaluate((start) => {
      window.__ws.push({
        ...window.__lastPush,
        start: new Date(start + 70000).toISOString(),
        end: new Date(start + 130000).toISOString(),
      });
    }, start);
    expect(await lastPoints()).toEqual(after);
  });

  for (const [range, step] of [['1', '10s'], ['168', '1h']]) {
    test(`a push adds nothing to charts at ${step} steps`, async ({ page }) => {
      await prepareTraffic(page, { socket: true });
      await openTrafficTab(page);
      await expect.poll(() => page.evaluate(() => Object.keys(trafficState.charts).length)).toBe(11);
      await page.selectOption('#traffic-range', range);
      await expect.poll(() => page.evaluate(() => trafficState.stepSeconds)).toBe(
        { '10s': 10, '1h': 3600 }[step]
      );
      await expect.poll(() => page.evaluate(() => Object.keys(trafficState.charts).length)).toBe(11);

      const snapshot = () => page.evaluate(() => JSON.stringify(trafficState.charts));
      const before = await snapshot();
      await page.evaluate(() => {
        // A minute starting on an hour, after everything drawn.
        const last = Math.max(
          ...Object.values(trafficState.charts).flatMap((c) => c.series.flatMap((s) => s.data.map((d) => d[0])))
        );
        const start = Math.ceil((last + 1) / 3600000) * 3600000;
        window.__ws.push({
          ...window.__live,
          start: new Date(start).toISOString(),
          end: new Date(start + 60000).toISOString(),
        });
      });
      // The tiles still follow the push.
      await expect(page.locator('#traffic-live-rps')).toHaveText('2.50');
      expect(await snapshot()).toBe(before);
    });
  }

  test('losing the permission on the socket stops the poll and says so', async ({ page }) => {
    await page.clock.install();
    await prepareTraffic(page, { socket: true });
    await openTrafficTab(page);
    await expect.poll(() => page.evaluate(() => window.__calls.live)).toBe(1);
    await expect(page.locator('#traffic-no-permission')).toBeHidden();

    // Another channel dropped: nothing changes.
    await page.evaluate(() => window.__ws.send({ type: 'unsubscribed', channel: 'events.user.1' }));
    await expect(page.locator('#traffic-body')).toBeVisible();

    await page.evaluate(() =>
      window.__ws.send({ type: 'unsubscribed', channel: 'traffic.live', reason: 'permission' })
    );
    await expect(page.locator('#traffic-no-permission')).toBeVisible();
    await expect(page.locator('#traffic-body')).toBeHidden();
    // The server already dropped the channel: no unsubscribe is sent, and
    // the handlers are gone.
    expect(await page.evaluate(() => window.__ws.sent)).toEqual([['subscribe', 'traffic.live']]);
    expect(await page.evaluate(() => (window.__ws.handlers['traffic.live'] || []).length)).toBe(0);
    expect(await page.evaluate(() => (window.__ws.handlers.unsubscribed || []).length)).toBe(0);

    // No push came, yet no poll follows.
    await page.clock.runFor(60000);
    expect(await page.evaluate(() => window.__calls.live)).toBe(1);
    // A late push changes nothing.
    await page.evaluate(() => window.__ws.push({ ...window.__live, requests_per_second: 99 }));
    await expect(page.locator('#traffic-live-rps')).toHaveText('2.50');
  });

  test('a 403 from the live read stops the poll and says so', async ({ page }) => {
    await page.clock.install();
    await prepareTraffic(page);
    await openTrafficTab(page);
    await expect.poll(() => page.evaluate(() => window.__calls.live)).toBe(1);

    await page.evaluate(() => {
      const error = new Error('Forbidden');
      error.status = 403;
      window.__liveError = error;
    });
    await page.clock.runFor(10000);
    await expect.poll(() => page.evaluate(() => window.__calls.live)).toBe(2);
    await expect(page.locator('#traffic-no-permission')).toBeVisible();
    await page.clock.runFor(60000);
    expect(await page.evaluate(() => window.__calls.live)).toBe(2);

    // Opening the tab again tries once more, and recovers once it is back.
    await page.evaluate(() => {
      window.__liveError = null;
      showSettingsTab('theme');
      showSettingsTab('traffic');
    });
    await expect.poll(() => page.evaluate(() => window.__calls.live)).toBe(3);
    await expect(page.locator('#traffic-no-permission')).toBeHidden();
    await expect(page.locator('#traffic-body')).toBeVisible();
  });
});
