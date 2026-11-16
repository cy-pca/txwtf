/**
 * Unit tests for the federation network-graph renderer
 * (txwtf/static/js/federation-admin.js — renderFederationGraph).
 *
 * The renderer is dependency-free and produces inline SVG, so we can assert on
 * the generated markup in jsdom without any charting library.
 */
const fedAdmin = require('../../txwtf/static/js/federation-admin');

describe('renderFederationGraph', () => {
    let container;
    let legend;

    beforeEach(() => {
        document.body.innerHTML = `
            <div id="federation-admin-graph"></div>
            <div id="federation-admin-graph-legend"></div>
        `;
        container = document.getElementById('federation-admin-graph');
        legend = document.getElementById('federation-admin-graph-legend');
    });

    it('shows an empty-state message when there are no nodes', () => {
        fedAdmin.renderFederationGraph({ local_domain: 'a.example', nodes: [], edges: [] });
        expect(container.textContent).toMatch(/No peer domains known/i);
    });

    it('renders a node circle for every domain and self at the centre', () => {
        const graph = {
            local_domain: 'a.example',
            peer_count: 1,
            route_count: 1,
            nodes: [
                { domain: 'a.example', kind: 'self', status: 'active', reachable: true },
                {
                    domain: 'b.example',
                    kind: 'peer',
                    status: 'active',
                    effective_trust: 0.9,
                    reachable: true,
                },
                { domain: 'c.example', kind: 'remote', reachable: true },
            ],
            edges: [
                { source: 'a.example', target: 'b.example', kind: 'peer' },
                {
                    source: 'b.example',
                    target: 'c.example',
                    kind: 'route',
                    best: true,
                },
            ],
        };
        fedAdmin.renderFederationGraph(graph);
        const svg = container.querySelector('svg');
        expect(svg).not.toBeNull();
        // One circle per node.
        expect(container.querySelectorAll('circle').length).toBe(3);
        // Every domain label rendered.
        const text = container.textContent;
        expect(text).toContain('a.example');
        expect(text).toContain('b.example');
        expect(text).toContain('c.example');
    });

    it('draws solid peer links and dashed route links', () => {
        const graph = {
            local_domain: 'a.example',
            nodes: [
                { domain: 'a.example', kind: 'self', reachable: true },
                { domain: 'b.example', kind: 'peer', effective_trust: 0.8, reachable: true },
                { domain: 'c.example', kind: 'remote', reachable: true },
            ],
            edges: [
                { source: 'a.example', target: 'b.example', kind: 'peer' },
                { source: 'b.example', target: 'c.example', kind: 'route', best: true },
            ],
        };
        fedAdmin.renderFederationGraph(graph);
        const lines = Array.from(container.querySelectorAll('line'));
        expect(lines.length).toBe(2);
        const dashed = lines.filter(l => l.getAttribute('stroke-dasharray'));
        expect(dashed.length).toBe(1); // only the route edge is dashed
    });

    it('escapes malicious domain names', () => {
        const graph = {
            local_domain: 'a.example',
            nodes: [
                { domain: 'a.example', kind: 'self', reachable: true },
                { domain: '<script>evil()</script>', kind: 'peer', reachable: true },
            ],
            edges: [],
        };
        fedAdmin.renderFederationGraph(graph);
        expect(container.innerHTML).not.toContain('<script>evil()');
        expect(container.querySelectorAll('script').length).toBe(0);
    });

    it('renders a legend with peer and route counts', () => {
        fedAdmin.renderFederationGraph({
            local_domain: 'a.example',
            peer_count: 2,
            route_count: 3,
            nodes: [{ domain: 'a.example', kind: 'self', reachable: true }],
            edges: [],
        });
        expect(legend.textContent).toContain('2 peers');
        expect(legend.textContent).toContain('3 routes');
    });
});
