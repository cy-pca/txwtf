/**
 * Unit tests for the newly-surfaced federation-admin panels
 * (txwtf/static/js/federation-admin.js): network health, cross-domain value,
 * network-messaging limits and federated-search limits.
 *
 * Each loader reads from window.txwtfApi and renders into a pre-defined
 * container, failing independently so a single broken endpoint never blanks the
 * screen. We stub the API and assert on the generated markup in jsdom.
 */
const fedAdmin = require('../../txwtf/static/js/federation-admin');

function setApi(overrides) {
    window.txwtfApi = Object.assign(
        {
            getFederationNetworkHealth: jest.fn(),
            getFederationValueSettings: jest.fn(),
            getFederationReserves: jest.fn(),
            getFederationSwapRates: jest.fn(),
            getFederationReconcile: jest.fn(),
            getFederationMessagingSettings: jest.fn(),
            getFederationSearchSettings: jest.fn(),
        },
        overrides
    );
}

describe('loadFederationAdminNetworkHealth', () => {
    beforeEach(() => {
        document.body.innerHTML = '<div id="federation-admin-network-health"></div>';
    });

    it('renders resilience cards and flags single-homed / unreachable domains', async () => {
        setApi({
            getFederationNetworkHealth: jest.fn().mockResolvedValue({
                local_domain: 'a.example',
                peers: { total: 3, eligible: 2, by_status: {}, average_effective_trust: 0.8 },
                routes: { total: 5, best: 4, withdrawn: 1 },
                destinations: {
                    known: 4,
                    reachable: 3,
                    unreachable: 1,
                    multi_homed: 2,
                    single_homed: 1,
                    single_homed_domains: ['b.example'],
                    unreachable_domains: ['z.example'],
                },
                resilience: { multi_homed_ratio: 0.6667, average_best_path_length: 1.5 },
            }),
        });
        await fedAdmin.loadFederationAdminNetworkHealth();
        const el = document.getElementById('federation-admin-network-health');
        expect(el.textContent).toMatch(/2 \/ 3/); // eligible peers
        expect(el.textContent).toMatch(/66\.7%/); // resilience ratio
        expect(el.innerHTML).toMatch(/b\.example/); // single-homed
        expect(el.innerHTML).toMatch(/z\.example/); // unreachable
    });

    it('shows a graceful message when the endpoint fails', async () => {
        setApi({
            getFederationNetworkHealth: jest.fn().mockRejectedValue(new Error('boom')),
        });
        await fedAdmin.loadFederationAdminNetworkHealth();
        expect(
            document.getElementById('federation-admin-network-health').textContent
        ).toMatch(/unavailable: boom/i);
    });
});

describe('loadFederationAdminValue', () => {
    beforeEach(() => {
        document.body.innerHTML = `
            <div id="federation-admin-value-settings"></div>
            <div id="federation-admin-value-reserves"></div>
            <div id="federation-admin-value-rates"></div>
            <div id="federation-admin-value-reconcile"></div>
        `;
    });

    it('renders settings, reserves, swap rates and reconciliation', async () => {
        setApi({
            getFederationValueSettings: jest.fn().mockResolvedValue({
                transfer_max_per_tx: '1000',
                reserve_max: '5000',
                swap_default_spread: '0.01',
                transfer_min_trust: '0.5',
                supported_currencies: ['USD', 'EUR'],
            }),
            getFederationReserves: jest.fn().mockResolvedValue({
                reserves: [{ peer_domain: 'b.example', currency: 'USD', account_id: 1, balance: '250' }],
            }),
            getFederationSwapRates: jest.fn().mockResolvedValue({
                rates: [{ from_currency: 'USD', to_currency: 'EUR', rate: '0.9', spread: '0.01', enabled: true }],
            }),
            getFederationReconcile: jest.fn().mockResolvedValue({
                rows: [{ peer_domain: 'b.example', currency: 'USD', reserve_balance: '250', escrowed_out: '10', credited_in: '5', net: '245' }],
            }),
        });
        await fedAdmin.loadFederationAdminValue();
        expect(document.getElementById('federation-admin-value-settings').textContent).toMatch(/USD, EUR/);
        expect(document.getElementById('federation-admin-value-settings').textContent).toMatch(/50\.0%/); // min trust
        expect(document.getElementById('federation-admin-value-reserves').innerHTML).toMatch(/b\.example/);
        expect(document.getElementById('federation-admin-value-rates').textContent).toMatch(/USD/);
        expect(document.getElementById('federation-admin-value-reconcile').textContent).toMatch(/245/);
    });

    it('renders empty states when there is no value data', async () => {
        setApi({
            getFederationValueSettings: jest.fn().mockResolvedValue({
                transfer_max_per_tx: '0', reserve_max: '0', swap_default_spread: '0',
                transfer_min_trust: '0', supported_currencies: [],
            }),
            getFederationReserves: jest.fn().mockResolvedValue({ reserves: [] }),
            getFederationSwapRates: jest.fn().mockResolvedValue({ rates: [] }),
            getFederationReconcile: jest.fn().mockResolvedValue({ rows: [] }),
        });
        await fedAdmin.loadFederationAdminValue();
        expect(document.getElementById('federation-admin-value-reserves').textContent).toMatch(/No reserves/i);
        expect(document.getElementById('federation-admin-value-rates').textContent).toMatch(/No swap rates/i);
        expect(document.getElementById('federation-admin-value-reconcile').textContent).toMatch(/Nothing to reconcile/i);
    });
});

describe('loadFederationAdminMessaging & loadFederationAdminSearch', () => {
    beforeEach(() => {
        document.body.innerHTML = `
            <div id="federation-admin-messaging"></div>
            <div id="federation-admin-search"></div>
        `;
    });

    it('renders messaging resource-limit settings', async () => {
        setApi({
            getFederationMessagingSettings: jest.fn().mockResolvedValue({
                rate_window_seconds: '60',
                rate_max_per_window: '100',
                coalesce_window_seconds: '5',
                shed_trust_threshold: '0.25',
                shed_priority_max: '3',
            }),
        });
        await fedAdmin.loadFederationAdminMessaging();
        const el = document.getElementById('federation-admin-messaging');
        expect(el.textContent).toMatch(/100/);
        expect(el.textContent).toMatch(/25\.0%/); // shed trust threshold as pct
    });

    it('renders federated-search resource-limit settings', async () => {
        setApi({
            getFederationSearchSettings: jest.fn().mockResolvedValue({
                fanout_timeout_seconds: '3',
                max_results_per_peer: '20',
                max_cached_results: '200',
                rate_max_per_window: '30',
                rate_window_seconds: '60',
                min_trust: '0.4',
            }),
        });
        await fedAdmin.loadFederationAdminSearch();
        const el = document.getElementById('federation-admin-search');
        expect(el.textContent).toMatch(/20/);
        expect(el.textContent).toMatch(/40\.0%/); // min trust as pct
    });
});
