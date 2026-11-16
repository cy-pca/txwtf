/**
 * Federation trust-dashboard admin screen.
 *
 * Consumes the /admin/federation/* endpoints (FederationAdmin permission) plus
 * /admin/cluster/nodes (StatsJobView) to render a read-only operator view of
 * the web of trust, peer domains, asserted trust edges and cluster health.
 *
 * Follows the same conventions as mailbox.js: permission-checked sub-loaders,
 * template-literal rendering into pre-defined containers, and defensive
 * try/catch around every API call.
 */

/** HTML-escape a value for safe insertion into innerHTML. */
function _fedEscape(value) {
    if (value === null || value === undefined) return '';
    return String(value)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

/** Render a trust value (0..1 string) as a percentage. */
function _fedTrustPct(value) {
    const n = Number(value);
    if (!isFinite(n)) return _fedEscape(value);
    return `${(n * 100).toFixed(1)}%`;
}

/** Bulma tag class for a peer/node status. */
function _fedStatusClass(status) {
    switch (String(status || '').toLowerCase()) {
        case 'active':
        case 'online':
            return 'is-success';
        case 'pending':
            return 'is-warning';
        case 'suspended':
            return 'is-warning is-light';
        case 'blocked':
        case 'offline':
            return 'is-danger';
        default:
            return 'is-light';
    }
}

/**
 * Entry point invoked by showScreen('federation-admin'). Loads every panel in
 * parallel; each panel fails independently so one broken endpoint does not
 * blank the whole screen.
 */
async function loadFederationAdminScreen() {
    if (typeof hasPermission === 'function' && !hasPermission('FederationAdmin')) {
        const status = document.getElementById('federation-admin-status');
        if (status) {
            status.className = 'notification is-warning mb-4';
            status.textContent = 'You do not have permission to view federation administration.';
        }
        return;
    }
    await Promise.all([
        loadFederationAdminSummary(),
        loadFederationAdminPeers(),
        loadFederationAdminTrustEdges(),
        loadFederationAdminGraph(),
        loadFederationAdminClusterNodes(),
        loadFederationAdminNetworkHealth(),
        loadFederationAdminValue(),
        loadFederationAdminMessaging(),
        loadFederationAdminSearch(),
    ]);
    _fedBindGraphControls();
}

/** Status banner + summary cards from GET /admin/federation/{settings,dashboard}. */
async function loadFederationAdminSummary() {
    const statusEl = document.getElementById('federation-admin-status');
    const summaryEl = document.getElementById('federation-admin-summary');
    try {
        const [settings, dashboard] = await Promise.all([
            window.txwtfApi.getFederationSettings(),
            window.txwtfApi.getFederationDashboard(),
        ]);

        if (statusEl) {
            const enabled = !!(settings && settings.enabled);
            statusEl.className = `notification ${enabled ? 'is-success is-light' : 'is-light'} mb-4`;
            const domain = _fedEscape((settings && settings.local_domain) || 'not configured');
            const policy = _fedEscape((settings && settings.peering_policy) || 'unknown');
            statusEl.innerHTML = `
                <strong>Federation ${enabled ? 'enabled' : 'disabled'}</strong>
                &nbsp;·&nbsp; local domain: <code>${domain}</code>
                &nbsp;·&nbsp; inbound policy: <code>${policy}</code>`;
        }

        if (summaryEl) {
            const cards = [
                { label: 'Peers', value: dashboard.total_peers, icon: 'fa-globe' },
                { label: 'Trusted peers', value: dashboard.trusted_peers, icon: 'fa-shield-halved' },
                { label: 'Avg. effective trust', value: _fedTrustPct(dashboard.average_effective_trust), icon: 'fa-scale-balanced' },
                { label: 'Trust edges', value: dashboard.trust_edges, icon: 'fa-diagram-project' },
            ];
            summaryEl.innerHTML = cards.map(c => `
                <div class="column is-one-quarter">
                    <div class="box has-text-centered">
                        <span class="icon is-large has-text-grey"><i class="fas ${c.icon} fa-2x"></i></span>
                        <p class="heading mt-2">${_fedEscape(c.label)}</p>
                        <p class="title is-4">${_fedEscape(c.value)}</p>
                    </div>
                </div>`).join('');
        }
    } catch (err) {
        if (statusEl) {
            statusEl.className = 'notification is-danger is-light mb-4';
            statusEl.textContent = `Failed to load federation status: ${err && err.message ? err.message : err}`;
        }
        if (summaryEl) summaryEl.innerHTML = '';
    }
}

/** Peer table from GET /admin/federation/peers. */
async function loadFederationAdminPeers() {
    const body = document.getElementById('federation-admin-peers-body');
    if (!body) return;
    try {
        const resp = await window.txwtfApi.getFederationPeers();
        const peers = (resp && resp.peers) || [];
        if (!peers.length) {
            body.innerHTML = '<tr><td colspan="5" class="has-text-grey">No peer domains.</td></tr>';
            return;
        }
        body.innerHTML = peers.map(p => {
            const behavior = p.behavior || {};
            const trustTag = p.passes_gate ? 'is-success' : 'is-warning';
            return `
                <tr>
                    <td><code>${_fedEscape(p.domain)}</code></td>
                    <td><span class="tag ${_fedStatusClass(p.status)}">${_fedEscape(p.status)}</span></td>
                    <td><span class="tag ${trustTag} is-light">${_fedTrustPct(p.effective_trust)}</span></td>
                    <td>${_fedTrustPct(behavior.uptime_ratio)}</td>
                    <td>${_fedEscape(behavior.avg_latency_ms)} ms</td>
                </tr>`;
        }).join('');
    } catch (err) {
        body.innerHTML = `<tr><td colspan="5" class="has-text-danger">Failed to load peers: ${_fedEscape(err && err.message ? err.message : err)}</td></tr>`;
    }
}

/** Trust edges table from GET /admin/federation/trust/edges. */
async function loadFederationAdminTrustEdges() {
    const body = document.getElementById('federation-admin-edges-body');
    if (!body) return;
    try {
        const resp = await window.txwtfApi.getFederationTrustEdges();
        const edges = (resp && resp.edges) || [];
        if (!edges.length) {
            body.innerHTML = '<tr><td colspan="3" class="has-text-grey">No asserted trust edges.</td></tr>';
            return;
        }
        body.innerHTML = edges.map(e => `
            <tr>
                <td><code>${_fedEscape(e.from_domain)}</code></td>
                <td><code>${_fedEscape(e.to_domain)}</code></td>
                <td>${_fedTrustPct(e.asserted_trust)}</td>
            </tr>`).join('');
    } catch (err) {
        body.innerHTML = `<tr><td colspan="3" class="has-text-danger">Failed to load trust edges: ${_fedEscape(err && err.message ? err.message : err)}</td></tr>`;
    }
}

/** Cluster nodes panel from GET /admin/cluster/nodes (StatsJobView). */
async function loadFederationAdminClusterNodes() {
    const el = document.getElementById('federation-admin-cluster');
    if (!el) return;
    try {
        const resp = await window.txwtfApi.getClusterNodes();
        if (!resp || !resp.cluster_enabled) {
            el.innerHTML = '<span class="has-text-grey">Cluster mode is disabled (single-node deployment).</span>';
            return;
        }
        const nodes = resp.nodes || [];
        if (!nodes.length) {
            el.innerHTML = '<span class="has-text-grey">No cluster nodes registered.</span>';
            return;
        }
        const thisNode = resp.this_node;
        const rows = nodes.map(n => {
            const isThis = n.node_id === thisNode;
            const liveTag = n.live ? '<span class="tag is-success is-light">live</span>' : '<span class="tag is-danger is-light">stale</span>';
            const leaderTag = n.is_leader ? ' <span class="tag is-info is-light">leader</span>' : '';
            const thisTag = isThis ? ' <span class="tag is-link is-light">this node</span>' : '';
            return `
                <tr>
                    <td><code>${_fedEscape(n.node_id)}</code>${leaderTag}${thisTag}</td>
                    <td><span class="tag ${_fedStatusClass(n.status)}">${_fedEscape(n.status)}</span> ${liveTag}</td>
                    <td>${_fedEscape(n.region || '—')}</td>
                    <td>${_fedEscape(n.version || '—')}</td>
                    <td>${_fedEscape(n.last_heartbeat || 'never')}</td>
                </tr>`;
        }).join('');
        el.innerHTML = `
            <div class="table-container">
                <table class="table is-fullwidth is-narrow">
                    <thead>
                        <tr><th>Node</th><th>Status</th><th>Region</th><th>Version</th><th>Last heartbeat</th></tr>
                    </thead>
                    <tbody>${rows}</tbody>
                </table>
            </div>`;
    } catch (err) {
        // Cluster nodes need StatsJobView; a FederationAdmin without it gets 403.
        el.innerHTML = `<span class="has-text-grey">Cluster health unavailable: ${_fedEscape(err && err.message ? err.message : err)}</span>`;
    }
}

/** Interpolate a red→amber→green colour for a trust value in [0, 1]. */
function _fedTrustColor(t) {
    const n = Math.max(0, Math.min(1, Number(t)));
    // 0 => red (0deg), 0.5 => amber (~45deg), 1 => green (120deg)
    const hue = Math.round(120 * n);
    return `hsl(${hue}, 70%, 45%)`;
}

/**
 * Render the federation network graph as a dependency-free SVG.
 *
 * Layout is deterministic and radial: this domain sits at the centre, direct
 * peers form an inner ring, and destinations reachable only via learned
 * path-vector routes form an outer ring. Direct peer links are drawn solid;
 * learned route adjacencies are drawn dashed, with the currently-selected best
 * path highlighted. Node colour/size encode effective trust.
 */
function renderFederationGraph(graph) {
    const container = document.getElementById('federation-admin-graph');
    const legend = document.getElementById('federation-admin-graph-legend');
    if (!container) return;

    const nodes = (graph && graph.nodes) || [];
    const edges = (graph && graph.edges) || [];
    if (!nodes.length) {
        container.innerHTML = '<span class="has-text-grey">No peer domains known yet.</span>';
        if (legend) legend.textContent = '';
        return;
    }

    const W = 820;
    const H = 540;
    const cx = W / 2;
    const cy = H / 2;
    const r1 = 150; // direct peers
    const r2 = 240; // remote-only destinations

    const local = (graph && graph.local_domain) || '';
    const selfNodes = nodes.filter(n => n.kind === 'self' || n.domain === local);
    const peerNodes = nodes.filter(n => n.kind === 'peer' && n.domain !== local);
    const remoteNodes = nodes.filter(n => n.kind !== 'self' && n.kind !== 'peer' && n.domain !== local);

    const pos = {};
    if (selfNodes.length) pos[selfNodes[0].domain] = { x: cx, y: cy };
    const place = (list, radius) => {
        const count = list.length || 1;
        list.forEach((n, i) => {
            const angle = (2 * Math.PI * i) / count - Math.PI / 2;
            pos[n.domain] = {
                x: cx + radius * Math.cos(angle),
                y: cy + radius * Math.sin(angle),
            };
        });
    };
    place(peerNodes, r1);
    place(remoteNodes, r2);
    // Any node without a computed position (defensive) gets the centre.
    nodes.forEach(n => { if (!pos[n.domain]) pos[n.domain] = { x: cx, y: cy }; });

    const svgEdges = edges.map(e => {
        const a = pos[e.source];
        const b = pos[e.target];
        if (!a || !b) return '';
        if (e.kind === 'peer') {
            return `<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="#3273dc" stroke-width="2" opacity="0.7" />`;
        }
        // route edge (dashed); best path emphasised.
        const best = !!e.best;
        return `<line x1="${a.x}" y1="${a.y}" x2="${b.x}" y2="${b.y}" stroke="${best ? '#23d160' : '#b5b5b5'}" stroke-width="${best ? 2.5 : 1.5}" stroke-dasharray="5,4" opacity="0.8" />`;
    }).join('');

    const svgNodes = nodes.map(n => {
        const p = pos[n.domain];
        if (!p) return '';
        const isSelf = n.kind === 'self' || n.domain === local;
        const trust = n.effective_trust !== undefined ? n.effective_trust : (isSelf ? 1 : 0.5);
        const radius = isSelf ? 16 : (8 + 8 * Math.max(0, Math.min(1, Number(trust))));
        const fill = isSelf ? '#209cee' : (n.reachable === false ? '#b5b5b5' : _fedTrustColor(trust));
        const stroke = isSelf ? '#0a3d62' : '#ffffff';
        const label = _fedEscape(n.domain);
        const statusLine = n.status ? ` — ${_fedEscape(n.status)}` : '';
        const trustLine = n.effective_trust !== undefined ? `\nTrust: ${_fedTrustPct(n.effective_trust)}` : '';
        const kindLine = isSelf ? 'This domain' : (n.kind === 'peer' ? 'Direct peer' : 'Reachable via route');
        return `
            <g class="fed-graph-node">
                <title>${label}${statusLine}\n${_fedEscape(kindLine)}${trustLine}</title>
                <circle cx="${p.x}" cy="${p.y}" r="${radius}" fill="${fill}" stroke="${stroke}" stroke-width="2" />
                <text x="${p.x}" y="${p.y + radius + 12}" text-anchor="middle" font-size="11" fill="#363636">${label}</text>
            </g>`;
    }).join('');

    container.innerHTML = `
        <svg viewBox="0 0 ${W} ${H}" width="100%" preserveAspectRatio="xMidYMid meet" role="img" aria-label="Federation network graph">
            <g class="fed-graph-edges">${svgEdges}</g>
            <g class="fed-graph-nodes">${svgNodes}</g>
        </svg>`;

    if (legend) {
        legend.innerHTML = `
            <span class="mr-3"><span style="display:inline-block;width:10px;height:10px;border-radius:50%;background:#209cee;"></span> this domain</span>
            <span class="mr-3"><span style="display:inline-block;width:24px;height:2px;background:#3273dc;vertical-align:middle;"></span> direct peer link</span>
            <span class="mr-3"><span style="display:inline-block;width:24px;height:0;border-top:2px dashed #23d160;vertical-align:middle;"></span> best route</span>
            <span class="mr-3"><span style="display:inline-block;width:24px;height:0;border-top:2px dashed #b5b5b5;vertical-align:middle;"></span> alternate route</span>
            <span>${graph.peer_count || 0} peers · ${graph.route_count || 0} routes</span>`;
    }
}

/** Network graph panel from GET /admin/federation/graph. */
async function loadFederationAdminGraph() {
    const container = document.getElementById('federation-admin-graph');
    if (!container) return;
    try {
        const graph = await window.txwtfApi.getFederationGraph();
        renderFederationGraph(graph);
    } catch (err) {
        container.innerHTML = `<span class="has-text-danger">Failed to load network graph: ${_fedEscape(err && err.message ? err.message : err)}</span>`;
    }
}

/** Wire the graph refresh + route-exchange buttons (idempotent). */
function _fedBindGraphControls() {
    const refreshBtn = document.getElementById('federation-admin-graph-refresh');
    if (refreshBtn && !refreshBtn._fedBound) {
        refreshBtn._fedBound = true;
        refreshBtn.addEventListener('click', () => loadFederationAdminGraph());
    }
    const exchangeBtn = document.getElementById('federation-admin-routes-exchange');
    if (exchangeBtn && !exchangeBtn._fedBound) {
        exchangeBtn._fedBound = true;
        exchangeBtn.addEventListener('click', async () => {
            exchangeBtn.classList.add('is-loading');
            try {
                await window.txwtfApi.exchangeFederationRoutes();
                await loadFederationAdminGraph();
            } catch (err) {
                if (typeof showToast === 'function') {
                    showToast(`Route exchange failed: ${err && err.message ? err.message : err}`, 'danger');
                }
            } finally {
                exchangeBtn.classList.remove('is-loading');
            }
        });
    }
}

/** Render a definition-list of key/value settings into a container. */
function _fedRenderSettings(el, pairs) {
    el.innerHTML = `
        <table class="table is-fullwidth is-narrow">
            <tbody>${pairs.map(([k, v]) => `
                <tr><th style="width:55%">${_fedEscape(k)}</th><td><code>${_fedEscape(v)}</code></td></tr>`).join('')}
            </tbody>
        </table>`;
}

/** Network-health panel from GET /admin/federation/network-health. */
async function loadFederationAdminNetworkHealth() {
    const el = document.getElementById('federation-admin-network-health');
    if (!el) return;
    try {
        const h = await window.txwtfApi.getFederationNetworkHealth();
        const peers = h.peers || {};
        const routes = h.routes || {};
        const dests = h.destinations || {};
        const res = h.resilience || {};
        const cards = [
            { label: 'Eligible peers', value: `${peers.eligible || 0} / ${peers.total || 0}`, icon: 'fa-plug-circle-check' },
            { label: 'Best routes', value: `${routes.best || 0} / ${routes.total || 0}`, icon: 'fa-route' },
            { label: 'Reachable dests', value: `${dests.reachable || 0} / ${dests.known || 0}`, icon: 'fa-diagram-project' },
            { label: 'Multi-homed', value: `${dests.multi_homed || 0}`, icon: 'fa-code-branch' },
            { label: 'Resilience', value: _fedTrustPct(res.multi_homed_ratio), icon: 'fa-shield-halved' },
            { label: 'Avg path length', value: res.average_best_path_length !== undefined ? res.average_best_path_length : '—', icon: 'fa-ruler-horizontal' },
        ];
        const single = (dests.single_homed_domains || []);
        const unreachable = (dests.unreachable_domains || []);
        el.innerHTML = `
            <div class="columns is-multiline mb-2">
                ${cards.map(c => `
                    <div class="column is-2">
                        <div class="box has-text-centered p-3">
                            <span class="icon has-text-grey"><i class="fas ${c.icon}"></i></span>
                            <p class="heading mt-1">${_fedEscape(c.label)}</p>
                            <p class="title is-6">${_fedEscape(c.value)}</p>
                        </div>
                    </div>`).join('')}
            </div>
            ${single.length ? `<p class="is-size-7"><span class="tag is-warning is-light">single-homed</span> ${single.map(d => `<code>${_fedEscape(d)}</code>`).join(' ')}</p>` : ''}
            ${unreachable.length ? `<p class="is-size-7 mt-1"><span class="tag is-danger is-light">unreachable</span> ${unreachable.map(d => `<code>${_fedEscape(d)}</code>`).join(' ')}</p>` : ''}`;
    } catch (err) {
        el.innerHTML = `<span class="has-text-grey">Network health unavailable: ${_fedEscape(err && err.message ? err.message : err)}</span>`;
    }
}

/** Cross-domain value panel: settings + reserves + swap rates + reconcile (Phase 9). */
async function loadFederationAdminValue() {
    const settingsEl = document.getElementById('federation-admin-value-settings');
    const reservesEl = document.getElementById('federation-admin-value-reserves');
    const ratesEl = document.getElementById('federation-admin-value-rates');
    const reconcileEl = document.getElementById('federation-admin-value-reconcile');

    if (settingsEl) {
        try {
            const s = await window.txwtfApi.getFederationValueSettings();
            _fedRenderSettings(settingsEl, [
                ['Max per transfer', s.transfer_max_per_tx],
                ['Reserve max', s.reserve_max],
                ['Default swap spread', s.swap_default_spread],
                ['Min trust to transfer', _fedTrustPct(s.transfer_min_trust)],
                ['Supported currencies', (s.supported_currencies || []).join(', ') || '—'],
            ]);
        } catch (err) {
            settingsEl.innerHTML = `<span class="has-text-grey">Value settings unavailable: ${_fedEscape(err && err.message ? err.message : err)}</span>`;
        }
    }
    if (reservesEl) {
        try {
            const resp = await window.txwtfApi.getFederationReserves();
            const rows = (resp && resp.reserves) || [];
            reservesEl.innerHTML = rows.length ? `
                <table class="table is-fullwidth is-narrow is-striped">
                    <thead><tr><th>Peer domain</th><th>Currency</th><th>Balance</th></tr></thead>
                    <tbody>${rows.map(r => `
                        <tr><td><code>${_fedEscape(r.peer_domain)}</code></td><td>${_fedEscape(r.currency)}</td><td>${_fedEscape(r.balance)}</td></tr>`).join('')}
                    </tbody>
                </table>` : '<span class="has-text-grey is-size-7">No reserves.</span>';
        } catch (err) {
            reservesEl.innerHTML = `<span class="has-text-grey is-size-7">Reserves unavailable: ${_fedEscape(err && err.message ? err.message : err)}</span>`;
        }
    }
    if (ratesEl) {
        try {
            const resp = await window.txwtfApi.getFederationSwapRates();
            const rows = (resp && resp.rates) || [];
            ratesEl.innerHTML = rows.length ? `
                <table class="table is-fullwidth is-narrow is-striped">
                    <thead><tr><th>From</th><th>To</th><th>Rate</th><th>Spread</th><th>Enabled</th></tr></thead>
                    <tbody>${rows.map(r => `
                        <tr><td>${_fedEscape(r.from_currency)}</td><td>${_fedEscape(r.to_currency)}</td><td>${_fedEscape(r.rate)}</td><td>${_fedEscape(r.spread)}</td><td>${r.enabled ? '<span class="tag is-success is-light">yes</span>' : '<span class="tag is-light">no</span>'}</td></tr>`).join('')}
                    </tbody>
                </table>` : '<span class="has-text-grey is-size-7">No swap rates published.</span>';
        } catch (err) {
            ratesEl.innerHTML = `<span class="has-text-grey is-size-7">Swap rates unavailable: ${_fedEscape(err && err.message ? err.message : err)}</span>`;
        }
    }
    if (reconcileEl) {
        try {
            const resp = await window.txwtfApi.getFederationReconcile();
            const rows = (resp && resp.rows) || [];
            reconcileEl.innerHTML = rows.length ? `
                <table class="table is-fullwidth is-narrow is-striped">
                    <thead><tr><th>Peer domain</th><th>Currency</th><th>Reserve</th><th>Escrowed out</th><th>Credited in</th><th>Net</th></tr></thead>
                    <tbody>${rows.map(r => `
                        <tr><td><code>${_fedEscape(r.peer_domain)}</code></td><td>${_fedEscape(r.currency)}</td><td>${_fedEscape(r.reserve_balance)}</td><td>${_fedEscape(r.escrowed_out)}</td><td>${_fedEscape(r.credited_in)}</td><td>${_fedEscape(r.net)}</td></tr>`).join('')}
                    </tbody>
                </table>` : '<span class="has-text-grey is-size-7">Nothing to reconcile.</span>';
        } catch (err) {
            reconcileEl.innerHTML = `<span class="has-text-grey is-size-7">Reconcile unavailable: ${_fedEscape(err && err.message ? err.message : err)}</span>`;
        }
    }
}

/** Network-messaging resource-limit panel from GET /admin/federation/messaging/settings (Phase 10). */
async function loadFederationAdminMessaging() {
    const el = document.getElementById('federation-admin-messaging');
    if (!el) return;
    try {
        const s = await window.txwtfApi.getFederationMessagingSettings();
        _fedRenderSettings(el, [
            ['Rate window (s)', s.rate_window_seconds],
            ['Max per window', s.rate_max_per_window],
            ['Coalesce window (s)', s.coalesce_window_seconds],
            ['Shed trust threshold', _fedTrustPct(s.shed_trust_threshold)],
            ['Shed priority max', s.shed_priority_max],
        ]);
    } catch (err) {
        el.innerHTML = `<span class="has-text-grey">Messaging settings unavailable: ${_fedEscape(err && err.message ? err.message : err)}</span>`;
    }
}

/** Federated-search resource-limit panel from GET /admin/federation/search/settings (Phase 11). */
async function loadFederationAdminSearch() {
    const el = document.getElementById('federation-admin-search');
    if (!el) return;
    try {
        const s = await window.txwtfApi.getFederationSearchSettings();
        _fedRenderSettings(el, [
            ['Fanout timeout (s)', s.fanout_timeout_seconds],
            ['Max results per peer', s.max_results_per_peer],
            ['Max cached results', s.max_cached_results],
            ['Rate max per window', s.rate_max_per_window],
            ['Rate window (s)', s.rate_window_seconds],
            ['Min trust', _fedTrustPct(s.min_trust)],
        ]);
    } catch (err) {
        el.innerHTML = `<span class="has-text-grey">Search settings unavailable: ${_fedEscape(err && err.message ? err.message : err)}</span>`;
    }
}

// Expose for the router (app.js) and Playwright specs.
if (typeof window !== 'undefined') {
    window.loadFederationAdminScreen = loadFederationAdminScreen;
    window.loadFederationAdminSummary = loadFederationAdminSummary;
    window.loadFederationAdminPeers = loadFederationAdminPeers;
    window.loadFederationAdminTrustEdges = loadFederationAdminTrustEdges;
    window.loadFederationAdminClusterNodes = loadFederationAdminClusterNodes;
    window.loadFederationAdminGraph = loadFederationAdminGraph;
    window.renderFederationGraph = renderFederationGraph;
    window.loadFederationAdminNetworkHealth = loadFederationAdminNetworkHealth;
    window.loadFederationAdminValue = loadFederationAdminValue;
    window.loadFederationAdminMessaging = loadFederationAdminMessaging;
    window.loadFederationAdminSearch = loadFederationAdminSearch;
}

if (typeof module !== 'undefined' && module.exports) {
    module.exports = {
        loadFederationAdminScreen,
        loadFederationAdminSummary,
        loadFederationAdminPeers,
        loadFederationAdminTrustEdges,
        loadFederationAdminClusterNodes,
        loadFederationAdminGraph,
        renderFederationGraph,
        loadFederationAdminNetworkHealth,
        loadFederationAdminValue,
        loadFederationAdminMessaging,
        loadFederationAdminSearch,
    };
}