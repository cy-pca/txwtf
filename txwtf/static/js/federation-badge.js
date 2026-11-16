/**
 * Federated identity rendering helpers for the SPA (Phase 5, item 3).
 *
 * Federated content carries an `origin_domain` (the home domain that minted the
 * object) alongside a local handle. These pure helpers turn that into the
 * user-facing affordances the roadmap calls for:
 *   - a `📡 peer.org` origin badge on remote accounts/content, and
 *   - a full `@user@peer.org` federated address for remote actors.
 *
 * Everything here is dependency-free and DOM-free so it can be unit-tested
 * under jest and reused by any renderer. HTML output is escaped.
 *
 * Exposes `window.TxwtfFederation` in the browser and a CommonJS export under
 * Node/jest.
 */
(function (root, factory) {
    'use strict';
    const api = factory();
    if (typeof module === 'object' && module.exports) {
        module.exports = api;
    }
    if (root) {
        root.TxwtfFederation = api;
    }
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    const SIGIL = '@';
    const SATELLITE = '📡';

    /** Module-level fallback for "our" domain; renderers may set it once. */
    let _localDomain = null;

    /** HTML-escape a value for safe insertion into innerHTML. */
    function escapeHtml(value) {
        if (value === null || value === undefined) return '';
        return String(value)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    /** Normalize a domain: trim, strip a leading `@`, lowercase. */
    function normalizeDomain(domain) {
        if (domain === null || domain === undefined) return '';
        let d = String(domain).trim();
        if (d.startsWith(SIGIL)) d = d.slice(1);
        return d.toLowerCase();
    }

    /** Set the domain this instance considers local (used as the default). */
    function setLocalDomain(domain) {
        _localDomain = normalizeDomain(domain) || null;
    }

    /** Return the currently configured local domain (or null). */
    function getLocalDomain() {
        return _localDomain;
    }

    /**
     * Parse a federated address into `{ username, domain }`.
     * Accepts `user`, `@user`, `user@domain`, or `@user@domain`. Returns
     * `domain: null` when no domain component is present.
     */
    function parseFederatedAddress(address) {
        if (address === null || address === undefined) {
            return { username: '', domain: null };
        }
        let s = String(address).trim();
        if (s.startsWith(SIGIL)) s = s.slice(1);
        const at = s.indexOf(SIGIL);
        if (at === -1) {
            return { username: s, domain: null };
        }
        return {
            username: s.slice(0, at),
            domain: normalizeDomain(s.slice(at + 1)) || null,
        };
    }

    /**
     * Decide whether `originDomain` is remote relative to `localDomain`
     * (falling back to the configured local domain). A missing/blank origin is
     * treated as local (local content usually carries no origin).
     */
    function isRemoteOrigin(originDomain, localDomain) {
        const origin = normalizeDomain(originDomain);
        if (!origin) return false;
        const local = normalizeDomain(
            localDomain !== undefined && localDomain !== null ? localDomain : _localDomain
        );
        if (!local) return true; // unknown local domain: any explicit origin is remote
        return origin !== local;
    }

    /**
     * Format a full federated address. Remote actors render as
     * `@user@domain`; local actors (or unknown origin) render as `@user`.
     */
    function formatFederatedAddress(username, originDomain, localDomain) {
        const parsed = parseFederatedAddress(username);
        const name = parsed.username;
        // An address like "user@domain" carries its own origin.
        const origin = normalizeDomain(originDomain) || parsed.domain || '';
        if (origin && isRemoteOrigin(origin, localDomain)) {
            return `${SIGIL}${name}${SIGIL}${origin}`;
        }
        return `${SIGIL}${name}`;
    }

    /**
     * Render an origin badge (`📡 peer.org`) for remote content, or an empty
     * string for local content. Returns escaped HTML safe for innerHTML.
     *
     * @param {object} opts
     * @param {string} opts.originDomain - The object's origin domain.
     * @param {string} [opts.localDomain] - Override for the local domain.
     * @param {string} [opts.className] - Extra classes for the tag element.
     */
    function renderOriginBadge(opts) {
        const o = opts || {};
        const origin = normalizeDomain(o.originDomain);
        if (!isRemoteOrigin(origin, o.localDomain)) return '';
        const extra = o.className ? ' ' + escapeHtml(o.className) : '';
        const title = `Remote content from ${origin}`;
        return (
            `<span class="tag is-info is-light txwtf-origin-badge${extra}" ` +
            `title="${escapeHtml(title)}">${SATELLITE} ${escapeHtml(origin)}</span>`
        );
    }

    return {
        SIGIL,
        SATELLITE,
        escapeHtml,
        normalizeDomain,
        setLocalDomain,
        getLocalDomain,
        parseFederatedAddress,
        isRemoteOrigin,
        formatFederatedAddress,
        renderOriginBadge,
    };
});
