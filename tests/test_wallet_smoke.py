"""Wallet integration smoke tests.

These tests exercise the end-to-end wallet flow (deposit scan + withdrawal)
using a deterministic regtest-style RPC stub, and verify the reserve-ratio math
against synthetic liabilities issued by the internal bank ledger.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Dict, List

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core.bank import Bank
from txwtf.core.db import get_session
from txwtf.core.wallet.deposit import process_incoming_deposits
from tests.utils import reset_test_database

from tests.test_wallet_api_endpoints import (
    _auth_headers,
    _register_and_login,
    ensure_currency,
    ensure_user_account,
    ensure_wallet_config,
    fund_account,
    make_user_admin,
    upsert_user_wallet_settings,
)


class RegtestRPCStub:
    """Minimal Bitcoin Core RPC stub with helpers for smoke tests."""

    def __init__(self) -> None:
        self._transactions: List[Dict[str, object]] = []
        self._tx_details: Dict[str, Dict[str, object]] = {}
        self._address_counter = 0
        self.wallet_balance = Decimal("0")
        self.sent: List[Dict[str, Decimal]] = []
        self.validated: List[str] = []

    async def __aenter__(self) -> "RegtestRPCStub":  # pragma: no cover - trivial
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:  # pragma: no cover - trivial
        return None

    def queue_receive(
        self, address: str, amount: Decimal, confirmations: int = 3
    ) -> str:
        """Queue an inbound regtest transaction for scan processing."""

        txid = f"regtest-tx-{len(self._transactions) + 1}"
        tx = {
            "category": "receive",
            "address": address,
            "amount": amount,
            "confirmations": confirmations,
            "txid": txid,
            "vout": 0,
            "blockhash": f"block-{len(self._transactions) + 1}",
            "blockheight": 200 + len(self._transactions),
        }
        self._transactions.append(tx)
        self._tx_details[txid] = {
            "confirmations": confirmations,
            "blockhash": tx["blockhash"],
            "blockheight": tx["blockheight"],
        }
        self.wallet_balance += amount
        return txid

    async def list_transactions(self, *_args, **_kwargs) -> List[Dict[str, object]]:
        return list(self._transactions)

    async def get_transaction(
        self, txid: str, include_watchonly: bool = True
    ) -> Dict[str, object]:
        return self._tx_details.get(txid, {"confirmations": 0})

    async def get_new_address(self, label: str) -> str:
        self._address_counter += 1
        return f"bcrt1q{label.replace('user_', '')}{self._address_counter:02d}testaddress000000000000"

    async def validate_address(self, address: str) -> Dict[str, bool]:
        self.validated.append(address)
        return {"isvalid": True}

    async def send_to_address(
        self,
        address: str,
        amount: Decimal,
        comment: str = "",
        comment_to: str = "",
        subtract_fee: bool = False,
    ) -> str:
        self.sent.append({"address": address, "amount": amount})
        self.wallet_balance -= amount
        return f"regtest-broadcast-{len(self.sent)}"

    async def estimate_smart_fee(self, conf_target: int = 6) -> Dict[str, str]:
        return {"feerate": "0.0002"}

    async def get_wallet_info(self) -> Dict[str, object]:
        return {
            "balance": str(self.wallet_balance),
            "txcount": len(self._transactions),
            "warnings": None,
        }

    def set_wallet_balance(self, amount: Decimal) -> None:
        self.wallet_balance = amount


@pytest_asyncio.fixture(autouse=True)
async def _reset_wallet_smoke_db() -> None:
    await reset_test_database()


@pytest.mark.asyncio
async def test_wallet_end_to_end_smoke_flow(monkeypatch):
    """Deposit detection + withdrawal broadcast using the regtest stub."""

    stub = RegtestRPCStub()
    monkeypatch.setattr(
        "txwtf.core.wallet.deposit.get_rpc_client", lambda config, endpoint=None: stub
    )
    monkeypatch.setattr(
        "txwtf.core.wallet.withdrawal.get_rpc_client",
        lambda config, endpoint=None: stub,
    )
    monkeypatch.setattr(
        "txwtf.core.wallet.fees.get_rpc_client", lambda config, endpoint=None: stub
    )

    app = create_app()
    async with LifespanManager(app, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            creds = await _register_and_login(client)
            engine = app._engine
            await ensure_currency(engine, "BTC")
            await ensure_wallet_config(
                engine,
                "BTC",
                enabled=True,
                hot_wallet_loaded=True,
                required_confirmations=1,
            )

            headers = _auth_headers(creds["token"])
            deposit_resp = await client.get(
                "/wallet/deposit/address/BTC", headers=headers
            )
            assert deposit_resp.status_code == 200
            deposit_address = deposit_resp.json()["address"]

            stub.queue_receive(deposit_address, Decimal("0.75"), confirmations=2)
            account_id = await ensure_user_account(engine, creds["user_id"])
            async with get_session(engine) as session:
                await process_incoming_deposits(session, "BTC")
                bank = Bank(session)
                balance = await bank.balance(account_id, "BTC")
            assert balance == Decimal("0.75")
            await upsert_user_wallet_settings(
                engine, creds["user_id"], "BTC", Decimal("1")
            )

            withdrawal_payload = {
                "account_id": account_id,
                "currency_symbol": "BTC",
                "to_address": "bc1qregtestdestination000000000000000000000000",
                "amount": "0.25",
                "user_fee_rate": "0.0002",
            }
            withdrawal_resp = await client.post(
                "/wallet/withdrawal",
                json=withdrawal_payload,
                headers=headers,
            )
            assert withdrawal_resp.status_code == 200, withdrawal_resp.text

    assert stub.validated == [withdrawal_payload["to_address"]]
    assert stub.sent == [
        {"address": withdrawal_payload["to_address"], "amount": Decimal("0.25")}
    ]


@pytest.mark.asyncio
async def test_wallet_reserve_ratio_matches_synthetic_liabilities(monkeypatch):
    """Reserve endpoint should reflect synthetic issuances in the bank ledger."""

    stub = RegtestRPCStub()
    monkeypatch.setattr(
        "txwtf.core.wallet.admin.get_rpc_client", lambda config, endpoint=None: stub
    )

    app = create_app()
    async with LifespanManager(app, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            creds = await _register_and_login(client)
            engine = app._engine
            await ensure_currency(engine, "BTC")
            await ensure_wallet_config(
                engine, "BTC", enabled=True, hot_wallet_loaded=True
            )
            await make_user_admin(engine, creds["user_id"])
            account_id = await ensure_user_account(engine, creds["user_id"])
            await fund_account(engine, account_id, "BTC", Decimal("150"))
            stub.set_wallet_balance(Decimal("120"))

            headers = _auth_headers(creds["token"])
            reserve_resp = await client.get(
                "/wallet/admin/reserve/BTC", headers=headers
            )
            assert reserve_resp.status_code == 200
            payload = reserve_resp.json()

    assert Decimal(str(payload["liabilities"])) == Decimal("150")
    assert Decimal(str(payload["hot_wallet_balance"])) == Decimal("120")
    assert Decimal(str(payload["reserve_ratio"])) == Decimal("0.8000")
    assert Decimal(str(payload["reserve_percent"])) == Decimal("80.00")
