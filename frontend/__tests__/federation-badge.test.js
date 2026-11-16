/**
 * Unit tests for the federated identity rendering helpers
 * (txwtf/static/js/federation-badge.js, Phase 5 item 3).
 */
const fed = require('../../txwtf/static/js/federation-badge');

describe('TxwtfFederation identity helpers', () => {
    beforeEach(() => {
        // Reset the module-level local domain between tests.
        fed.setLocalDomain(null);
    });

    describe('normalizeDomain', () => {
        it('trims, strips a leading @, and lowercases', () => {
            expect(fed.normalizeDomain('  @Peer.ORG ')).toBe('peer.org');
            expect(fed.normalizeDomain('tx.wtf')).toBe('tx.wtf');
            expect(fed.normalizeDomain(null)).toBe('');
            expect(fed.normalizeDomain(undefined)).toBe('');
        });
    });

    describe('parseFederatedAddress', () => {
        it('parses bare usernames with no domain', () => {
            expect(fed.parseFederatedAddress('alice')).toEqual({
                username: 'alice',
                domain: null,
            });
            expect(fed.parseFederatedAddress('@alice')).toEqual({
                username: 'alice',
                domain: null,
            });
        });

        it('parses full federated addresses', () => {
            expect(fed.parseFederatedAddress('bob@peer.org')).toEqual({
                username: 'bob',
                domain: 'peer.org',
            });
            expect(fed.parseFederatedAddress('@bob@Peer.ORG')).toEqual({
                username: 'bob',
                domain: 'peer.org',
            });
        });

        it('is defensive against null/undefined', () => {
            expect(fed.parseFederatedAddress(null)).toEqual({
                username: '',
                domain: null,
            });
        });
    });

    describe('isRemoteOrigin', () => {
        it('treats a blank origin as local', () => {
            expect(fed.isRemoteOrigin('', 'tx.wtf')).toBe(false);
            expect(fed.isRemoteOrigin(null, 'tx.wtf')).toBe(false);
        });

        it('compares origin against the local domain case-insensitively', () => {
            expect(fed.isRemoteOrigin('TX.WTF', 'tx.wtf')).toBe(false);
            expect(fed.isRemoteOrigin('peer.org', 'tx.wtf')).toBe(true);
        });

        it('falls back to the configured local domain', () => {
            fed.setLocalDomain('tx.wtf');
            expect(fed.isRemoteOrigin('tx.wtf')).toBe(false);
            expect(fed.isRemoteOrigin('peer.org')).toBe(true);
        });

        it('treats any explicit origin as remote when local is unknown', () => {
            expect(fed.isRemoteOrigin('peer.org')).toBe(true);
        });
    });

    describe('formatFederatedAddress', () => {
        beforeEach(() => fed.setLocalDomain('tx.wtf'));

        it('renders local actors without a domain', () => {
            expect(fed.formatFederatedAddress('alice', 'tx.wtf')).toBe('@alice');
            expect(fed.formatFederatedAddress('alice')).toBe('@alice');
        });

        it('renders remote actors as @user@domain', () => {
            expect(fed.formatFederatedAddress('bob', 'peer.org')).toBe('@bob@peer.org');
        });

        it('reads the origin from a combined user@domain input', () => {
            expect(fed.formatFederatedAddress('bob@peer.org')).toBe('@bob@peer.org');
            expect(fed.formatFederatedAddress('@alice@tx.wtf')).toBe('@alice');
        });
    });

    describe('renderOriginBadge', () => {
        beforeEach(() => fed.setLocalDomain('tx.wtf'));

        it('returns an empty string for local content', () => {
            expect(fed.renderOriginBadge({ originDomain: 'tx.wtf' })).toBe('');
            expect(fed.renderOriginBadge({ originDomain: '' })).toBe('');
        });

        it('renders a satellite badge for remote content', () => {
            const html = fed.renderOriginBadge({ originDomain: 'peer.org' });
            expect(html).toContain('📡');
            expect(html).toContain('peer.org');
            expect(html).toContain('txwtf-origin-badge');
            expect(html).toContain('title="Remote content from peer.org"');
        });

        it('escapes a malicious origin domain', () => {
            const html = fed.renderOriginBadge({
                originDomain: 'evil<script>.org',
                localDomain: 'tx.wtf',
            });
            expect(html).not.toContain('<script>');
            expect(html).toContain('&lt;script&gt;');
        });

        it('honours a localDomain override', () => {
            expect(fed.renderOriginBadge({ originDomain: 'peer.org', localDomain: 'peer.org' })).toBe('');
            expect(fed.renderOriginBadge({ originDomain: 'tx.wtf', localDomain: 'peer.org' })).toContain('tx.wtf');
        });
    });
});
