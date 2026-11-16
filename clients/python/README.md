# txwtf-client

Async Python client for the [txwtf](https://github.com/atx-crypto-club/txwtf) API.
It needs only [httpx](https://www.python-httpx.org/); the `ws` extra adds
`websockets` for live event streams (`client.ws`).

```bash
pip install txwtf-client          # HTTP API
pip install 'txwtf-client[ws]'    # plus WebSocket events
```

```python
import asyncio
from txwtf_client import TxwtfClient


async def main():
    async with TxwtfClient("https://tx.wtf", timeout=10) as client:
        await client.login("alice", "password")
        me = await client.user.get_self()
        print(me["username"], await client.version())


asyncio.run(main())
```

Responses are the decoded JSON (dicts and lists). Errors are raised as
`httpx.HTTPStatusError` and the server's error body is logged on the
`txwtf_client.client` logger. `client.client` is the underlying
`httpx.AsyncClient`, so tests can swap in an `httpx.ASGITransport`.

The package lives in the txwtf repository under `clients/python/` and is
versioned with it. Inside txwtf, `txwtf.client` re-exports it for older
imports.
