"""
Tests for txwtf.core.mailinabox.MailInABoxClient.

Mocked unit tests cover request shape, error mapping, and helper methods.
A live integration test runs against a real MiaB instance only when the
``MIAB_INTEGRATION_URL`` env var is set; otherwise it is skipped.
"""

from __future__ import annotations

import json
import os

import httpx
import pytest

from txwtf.core.mailinabox import (
    MailInABoxClient,
    MailInABoxConfig,
    MiaBError,
    get_miab_config_from_settings,
    save_miab_config_to_settings,
)
from txwtf.core.db import get_engine, get_session, init_db


def _config(**kw) -> MailInABoxConfig:
    base = dict(
        api_url="https://miab.example.test",
        admin_email="admin@example.test",
        admin_password="hunter2",
    )
    base.update(kw)
    return MailInABoxConfig(**base)


def _mock_transport(handler):
    return httpx.MockTransport(handler)


def _mocked_client(handler) -> MailInABoxClient:
    """Construct a MailInABoxClient with a mocked httpx transport."""
    cfg = _config()
    client = MailInABoxClient(cfg)
    client._client = httpx.AsyncClient(
        base_url=cfg.api_url,
        auth=(cfg.admin_email, cfg.admin_password),
        transport=_mock_transport(handler),
    )
    return client


@pytest.mark.asyncio
async def test_get_users_parses_json_grouped_by_domain():
    payload = [
        {
            "domain": "tx.wtf",
            "users": [{"email": "alice@tx.wtf"}, {"email": "bob@tx.wtf"}],
        },
        {"domain": "atxcf.club", "users": [{"email": "carol@atxcf.club"}]},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/admin/mail/users"
        assert request.url.params.get("format") == "json"
        # Basic auth header present
        assert request.headers["authorization"].startswith("Basic ")
        return httpx.Response(200, json=payload)

    client = _mocked_client(handler)
    try:
        result = await client.get_users()
        assert result == payload
        flat = await client.list_user_addresses()
    finally:
        await client._client.aclose()
        client._client = None
    assert "alice@tx.wtf" in flat
    assert "carol@atxcf.club" in flat


@pytest.mark.asyncio
async def test_get_user_lookup_case_insensitive():
    payload = [
        {"domain": "tx.wtf", "users": [{"email": "Alice@tx.wtf"}]},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    client = _mocked_client(handler)
    try:
        u = await client.get_user("alice@TX.WTF")
        assert u is not None and u["email"] == "Alice@tx.wtf"
        u2 = await client.get_user("nope@tx.wtf")
        assert u2 is None
    finally:
        await client._client.aclose()


@pytest.mark.asyncio
async def test_create_user_sends_form_and_optional_quota():
    seen = {"calls": []}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["calls"].append(
            (request.method, request.url.path, request.read().decode())
        )
        if request.url.path == "/admin/mail/users/add":
            return httpx.Response(200, text="mail user added")
        if request.url.path == "/admin/mail/users/quota":
            return httpx.Response(200, text="quota updated")
        return httpx.Response(404, text="nope")

    client = _mocked_client(handler)
    try:
        out = await client.create_user(
            "new@tx.wtf", "p4ssw0rd", privileges=["admin"], quota_mb=2048
        )
        assert out == "mail user added"
    finally:
        await client._client.aclose()

    paths = [c[1] for c in seen["calls"]]
    assert "/admin/mail/users/add" in paths
    assert "/admin/mail/users/quota" in paths
    add_body = next(c[2] for c in seen["calls"] if c[1] == "/admin/mail/users/add")
    assert "email=new%40tx.wtf" in add_body
    assert "password=p4ssw0rd" in add_body
    assert "privileges=admin" in add_body
    quota_body = next(c[2] for c in seen["calls"] if c[1] == "/admin/mail/users/quota")
    assert "quota=2048M" in quota_body


@pytest.mark.asyncio
async def test_set_quota_zero_means_unlimited():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.read().decode()
        return httpx.Response(200, text="ok")

    client = _mocked_client(handler)
    try:
        await client.set_quota("a@b.c", 0)
    finally:
        await client._client.aclose()
    assert "quota=0" in seen["body"]
    assert "quota=0M" not in seen["body"]


@pytest.mark.asyncio
async def test_get_domains_splits_text_response():
    text = "tx.wtf\natxcf.club\n0rb.net\n\n"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/admin/mail/domains"
        return httpx.Response(200, text=text)

    client = _mocked_client(handler)
    try:
        domains = await client.get_domains()
    finally:
        await client._client.aclose()
    assert domains == ["tx.wtf", "atxcf.club", "0rb.net"]


@pytest.mark.asyncio
async def test_add_alias_serializes_forwards_to_csv():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = request.read().decode()
        return httpx.Response(200, text="alias added")

    client = _mocked_client(handler)
    try:
        out = await client.add_alias(
            "support@tx.wtf",
            ["alice@tx.wtf", "bob@tx.wtf"],
        )
    finally:
        await client._client.aclose()
    assert out == "alias added"
    assert "address=support%40tx.wtf" in seen["body"]
    assert "forwards_to=alice%40tx.wtf%2Cbob%40tx.wtf" in seen["body"]


@pytest.mark.asyncio
async def test_error_response_raises_miab_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="not authorized")

    client = _mocked_client(handler)
    try:
        with pytest.raises(MiaBError) as exc_info:
            await client.get_users()
    finally:
        await client._client.aclose()
    assert exc_info.value.status == 403
    assert "not authorized" in exc_info.value.body


@pytest.mark.asyncio
async def test_health_check_success():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/admin/system/version"
        return httpx.Response(200, text="v68\n")

    client = _mocked_client(handler)
    try:
        result = await client.health_check()
    finally:
        await client._client.aclose()
    assert result["success"] is True
    assert result["version"] == "v68"


@pytest.mark.asyncio
async def test_health_check_failure_returns_error_dict():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    client = _mocked_client(handler)
    try:
        result = await client.health_check()
    finally:
        await client._client.aclose()
    assert result["success"] is False
    assert result["status"] == 500


def test_config_configured_property():
    assert _config().configured is True
    assert MailInABoxConfig().configured is False
    assert MailInABoxConfig(api_url="x", admin_email="y").configured is False


def test_config_requires_creds_in_constructor():
    with pytest.raises(ValueError):
        MailInABoxClient(MailInABoxConfig())


@pytest.mark.asyncio
async def test_save_and_load_config_round_trip():
    eng = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    async with get_session(eng) as session:
        cfg = MailInABoxConfig(
            api_url="https://miab.example.test",
            admin_email="admin@example.test",
            admin_password="s3cret",
            default_domain="tx.wtf",
            default_quota_mb=2048,
            managed_domains=["tx.wtf", "atxcf.club"],
            verify_ssl=False,
            enabled=True,
        )
        await save_miab_config_to_settings(session, cfg)

    async with get_session(eng) as session:
        loaded = await get_miab_config_from_settings(session)
    assert loaded.api_url == "https://miab.example.test"
    assert loaded.admin_email == "admin@example.test"
    assert loaded.admin_password == "s3cret"
    assert loaded.default_domain == "tx.wtf"
    assert loaded.default_quota_mb == 2048
    assert loaded.managed_domains == ["tx.wtf", "atxcf.club"]
    assert loaded.verify_ssl is False
    assert loaded.enabled is True
    assert loaded.configured is True


# ---------------------------------------------------------------------------
# Live integration test -- skipped unless MIAB_INTEGRATION_URL is provided.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.skipif(
    not os.environ.get("MIAB_INTEGRATION_URL"),
    reason="MIAB_INTEGRATION_URL not set; live MiaB integration skipped",
)
async def test_integration_get_domains_and_users():
    cfg = MailInABoxConfig(
        api_url=os.environ["MIAB_INTEGRATION_URL"],
        admin_email=os.environ["MIAB_INTEGRATION_EMAIL"],
        admin_password=os.environ["MIAB_INTEGRATION_PASSWORD"],
        verify_ssl=os.environ.get("MIAB_INTEGRATION_VERIFY_SSL", "1") == "1",
    )
    async with MailInABoxClient(cfg) as client:
        domains = await client.get_domains()
        assert isinstance(domains, list)
        assert len(domains) > 0
        addresses = await client.list_user_addresses()
        assert isinstance(addresses, list)
        h = await client.health_check()
        assert h["success"] is True
