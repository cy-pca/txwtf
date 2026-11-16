/**
 * Tests for the billing/attachment client methods on TxwtfAPI.
 *
 * These tests stub `fetch` and verify each wrapper hits the correct
 * URL, HTTP method, and request body. They're the JS-side complement
 * to ``tests/test_attachment_billing_api.py`` — together they pin
 * down the wire contract for the new attachment-storage endpoints.
 */

const { TxwtfAPI } = require('../../txwtf/static/js/api');

function jsonResponse(body, { status = 200 } = {}) {
    return {
        ok: status >= 200 && status < 300,
        status,
        headers: new Headers({ 'content-type': 'application/json' }),
        text: () => Promise.resolve(JSON.stringify(body)),
        json: () => Promise.resolve(body),
    };
}

describe('TxwtfAPI billing wrappers', () => {
    let api;

    beforeEach(() => {
        api = new TxwtfAPI('https://example.test');
        api.setToken('test-token');
        global.fetch = jest.fn();
    });

    afterEach(() => {
        global.localStorage.clear();
    });

    // ------------------------------------------------------------------
    // User-facing
    // ------------------------------------------------------------------

    it('getScripBalance hits GET /billing/scrip/balance', async () => {
        global.fetch.mockResolvedValue(
            jsonResponse({ symbol: 'SCRIP', balance: '0', cents_equivalent: 0 })
        );
        const result = await api.getScripBalance();
        expect(global.fetch).toHaveBeenCalledWith(
            'https://example.test/billing/scrip/balance',
            expect.objectContaining({ method: 'GET' })
        );
        expect(result.symbol).toBe('SCRIP');
    });

    it('listBillingSKUs encodes kind and enabled_only', async () => {
        global.fetch.mockResolvedValue(jsonResponse({ skus: [] }));
        await api.listBillingSKUs({ kind: 'quota_user_attachment' });
        const url = global.fetch.mock.calls[0][0];
        expect(url).toContain('/billing/skus?');
        expect(url).toContain('kind=quota_user_attachment');
        expect(url).toContain('enabled_only=true');
    });

    it('listBillingSKUs sends the scrip_pack filter the top-up screen uses', async () => {
        global.fetch.mockResolvedValue(jsonResponse({ skus: [] }));
        await api.listBillingSKUs({ kind: 'scrip_pack' });
        expect(global.fetch.mock.calls[0][0]).toContain('kind=scrip_pack');
    });

    it('createBillingOrder POSTs the sku code to /billing/orders', async () => {
        global.fetch.mockResolvedValue(
            jsonResponse({ id: 1, status: 'draft' }, { status: 201 })
        );
        await api.createBillingOrder('SCRIP_50');
        const [url, opts] = global.fetch.mock.calls[0];
        expect(url).toBe('https://example.test/billing/orders');
        expect(opts.method).toBe('POST');
        expect(JSON.parse(opts.body)).toEqual({ sku_code: 'SCRIP_50' });
    });

    it('payBillingOrder POSTs the card token to /billing/orders/{id}/pay', async () => {
        global.fetch.mockResolvedValue(
            jsonResponse({ order: { id: 1, status: 'credited' } })
        );
        await api.payBillingOrder(1, 'cnon:sq-test');
        const [url, opts] = global.fetch.mock.calls[0];
        expect(url).toBe('https://example.test/billing/orders/1/pay');
        expect(opts.method).toBe('POST');
        expect(JSON.parse(opts.body)).toEqual({ source_id: 'cnon:sq-test' });
    });

    it('has no wrappers for routes the server lacks', () => {
        // POST /billing/pay and GET /admin/billing/skus/{code} do not exist.
        expect(api.payScripPack).toBeUndefined();
        expect(api.adminGetSKU).toBeUndefined();
    });

    it('listMyContracts hits GET /billing/contracts', async () => {
        global.fetch.mockResolvedValue(jsonResponse({ contracts: [] }));
        await api.listMyContracts();
        expect(global.fetch.mock.calls[0][0]).toBe(
            'https://example.test/billing/contracts'
        );
    });

    it('createContract POSTs sku_code with optional params', async () => {
        global.fetch.mockResolvedValue(jsonResponse({ id: 1 }));
        await api.createContract({
            sku_code: 'mailbox-basic',
            params: { domain: 'example.test' },
        });
        const opts = global.fetch.mock.calls[0][1];
        expect(JSON.parse(opts.body)).toEqual({
            sku_code: 'mailbox-basic',
            params: { domain: 'example.test' },
        });
    });

    it('cancelContract POSTs to /billing/contracts/{id}/cancel', async () => {
        global.fetch.mockResolvedValue(jsonResponse({ id: 42, status: 'cancelled' }));
        await api.cancelContract(42);
        const [url, opts] = global.fetch.mock.calls[0];
        expect(url).toBe('https://example.test/billing/contracts/42/cancel');
        expect(opts.method).toBe('POST');
    });

    it('changeContractSKU POSTs the new sku', async () => {
        global.fetch.mockResolvedValue(jsonResponse({ id: 7 }));
        await api.changeContractSKU(7, 'attachment-storage-100gb');
        const [url, opts] = global.fetch.mock.calls[0];
        expect(url).toBe(
            'https://example.test/billing/contracts/7/change-sku'
        );
        expect(JSON.parse(opts.body)).toEqual({
            sku_code: 'attachment-storage-100gb',
        });
    });

    it('getAttachmentUsage hits GET /billing/attachments/usage', async () => {
        const body = {
            used_bytes: 0,
            used_gb: '0.0000',
            included_gb: '1',
            overage_per_gb_scrip: '0.5',
            base_daily_scrip: '0',
            projected_daily_scrip: '0',
            contract_id: 5,
            contract_status: 'active',
            sku_code: 'attachment-storage-free',
        };
        global.fetch.mockResolvedValue(jsonResponse(body));
        const result = await api.getAttachmentUsage();
        expect(global.fetch.mock.calls[0][0]).toBe(
            'https://example.test/billing/attachments/usage'
        );
        expect(result).toEqual(body);
    });

    it('upgradeAttachmentTier POSTs the desired sku', async () => {
        global.fetch.mockResolvedValue(
            jsonResponse({ id: 5, sku_code: 'attachment-storage-100gb' })
        );
        await api.upgradeAttachmentTier('attachment-storage-100gb');
        const [url, opts] = global.fetch.mock.calls[0];
        expect(url).toBe('https://example.test/billing/attachments/upgrade');
        expect(opts.method).toBe('POST');
        expect(JSON.parse(opts.body)).toEqual({
            sku_code: 'attachment-storage-100gb',
        });
    });

    // ------------------------------------------------------------------
    // Admin-facing
    // ------------------------------------------------------------------

    it('adminUpsertSKU PUTs the full payload to /admin/billing/skus/{code}', async () => {
        global.fetch.mockResolvedValue(jsonResponse({ id: 1 }));
        const payload = {
            code: 'attachment-storage-100gb',
            kind: 'quota_user_attachment',
            name: 'Attachment Storage 100 GB',
            daily_scrip_cost: '2',
            config: { default_included_gb: '100', default_overage_per_gb: '0.1' },
        };
        await api.adminUpsertSKU(payload);
        const [url, opts] = global.fetch.mock.calls[0];
        expect(url).toBe(
            'https://example.test/admin/billing/skus/attachment-storage-100gb'
        );
        expect(opts.method).toBe('PUT');
        expect(JSON.parse(opts.body)).toEqual(payload);
    });

    it('adminDeleteSKU DELETEs /admin/billing/skus/{code}', async () => {
        global.fetch.mockResolvedValue({
            ok: true,
            status: 204,
            headers: new Headers(),
            text: () => Promise.resolve(''),
            json: () => Promise.resolve(null),
        });
        await api.adminDeleteSKU('SCRIP_50');
        const [url, opts] = global.fetch.mock.calls[0];
        expect(url).toBe('https://example.test/admin/billing/skus/SCRIP_50');
        expect(opts.method).toBe('DELETE');
    });

    it('adminSyncSKUToSquare URL-encodes the code', async () => {
        global.fetch.mockResolvedValue(jsonResponse({ id: 1 }));
        await api.adminSyncSKUToSquare('attachment storage/100');
        expect(global.fetch.mock.calls[0][0]).toBe(
            'https://example.test/admin/billing/skus/attachment%20storage%2F100/square/sync'
        );
    });

    it('adminImportSKUsFromSquare passes create_missing', async () => {
        global.fetch.mockResolvedValue(
            jsonResponse({ examined: 0, linked: 0, created: 0, skipped: 0 })
        );
        await api.adminImportSKUsFromSquare({ create_missing: true });
        const opts = global.fetch.mock.calls[0][1];
        expect(JSON.parse(opts.body)).toEqual({ create_missing: true });
    });

    it('adminGetAttachmentUsage forwards user_id and limit', async () => {
        global.fetch.mockResolvedValue(
            jsonResponse({ rows: [], total_users: 0, total_bytes: 0 })
        );
        await api.adminGetAttachmentUsage({ user_id: 7, limit: 25 });
        const url = global.fetch.mock.calls[0][0];
        expect(url).toContain('/admin/billing/attachments/usage?');
        expect(url).toContain('user_id=7');
        expect(url).toContain('limit=25');
    });

    it('adminGetAttachmentUsage works without user_id', async () => {
        global.fetch.mockResolvedValue(
            jsonResponse({ rows: [], total_users: 0, total_bytes: 0 })
        );
        await api.adminGetAttachmentUsage();
        const url = global.fetch.mock.calls[0][0];
        expect(url).toContain('limit=50');
        expect(url).not.toContain('user_id=');
    });

    it('adminListContracts builds the query string', async () => {
        global.fetch.mockResolvedValue(jsonResponse({ contracts: [] }));
        await api.adminListContracts({ user_id: 3, status: 'active' });
        const url = global.fetch.mock.calls[0][0];
        expect(url).toContain('user_id=3');
        expect(url).toContain('status=active');
        expect(url).toContain('limit=100');
        expect(url).toContain('offset=0');
    });

    it('adminCancelContract POSTs to /admin/billing/contracts/{id}/cancel', async () => {
        global.fetch.mockResolvedValue(jsonResponse({ id: 99, status: 'cancelled' }));
        await api.adminCancelContract(99);
        const [url, opts] = global.fetch.mock.calls[0];
        expect(url).toBe('https://example.test/admin/billing/contracts/99/cancel');
        expect(opts.method).toBe('POST');
    });

    // ------------------------------------------------------------------
    // Error mapping
    // ------------------------------------------------------------------

    it('upgradeAttachmentTier surfaces backend 400 details', async () => {
        global.fetch.mockResolvedValue({
            ok: false,
            status: 400,
            headers: new Headers({ 'content-type': 'application/json' }),
            text: () =>
                Promise.resolve(JSON.stringify({ detail: 'SKU kind mismatch' })),
            json: () => Promise.resolve({ detail: 'SKU kind mismatch' }),
        });
        await expect(
            api.upgradeAttachmentTier('mailbox-basic')
        ).rejects.toThrow('SKU kind mismatch');
    });
});
