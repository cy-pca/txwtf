"""Integration tests for wallet-specific API routes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import select, func

from txwtf.api import create_app
from txwtf.core import add_user_to_group, gen_user, get_or_create_admin_group
from txwtf.core.bank import Bank
from txwtf.core.db import get_session
from txwtf.core.errors import BankError, GroupError
from txwtf.core.model import (
    BankAccount,
    DepositAddress,
    DepositStatus,
    ExternalDeposit,
    UserWalletSettings,
    WalletConfig,
    WithdrawalStatus,
)

from tests.utils import reset_test_database


@pytest_asyncio.fixture(autouse=True)
async def _reset_wallet_db() -> None:
    await reset_test_database()


@pytest.fixture(autouse=True)
def _isolate_wallet_background_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _skip_withdrawals(
        self, currency_symbol
    ) -> None:  # pragma: no cover - testing aid
        return None

    monkeypatch.setattr(
        "txwtf.core.jobs.WalletJobManager._run_process_withdrawals",
        _skip_withdrawals,
    )
    monkeypatch.setattr(
        "txwtf.core.wallet.deposit.get_rpc_client",
        lambda config: RPCStub({}),
    )
    monkeypatch.setattr(
        "txwtf.core.wallet.withdrawal.get_rpc_client",
        lambda config: RPCStub({}),
    )
    monkeypatch.setattr(
        "txwtf.core.wallet.fees.get_rpc_client",
        lambda config: RPCStub({}),
    )


class RPCStub:
    """Async context manager that mimics the wallet RPC client."""

    def __init__(self, events: Dict[str, List]):
        self._events = events
        self._feerate = "0.0002"

    async def __aenter__(self) -> "RPCStub":  # pragma: no cover - trivial
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:  # pragma: no cover - trivial
        return None

    async def get_new_address(self, label: str) -> str:
        return "bcrt1qstubtestaddress000000000000000000000000000"

    async def list_transactions(self, *_, **__) -> List[Dict]:
        return []

    async def get_transaction(self, txid: str, include_watchonly: bool = True) -> Dict:
        return {"txid": txid, "confirmations": 0}

    async def validate_address(self, address: str) -> Dict[str, bool]:
        self._events.setdefault("validated", []).append(address)
        return {"isvalid": True}

    async def get_wallet_info(self) -> Dict[str, str]:
        return self._events.get(
            "wallet_info",
            {"balance": "0", "txcount": 0, "warnings": None},
        )

    async def load_wallet(self, wallet_name: str) -> Dict[str, str]:
        self._events.setdefault("loaded_wallets", []).append(wallet_name)
        return {"name": wallet_name}

    async def unload_wallet(
        self, wallet_name: str | None = None
    ) -> Dict[str, str | None]:
        self._events.setdefault("unloaded_wallets", []).append(wallet_name)
        return {"name": wallet_name}

    async def backup_wallet(self, destination: str) -> None:
        self._events.setdefault("backups", []).append(destination)

    async def dump_wallet(self, filename: str) -> Dict[str, str]:
        self._events.setdefault("dumps", []).append(filename)
        return {"filename": filename}

    async def import_wallet(self, filename: str) -> None:
        self._events.setdefault("imports", []).append(filename)

    async def send_to_address(
        self,
        address: str,
        amount: Decimal,
        comment: str = "",
        comment_to: str = "",
        subtract_fee: bool = False,
    ) -> str:
        self._events.setdefault("sent", []).append(
            {"address": address, "amount": amount}
        )
        return "stub-broadcast"

    async def estimate_smart_fee(self, conf_target: int) -> Dict[str, str]:
        return {"feerate": self._feerate}


async def _register_and_login(client: AsyncClient) -> Dict[str, str]:
    fake = gen_user()
    register_resp = await client.post(
        "/user/register",
        json={
            "username": fake.username,
            "password": fake.password,
            "verify_password": fake.password,
            "name": fake.name,
            "email": fake.email,
        },
    )
    assert register_resp.status_code == 200, register_resp.text
    user_id = register_resp.json()["id"]

    login_resp = await client.post(
        "/user/login",
        json={"username": fake.username, "password": fake.password},
    )
    assert login_resp.status_code == 200, login_resp.text
    token = login_resp.json()["token"]
    return {
        "user_id": user_id,
        "token": token,
        "username": fake.username,
        "password": fake.password,
    }


def _auth_headers(token: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def ensure_currency(engine, symbol: str) -> None:
    async with get_session(engine) as session:
        bank = Bank(session)
        try:
            await bank.create_currency(
                symbol, description=symbol, max_issuance=Decimal("1000000")
            )
        except BankError:
            pass


async def make_user_admin(engine, user_id: int) -> None:
    async with get_session(engine) as session:
        admin_group = await get_or_create_admin_group(session)
        try:
            await add_user_to_group(session, admin_group.id, user_id, do_commit=True)
        except GroupError:
            pass


async def ensure_wallet_config(
    engine, currency_symbol: str = "BTC", **overrides
) -> WalletConfig:
    defaults = {
        "rpc_host": "127.0.0.1",
        "rpc_port": 18443,
        "rpc_user": "user",
        "rpc_password": "pass",
        "required_confirmations": 1,
        "min_withdrawal": Decimal("0.0001"),
        "max_withdrawal": Decimal("0"),
        "default_fee_rate": Decimal("0.0001"),
        "min_fee_rate": Decimal("0.00001"),
        "max_fee_rate": Decimal("0.01"),
        "system_auto_approve_threshold": Decimal("10"),
        "enabled": True,
    }
    defaults.update(overrides)

    async with get_session(engine) as session:
        stmt = select(WalletConfig).where(
            WalletConfig.currency_symbol == currency_symbol
        )
        result = await session.exec(stmt)
        config = result.first()
        if config:
            for key, value in defaults.items():
                setattr(config, key, value)
        else:
            config = WalletConfig(currency_symbol=currency_symbol, **defaults)
        session.add(config)
        await session.commit()
        await session.refresh(config)
        return config


async def ensure_user_account(engine, user_id: int) -> int:
    async with get_session(engine) as session:
        stmt = select(BankAccount).where(BankAccount.user_id == user_id)
        result = await session.exec(stmt)
        account = result.first()
        if account:
            return account.id
        stmt_max = select(func.max(BankAccount.id))
        max_id = await session.scalar(stmt_max) or 0
        account = BankAccount(
            id=max_id + 1,
            user_id=user_id,
            name=f"user{user_id}",
            enabled=True,
        )
        session.add(account)
        await session.commit()
        await session.refresh(account)
        return account.id


async def fund_account(engine, account_id: int, symbol: str, amount: Decimal) -> None:
    async with get_session(engine) as session:
        bank = Bank(session)
        bank_account_id = await bank.get_bank_account_id()
        await bank.allow_negative(bank_account_id, symbol, True, Decimal("1000000"))
        await bank.transfer(bank_account_id, account_id, amount, symbol)


async def create_deposit_address(
    engine,
    user_id: int,
    currency_symbol: str,
    address: str,
) -> DepositAddress:
    async with get_session(engine) as session:
        deposit = DepositAddress(
            user_id=user_id,
            currency_symbol=currency_symbol,
            address=address,
            active=True,
        )
        session.add(deposit)
        await session.commit()
        await session.refresh(deposit)
        return deposit


async def create_external_deposit(
    engine,
    user_id: int,
    deposit_address_id: int,
    currency_symbol: str,
    amount: Decimal,
    *,
    tx_hash: str | None = None,
    vout_index: int = 0,
    confirmations: int = 0,
    required_confirmations: int = 1,
    status: DepositStatus = DepositStatus.PENDING_CONFIRMATION,
    detected_at: datetime | None = None,
    confirmed_at: datetime | None = None,
    credited_at: datetime | None = None,
) -> ExternalDeposit:
    tx_hash = (
        tx_hash
        or f"tx-{user_id}-{deposit_address_id}-{int(datetime.now(timezone.utc).timestamp())}"
    )

    def _as_naive(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    payload = {
        "user_id": user_id,
        "deposit_address_id": deposit_address_id,
        "currency_symbol": currency_symbol,
        "tx_hash": tx_hash,
        "vout_index": vout_index,
        "amount": amount,
        "confirmations": confirmations,
        "required_confirmations": required_confirmations,
        "status": status,
    }
    if detected_at is not None:
        payload["detected_at"] = detected_at
    if confirmed_at is not None:
        payload["confirmed_at"] = _as_naive(confirmed_at)
    if credited_at is not None:
        payload["credited_at"] = _as_naive(credited_at)

    async with get_session(engine) as session:
        deposit = ExternalDeposit(**payload)
        session.add(deposit)
        await session.commit()
        await session.refresh(deposit)
        return deposit


async def upsert_user_wallet_settings(
    engine,
    user_id: int,
    currency_symbol: str,
    threshold: Decimal,
) -> None:
    async with get_session(engine) as session:
        stmt = select(UserWalletSettings).where(
            UserWalletSettings.user_id == user_id,
            UserWalletSettings.currency_symbol == currency_symbol,
        )
        result = await session.exec(stmt)
        settings = result.first()
        if settings:
            settings.auto_approve_threshold = threshold
            settings.require_2fa_for_withdrawals = False
        else:
            settings = UserWalletSettings(
                user_id=user_id,
                currency_symbol=currency_symbol,
                auto_approve_threshold=threshold,
                require_2fa_for_withdrawals=False,
            )
        session.add(settings)
        await session.commit()


@pytest.mark.asyncio
async def test_wallet_deposit_address_endpoint_returns_existing(monkeypatch):
    events: Dict[str, List] = {}
    monkeypatch.setattr(
        "txwtf.core.wallet.deposit.get_rpc_client",
        lambda config, endpoint=None: RPCStub(events),
    )

    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            creds = await _register_and_login(client)
            engine = app._engine
            await ensure_currency(engine, "BTC")
            await ensure_wallet_config(engine, "BTC")
            target_address = "bcrt1qapitestaddressxxxxxxxxxxxxxxxxxxxxxxxxxx"
            await create_deposit_address(
                engine, creds["user_id"], "BTC", target_address
            )

            response = await client.get(
                "/wallet/deposit/address/BTC",
                headers=_auth_headers(creds["token"]),
            )

    assert response.status_code == 200
    body = response.json()
    assert body["currency_symbol"] == "BTC"
    assert body["address"] == target_address
    assert body["active"] is True


@pytest.mark.asyncio
async def test_wallet_deposit_history_and_detail_endpoints():
    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            creds = await _register_and_login(client)
            engine = app._engine
            await ensure_currency(engine, "BTC")
            await ensure_wallet_config(engine, "BTC")
            deposit_addr = await create_deposit_address(
                engine,
                creds["user_id"],
                "BTC",
                "bcrt1qhistoryaddressxxxxxxxxxxxxxxxxxxxxxxxx",
            )
            older = await create_external_deposit(
                engine,
                creds["user_id"],
                deposit_addr.id,
                "BTC",
                Decimal("0.1"),
                tx_hash="tx-old",
                confirmations=1,
                status=DepositStatus.CONFIRMED,
                detected_at=datetime.now(timezone.utc) - timedelta(minutes=10),
                confirmed_at=datetime.now(timezone.utc) - timedelta(minutes=9),
            )
            newer = await create_external_deposit(
                engine,
                creds["user_id"],
                deposit_addr.id,
                "BTC",
                Decimal("0.3"),
                tx_hash="tx-new",
                confirmations=2,
                status=DepositStatus.CREDITED,
                detected_at=datetime.now(timezone.utc),
                confirmed_at=datetime.now(timezone.utc),
                credited_at=datetime.now(timezone.utc),
            )

            headers = _auth_headers(creds["token"])
            history_resp = await client.get(
                "/wallet/deposit/history",
                params={"limit": 1},
                headers=headers,
            )
            assert history_resp.status_code == 200
            history = history_resp.json()
            assert history["total"] == 2
            assert len(history["deposits"]) == 1
            assert history["deposits"][0]["tx_hash"] == newer.tx_hash
            assert history["deposits"][0]["address"] == deposit_addr.address

            detail_resp = await client.get(
                f"/wallet/deposit/{older.id}",
                headers=headers,
            )
            assert detail_resp.status_code == 200
            detail = detail_resp.json()
            assert detail["tx_hash"] == older.tx_hash
            assert detail["currency_symbol"] == "BTC"
            assert Decimal(str(detail["amount"])) == Decimal("0.1")


@pytest.mark.asyncio
async def test_wallet_withdrawal_endpoint_processes_auto_approved_request(monkeypatch):
    events: Dict[str, List] = {"sent": [], "validated": []}
    monkeypatch.setattr(
        "txwtf.core.wallet.withdrawal.get_rpc_client",
        lambda config, endpoint=None: RPCStub(events),
    )
    monkeypatch.setattr(
        "txwtf.core.wallet.fees.get_rpc_client",
        lambda config, endpoint=None: RPCStub(events),
    )

    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            creds = await _register_and_login(client)
            engine = app._engine
            await ensure_currency(engine, "BTC")
            await ensure_wallet_config(engine, "BTC")
            account_id = await ensure_user_account(engine, creds["user_id"])
            await fund_account(engine, account_id, "BTC", Decimal("1"))
            await upsert_user_wallet_settings(
                engine, creds["user_id"], "BTC", Decimal("0.75")
            )

            payload = {
                "account_id": account_id,
                "currency_symbol": "BTC",
                "to_address": "bc1qdestinationaddress000000000000000000000000000",
                "amount": "0.5",
                "user_fee_rate": "0.0002",
            }
            response = await client.post(
                "/wallet/withdrawal",
                json=payload,
                headers=_auth_headers(creds["token"]),
            )

    assert response.status_code == 200
    body = response.json()
    assert body["currency_symbol"] == "BTC"
    assert body["status"] == WithdrawalStatus.BROADCAST.value
    assert body["tx_hash"] == "stub-broadcast"
    assert events["validated"] == [payload["to_address"]]
    assert events["sent"] == [
        {"address": payload["to_address"], "amount": Decimal("0.5")}
    ]


@pytest.mark.asyncio
async def test_wallet_withdrawal_history_and_detail_endpoints(monkeypatch):
    events: Dict[str, List] = {"sent": [], "validated": []}
    monkeypatch.setattr(
        "txwtf.core.wallet.withdrawal.get_rpc_client",
        lambda config, endpoint=None: RPCStub(events),
    )
    monkeypatch.setattr(
        "txwtf.core.wallet.fees.get_rpc_client",
        lambda config, endpoint=None: RPCStub(events),
    )

    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            creds = await _register_and_login(client)
            engine = app._engine
            await ensure_currency(engine, "BTC")
            await ensure_wallet_config(engine, "BTC")
            account_id = await ensure_user_account(engine, creds["user_id"])
            await fund_account(engine, account_id, "BTC", Decimal("5"))
            await upsert_user_wallet_settings(
                engine, creds["user_id"], "BTC", Decimal("10")
            )

            headers = _auth_headers(creds["token"])
            first_payload = {
                "account_id": account_id,
                "currency_symbol": "BTC",
                "to_address": "bc1qwithdrawhistory000000000000000000000000",
                "amount": "0.3",
            }
            first_resp = await client.post(
                "/wallet/withdrawal",
                json=first_payload,
                headers=headers,
            )
            assert first_resp.status_code == 200, first_resp.text
            first_body = first_resp.json()

            second_payload = {
                "account_id": account_id,
                "currency_symbol": "BTC",
                "to_address": "bc1qwithdrawhistory22222222222222222222222",
                "amount": "0.4",
            }
            second_resp = await client.post(
                "/wallet/withdrawal",
                json=second_payload,
                headers=headers,
            )
            assert second_resp.status_code == 200, second_resp.text
            second_body = second_resp.json()

            history_resp = await client.get(
                "/wallet/withdrawal/history",
                headers=headers,
            )
            assert history_resp.status_code == 200
            history = history_resp.json()
            assert history["total"] == 2
            assert len(history["withdrawals"]) == 2
            assert {w["id"] for w in history["withdrawals"]} == {
                first_body["id"],
                second_body["id"],
            }

            detail_resp = await client.get(
                f"/wallet/withdrawal/{first_body['id']}",
                headers=headers,
            )
            assert detail_resp.status_code == 200
            detail = detail_resp.json()
            assert detail["status"] == WithdrawalStatus.BROADCAST.value
            assert detail["to_address"] == first_payload["to_address"]


@pytest.mark.asyncio
async def test_wallet_admin_status_and_config_endpoints(monkeypatch):
    events: Dict[str, List] = {
        "wallet_info": {"balance": 1.25, "txcount": 42, "warnings": "clean"}
    }
    monkeypatch.setattr(
        "txwtf.core.wallet.admin.get_rpc_client",
        lambda config, endpoint=None: RPCStub(events),
    )

    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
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

            headers = _auth_headers(creds["token"])
            status_resp = await client.get("/wallet/admin/status/BTC", headers=headers)
            assert status_resp.status_code == 200
            status = status_resp.json()
            assert status["currency_symbol"] == "BTC"
            assert status["enabled"] is True
            assert status["balance"] == str(events["wallet_info"]["balance"])
            assert status["txcount"] == str(events["wallet_info"]["txcount"])

            config_resp = await client.get("/wallet/admin/config/BTC", headers=headers)
            assert config_resp.status_code == 200
            config = config_resp.json()
            assert config["enabled"] is True

            update_payload = {
                "rpc_host": "10.10.10.2",
                "min_withdrawal": "0.005",
                "system_auto_approve_threshold": "0.5",
                "enabled": False,
            }
            put_resp = await client.put(
                "/wallet/admin/config/BTC",
                json=update_payload,
                headers=headers,
            )
            assert put_resp.status_code == 200
            updated = put_resp.json()
            assert updated["rpc_host"] == update_payload["rpc_host"]
            assert updated["enabled"] is False
            assert Decimal(str(updated["min_withdrawal"])) == Decimal("0.005")
            assert Decimal(str(updated["system_auto_approve_threshold"])) == Decimal(
                "0.5"
            )

            verify_resp = await client.get("/wallet/admin/config/BTC", headers=headers)
            assert verify_resp.status_code == 200
            verify = verify_resp.json()
            assert verify["rpc_host"] == update_payload["rpc_host"]
            assert verify["enabled"] is False


@pytest.mark.asyncio
async def test_wallet_admin_reserve_endpoint(monkeypatch):
    events: Dict[str, List] = {
        "wallet_info": {"balance": "8.5", "txcount": 100, "warnings": None}
    }
    monkeypatch.setattr(
        "txwtf.core.wallet.admin.get_rpc_client",
        lambda config, endpoint=None: RPCStub(events),
    )

    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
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
            await fund_account(engine, account_id, "BTC", Decimal("5"))

            headers = _auth_headers(creds["token"])
            reserve_resp = await client.get(
                "/wallet/admin/reserve/BTC", headers=headers
            )
            assert reserve_resp.status_code == 200
            payload = reserve_resp.json()
            assert payload["currency_symbol"] == "BTC"
            assert payload["wallet_enabled"] is True
            assert Decimal(str(payload["hot_wallet_balance"])) == Decimal("8.5")
            assert Decimal(str(payload["liabilities"])) == Decimal("5")
            assert Decimal(str(payload["reserve_ratio"])) == Decimal("1.7000")
            assert Decimal(str(payload["reserve_percent"])) == Decimal("170.00")
            assert Decimal(str(payload["deficit"])) == Decimal("0")
            assert payload.get("notes") == []


@pytest.mark.asyncio
async def test_wallet_settings_get_and_update_round_trip():
    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            creds = await _register_and_login(client)
            engine = app._engine
            await ensure_currency(engine, "BTC")
            await ensure_wallet_config(
                engine, "BTC", system_auto_approve_threshold=Decimal("5")
            )
            await upsert_user_wallet_settings(
                engine, creds["user_id"], "BTC", Decimal("1")
            )

            headers = _auth_headers(creds["token"])
            get_resp = await client.get("/wallet/settings/BTC", headers=headers)
            assert get_resp.status_code == 200
            payload = get_resp.json()
            assert Decimal(str(payload["auto_approve_threshold"])) == Decimal("1")
            assert Decimal(str(payload["system_auto_approve_threshold"])) == Decimal(
                "5"
            )

            update = {
                "auto_approve_threshold": "2.5",
                "require_2fa_for_withdrawals": True,
                "email_on_deposit_detected": True,
                "email_on_deposit_confirmed": True,
                "email_on_withdrawal_approved": True,
                "email_on_withdrawal_confirmed": True,
                "default_withdrawal_address": "bc1qdefaultdest0000000000000000000000000",
            }
            put_resp = await client.put(
                "/wallet/settings/BTC", json=update, headers=headers
            )
            assert put_resp.status_code == 200
            updated = put_resp.json()
            assert Decimal(str(updated["auto_approve_threshold"])) == Decimal("2.5")
            assert updated["require_2fa_for_withdrawals"] is True
            assert updated["email_on_deposit_detected"] is True
            assert (
                updated["default_withdrawal_address"]
                == update["default_withdrawal_address"]
            )


@pytest.mark.asyncio
async def test_wallet_fee_estimate_accepts_user_override():
    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            creds = await _register_and_login(client)
            engine = app._engine
            await ensure_currency(engine, "BTC")
            await ensure_wallet_config(engine, "BTC")

            resp = await client.get(
                "/wallet/withdrawal/fee-estimate",
                params={"currency_symbol": "BTC", "user_fee_rate": "0.0003"},
                headers=_auth_headers(creds["token"]),
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["currency_symbol"] == "BTC"
            assert Decimal(str(data["fee"])) == Decimal("0.0003")


@pytest.mark.asyncio
async def test_wallet_admin_pending_withdrawal_flow(monkeypatch):
    events: Dict[str, List] = {"sent": [], "validated": []}
    monkeypatch.setattr(
        "txwtf.core.wallet.withdrawal.get_rpc_client",
        lambda config, endpoint=None: RPCStub(events),
    )
    monkeypatch.setattr(
        "txwtf.core.wallet.fees.get_rpc_client",
        lambda config, endpoint=None: RPCStub(events),
    )

    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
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
                system_auto_approve_threshold=Decimal("0.01"),
            )
            await upsert_user_wallet_settings(
                engine, creds["user_id"], "BTC", Decimal("0")
            )
            await make_user_admin(engine, creds["user_id"])
            account_id = await ensure_user_account(engine, creds["user_id"])
            await fund_account(engine, account_id, "BTC", Decimal("5"))

            headers = _auth_headers(creds["token"])
            first_payload = {
                "account_id": account_id,
                "currency_symbol": "BTC",
                "to_address": "bc1qadminwithdraw0000000000000000000000000",
                "amount": "1",
            }
            first_resp = await client.post(
                "/wallet/withdrawal", json=first_payload, headers=headers
            )
            assert first_resp.status_code == 200
            first_body = first_resp.json()
            assert first_body["status"] == WithdrawalStatus.PENDING_APPROVAL.value

            second_payload = {
                "account_id": account_id,
                "currency_symbol": "BTC",
                "to_address": "bc1qadminwithdraw1111111111111111111111111",
                "amount": "0.5",
            }
            second_resp = await client.post(
                "/wallet/withdrawal", json=second_payload, headers=headers
            )
            assert second_resp.status_code == 200
            second_body = second_resp.json()
            assert second_body["status"] == WithdrawalStatus.PENDING_APPROVAL.value

            pending_resp = await client.get(
                "/wallet/admin/pending-withdrawals", headers=headers
            )
            assert pending_resp.status_code == 200
            pending = pending_resp.json()
            assert pending["total"] == 2
            assert {w["id"] for w in pending["withdrawals"]} == {
                first_body["id"],
                second_body["id"],
            }

            approve_resp = await client.post(
                f"/wallet/admin/approve/{first_body['id']}",
                headers=headers,
            )
            assert approve_resp.status_code == 200
            approved = approve_resp.json()
            assert approved["status"] == WithdrawalStatus.BROADCAST.value
            assert events["sent"] == [
                {"address": first_payload["to_address"], "amount": Decimal("1")}
            ]

            reject_resp = await client.post(
                f"/wallet/admin/reject/{second_body['id']}",
                headers=headers,
            )
            assert reject_resp.status_code == 200
            rejected = reject_resp.json()
            assert rejected["status"] == WithdrawalStatus.REJECTED.value
            assert len(events["sent"]) == 1

            final_resp = await client.get(
                "/wallet/admin/pending-withdrawals", headers=headers
            )
            assert final_resp.status_code == 200
            assert final_resp.json()["total"] == 0


@pytest.mark.asyncio
async def test_wallet_admin_wallet_file_operations(monkeypatch):
    events: Dict[str, List] = {
        "loaded_wallets": [],
        "unloaded_wallets": [],
        "backups": [],
        "dumps": [],
        "imports": [],
    }
    monkeypatch.setattr(
        "txwtf.core.wallet.admin.get_rpc_client",
        lambda config, endpoint=None: RPCStub(events),
    )

    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            creds = await _register_and_login(client)
            engine = app._engine
            await ensure_currency(engine, "BTC")
            await ensure_wallet_config(
                engine, "BTC", enabled=True, hot_wallet_loaded=False
            )
            await make_user_admin(engine, creds["user_id"])

            headers = _auth_headers(creds["token"])
            load_resp = await client.post(
                "/wallet/admin/load/BTC",
                json={"wallet_name": "primary"},
                headers=headers,
            )
            assert load_resp.status_code == 200
            assert "primary" in events["loaded_wallets"]

            unload_resp = await client.post(
                "/wallet/admin/unload/BTC",
                headers=headers,
            )
            assert unload_resp.status_code == 200
            assert events["unloaded_wallets"][-1] == "primary"

            backup_resp = await client.post(
                "/wallet/admin/backup/BTC",
                json={"destination": "/tmp/btc-backup.dat"},
                headers=headers,
            )
            assert backup_resp.status_code == 200
            assert events["backups"][-1] == "/tmp/btc-backup.dat"

            export_resp = await client.post(
                "/wallet/admin/export/BTC",
                json={"export_path": "/tmp/btc-dump.txt"},
                headers=headers,
            )
            assert export_resp.status_code == 200
            assert events["dumps"][-1] == "/tmp/btc-dump.txt"

            import_resp = await client.post(
                "/wallet/admin/import/BTC",
                json={"import_path": "/tmp/btc-import.txt"},
                headers=headers,
            )
            assert import_resp.status_code == 200
            assert events["imports"][-1] == "/tmp/btc-import.txt"


@pytest.mark.asyncio
async def test_wallet_admin_endpoints_require_permissions(monkeypatch):
    events: Dict[str, List] = {}
    monkeypatch.setattr(
        "txwtf.core.wallet.admin.get_rpc_client",
        lambda config, endpoint=None: RPCStub(events),
    )

    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            await _register_and_login(client)  # first user becomes default admin
            creds = await _register_and_login(client)
            engine = app._engine
            await ensure_currency(engine, "BTC")
            await ensure_wallet_config(engine, "BTC", enabled=True)

            headers = _auth_headers(creds["token"])
            resp = await client.get("/wallet/admin/status/BTC", headers=headers)
            assert resp.status_code == 401


# This is the only test that boots the app with background jobs ENABLED
# (disable_background_jobs=False overrides the conftest gate). That starts ~10
# job managers writing to the shared ./test_unit.db, so it does not belong in
# the unit lane's serial single-file SQLite run -- mark it integration so only
# the integration lanes (real services, full `pytest tests/`) run it.
@pytest.mark.integration
@pytest.mark.asyncio
async def test_wallet_admin_job_status_endpoint():
    app = create_app(disable_background_jobs=False)
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            creds = await _register_and_login(client)
            engine = app._engine
            await ensure_currency(engine, "BTC")
            await ensure_wallet_config(engine, "BTC", enabled=True)
            await make_user_admin(engine, creds["user_id"])

            headers = _auth_headers(creds["token"])
            resp = await client.get("/wallet/admin/jobs/status", headers=headers)
            assert resp.status_code == 200
            payload = resp.json()
            assert payload["job_name"] == "wallet"
            assert payload["queue"]["running"] is True


@pytest.mark.asyncio
async def test_wallet_admin_job_status_endpoint_requires_admin():
    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        ) as client:
            await _register_and_login(client)
            creds = await _register_and_login(client)

            headers = _auth_headers(creds["token"])
            resp = await client.get("/wallet/admin/jobs/status", headers=headers)
            assert resp.status_code == 401
