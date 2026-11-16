"""The standalone txwtf-client package (clients/python).

It must import with nothing but httpx (and optionally websockets), so other
apps can depend on it without pulling in the txwtf server.
"""

import logging
import subprocess
import sys
import textwrap
from datetime import datetime, timezone

import httpx
import pytest

import txwtf_client
from txwtf_client import (
    InfoSchema,
    SystemLogEntry,
    SystemLogResponse,
    TxwtfClient,
)

# Server-side packages the client must never import.
SERVER_PACKAGES = [
    "txwtf",
    "fastapi",
    "starlette",
    "sqlmodel",
    "sqlalchemy",
    "pydantic",
    "aiohttp",
    "faker",
    "redis",
    "uvicorn",
]


def test_imports_without_server_packages():
    code = textwrap.dedent(f"""
        import importlib.abc
        import sys

        blocked = set({SERVER_PACKAGES!r})

        class Block(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name.partition(".")[0] in blocked:
                    raise ImportError("blocked import: " + name)
                return None

        sys.meta_path.insert(0, Block())
        import txwtf_client

        client = txwtf_client.TxwtfClient("http://example.invalid")
        assert isinstance(client.client, txwtf_client.client.httpx.AsyncClient)
        print("ok")
        """)
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ok"


def test_txwtf_client_shims_are_the_same_objects():
    import txwtf.client
    import txwtf.client.txwtf_client as legacy

    assert txwtf.client.TxwtfClient is TxwtfClient
    assert legacy.TxwtfClient is TxwtfClient
    assert legacy.WebSocketClient is txwtf_client.WebSocketClient
    assert legacy.StreamAPI is txwtf_client.StreamAPI
    assert legacy.TwoFactorRequired is txwtf_client.TwoFactorRequired
    assert legacy.HAS_WEBSOCKETS is txwtf_client.HAS_WEBSOCKETS


def test_info_schema_from_dict():
    info = InfoSchema.from_dict(
        {
            "message": "txwtf v0.4.0",
            "code": 1,
            "data": None,
            "version": "0.4.0",
            "start_time": "2026-10-12T13:41:24.472642Z",
            "added_by_a_newer_server": True,
        }
    )
    assert info.version == "0.4.0"
    assert info.start_time == datetime(2026, 10, 12, 13, 41, 24, 472642, timezone.utc)
    assert info.message == "txwtf v0.4.0"


def test_system_log_response_from_dict():
    page = SystemLogResponse.from_dict(
        {
            "entries": [
                {
                    "id": 7,
                    "event_code": 3,
                    "user_id": 1,
                    "username": "root",
                    "event_time": "2026-10-12T13:41:24",
                    "event_desc": "login",
                }
            ],
            "total_count": 1,
            "limit": 50,
            "offset": 0,
        }
    )
    assert (page.total_count, page.limit, page.offset) == (1, 50, 0)
    assert page.entries == [
        SystemLogEntry(
            id=7,
            event_code=3,
            user_id=1,
            username="root",
            event_time=datetime(2026, 10, 12, 13, 41, 24),
            event_desc="login",
        )
    ]


def _mock_client(handler, **kwargs) -> TxwtfClient:
    client = TxwtfClient("http://test", **kwargs)
    client.client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://test"
    )
    return client


async def test_timeout_is_configurable():
    assert TxwtfClient("http://test").client.timeout == httpx.Timeout(5.0)
    assert TxwtfClient("http://test", timeout=30).client.timeout == httpx.Timeout(30)
    assert TxwtfClient("http://test", timeout=None).client.timeout == httpx.Timeout(
        None
    )


async def test_async_context_manager_closes_the_http_client():
    def handler(request):
        return httpx.Response(
            200, json={"version": "0.4.0", "start_time": "2026-10-12T00:00:00Z"}
        )

    async with _mock_client(handler) as client:
        assert await client.version() == "0.4.0"
    assert client.client.is_closed


async def test_http_errors_are_logged_and_raised(caplog, capsys):
    def handler(request):
        return httpx.Response(403, json={"detail": "nope"})

    client = _mock_client(handler)
    with caplog.at_level(logging.WARNING, logger="txwtf_client"):
        with pytest.raises(httpx.HTTPStatusError):
            await client.user.get_self()
    await client.close()

    assert '403 Forbidden: {"detail": "nope"}' in caplog.text
    assert capsys.readouterr().out == ""
