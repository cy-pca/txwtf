/**
 * TxwtfWebSocket authenticates with single-use tickets from POST /ws/ticket
 * (docs/MESSAGING.md, "Authenticating a socket"), never with ?token=.
 */
const { TxwtfAPI } = require('../../txwtf/static/js/api');
const TxwtfWebSocket = require('../../txwtf/static/js/txwtf-websocket');

const TOKEN = 'header.session-jwt.signature';

class FakeWebSocket {
  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.sent = [];
    FakeWebSocket.instances.push(this);
  }

  send(data) {
    this.sent.push(data);
  }

  close() {
    this.readyState = 3;
  }

  // Server side of the fake.
  accept() {
    this.readyState = FakeWebSocket.OPEN;
    if (this.onopen) this.onopen();
  }

  confirm() {
    this.onmessage({ data: JSON.stringify({ type: 'connected', channels: [] }) });
  }

  serverClose(code, reason = '') {
    this.readyState = 3;
    if (this.onclose) this.onclose({ code, reason });
  }
}
FakeWebSocket.OPEN = 1;
FakeWebSocket.instances = [];

function jsonResponse(body) {
  return {
    ok: true,
    status: 200,
    headers: new Headers({ 'content-type': 'application/json' }),
    text: () => Promise.resolve(JSON.stringify(body)),
  };
}

function errorResponse(status, detail) {
  return {
    ok: false,
    status,
    json: () => Promise.resolve({ detail }),
  };
}

async function flushPromises() {
  for (let i = 0; i < 20; i++) {
    await Promise.resolve();
  }
}

function lastSocket() {
  return FakeWebSocket.instances[FakeWebSocket.instances.length - 1];
}

function queryOf(socket) {
  return new URL(socket.url).searchParams;
}

describe('TxwtfWebSocket ticket authentication', () => {
  let api;
  let ws;
  let issued;
  let logSpies;

  beforeEach(() => {
    jest.useFakeTimers();
    FakeWebSocket.instances = [];
    global.WebSocket = FakeWebSocket;
    global.localStorage.clear();

    issued = [];
    global.fetch = jest.fn((url) => {
      if (String(url).endsWith('/ws/ticket')) {
        const ticket = `wst_ticket${issued.length + 1}`;
        issued.push(ticket);
        return Promise.resolve(jsonResponse({ ticket, expires_in: 30 }));
      }
      return Promise.reject(new Error(`unexpected fetch ${url}`));
    });

    api = new TxwtfAPI('https://tx.example');
    api.setToken(TOKEN);
    ws = new TxwtfWebSocket(api);

    logSpies = ['log', 'warn', 'error'].map((level) =>
      jest.spyOn(console, level).mockImplementation(() => {})
    );
  });

  afterEach(() => {
    ws.disconnect();
    jest.clearAllTimers();
    jest.useRealTimers();
    logSpies.forEach((spy) => spy.mockRestore());
  });

  function loggedText() {
    return logSpies
      .flatMap((spy) => spy.mock.calls)
      .map((args) => args.map((a) => (a instanceof Error ? a.message : String(a))).join(' '))
      .join('\n');
  }

  it('gets a ticket with the Bearer token and connects with ?ticket=, not ?token=', async () => {
    const connecting = ws.connect(['events.public']);
    await flushPromises();

    expect(global.fetch).toHaveBeenCalledTimes(1);
    const [url, options] = global.fetch.mock.calls[0];
    expect(url).toBe('https://tx.example/ws/ticket');
    expect(options.method).toBe('POST');
    expect(options.headers.Authorization).toBe(`Bearer ${TOKEN}`);

    const socket = lastSocket();
    expect(socket.url.startsWith('wss://tx.example/ws/events?')).toBe(true);
    expect(queryOf(socket).get('ticket')).toBe('wst_ticket1');
    expect(queryOf(socket).get('channels')).toBe('events.public');
    expect(queryOf(socket).has('token')).toBe(false);
    expect(socket.url).not.toContain(TOKEN);

    socket.accept();
    socket.confirm();
    await expect(connecting).resolves.toMatchObject({ type: 'connected' });
    expect(ws.connected).toBe(true);
  });

  it('connects anonymously without a ticket when there is no token', async () => {
    api.clearToken();
    const connecting = ws.connect(['events.public']);
    await flushPromises();

    expect(global.fetch).not.toHaveBeenCalled();
    const socket = lastSocket();
    expect(queryOf(socket).has('ticket')).toBe(false);
    expect(queryOf(socket).has('token')).toBe(false);

    socket.accept();
    socket.confirm();
    await expect(connecting).resolves.toMatchObject({ type: 'connected' });
  });

  it('fetches a fresh ticket for every reconnect', async () => {
    const connecting = ws.connect(['events.public']);
    await flushPromises();
    lastSocket().accept();
    lastSocket().confirm();
    await connecting;

    // A network drop: back off, then reconnect with a new ticket.
    const reconnecting = jest.fn();
    ws.on('websocket.reconnecting', reconnecting);
    lastSocket().serverClose(1006);
    expect(reconnecting).toHaveBeenCalledTimes(1);
    expect(FakeWebSocket.instances).toHaveLength(1);

    jest.advanceTimersByTime(1000);
    await flushPromises();

    expect(global.fetch).toHaveBeenCalledTimes(2);
    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(queryOf(lastSocket()).get('ticket')).toBe('wst_ticket2');
  });

  it('on close 4001 gets a new ticket and reconnects at once, without backoff', async () => {
    const reconnecting = jest.fn();
    ws.on('websocket.reconnecting', reconnecting);

    const connecting = ws.connect(['events.public']);
    await flushPromises();
    const refused = lastSocket();
    // The server accepts a refused ticket's socket, then closes it.
    refused.accept();
    refused.serverClose(4001, 'Invalid or expired ticket');
    await flushPromises();

    expect(reconnecting).not.toHaveBeenCalled();
    expect(ws.reconnectAttempts).toBe(0);
    expect(global.fetch).toHaveBeenCalledTimes(2);
    expect(FakeWebSocket.instances).toHaveLength(2);
    expect(queryOf(lastSocket()).get('ticket')).toBe('wst_ticket2');

    // The original connect() settles with the retry.
    lastSocket().accept();
    lastSocket().confirm();
    await expect(connecting).resolves.toMatchObject({ type: 'connected' });
    expect(ws.connected).toBe(true);
  });

  it('falls back to backoff when tickets keep being refused', async () => {
    const reconnecting = jest.fn();
    ws.on('websocket.reconnecting', reconnecting);

    const connecting = ws.connect(['events.public']);
    connecting.catch(() => {});
    await flushPromises();

    // One ticket plus maxTicketRetries immediate retries, all refused.
    for (let i = 0; i <= ws.maxTicketRetries; i++) {
      lastSocket().accept();
      lastSocket().serverClose(4001, 'Invalid or expired ticket');
      await flushPromises();
    }

    expect(FakeWebSocket.instances).toHaveLength(ws.maxTicketRetries + 1);
    await expect(connecting).rejects.toThrow('closed before connecting (code 4001)');
    expect(reconnecting).toHaveBeenCalledTimes(1);
    expect(reconnecting.mock.calls[0][0].data).toEqual({ attempt: 1, delay: 1000 });

    // The backoff reconnect still uses a new ticket, and another refusal
    // backs off further rather than retrying at once.
    jest.advanceTimersByTime(1000);
    await flushPromises();
    expect(FakeWebSocket.instances).toHaveLength(ws.maxTicketRetries + 2);
    expect(queryOf(lastSocket()).get('ticket')).toBe(`wst_ticket${ws.maxTicketRetries + 2}`);
    lastSocket().accept();
    lastSocket().serverClose(4001, 'Invalid or expired ticket');
    await flushPromises();
    expect(FakeWebSocket.instances).toHaveLength(ws.maxTicketRetries + 2);
    expect(reconnecting).toHaveBeenCalledTimes(2);
    expect(reconnecting.mock.calls[1][0].data).toEqual({ attempt: 2, delay: 2000 });
  });

  it('backs off when the ticket request fails', async () => {
    global.fetch.mockImplementationOnce(() =>
      Promise.resolve(errorResponse(503, 'Too many outstanding WebSocket tickets; retry shortly'))
    );
    const reconnecting = jest.fn();
    ws.on('websocket.reconnecting', reconnecting);

    await expect(ws.connect(['events.public'])).rejects.toThrow('Failed to get a WebSocket ticket');
    expect(FakeWebSocket.instances).toHaveLength(0);
    expect(reconnecting).toHaveBeenCalledTimes(1);

    jest.advanceTimersByTime(1000);
    await flushPromises();
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(queryOf(lastSocket()).get('ticket')).toBe('wst_ticket1');
  });

  it('reconnects anonymously after /ws/ticket rejects the session', async () => {
    global.fetch.mockImplementationOnce(() =>
      Promise.resolve(errorResponse(401, 'Invalid or expired session'))
    );

    await expect(ws.connect(['events.public'])).rejects.toThrow('Failed to get a WebSocket ticket');
    expect(api.token).toBeNull();

    jest.advanceTimersByTime(1000);
    await flushPromises();
    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(queryOf(lastSocket()).has('ticket')).toBe(false);
    expect(queryOf(lastSocket()).has('token')).toBe(false);
  });

  it('does not open a socket when disconnect() runs while the ticket is in flight', async () => {
    const connecting = ws.connect(['events.public']);
    ws.disconnect();

    await expect(connecting).rejects.toThrow('superseded');
    expect(FakeWebSocket.instances).toHaveLength(0);
  });

  it('ignores a 4001 from a socket that disconnect() already dropped', async () => {
    ws.connect(['events.public']).catch(() => {});
    await flushPromises();
    const dropped = lastSocket();
    ws.disconnect();

    dropped.serverClose(4001, 'Invalid or expired ticket');
    await flushPromises();
    jest.advanceTimersByTime(60000);
    await flushPromises();
    expect(FakeWebSocket.instances).toHaveLength(1);
    expect(global.fetch).toHaveBeenCalledTimes(1);
  });

  it('still re-tickets on 4001 when connecting again after disconnect() (log out, log in)', async () => {
    ws.disconnect();
    const connecting = ws.connect(['events.public']);
    await flushPromises();
    lastSocket().accept();
    lastSocket().serverClose(4001, 'Invalid or expired ticket');
    await flushPromises();

    expect(FakeWebSocket.instances).toHaveLength(2);
    lastSocket().accept();
    lastSocket().confirm();
    await expect(connecting).resolves.toMatchObject({ type: 'connected' });
  });

  it('redacts the ticket from a WebSocket constructor error', async () => {
    global.WebSocket = class {
      constructor(url) {
        throw new SyntaxError(`Failed to construct 'WebSocket': The URL '${url}' is invalid.`);
      }
    };

    const error = await ws.connect(['events.public']).catch((e) => e);
    expect(error.message).toContain('ticket=[redacted]');
    expect(error.message).not.toContain('wst_ticket1');
  });

  it('never logs the ticket or the token', async () => {
    const connecting = ws.connect(['events.public']);
    await flushPromises();
    lastSocket().accept();
    lastSocket().serverClose(4001, 'Invalid or expired ticket');
    await flushPromises();
    lastSocket().onerror({ type: 'error', target: lastSocket() });
    lastSocket().serverClose(1006);
    await connecting.catch(() => {});
    jest.advanceTimersByTime(1000);
    await flushPromises();

    expect(issued.length).toBeGreaterThan(1);
    const text = loggedText();
    expect(text).not.toContain(TOKEN);
    issued.forEach((ticket) => expect(text).not.toContain(ticket));
  });

  // traffic.live (docs/STATISTICS.md#live-push): subscribed on the open
  // socket, kept across reconnects, and dispatched by its message type.
  it('subscribes on the open socket and again on every reconnect', async () => {
    const connecting = ws.connect(['events.public']);
    await flushPromises();
    lastSocket().accept();
    lastSocket().confirm();
    await connecting;

    ws.subscribe('traffic.live');
    expect(lastSocket().sent.map((m) => JSON.parse(m))).toEqual([
      { type: 'subscribe', channel: 'traffic.live' },
    ]);
    const pushes = [];
    ws.on('traffic.live', (message) => pushes.push(message.data));
    lastSocket().onmessage({
      data: JSON.stringify({ type: 'traffic.live', data: { requests: 5 } }),
    });
    expect(pushes).toEqual([{ requests: 5 }]);

    lastSocket().serverClose(1006);
    jest.advanceTimersByTime(1000);
    await flushPromises();
    expect(queryOf(lastSocket()).get('channels')).toBe('events.public,traffic.live');
  });

  it('forgets a channel on unsubscribe, or when the server drops it', async () => {
    ws.subscribe('traffic.live');  // no socket yet: only remembered
    const connecting = ws.connect(['events.public', 'traffic.live']);
    await flushPromises();
    lastSocket().accept();
    lastSocket().confirm();
    await connecting;

    ws.unsubscribe('traffic.live');
    expect(JSON.parse(lastSocket().sent[0])).toEqual({ type: 'unsubscribe', channel: 'traffic.live' });
    ws.subscribe('traffic.live');
    lastSocket().onmessage({
      data: JSON.stringify({ type: 'unsubscribed', channel: 'traffic.live', reason: 'permission' }),
    });
    lastSocket().serverClose(1006);
    jest.advanceTimersByTime(1000);
    await flushPromises();
    expect(queryOf(lastSocket()).get('channels')).toBe('events.public');
  });
});
