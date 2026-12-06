/**
 * Public traffic figures (TA7 of docs/roadmap/TRAFFIC_ANALYTICS.md, section 8).
 *
 * Draws GET /stats/public into #public-stats-root on the public-stats screen
 * (/app/public-stats), for anyone, logged in or not. The figures refresh
 * every minute while the screen is shown, matching the server's cache.
 */
(function () {
    'use strict';

    const REFRESH_MS = 60000;
    let timer = null;
    let dailyChart = null;
    let countryWindow = 'day';
    let last = null;

    const countryNames = (() => {
        try {
            return new Intl.DisplayNames([navigator.language || 'en'], { type: 'region' });
        } catch (e) {
            return null;
        }
    })();

    function countryName(code) {
        try {
            return (countryNames && countryNames.of(code)) || code;
        } catch (e) {
            return code;
        }
    }

    function el(tag, attrs, children) {
        const node = document.createElement(tag);
        for (const [key, value] of Object.entries(attrs || {})) {
            if (key === 'text') node.textContent = value;
            else if (key === 'class') node.className = value;
            else node.setAttribute(key, value);
        }
        for (const child of children || []) {
            if (child) node.appendChild(child);
        }
        return node;
    }

    function rate(value) {
        if (value === null || value === undefined) return '–';
        if (value >= 100) return value.toFixed(0);
        if (value >= 1) return value.toFixed(1);
        return value.toFixed(2);
    }

    function count(value) {
        return (value || 0).toLocaleString();
    }

    function percent(share) {
        return (100 * (share || 0)).toFixed(1) + '%';
    }

    function time(iso) {
        try {
            return new Date(iso).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
        } catch (e) {
            return iso;
        }
    }

    function tile(label, value, note) {
        return el('div', { class: 'column is-half-mobile is-half-tablet is-one-quarter-desktop' }, [
            el('div', { class: 'box has-text-centered public-stats-tile' }, [
                el('p', { class: 'heading', text: label }),
                el('p', { class: 'title is-4', text: value }),
                note ? el('p', { class: 'is-size-7 has-text-grey', text: note }) : null,
            ]),
        ]);
    }

    function section(title, icon, body) {
        return el('div', { class: 'box' }, [
            el('h3', { class: 'title is-5' }, [
                el('span', { class: 'icon' }, [el('i', { class: 'fas ' + icon })]),
                el('span', { text: ' ' + title }),
            ]),
            body,
        ]);
    }

    function ratesSection(rates) {
        const peak = rates.peak_minute;
        return section('Requests per second', 'fa-tachometer-alt', el('div', { class: 'columns is-multiline is-mobile' }, [
            tile('Last minute', rate(rates.per_second_minute)),
            tile('Last hour', rate(rates.per_second_hour)),
            tile('Last day', rate(rates.per_second_day)),
            tile('Peak minute today', peak ? rate(peak.per_second) : '–',
                peak ? 'at ' + time(peak.t) : 'none yet'),
        ]));
    }

    function liveSection(live) {
        return section('Right now', 'fa-signal', el('div', { class: 'columns is-multiline is-mobile' }, [
            tile('Live connections', count(live.connections)),
            tile('Users online', count(live.users_online),
                'active in the last ' + Math.round(live.online_seconds / 60) + ' min'),
        ]));
    }

    function countryRow(label, requests, share) {
        return el('div', { class: 'mb-2' }, [
            el('div', { class: 'level is-mobile mb-1' }, [
                el('div', { class: 'level-left' }, [el('span', { text: label })]),
                el('div', { class: 'level-right' }, [
                    el('span', { class: 'has-text-grey', text: count(requests) + ' · ' + percent(share) }),
                ]),
            ]),
            el('progress', {
                class: 'progress is-small is-info',
                value: String(Math.round(1000 * (share || 0))),
                max: '1000',
            }),
        ]);
    }

    function countriesSection(countries) {
        const body = el('div');
        const tabs = el('div', { class: 'tabs is-small' }, [el('ul', {}, [
            ['day', 'Last day'], ['week', 'Last week'],
        ].map(([key, label]) => {
            const link = el('a', { text: label });
            link.addEventListener('click', () => {
                countryWindow = key;
                render(last);
            });
            return el('li', { class: key === countryWindow ? 'is-active' : '' }, [link]);
        }))]);
        body.appendChild(tabs);
        const win = countries[countryWindow];
        if (!win || !win.total) {
            body.appendChild(el('p', { class: 'has-text-grey', text: 'No requests in this window yet.' }));
        } else {
            for (const c of win.countries) {
                body.appendChild(countryRow(countryName(c.country), c.requests, c.share));
            }
            if (win.other && win.other.requests) {
                body.appendChild(countryRow('Other', win.other.requests, win.other.share));
            }
            if (win.regions && win.regions.length) {
                body.appendChild(el('h3', { class: 'title is-6 mt-4 mb-2', text: 'Regions' }));
                for (const r of win.regions) {
                    body.appendChild(countryRow(r.region + ' (' + countryName(r.country) + ')', r.requests, r.share));
                }
            }
        }
        body.appendChild(el('p', {
            class: 'is-size-7 has-text-grey mt-3',
            text: 'A country or region is listed only when at least ' + countries.min_clients +
                ' different clients reached the site from it in the window; the rest are in Other.',
        }));
        return section('Where requests come from', 'fa-globe', body);
    }

    function dailySection(daily) {
        const chart = el('div', { id: 'public-stats-daily-chart' });
        const sec = section('Requests per day (UTC), last 30 days', 'fa-chart-bar', chart);
        if (typeof ApexCharts === 'undefined') {
            const table = el('table', { class: 'table is-narrow is-fullwidth' }, [
                el('tbody', {}, daily.map(d => el('tr', {}, [
                    el('td', { text: d.date }),
                    el('td', { class: 'has-text-right', text: count(d.requests) }),
                ]))),
            ]);
            chart.appendChild(table);
            return { node: sec, draw: null };
        }
        return {
            node: sec,
            draw: () => {
                dailyChart = new ApexCharts(chart, {
                    chart: { type: 'bar', height: 260, toolbar: { show: false }, background: 'transparent' },
                    theme: { mode: typeof getChartThemeMode === 'function' ? getChartThemeMode() : 'dark' },
                    series: [{ name: 'Requests', data: daily.map(d => d.requests) }],
                    xaxis: { categories: daily.map(d => d.date.slice(5)), labels: { rotate: -45 } },
                    dataLabels: { enabled: false },
                    plotOptions: { bar: { columnWidth: '70%' } },
                    tooltip: { y: { formatter: v => count(v) } },
                });
                dailyChart.render();
            },
        };
    }

    function message(text) {
        return el('div', { class: 'box' }, [el('p', { class: 'has-text-grey', text })]);
    }

    function header(stats) {
        const back = el('a', { class: 'button is-small', href: '/app' }, [
            el('span', { class: 'icon' }, [el('i', { class: 'fas fa-arrow-left' })]),
            el('span', { text: 'Back' }),
        ]);
        return el('div', { class: 'level mb-4' }, [
            el('div', { class: 'level-left' }, [
                el('h2', { class: 'title is-4 mb-0' }, [
                    el('span', { class: 'icon' }, [el('i', { class: 'fas fa-chart-line' })]),
                    el('span', { text: ' Site traffic' }),
                ]),
            ]),
            el('div', { class: 'level-right' }, [
                stats ? el('span', { class: 'is-size-7 has-text-grey mr-3', text: 'Updated ' + time(stats.generated_at) }) : null,
                back,
            ]),
        ]);
    }

    function render(stats, error) {
        const root = document.getElementById('public-stats-root');
        if (!root) return;
        if (dailyChart) {
            try { dailyChart.destroy(); } catch (e) { /* already gone */ }
            dailyChart = null;
        }
        root.replaceChildren(header(stats));
        if (error) {
            root.appendChild(message(error));
            return;
        }
        const shown = new Set(stats.sections || []);
        let draw = null;
        if (shown.has('rates') && stats.rates) root.appendChild(ratesSection(stats.rates));
        if (shown.has('live') && stats.live) root.appendChild(liveSection(stats.live));
        if (shown.has('countries') && stats.countries) root.appendChild(countriesSection(stats.countries));
        if (shown.has('daily') && stats.daily) {
            const daily = dailySection(stats.daily);
            root.appendChild(daily.node);
            draw = daily.draw;
        }
        if (!shown.size) root.appendChild(message('No figures are shown on this site.'));
        if (draw) draw();
    }

    // The backend's URL for a path: config.json's api_base once api.js has
    // loaded it (docs/FRONTEND.md#runtime-config), else this origin.
    async function backendUrl(path) {
        const api = window.txwtfApi;
        if (!api) return path;
        if (api.configReady) await api.configReady;
        return api.url(path);
    }

    async function load() {
        let response;
        try {
            response = await fetch(await backendUrl('/stats/public'), { headers: { Accept: 'application/json' } });
        } catch (e) {
            render(null, 'Could not reach the server.');
            return;
        }
        if (response.status === 404) {
            last = null;
            render(null, 'Public traffic figures are turned off on this site.');
            return;
        }
        if (response.status === 429) {
            if (!last) render(null, 'Too many requests; try again in a minute.');
            return;
        }
        if (!response.ok) {
            if (!last) render(null, 'Could not load the figures (' + response.status + ').');
            return;
        }
        last = await response.json();
        render(last);
    }

    function stop() {
        if (timer) {
            clearInterval(timer);
            timer = null;
        }
    }

    /** Called by showScreen('public-stats'). */
    window.loadPublicStats = function () {
        stop();
        load();
        timer = setInterval(() => {
            const screen = document.getElementById('screen-public-stats');
            if (!screen || screen.classList.contains('is-hidden')) {
                stop();
                return;
            }
            load();
        }, REFRESH_MS);
    };
})();
