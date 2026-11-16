const { TxwtfAPI } = require('../../txwtf/static/js/api');

describe('TxwtfAPI.request', () => {
  let api;

  beforeEach(() => {
    api = new TxwtfAPI('https://example.com');
    global.fetch = jest.fn();
    global.localStorage.clear();
  });

  it('throws a descriptive error when the backend sends non-JSON content', async () => {
    const htmlBody = '<html><body>Error</body></html>';
    global.fetch.mockResolvedValue({
      ok: true,
      status: 200,
      headers: new Headers({ 'content-type': 'text/html' }),
      text: () => Promise.resolve(htmlBody)
    });

    await expect(api.request('GET', '/info', null, false)).rejects.toThrow('Expected JSON response');
  });

  it('parses JSON payloads when content-type is correct', async () => {
    global.fetch.mockResolvedValue({
      ok: true,
      status: 200,
      headers: new Headers({ 'content-type': 'application/json' }),
      text: () => Promise.resolve('{"status":"ok"}')
    });

    await expect(api.request('GET', '/info', null, false)).resolves.toEqual({ status: 'ok' });
  });
});
