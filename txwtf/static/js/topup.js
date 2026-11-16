/**
 * Top-Up SCRIP screen.
 *
 * Fetches /billing/square/public-config, dynamically loads the matching
 * Square Web Payments SDK (sandbox or production CDN), attaches a card
 * input, then drives the create-order / pay-order flow.
 */
(function () {
    'use strict';

    const SDK_URLS = {
        sandbox: 'https://sandbox.web.squarecdn.com/v1/square.js',
        production: 'https://web.squarecdn.com/v1/square.js',
    };

    const state = {
        cfg: null,
        skus: [],
        selectedSku: null,
        payments: null,  // Square.payments() instance
        card: null,      // attached card object
        cardEnvLoaded: null,
        loadingSdk: null,
    };

    function $(id) { return document.getElementById(id); }

    function setStatus(msg, kind) {
        const el = $('topup-pay-status');
        if (!el) return;
        el.className = 'notification mt-3 is-' + (kind || 'info');
        el.textContent = msg;
        el.classList.remove('is-hidden');
    }

    function clearStatus() {
        const el = $('topup-pay-status');
        if (el) el.classList.add('is-hidden');
    }

    function loadSquareSdk(env) {
        if (state.cardEnvLoaded === env && window.Square) {
            return Promise.resolve(window.Square);
        }
        if (state.loadingSdk) return state.loadingSdk;
        const url = SDK_URLS[env === 'production' ? 'production' : 'sandbox'];
        state.loadingSdk = new Promise((resolve, reject) => {
            // Remove any previously loaded SDK if env switched.
            document.querySelectorAll('script[data-square-sdk]').forEach(s => s.remove());
            const s = document.createElement('script');
            s.src = url;
            s.async = true;
            s.dataset.squareSdk = env;
            s.onload = () => {
                state.cardEnvLoaded = env;
                state.loadingSdk = null;
                if (!window.Square) {
                    reject(new Error('Square SDK loaded but window.Square is missing'));
                    return;
                }
                resolve(window.Square);
            };
            s.onerror = () => {
                state.loadingSdk = null;
                reject(new Error('Failed to load Square Web Payments SDK from ' + url));
            };
            document.head.appendChild(s);
        });
        return state.loadingSdk;
    }

    async function loadTopupScreen() {
        clearStatus();
        $('topup-disabled-msg').classList.add('is-hidden');
        $('topup-content').classList.add('is-hidden');
        $('topup-pay-block').classList.add('is-hidden');
        $('topup-balance').textContent = '— SCRIP';
        $('topup-runway').textContent = '—';

        let cfg;
        try {
            cfg = await api.getSquarePublicConfig();
        } catch (err) {
            console.error('square public-config failed', err);
            $('topup-disabled-msg').textContent =
                'Could not contact the billing service. Please try again later.';
            $('topup-disabled-msg').classList.remove('is-hidden');
            return;
        }
        state.cfg = cfg;

        if (!cfg.enabled || !cfg.configured) {
            $('topup-disabled-msg').textContent = !cfg.enabled
                ? 'Card top-ups are temporarily disabled by the operator.'
                : 'Card top-ups have not been configured yet.';
            $('topup-disabled-msg').classList.remove('is-hidden');
            return;
        }

        $('topup-content').classList.remove('is-hidden');

        // Balance + SKUs in parallel
        const [, skuResp] = await Promise.all([
            refreshTopupBalance(),
            api.listBillingSKUs({ kind: 'scrip_pack' }).catch(() => ({ skus: [] })),
        ]);
        state.skus = skuResp.skus || [];
        renderSkuList();
    }

    async function refreshTopupBalance() {
        const bal = await api.getScripBalance().catch(() => null);
        if (!bal) return;
        $('topup-balance').textContent = (bal.balance || '0') + ' SCRIP';
        $('topup-runway').textContent = bal.runway_days != null
            ? bal.runway_days + ' days'
            : '∞';
    }

    function renderSkuList() {
        const host = $('topup-sku-list');
        if (!state.skus.length) {
            host.innerHTML = '<div class="notification is-warning is-light">'
                + 'No SCRIP packs are currently available. Please ask an admin.'
                + '</div>';
            return;
        }
        host.innerHTML = '';
        for (const sku of state.skus) {
            const usd = ((sku.price_cents || 0) / 100).toFixed(2);
            const scrip = sku.scrip_amount || '0';
            const card = document.createElement('div');
            card.className = 'box mb-2 is-clickable';
            card.dataset.skuCode = sku.code;
            card.innerHTML = `
                <div class="level mb-0">
                    <div class="level-left">
                        <div>
                            <p class="title is-5 mb-1">${escapeHtml(sku.name)}</p>
                            <p class="help">${escapeHtml(sku.description || '')}</p>
                        </div>
                    </div>
                    <div class="level-right">
                        <div class="has-text-right">
                            <p class="title is-5 has-text-primary mb-1">${scrip} SCRIP</p>
                            <p class="subtitle is-6 mb-0">$${usd} ${escapeHtml(sku.currency || 'USD')}</p>
                        </div>
                    </div>
                </div>
            `;
            card.addEventListener('click', () => selectSku(sku, card));
            host.appendChild(card);
        }
    }

    function selectSku(sku, cardEl) {
        state.selectedSku = sku;
        // Visual selection state
        document.querySelectorAll('#topup-sku-list .box').forEach(b => {
            b.classList.remove('has-background-primary-dark');
            b.style.borderColor = '';
        });
        cardEl.style.borderColor = 'var(--theme-primary)';
        cardEl.style.borderWidth = '2px';
        cardEl.style.borderStyle = 'solid';
        $('topup-pay-btn-label').textContent =
            `Pay $${((sku.price_cents || 0) / 100).toFixed(2)} for ${sku.scrip_amount} SCRIP`;
        $('topup-pay-block').classList.remove('is-hidden');
        clearStatus();
        ensureCardAttached().catch(err => {
            console.error('attach card failed', err);
            setStatus('Could not load the card input: ' + (err.message || err), 'danger');
        });
    }

    async function ensureCardAttached() {
        if (state.card) {
            $('topup-pay-btn').disabled = false;
            return;
        }
        const cfg = state.cfg;
        const Sq = await loadSquareSdk(cfg.environment);
        if (!state.payments) {
            state.payments = Sq.payments(cfg.application_id, cfg.location_id);
        }
        state.card = await state.payments.card();
        await state.card.attach('#topup-card-container');
        $('topup-pay-btn').disabled = false;
    }

    async function topupPay() {
        if (!state.selectedSku || !state.card) return;
        const btn = $('topup-pay-btn');
        btn.disabled = true;
        btn.classList.add('is-loading');
        clearStatus();
        try {
            const tokRes = await state.card.tokenize();
            if (tokRes.status !== 'OK') {
                const detail = (tokRes.errors || []).map(e => e.message).join('; ');
                throw new Error(detail || 'Card tokenization failed');
            }
            // Create draft order
            const order = await api.createBillingOrder(state.selectedSku.code);
            // Pay
            const payResp = await api.payBillingOrder(order.id, tokRes.token);
            setStatus(
                `Success! ${state.selectedSku.scrip_amount} SCRIP credited to your account.`,
                'success'
            );
            await refreshTopupBalance();
        } catch (err) {
            console.error('topup pay failed', err);
            setStatus('Payment failed: ' + (err.message || err), 'danger');
        } finally {
            btn.classList.remove('is-loading');
            btn.disabled = false;
        }
    }

    function escapeHtml(s) {
        if (s == null) return '';
        return String(s)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#039;');
    }

    // Export to global scope so app.js can dispatch the screen change.
    window.loadTopupScreen = loadTopupScreen;
    window.refreshTopupBalance = refreshTopupBalance;
    window.topupPay = topupPay;
})();
