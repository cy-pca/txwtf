"""
Square Payments API async client.

Wraps the subset of the Square ``v2`` REST API needed to charge a
nonce-style payment source for a SCRIP_PACK SKU and handle webhooks.

Reference:
    https://developer.squareup.com/reference/square/payments-api
    https://developer.squareup.com/docs/webhooks/step3validate

Configuration is read from globalsettings under the ``square`` parent::

    square/application_id
    square/access_token
    square/location_id
    square/webhook_signature_key
    square/environment   ("sandbox" | "production"; default "sandbox")
    square/enabled       ("true" | "false"; default "true")

When ``square/enabled`` is ``"false"``, :pyattr:`SquareConfig.configured`
returns ``False`` and all charge / refund call sites short-circuit with a
503-class error. Use this to gracefully disable payments without
rotating credentials.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger(__name__)


SQUARE_API_VERSION = "2024-04-17"

SQUARE_PROD_BASE = "https://connect.squareup.com"
SQUARE_SANDBOX_BASE = "https://connect.squareupsandbox.com"


class SquareError(Exception):
    def __init__(self, status: int, code: str, detail: str, body: Any = None):
        super().__init__(f"Square error {status} ({code}): {detail}")
        self.status = status
        self.code = code
        self.detail = detail
        self.body = body


@dataclass
class SquareConfig:
    application_id: str = ""
    access_token: str = ""
    location_id: str = ""
    webhook_signature_key: str = ""
    environment: str = "sandbox"
    enabled: bool = True
    timeout: float = 30.0

    @property
    def base_url(self) -> str:
        return (
            SQUARE_PROD_BASE
            if self.environment == "production"
            else SQUARE_SANDBOX_BASE
        )

    @property
    def credentials_present(self) -> bool:
        """True if the access token and location id are set.

        Distinct from :pyattr:`configured`, which is also gated by the
        ``square/enabled`` master kill-switch.
        """
        return bool(self.access_token and self.location_id)

    @property
    def configured(self) -> bool:
        """True only if credentials are present *and* the kill-switch
        is on."""
        return self.enabled and self.credentials_present


async def get_square_config_from_settings(session) -> SquareConfig:
    from txwtf.core import get_setting_record

    async def _g(*args, default):
        # Read system-scoped settings without per-user ownership checks.
        rec = await get_setting_record(
            session, *args, default=default, create=True, check_ownership=False
        )
        return rec.val if rec is not None else None

    return SquareConfig(
        application_id=await _g("square", "application_id", default="") or "",
        access_token=await _g("square", "access_token", default="") or "",
        location_id=await _g("square", "location_id", default="") or "",
        webhook_signature_key=await _g("square", "webhook_signature_key", default="")
        or "",
        environment=await _g("square", "environment", default="sandbox") or "sandbox",
        enabled=_parse_bool(
            await _g("square", "enabled", default="true"), default=True
        ),
    )


def _parse_bool(val: Any, *, default: bool = True) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    return default


async def save_square_config_to_settings(session, config: SquareConfig) -> None:
    from txwtf.core import set_setting

    await set_setting(session, "square", "application_id", config.application_id)
    if config.access_token:
        await set_setting(session, "square", "access_token", config.access_token)
    await set_setting(session, "square", "location_id", config.location_id)
    if config.webhook_signature_key:
        await set_setting(
            session, "square", "webhook_signature_key", config.webhook_signature_key
        )
    await set_setting(session, "square", "environment", config.environment)
    await set_setting(
        session, "square", "enabled", "true" if config.enabled else "false"
    )


def verify_webhook_signature(
    body_bytes: bytes,
    signature_header: str,
    signing_key: str,
    notification_url: str,
) -> bool:
    """Validate Square's ``x-square-hmacsha256-signature`` header.

    Square signs the concatenation of the absolute notification URL and
    the raw body using the configured key; the HMAC-SHA256 digest is
    base64-encoded.
    """
    if not signature_header or not signing_key or not notification_url:
        return False
    payload = notification_url.encode("utf-8") + body_bytes
    digest = hmac.new(signing_key.encode("utf-8"), payload, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("ascii")
    return hmac.compare_digest(expected, signature_header)


class SquareClient:
    """Async HTTP client for the Square Payments API."""

    def __init__(self, config: SquareConfig):
        if not config.configured:
            raise ValueError("SquareConfig requires access_token and location_id")
        self.config = config
        self._client: Optional[httpx.AsyncClient] = None

    async def __aenter__(self) -> "SquareClient":
        self._client = self._make_client()
        return self

    async def __aexit__(self, *exc) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def _make_client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.config.base_url,
            headers={
                "Authorization": f"Bearer {self.config.access_token}",
                "Square-Version": SQUARE_API_VERSION,
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            timeout=self.config.timeout,
        )

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        own = self._client is None
        client = self._client or self._make_client()
        try:
            resp = await client.request(method, path, json=json_body)
        finally:
            if own:
                await client.aclose()

        try:
            data = resp.json() if resp.content else {}
        except Exception:
            data = {"_raw": resp.text}

        if resp.status_code >= 400 or "errors" in data:
            errs = data.get("errors") or []
            first = errs[0] if errs else {}
            raise SquareError(
                status=resp.status_code,
                code=str(first.get("code", "unknown")),
                detail=str(first.get("detail", resp.text)),
                body=data,
            )
        return data

    async def list_locations(self) -> Dict[str, Any]:
        return await self._request("GET", "/v2/locations")

    async def create_payment(
        self,
        *,
        source_id: str,
        amount_cents: int,
        currency: str = "USD",
        idempotency_key: str,
        reference_id: Optional[str] = None,
        note: Optional[str] = None,
        autocomplete: bool = True,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "source_id": source_id,
            "idempotency_key": idempotency_key,
            "amount_money": {"amount": int(amount_cents), "currency": currency},
            "location_id": self.config.location_id,
            "autocomplete": autocomplete,
        }
        if reference_id:
            body["reference_id"] = reference_id
        if note:
            body["note"] = note
        return await self._request("POST", "/v2/payments", json_body=body)

    async def get_payment(self, payment_id: str) -> Dict[str, Any]:
        return await self._request("GET", f"/v2/payments/{payment_id}")

    async def refund_payment(
        self,
        *,
        payment_id: str,
        amount_cents: int,
        currency: str,
        idempotency_key: str,
        reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "idempotency_key": idempotency_key,
            "payment_id": payment_id,
            "amount_money": {"amount": int(amount_cents), "currency": currency},
        }
        if reason:
            body["reason"] = reason
        return await self._request("POST", "/v2/refunds", json_body=body)
