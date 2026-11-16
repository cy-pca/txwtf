"""Tests for `txwtf.core.square` — webhook signature verification and the
async HTTP client (mocked via `httpx.MockTransport`)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json

import httpx
import pytest

from txwtf.core.square import (
    SquareClient,
    SquareConfig,
    SquareError,
    verify_webhook_signature,
)

# ---------------------------------------------------------------------------
# Webhook signature verification
# ---------------------------------------------------------------------------


def _sign(body: bytes, key: str, url: str) -> str:
    payload = url.encode("utf-8") + body
    digest = hmac.new(key.encode("utf-8"), payload, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def test_verify_webhook_signature_accepts_valid():
    key = "supersecret"
    url = "https://example.com/webhooks/square"
    body = b'{"type":"payment.updated"}'
    sig = _sign(body, key, url)
    assert verify_webhook_signature(body, sig, key, url) is True


def test_verify_webhook_signature_rejects_tampered_body():
    key = "supersecret"
    url = "https://example.com/webhooks/square"
    body = b'{"type":"payment.updated"}'
    sig = _sign(body, key, url)
    assert verify_webhook_signature(b"tampered", sig, key, url) is False


def test_verify_webhook_signature_rejects_wrong_url():
    key = "supersecret"
    body = b"{}"
    sig = _sign(body, key, "https://a/")
    assert verify_webhook_signature(body, sig, key, "https://b/") is False


def test_verify_webhook_signature_rejects_missing_inputs():
    assert verify_webhook_signature(b"{}", "", "key", "https://x") is False
    assert verify_webhook_signature(b"{}", "sig", "", "https://x") is False
    assert verify_webhook_signature(b"{}", "sig", "key", "") is False


# ---------------------------------------------------------------------------
# SquareClient (mocked)
# ---------------------------------------------------------------------------


def _cfg() -> SquareConfig:
    return SquareConfig(
        application_id="app",
        access_token="tok",
        location_id="LOC",
        environment="sandbox",
    )


def _patch_client(client: SquareClient, transport: httpx.MockTransport) -> None:
    """Inject a MockTransport-backed httpx.AsyncClient into the SquareClient."""
    client._client = httpx.AsyncClient(
        base_url=client.config.base_url,
        headers={
            "Authorization": f"Bearer {client.config.access_token}",
            "Square-Version": "2024-04-17",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
        transport=transport,
    )


@pytest.mark.asyncio
async def test_create_payment_sends_expected_body_and_returns_data():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content.decode("utf-8"))
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(
            200,
            json={"payment": {"id": "pay-1", "status": "COMPLETED"}},
        )

    client = SquareClient(_cfg())
    _patch_client(client, httpx.MockTransport(handler))
    try:
        data = await client.create_payment(
            source_id="cnon:card-123",
            amount_cents=500,
            idempotency_key="idem-1",
            reference_id="order-7",
            note="Pack $5",
        )
    finally:
        await client._client.aclose()

    assert captured["method"] == "POST"
    assert captured["path"] == "/v2/payments"
    assert captured["auth"] == "Bearer tok"
    body = captured["body"]
    assert body["source_id"] == "cnon:card-123"
    assert body["idempotency_key"] == "idem-1"
    assert body["amount_money"] == {"amount": 500, "currency": "USD"}
    assert body["location_id"] == "LOC"
    assert body["reference_id"] == "order-7"
    assert body["note"] == "Pack $5"
    assert body["autocomplete"] is True
    assert data["payment"]["id"] == "pay-1"


@pytest.mark.asyncio
async def test_create_payment_raises_squareerror_on_4xx():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"errors": [{"code": "INVALID_CARD", "detail": "bad card"}]},
        )

    client = SquareClient(_cfg())
    _patch_client(client, httpx.MockTransport(handler))
    try:
        with pytest.raises(SquareError) as exc:
            await client.create_payment(
                source_id="src",
                amount_cents=100,
                idempotency_key="i",
            )
    finally:
        await client._client.aclose()

    assert exc.value.status == 400
    assert exc.value.code == "INVALID_CARD"
    assert "bad card" in exc.value.detail


@pytest.mark.asyncio
async def test_get_payment_round_trips():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v2/payments/pay-9"
        return httpx.Response(200, json={"payment": {"id": "pay-9"}})

    client = SquareClient(_cfg())
    _patch_client(client, httpx.MockTransport(handler))
    try:
        data = await client.get_payment("pay-9")
    finally:
        await client._client.aclose()
    assert data["payment"]["id"] == "pay-9"


@pytest.mark.asyncio
async def test_refund_payment_posts_refund_body():
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"refund": {"id": "ref-1"}})

    client = SquareClient(_cfg())
    _patch_client(client, httpx.MockTransport(handler))
    try:
        data = await client.refund_payment(
            payment_id="pay-1",
            amount_cents=250,
            currency="USD",
            idempotency_key="ref-idem-1",
            reason="customer_request",
        )
    finally:
        await client._client.aclose()

    body = captured["body"]
    assert body["payment_id"] == "pay-1"
    assert body["amount_money"] == {"amount": 250, "currency": "USD"}
    assert body["idempotency_key"] == "ref-idem-1"
    assert body["reason"] == "customer_request"
    assert data["refund"]["id"] == "ref-1"


def test_squareconfig_requires_token_and_location():
    with pytest.raises(ValueError):
        SquareClient(SquareConfig())
