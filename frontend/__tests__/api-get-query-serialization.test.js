// Regression tests for #295 / PR #91.
//
// Before the fix, TxwtfAPI.request only attached `data` as a JSON body for
// POST/PUT/DELETE — GET silently dropped it. That broke every caller that
// passed pagination params as the third argument (timeline load-more's
// before_id, hashtag list offset, post replies, etc.) because the server
// then fell back to its defaults and returned page 1 forever.

const { TxwtfAPI } = require('../../txwtf/static/js/api');

function okJsonResponse(payload = {}) {
  return {
    ok: true,
    status: 200,
    headers: new Headers({ 'content-type': 'application/json' }),
    text: () => Promise.resolve(JSON.stringify(payload)),
  };
}

describe('TxwtfAPI.request — GET data serialization (#295)', () => {
  let api;

  beforeEach(() => {
    api = new TxwtfAPI('https://example.com');
    global.fetch = jest.fn().mockResolvedValue(okJsonResponse({}));
    global.localStorage.clear();
  });

  it('serializes a GET data object as a URL query string', async () => {
    await api.request('GET', '/social/timeline/public', { limit: 20, before_id: 137 }, false);

    expect(global.fetch).toHaveBeenCalledTimes(1);
    const [calledUrl, options] = global.fetch.mock.calls[0];
    expect(calledUrl).toBe('https://example.com/social/timeline/public?limit=20&before_id=137');
    expect(options.method).toBe('GET');
    expect(options.body).toBeUndefined();
  });

  it('appends params with & when the endpoint already contains ?', async () => {
    await api.request('GET', '/social/posts?include=deleted', { limit: 5 }, false);

    const [calledUrl] = global.fetch.mock.calls[0];
    expect(calledUrl).toBe('https://example.com/social/posts?include=deleted&limit=5');
  });

  it('skips null and undefined values so they do not become "null"/"undefined"', async () => {
    await api.request('GET', '/x', { a: 1, b: null, c: undefined, d: 'k' }, false);

    const [calledUrl] = global.fetch.mock.calls[0];
    expect(calledUrl).toBe('https://example.com/x?a=1&d=k');
  });

  it('omits the query string when the data object is empty', async () => {
    await api.request('GET', '/x', {}, false);

    const [calledUrl] = global.fetch.mock.calls[0];
    expect(calledUrl).toBe('https://example.com/x');
  });

  it('does not put `data` into the body for GET requests', async () => {
    await api.request('GET', '/x', { a: 1 }, false);

    const [, options] = global.fetch.mock.calls[0];
    expect(options.body).toBeUndefined();
  });

  it('still sends POST data as a JSON body and leaves the URL untouched', async () => {
    await api.request('POST', '/social/posts', { content: 'hi', visibility: 'public' }, false);

    const [calledUrl, options] = global.fetch.mock.calls[0];
    expect(calledUrl).toBe('https://example.com/social/posts');
    expect(options.method).toBe('POST');
    expect(options.body).toBe(JSON.stringify({ content: 'hi', visibility: 'public' }));
  });

  it('stringifies non-primitive values via String()', async () => {
    await api.request('GET', '/x', { ids: [1, 2, 3], n: 0 }, false);

    const [calledUrl] = global.fetch.mock.calls[0];
    // URLSearchParams calls String() on the value; arrays join with ","
    expect(calledUrl).toBe('https://example.com/x?ids=1%2C2%2C3&n=0');
  });
});
