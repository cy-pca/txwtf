/**
 * Site Settings -> Traffic tab (TA4 of docs/roadmap/TRAFFIC_ANALYTICS.md).
 *
 * The tab reads /admin/traffic/live, /series and /top, all behind
 * StatsTrafficView. As in the other admin specs, window.txwtfApi (the same
 * object as `api`) is stubbed rather than run against real traffic: the
 * backend in this lane has had almost none, and an unstubbed call would 401
 * and log the page out. With `socket: true` the events socket is a stub too:
 * window.__ws.push(live) delivers a traffic.live push to the tab.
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
  bytes_in_per_second: 2048,
  bytes_out_per_second: 1048576,
  logins: { ok: 3, failed: 1 },
  refusals: { rate_limit: 5, country: 2 },
  ws_sessions: { ok: 4 },
  connections_live: 7,
  connections_live_by_node: { 'node-a': 3, 'node-b': 4 },
  sessions_active: 12,
};

async function prepareTraffic(page, { live = LIVE, perms = true, socket = false } = {}) {
  await page.goto('/app');
  await page.waitForSelector('#login-logo');
  await page.waitForFunction(
    () => typeof showSettingsTab === 'function' && window.txwtfApi
  );

  await page.evaluate(
    ({ live, perms, socket }) => {
      state.user = { id: 901, username: 'traffic_admin', email: 't@test.tx.wtf' };
      state.isLoggedIn = true;
      state.permissionCodes = { StatsTrafficView: 371 };
      state.userPermissions = perms ? [371] : [];
      window.showNotification = window.showNotification || (() => {});
      window.__calls = { live: 0, series: [], top: [] };
      window.__live = live;

      window.txwtfApi.getTrafficLive = async () => {
        window.__calls.live += 1;
        if (live === null) throw new Error('boom');
        return live;
      };
      window.txwtfApi.getTrafficSeries = async (name, params) => {
        window.__calls.series.push({ name, ...params });
        const t = (minutesAgo) =>
          new Date(
            Math.floor(Date.parse(params.to) / 60000) * 60000 - minutesAgo * 60000
          ).toISOString();
        const base = { name, step: '1m', start: params.from, end: params.to };
        if (name === 'requests') {
          return {
            ...base,
            kind: 'count',
            points: [
              { t: t(2), labels: { status_class: '2xx' }, value: 120, count: 120 },
              { t: t(2), labels: { status_class: '5xx' }, value: 6, count: 6 },
            ],
          };
        }
        if (name === 'latency_ms') {
          return {
            ...base,
            kind: 'mean',
            points: [{ t: t(2), labels: {}, value: 20, count: 4, sum: 80, min: 5, max: 50 }],
          };
        }
        if (name === 'connections.live') {
          return {
            ...base,
            kind: 'node_gauge',
            points: [
              { t: t(2), labels: { node: 'node-a' }, value: 3 },
              { t: t(2), labels: { node: 'node-b' }, value: 4 },
            ],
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
          group: [{ value: '<b>user</b>', count: 10, share: 1 }],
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
    { live, perms, socket }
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
        bytes_in_per_second: 0,
        bytes_out_per_second: 0,
        logins: {},
        refusals: {},
        connections_live: 0,
        connections_live_by_node: {},
        sessions_active: null,
      },
    });
    await openTrafficTab(page);

    await expect(page.locator('#traffic-live-rps')).toHaveText('0.00');
    await expect(page.locator('#traffic-live-status')).toHaveText('none');
    await expect(page.locator('#traffic-live-latency')).toHaveText('-');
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

  test('charts read the four series over the chosen range', async ({ page }) => {
    await prepareTraffic(page);
    await openTrafficTab(page);
    await expect.poll(() => page.evaluate(() => window.__calls.series.length)).toBe(5);

    const series = await page.evaluate(() => window.__calls.series);
    const byName = Object.fromEntries(series.map((s) => [s.name, s]));
    expect(Object.keys(byName).sort()).toEqual(
      ['bytes.in', 'bytes.out', 'connections.live', 'latency_ms', 'requests']
    );
    expect(byName.requests.group_by).toBe('status_class');
    expect(byName['connections.live'].group_by).toBe('node');
    const span = Date.parse(byName.requests.to) - Date.parse(byName.requests.from);
    expect(span).toBe(24 * 3600 * 1000);

    // Range 30 d: the series span and the top tables' hours follow it.
    await page.selectOption('#traffic-range', '720');
    await expect.poll(() => page.evaluate(() => window.__calls.series.length)).toBe(10);
    const later = await page.evaluate(() => window.__calls.series.slice(5));
    for (const s of later) {
      expect(Date.parse(s.to) - Date.parse(s.from)).toBe(720 * 3600 * 1000);
    }
    const top = await page.evaluate(() => window.__calls.top);
    expect(top.slice(-4).map((t) => t.hours)).toEqual([720, 720, 720, 720]);
  });

  test('counts become per-second rates with zeros in the empty buckets', async ({ page }) => {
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
      const rates = trafficChartSeries(response, { label: 'status_class', perSecond: true, fillZero: true });
      const means = trafficChartSeries(
        { ...response, kind: 'mean' },
        { name: 'avg' }
      );
      return {
        rates: rates.map((s) => ({ name: s.name, values: s.data.map((d) => d[1]) })),
        means: means.map((s) => s.data.length),
      };
    });
    expect(result.rates).toEqual([
      { name: '2xx', values: [0, 2, 0] },
      { name: '5xx', values: [0, 0, 0.1] },
    ]);
    // An average has no zero to fill: its gaps stay gaps.
    expect(result.means).toEqual([2]);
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

    const top = await page.evaluate(() => window.__calls.top);
    expect(top.map((t) => t.by).sort()).toEqual(
      ['country', 'group', 'login_method', 'refusal_reason']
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

  test('a push adds its minute to each chart', async ({ page }) => {
    await prepareTraffic(page, { socket: true });
    await openTrafficTab(page);
    await expect.poll(() => page.evaluate(() => Object.keys(trafficState.charts).length)).toBe(4);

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

    const end = await page.evaluate(() => {
      // A minute after every point the history drew. Not from the clock: the
      // zero-filled history runs up to the current minute, and a push for a
      // minute the chart already has is (rightly) skipped.
      const last = Math.max(
        ...Object.values(trafficState.charts).flatMap((c) => c.series.flatMap((s) => s.data.map((d) => d[0])))
      );
      const end = new Date(last + 60000).toISOString();
      window.__lastPush = {
        ...window.__live,
        end,
        window_seconds: 60,
        requests_by_status_class: { '2xx': 120, '4xx': 6 },
        latency_ms_avg: 30,
        latency_ms_max: 90,
        bytes_in_per_second: 100,
        bytes_out_per_second: 200,
        connections_live_by_node: { 'node-a': 5 },
      };
      window.__ws.push(window.__lastPush);
      return end;
    });
    const t = Date.parse(end);
    const after = await lastPoints();

    const requests = after['traffic-chart-requests'];
    expect(requests['2xx'].last).toEqual([t, 2]);
    expect(requests['4xx']).toEqual({ n: 1, last: [t, 0.1] });
    // A class with no requests in the minute gets a zero, as in the history.
    expect(requests['5xx'].last).toEqual([t, 0]);
    expect(after['traffic-chart-latency'].avg.last).toEqual([t, 30]);
    expect(after['traffic-chart-latency'].max.last).toEqual([t, 90]);
    expect(after['traffic-chart-bytes'].in.last).toEqual([t, 100]);
    expect(after['traffic-chart-bytes'].out.last).toEqual([t, 200]);
    expect(after['traffic-chart-connections']['node-a'].last).toEqual([t, 5]);
    // A gauge with no reading in the minute gets no point.
    expect(after['traffic-chart-connections']['node-b']).toEqual(before['traffic-chart-connections']['node-b']);

    // The same minute pushed again adds nothing.
    await page.evaluate(() => window.__ws.push(window.__lastPush));
    expect(await lastPoints()).toEqual(after);
  });
});
