"""Tests for on-chain wallet integration helpers."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

import pytest
from sqlmodel import select

from txwtf.core import gen_user, register_user
from txwtf.core.bank import Bank
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.errors import BankError
from txwtf.core.model import (
    BankAccount,
    DepositAddress,
    DepositStatus,
    ExternalDeposit,
    UserWalletSettings,
    WalletConfig,
    WalletEndpoint,
    WithdrawalStatus,
)
from txwtf.core.wallet import select_wallet_endpoint
from txwtf.core.wallet.deposit import (
    get_or_create_deposit_address,
    process_incoming_deposits,
)
from txwtf.core.wallet.withdrawal import create_withdrawal_request


class StubRPC:
    """Minimal async RPC stub for wallet tests."""

    def __init__(
        self,
        *,
        new_address: str = "bcrt1testaddress",
        transactions: Optional[List[Dict[str, Any]]] = None,
        tx_details: Optional[Dict[str, Dict[str, Any]]] = None,
        send_txid: str = "tx-send-1",
    ) -> None:
        self._new_address = new_address
        self._transactions = transactions or []
        self._tx_details = tx_details or {}
        self._send_txid = send_txid
        self.last_send: Optional[Dict[str, Any]] = None

    async def __aenter__(self) -> "StubRPC":
        return self

    async def __aexit__(
        self, exc_type, exc, tb
    ) -> None:  # pragma: no cover - nothing to clean up
        return None

    async def get_new_address(self, label: str) -> str:
        return self._new_address

    async def list_transactions(
        self,
        label: str = "*",
        count: int = 100,
        skip: int = 0,
        include_watchonly: bool = True,
    ) -> List[Dict[str, Any]]:
        return self._transactions

    async def get_transaction(
        self, txid: str, include_watchonly: bool = True
    ) -> Dict[str, Any]:
        return self._tx_details.get(txid, {"confirmations": 0})

    async def validate_address(self, address: str) -> Dict[str, Any]:
        return {"isvalid": True}

    async def send_to_address(
        self,
        address: str,
        amount: Decimal,
        comment: str = "",
        comment_to: str = "",
        subtract_fee: bool = False,
    ) -> str:
        self.last_send = {"address": address, "amount": amount}
        return self._send_txid


@asynccontextmanager
async def create_test_engine():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    try:
        yield engine
    finally:
        await engine.dispose()


def _wallet_defaults() -> Dict[str, Any]:
    return {
        "rpc_host": "localhost",
        "rpc_port": 18443,
        "rpc_user": "user",
        "rpc_password": "pass",
        "required_confirmations": 1,
        "min_deposit": Decimal("0.0001"),
        "min_withdrawal": Decimal("0.0001"),
        "max_withdrawal": Decimal("0"),
        "default_fee_rate": Decimal("0.0001"),
        "min_fee_rate": Decimal("0.00001"),
        "max_fee_rate": Decimal("0.01"),
        "system_auto_approve_threshold": Decimal("1"),
        "verification_required_for_withdrawals": False,
        "enabled": True,
    }


async def ensure_wallet_config(engine, currency_symbol: str = "BTC") -> WalletConfig:
    async with get_session(engine) as session:
        stmt = select(WalletConfig).where(
            WalletConfig.currency_symbol == currency_symbol
        )
        result = await session.exec(stmt)
        existing = result.first()
        if existing:
            return existing
        config = WalletConfig(currency_symbol=currency_symbol, **_wallet_defaults())
        session.add(config)
        await session.commit()
        await session.refresh(config)
        return config


async def register_test_user(engine) -> Tuple[int, int]:
    fake = gen_user()
    async with get_session(engine) as session:
        user = await register_user(
            session,
            fake.username,
            fake.password,
            fake.password,
            fake.name,
            fake.email,
            add_user_to_default_group=False,
        )
        account = BankAccount(user_id=user.id, name=f"user{user.id}", enabled=True)
        session.add(account)
        await session.commit()
        await session.refresh(account)
        return user.id, account.id


async def ensure_currency(engine, symbol: str) -> None:
    async with get_session(engine) as session:
        bank = Bank(session)
        try:
            await bank.create_currency(
                symbol, description=symbol, max_issuance=Decimal("1000000")
            )
        except BankError:
            await bank.set_currency_max_issuance(symbol, Decimal("1000000"))


async def fund_account(engine, account_id: int, symbol: str, amount: Decimal) -> None:
    async with get_session(engine) as session:
        bank = Bank(session)
        bank_account_id = await bank.get_bank_account_id()
        await bank.allow_negative(bank_account_id, symbol, True, Decimal("1000000"))
        await bank.transfer(bank_account_id, account_id, amount, symbol)


@pytest.mark.asyncio
async def test_get_or_create_deposit_address_provisions(monkeypatch):
    async with create_test_engine() as engine:
        user_id, _ = await register_test_user(engine)
        await ensure_wallet_config(engine)

        rpc = StubRPC(new_address="bcrt1qexampleaddress")
        monkeypatch.setattr(
            "txwtf.core.wallet.deposit.get_rpc_client",
            lambda config, endpoint=None: rpc,
        )

        async with get_session(engine) as session:
            first = await get_or_create_deposit_address(session, user_id, "BTC")
            second = await get_or_create_deposit_address(session, user_id, "BTC")

        assert first.id == second.id
        assert first.address == "bcrt1qexampleaddress"


@pytest.mark.asyncio
async def test_process_incoming_deposits_credits_balance(monkeypatch):
    async with create_test_engine() as engine:
        user_id, _ = await register_test_user(engine)
        await ensure_wallet_config(engine)
        await ensure_currency(engine, "BTC")

        async with get_session(engine) as session:
            deposit_address = DepositAddress(
                user_id=user_id,
                currency_symbol="BTC",
                address="bcrt1qincoming",
                active=True,
            )
            session.add(deposit_address)
            await session.commit()
            await session.refresh(deposit_address)

        tx_hash = "tx123"
        transactions = [
            {
                "category": "receive",
                "address": "bcrt1qincoming",
                "amount": Decimal("0.5"),
                "confirmations": 0,
                "txid": tx_hash,
                "vout": 0,
            }
        ]
        tx_details = {
            tx_hash: {
                "confirmations": 2,
                "blockhash": "block-hash",
                "blockheight": 150,
            }
        }
        rpc = StubRPC(transactions=transactions, tx_details=tx_details)
        monkeypatch.setattr(
            "txwtf.core.wallet.deposit.get_rpc_client",
            lambda config, endpoint=None: rpc,
        )

        async with get_session(engine) as session:
            await process_incoming_deposits(session, "BTC")
            stmt = select(ExternalDeposit)
            deposit = (await session.exec(stmt)).first()
            assert deposit is not None
            assert deposit.status == DepositStatus.CREDITED

            bank = Bank(session)
            balance = await bank.balance(deposit.credited_account_id, "BTC")
            assert balance == Decimal("0.5")


@pytest.mark.asyncio
async def test_create_withdrawal_auto_approves(monkeypatch):
    async with create_test_engine() as engine:
        user_id, account_id = await register_test_user(engine)
        await ensure_wallet_config(engine)
        await ensure_currency(engine, "BTC")
        await fund_account(engine, account_id, "BTC", Decimal("1.5"))

        async with get_session(engine) as session:
            settings = UserWalletSettings(
                user_id=user_id,
                currency_symbol="BTC",
                auto_approve_threshold=Decimal("1"),
                require_2fa_for_withdrawals=False,
            )
            session.add(settings)
            await session.commit()

        rpc = StubRPC(send_txid="broadcast123")
        monkeypatch.setattr(
            "txwtf.core.wallet.withdrawal.get_rpc_client",
            lambda config, endpoint=None: rpc,
        )

        async with get_session(engine) as session:
            withdrawal = await create_withdrawal_request(
                session,
                user_id,
                account_id,
                "BTC",
                "bc1qdestination",
                Decimal("0.5"),
                user_fee_rate=Decimal("0.0002"),
            )
            await session.refresh(withdrawal)

            assert withdrawal.status == WithdrawalStatus.BROADCAST
            assert withdrawal.tx_hash == "broadcast123"
            assert withdrawal.auto_approved is True
            bank = Bank(session)
            balance = await bank.balance(account_id, "BTC")
            assert balance == Decimal("1.5") - withdrawal.total_deducted


@pytest.mark.asyncio
async def test_select_wallet_endpoint_prefers_priority_and_weight():
    async with create_test_engine() as engine:
        await ensure_wallet_config(engine)
        async with get_session(engine) as session:
            stmt = select(WalletConfig).where(WalletConfig.currency_symbol == "BTC")
            config = (await session.exec(stmt)).first()
            assert config is not None
            primary = WalletEndpoint(
                wallet_config_id=config.id,
                label="primary",
                rpc_host="node-primary",
                rpc_port=18443,
                rpc_user="user",
                rpc_password="pass",
                priority=0,
                weight=1,
            )
            backup = WalletEndpoint(
                wallet_config_id=config.id,
                label="backup",
                rpc_host="node-backup",
                rpc_port=18444,
                rpc_user="user",
                rpc_password="pass",
                priority=1,
                weight=5,
            )
            session.add(primary)
            session.add(backup)
            await session.commit()
            selection = await select_wallet_endpoint(session, config)
            assert selection.rpc_host == "node-primary"


@pytest.mark.asyncio
async def test_select_wallet_endpoint_skips_disabled_and_cooldown():
    async with create_test_engine() as engine:
        await ensure_wallet_config(engine)
        async with get_session(engine) as session:
            stmt = select(WalletConfig).where(WalletConfig.currency_symbol == "BTC")
            config = (await session.exec(stmt)).first()
            assert config is not None
            disabled_endpoint = WalletEndpoint(
                wallet_config_id=config.id,
                label="maintenance",
                rpc_host="node-disabled",
                rpc_port=18443,
                rpc_user="user",
                rpc_password="pass",
                priority=0,
                weight=10,
                disabled=True,
            )
            cooling_endpoint = WalletEndpoint(
                wallet_config_id=config.id,
                label="cooldown",
                rpc_host="node-cooldown",
                rpc_port=18444,
                rpc_user="user",
                rpc_password="pass",
                priority=0,
                weight=5,
                cooldown_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            )
            healthy_endpoint = WalletEndpoint(
                wallet_config_id=config.id,
                label="ready",
                rpc_host="node-ready",
                rpc_port=18445,
                rpc_user="user",
                rpc_password="pass",
                priority=0,
                weight=1,
            )
            session.add(disabled_endpoint)
            session.add(cooling_endpoint)
            session.add(healthy_endpoint)
            await session.commit()
            selection = await select_wallet_endpoint(session, config)
            assert selection.rpc_host == "node-ready"
