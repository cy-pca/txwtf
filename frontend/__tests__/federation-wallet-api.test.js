// Tests for the user-facing cross-domain wallet API methods (Federation SPA
// Phase 9): `sendFederatedTransfer` and `getFederatedTransfers` wrap the
// JWT-authenticated `/wallet/federation/*` endpoints.

const { TxwtfAPI } = require('../../txwtf/static/js/api');

function okJsonResponse(payload = {}) {
  return {
    ok: true,
    status: 200,
    headers: new Headers({ 'content-type': 'application/json' }),
    text: () => Promise.resolve(JSON.stringify(payload)),
  };
}

describe('TxwtfAPI — federated wallet transfers (SPA Phase 9)', () => {
  let api;

  beforeEach(() => {
    api = new TxwtfAPI('https://example.com');
    global.fetch = jest.fn().mockResolvedValue(okJsonResponse({}));
    global.localStorage.clear();
  });

  it('POSTs a cross-domain transfer with the correct body', async () => {
    await api.sendFederatedTransfer({
      toActor: '@bob@peer.example',
      amount: '100',
      currency: 'SCRIP',
      memo: 'coffee',
    });

    expect(global.fetch).toHaveBeenCalledTimes(1);
    const [calledUrl, options] = global.fetch.mock.calls[0];
    expect(calledUrl).toBe('https://example.com/wallet/federation/transfer');
    expect(options.method).toBe('POST');
    expect(JSON.parse(options.body)).toEqual({
      to_actor: '@bob@peer.example',
      amount: '100',
      currency: 'SCRIP',
      memo: 'coffee',
    });
  });

  it('coerces a numeric amount to a string and omits an empty memo', async () => {
    await api.sendFederatedTransfer({
      toActor: '@bob@peer.example',
      amount: 42,
      currency: 'SCRIP',
    });

    const [, options] = global.fetch.mock.calls[0];
    const body = JSON.parse(options.body);
    expect(body.amount).toBe('42');
    expect('memo' in body).toBe(false);
  });

  it('requires toActor and currency', async () => {
    await expect(
      api.sendFederatedTransfer({ amount: '1', currency: 'SCRIP' })
    ).rejects.toThrow('toActor is required');
    await expect(
      api.sendFederatedTransfer({ toActor: '@bob@peer.example', amount: '1' })
    ).rejects.toThrow('currency is required');
  });

  it('GETs the current user transfers with a limit query param', async () => {
    await api.getFederatedTransfers(25);

    const [calledUrl, options] = global.fetch.mock.calls[0];
    expect(calledUrl).toBe('https://example.com/wallet/federation/transfers?limit=25');
    expect(options.method).toBe('GET');
    expect(options.body).toBeUndefined();
  });
});
