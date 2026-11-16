"""Coin-node RPC compatibility of the wallet RPC client.

The tests run txwtf's real ``BitcoinRPC`` against a small in-process HTTP
server that answers the way Bitcoin Core 31.1, Litecoin Core 0.21.5.8 and
Dogecoin Core 1.14.9 answered on regtest (see
``txwtf/core/wallet/capabilities.py``).
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any, Callable, List, Optional, Tuple

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import gen_user, register_user
from txwtf.core.bank import Bank
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.errors import BankError, WalletError, WalletRPCUnavailable
from txwtf.core.model import DepositAddress, ExternalDeposit, WalletConfig
from txwtf.core.wallet import BitcoinRPC, RPCConfig, capabilities_for
from txwtf.core.wallet.deposit import process_incoming_deposits
from txwtf.core.wallet.fees import estimate_withdrawal_fee
from tests.test_wallet_api_endpoints import (
    _auth_headers,
    _register_and_login,
    ensure_wallet_config,
    make_user_admin,
)
from tests.utils import reset_test_database

Reply = Tuple[int, Any]  # (HTTP status, JSON-able reply or raw body bytes)


def ok(result: Any) -> Reply:
    return 200, {"result": result, "error": None, "id": 1}


def rpc_error(code: int, message: str, status: int = 500) -> Reply:
    return status, {
        "result": None,
        "error": {"code": code, "message": message},
        "id": 1,
    }


METHOD_NOT_FOUND = rpc_error(-32601, "Method not found", status=404)
LEGACY_ONLY = rpc_error(-4, "Only legacy wallets are supported by this command")
BOTH_NAMES = rpc_error(
    -8,
    "Both the RPC endpoint wallet and wallet_name parameter were provided "
    "(only one allowed)",
)


class FakeNode:
    """Records every request and answers through ``handler``."""

    def __init__(self) -> None:
        self.requests: List[Tuple[str, str, list]] = []
        self.handler: Callable[[str, str, list], Reply] = lambda *_: ok(None)
        self.server: Optional[TestServer] = None

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.json()
        method, params = body["method"], body.get("params") or []
        self.requests.append((request.path, method, params))
        status, reply = self.handler(request.path, method, params)
        if isinstance(reply, bytes):
            return web.Response(status=status, body=reply)
        return web.json_response(reply, status=status)

    @property
    def port(self) -> int:
        return self.server.port

    def client(self, symbol: str, wallet_name: Optional[str] = None) -> BitcoinRPC:
        return BitcoinRPC(
            RPCConfig(
                host="127.0.0.1",
                port=self.port,
                user="txwtf",
                password="txwtf",
                wallet_name=wallet_name,
                currency_symbol=symbol,
                capabilities=capabilities_for(symbol),
            )
        )


@pytest_asyncio.fixture
async def node():
    fake = FakeNode()
    app = web.Application()
    app.router.add_route("POST", "/{tail:.*}", fake._handle)
    fake.server = TestServer(app, host="127.0.0.1")
    await fake.server.start_server()
    try:
        yield fake
    finally:
        await fake.server.close()


@asynccontextmanager
async def create_test_engine():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    try:
        yield engine
    finally:
        await engine.dispose()


async def register_test_user(engine) -> int:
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
        return user.id


async def ensure_currency(engine, symbol: str) -> None:
    async with get_session(engine) as session:
        try:
            await Bank(session).create_currency(
                symbol, description=symbol, max_issuance=Decimal("1000000")
            )
        except BankError:
            pass


def _litecoin_unload_rule(path: str, method: str, params: list) -> Reply:
    # Litecoin Core 0.21: naming the wallet in both the URL and the params is -8.
    if method == "unloadwallet" and path.startswith("/wallet/") and params:
        return BOTH_NAMES
    return ok({"warning": ""})


# ---------------------------------------------------------------------------
# Unusable HTTP replies
# ---------------------------------------------------------------------------


async def test_empty_404_from_wallet_endpoint_raises_wallet_error(node):
    # Dogecoin Core 1.14 answers any /wallet/<name> request like this.
    node.handler = lambda *_: (404, b"")
    async with node.client("BTC", wallet_name="txwtf-hot") as rpc:
        with pytest.raises(WalletError) as excinfo:
            await rpc.get_wallet_info()

    err = excinfo.value
    # Refused before any RPC ran, so not "outcome unknown".
    assert type(err) is WalletError
    assert err.args[0] == ErrorCode.WalletRPCError
    assert err.http_status == 404
    assert err.rpc_code is None
    assert "HTTP 404" in err.args[1]
    assert "empty body" in err.args[1]
    assert "leave wallet_name unset" in err.args[1]
    assert node.requests == [("/wallet/txwtf-hot", "getwalletinfo", [])]


@pytest.mark.parametrize(
    "status, body, error_cls, fragment",
    [
        (401, b"", WalletError, "check rpc_user/rpc_password"),
        (403, b"", WalletError, "rpcallowip"),
        (404, b"", WalletError, "rpc_host/rpc_port"),
        (502, b"<html>Bad Gateway</html>", WalletRPCUnavailable, "Bad Gateway"),
        (503, b"Work queue depth exceeded", WalletRPCUnavailable, "Work queue"),
        (200, b"null", WalletRPCUnavailable, "not a JSON-RPC reply"),
        (200, b"", WalletRPCUnavailable, "empty body"),
        (500, b"{truncated", WalletRPCUnavailable, "not a JSON-RPC reply"),
    ],
)
async def test_unusable_http_reply_raises_wallet_error_with_status(
    node, status, body, error_cls, fragment
):
    node.handler = lambda *_: (status, body)
    async with node.client("BTC") as rpc:
        with pytest.raises(WalletError) as excinfo:
            await rpc.send_to_address("bcrt1qdest", Decimal("0.1"))

    err = excinfo.value
    assert type(err) is error_cls
    assert err.args[0] == ErrorCode.WalletRPCError
    assert err.http_status == status
    assert f"HTTP {status}" in err.args[1]
    assert fragment in err.args[1]


async def test_rpc_error_reply_keeps_message_and_exposes_code(node):
    node.handler = lambda *_: rpc_error(
        -18, "Requested wallet does not exist or is not loaded"
    )
    async with node.client("BTC", wallet_name="gone") as rpc:
        with pytest.raises(WalletError) as excinfo:
            await rpc.get_new_address("user_1")

    err = excinfo.value
    assert type(err) is WalletError
    assert err.args[1] == (
        "RPC call getnewaddress failed: "
        "Requested wallet does not exist or is not loaded"
    )
    assert err.rpc_code == -18
    assert err.http_status == 500


# ---------------------------------------------------------------------------
# Dogecoin Core 1.14: single wallet, 1-arg estimatesmartfee
# ---------------------------------------------------------------------------


async def test_dogecoin_client_ignores_wallet_name_and_sends_one_arg_fee_estimate(
    node,
):
    def handler(path, method, params):
        if path != "/":
            return 404, b""
        if method == "getwalletinfo":
            return ok({"balance": 1.5, "txcount": 3})
        if method == "estimatesmartfee" and len(params) != 1:
            return rpc_error(-1, "estimatesmartfee nblocks")
        return ok({"feerate": -1, "blocks": 25})

    node.handler = handler
    async with node.client("DOGE", wallet_name="txwtf-hot") as rpc:
        assert rpc.url == rpc.base_url
        info = await rpc.get_wallet_info()
        estimate = await rpc.estimate_smart_fee(20)

    assert info["balance"] == 1.5
    assert estimate["feerate"] == Decimal("-1")
    assert node.requests == [
        ("/", "getwalletinfo", []),
        ("/", "estimatesmartfee", [20]),
    ]


async def test_bitcoin_and_litecoin_fee_estimates_keep_the_mode(node):
    node.handler = lambda *_: ok({"feerate": 0.0002, "blocks": 6})
    for symbol in ("BTC", "LTC"):
        async with node.client(symbol) as rpc:
            await rpc.estimate_smart_fee(6)
    assert [r[2] for r in node.requests] == [[6, "ECONOMICAL"], [6, "ECONOMICAL"]]


@pytest.mark.parametrize(
    "operation",
    [
        lambda rpc: rpc.list_wallets(),
        lambda rpc: rpc.load_wallet("txwtf-hot"),
        lambda rpc: rpc.unload_wallet("txwtf-hot"),
        lambda rpc: rpc.unload_wallet(),
    ],
    ids=["listwallets", "loadwallet", "unloadwallet-name", "unloadwallet"],
)
async def test_dogecoin_multiwallet_operations_are_unsupported(node, operation):
    async with node.client("DOGE", wallet_name="txwtf-hot") as rpc:
        with pytest.raises(WalletError) as excinfo:
            await operation(rpc)

    err = excinfo.value
    assert err.args[0] == ErrorCode.WalletUnsupportedOperation
    assert "Dogecoin Core" in err.args[1]
    assert "multiwallet" in err.args[1]
    assert node.requests == []


async def test_dogecoin_withdrawal_fee_falls_back_quietly(node, caplog):
    node.handler = lambda *_: ok({"feerate": -1, "blocks": 25})
    async with create_test_engine() as engine:
        async with get_session(engine) as session:
            session.add(
                WalletConfig(
                    currency_symbol="DOGE",
                    rpc_host="127.0.0.1",
                    rpc_port=node.port,
                    wallet_name="txwtf-hot",
                    required_confirmations=20,
                    default_fee_rate=Decimal("0.01"),
                    enabled=True,
                )
            )
            await session.commit()
            with caplog.at_level(logging.WARNING):
                fee = await estimate_withdrawal_fee(session, "DOGE")

    assert fee == Decimal("0.01")
    assert node.requests == [("/", "estimatesmartfee", [20])]
    assert "estimatesmartfee failed" not in caplog.text


# ---------------------------------------------------------------------------
# unloadwallet: never name the wallet in both the URL and the params
# ---------------------------------------------------------------------------


async def test_unloadwallet_uses_forms_litecoin_accepts(node):
    node.handler = _litecoin_unload_rule
    async with node.client("LTC", wallet_name="txwtf-hot") as rpc:
        await rpc.unload_wallet("txwtf-hot")
        await rpc.unload_wallet()
        await rpc.load_wallet("txwtf-hot")
        await rpc.list_wallets()

    assert node.requests == [
        ("/", "unloadwallet", ["txwtf-hot"]),
        ("/wallet/txwtf-hot", "unloadwallet", []),
        ("/", "loadwallet", ["txwtf-hot"]),
        ("/", "listwallets", []),
    ]


async def test_unloadwallet_without_any_wallet_is_rejected_locally(node):
    async with node.client("LTC") as rpc:
        with pytest.raises(WalletError) as excinfo:
            await rpc.unload_wallet()
    assert excinfo.value.args[0] == ErrorCode.InvalidInput
    assert node.requests == []


# ---------------------------------------------------------------------------
# backupwallet / dumpwallet / importwallet
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "chain, subdir",
    [("main", ""), ("test", "testnet3/"), ("regtest", "regtest/")],
)
async def test_dogecoin_backups_send_basename_and_report_datadir_location(
    node, chain, subdir
):
    def handler(path, method, params):
        if method == "getblockchaininfo":
            return ok({"chain": chain})
        return ok(None)  # backupwallet and dumpwallet both answer null

    node.handler = handler
    async with node.client("DOGE") as rpc:
        backup = await rpc.backup_wallet("/var/backups/wallets/doge-hot.dat")
        dump = await rpc.dump_wallet("C:\\exports\\doge-keys.txt")

    assert ("/", "backupwallet", ["doge-hot.dat"]) in node.requests
    assert ("/", "dumpwallet", ["doge-keys.txt"]) in node.requests
    assert backup["filename"] == f"<datadir>/{subdir}backups/doge-hot.dat"
    assert backup["requested"] == "/var/backups/wallets/doge-hot.dat"
    assert "never overwritten" in backup["note"]
    assert dump["filename"] == f"<datadir>/{subdir}backups/doge-keys.txt"


async def test_dogecoin_backup_needs_a_file_name(node):
    async with node.client("DOGE") as rpc:
        with pytest.raises(WalletError) as excinfo:
            await rpc.backup_wallet("/var/backups/wallets/")
    assert excinfo.value.args[0] == ErrorCode.InvalidInput
    assert node.requests == []


async def test_litecoin_backup_and_dump_keep_the_full_path(node):
    def handler(path, method, params):
        if method == "dumpwallet":
            return ok({"filename": "/srv/ltc/keys.txt"})
        return ok(None)

    node.handler = handler
    async with node.client("LTC", wallet_name="txwtf-hot") as rpc:
        backup = await rpc.backup_wallet("/srv/ltc/backup.dat")
        dump = await rpc.dump_wallet("keys.txt")
        await rpc.import_wallet("/srv/ltc/keys.txt")

    assert backup == {"filename": "/srv/ltc/backup.dat"}
    assert dump == {"filename": "/srv/ltc/keys.txt"}
    assert node.requests == [
        ("/wallet/txwtf-hot", "backupwallet", ["/srv/ltc/backup.dat"]),
        ("/wallet/txwtf-hot", "dumpwallet", ["keys.txt"]),
        ("/wallet/txwtf-hot", "importwallet", ["/srv/ltc/keys.txt"]),
    ]


@pytest.mark.parametrize(
    "reply", [METHOD_NOT_FOUND, LEGACY_ONLY], ids=["btc-31", "descriptor"]
)
@pytest.mark.parametrize("operation", ["dumpwallet", "importwallet"])
async def test_bitcoin_key_export_import_reports_unsupported(node, reply, operation):
    node.handler = lambda *_: reply
    async with node.client("BTC", wallet_name="txwtf-hot") as rpc:
        with pytest.raises(WalletError) as excinfo:
            if operation == "dumpwallet":
                await rpc.dump_wallet("/tmp/keys.txt")
            else:
                await rpc.import_wallet("/tmp/keys.txt")

    err = excinfo.value
    assert err.args[0] == ErrorCode.WalletUnsupportedOperation
    assert err.args[1].startswith(
        f"{operation} is not supported by this Bitcoin Core node/wallet (BTC)"
    )
    assert isinstance(err.__cause__, WalletError)
    assert err.__cause__.rpc_code == reply[1]["error"]["code"]


async def test_other_dumpwallet_errors_pass_through(node):
    node.handler = lambda *_: rpc_error(-8, "/tmp/keys.txt already exists.")
    async with node.client("BTC") as rpc:
        with pytest.raises(WalletError) as excinfo:
            await rpc.dump_wallet("/tmp/keys.txt")
    assert excinfo.value.args[0] == ErrorCode.WalletRPCError
    assert excinfo.value.rpc_code == -8


# ---------------------------------------------------------------------------
# Bitcoin Core 31.1 balance RPCs
# ---------------------------------------------------------------------------


async def test_wallet_info_balance_comes_from_getbalances_when_missing(node):
    balances = {"mine": {"trusted": 2.5, "untrusted_pending": 0.1, "immature": 50}}

    def handler(path, method, params):
        if method == "getwalletinfo":
            return ok({"walletname": "txwtf-hot", "txcount": 7, "descriptors": True})
        if method == "getbalances":
            return ok(balances)
        return METHOD_NOT_FOUND  # getunconfirmedbalance is gone in 31.1

    node.handler = handler
    async with node.client("BTC", wallet_name="txwtf-hot") as rpc:
        info = await rpc.get_wallet_info()
        unconfirmed = await rpc.get_unconfirmed_balance()

    assert info["balance"] == 2.5
    assert info["txcount"] == 7
    assert info["immature_balance"] == 50
    assert unconfirmed == Decimal("0.1")


# ---------------------------------------------------------------------------
# Deposit scanning: missing blockheight (Dogecoin) and vout (Litecoin MWEB)
# ---------------------------------------------------------------------------


async def _deposit_setup(engine, symbol: str, port: int, address: str) -> int:
    user_id = await register_test_user(engine)
    await ensure_currency(engine, symbol)
    async with get_session(engine) as session:
        session.add(
            WalletConfig(
                currency_symbol=symbol,
                rpc_host="127.0.0.1",
                rpc_port=port,
                required_confirmations=1,
                min_deposit=Decimal("0.0001"),
                enabled=True,
            )
        )
        session.add(
            DepositAddress(
                user_id=user_id, currency_symbol=symbol, address=address, active=True
            )
        )
        await session.commit()
    return user_id


async def test_dogecoin_deposits_without_blockheight_are_credited(node):
    receive = {
        "account": "user_1",
        "address": "nDogeDepositAddress",
        "category": "receive",
        "amount": 1000.0,
        "vout": 1,
        "confirmations": 3,
        "blockhash": "00ab",
        "txid": "dogetx",
    }

    def handler(path, method, params):
        if method == "listtransactions":
            return ok([receive])
        return ok({"txid": "dogetx", "confirmations": 3, "blockhash": "00ab"})

    node.handler = handler
    async with create_test_engine() as engine:
        await _deposit_setup(engine, "DOGE", node.port, receive["address"])
        async with get_session(engine) as session:
            await process_incoming_deposits(session, "DOGE")
            await process_incoming_deposits(session, "DOGE")
            deposit = (await session.exec(select(ExternalDeposit))).one()

    assert deposit.status.value == "credited"
    assert deposit.vout_index == 1
    assert deposit.block_hash == "00ab"
    assert deposit.block_height is None


async def test_receive_without_vout_is_skipped(node, caplog):
    # A Litecoin receive into an MWEB address has no "vout".
    receive = {
        "address": "rltc1qdeposit",
        "category": "receive",
        "amount": 2.0,
        "confirmations": 3,
        "txid": "mwebtx",
    }
    node.handler = lambda path, method, params: (
        ok([receive]) if method == "listtransactions" else ok({"confirmations": 3})
    )
    async with create_test_engine() as engine:
        await _deposit_setup(engine, "LTC", node.port, receive["address"])
        async with get_session(engine) as session:
            with caplog.at_level(logging.WARNING):
                await process_incoming_deposits(session, "LTC")
            deposits = (await session.exec(select(ExternalDeposit))).all()

    assert deposits == []
    assert "no vout" in caplog.text


async def test_mweb_deposit_addresses_are_refused(node):
    async with node.client("LTC") as rpc:
        with pytest.raises(WalletError) as excinfo:
            await rpc.get_new_address("user_1", "mweb")
    assert excinfo.value.args[0] == ErrorCode.InvalidInput
    assert node.requests == []


# ---------------------------------------------------------------------------
# Admin API end to end (real RPC client, fake node)
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def admin_api():
    await reset_test_database()
    app = create_app()
    async with LifespanManager(app, startup_timeout=30, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            creds = await _register_and_login(client)
            await make_user_admin(app._engine, creds["user_id"])
            yield client, app._engine, _auth_headers(creds["token"])


async def test_admin_api_dogecoin(node, admin_api):
    client, engine, headers = admin_api

    def handler(path, method, params):
        if path != "/":
            return 404, b""
        if method in ("loadwallet", "unloadwallet", "listwallets"):
            return METHOD_NOT_FOUND
        if method == "getwalletinfo":
            return ok({"balance": 5.0, "txcount": 2})
        if method == "getblockchaininfo":
            return ok({"chain": "main"})
        return ok(None)

    node.handler = handler
    await ensure_wallet_config(
        engine, "DOGE", rpc_port=node.port, wallet_name="txwtf-hot"
    )

    status = await client.get("/wallet/admin/status/DOGE", headers=headers)
    assert status.status_code == 200, status.text
    body = status.json()
    assert body["balance"] == "5.0"
    assert body["capabilities"]["multiwallet"] is False
    assert body["capabilities"]["backups_in_datadir"] is True

    load = await client.post(
        "/wallet/admin/load/DOGE", json={"wallet_name": "other"}, headers=headers
    )
    assert load.status_code == 422, load.text
    assert "WalletUnsupportedOperation" in load.json()["detail"]
    unload = await client.post("/wallet/admin/unload/DOGE", headers=headers)
    assert unload.status_code == 422, unload.text

    backup = await client.post(
        "/wallet/admin/backup/DOGE",
        json={"destination": "/var/backups/wallets/doge-2026-10-12.dat"},
        headers=headers,
    )
    assert backup.status_code == 200, backup.text
    assert backup.json()["message"] == "Backup completed"
    assert backup.json()["filename"] == "<datadir>/backups/doge-2026-10-12.dat"

    export = await client.post(
        "/wallet/admin/export/DOGE",
        json={"export_path": "/secure/doge-keys.txt"},
        headers=headers,
    )
    assert export.status_code == 200, export.text
    assert export.json()["filename"] == "<datadir>/backups/doge-keys.txt"

    assert all(path == "/" for path, _, _ in node.requests)
    assert ("/", "backupwallet", ["doge-2026-10-12.dat"]) in node.requests
    assert ("/", "dumpwallet", ["doge-keys.txt"]) in node.requests
    async with get_session(engine) as session:
        config = (
            await session.exec(
                select(WalletConfig).where(WalletConfig.currency_symbol == "DOGE")
            )
        ).one()
        assert config.wallet_name == "txwtf-hot"  # failed load changed nothing


async def test_admin_api_litecoin_unload(node, admin_api):
    client, engine, headers = admin_api
    node.handler = _litecoin_unload_rule
    await ensure_wallet_config(
        engine, "LTC", rpc_port=node.port, wallet_name="txwtf-hot"
    )

    unload = await client.post("/wallet/admin/unload/LTC", headers=headers)
    assert unload.status_code == 200, unload.text
    load = await client.post(
        "/wallet/admin/load/LTC", json={"wallet_name": "txwtf-hot"}, headers=headers
    )
    assert load.status_code == 200, load.text
    assert node.requests == [
        ("/", "unloadwallet", ["txwtf-hot"]),
        ("/", "loadwallet", ["txwtf-hot"]),
    ]


async def test_admin_api_bitcoin_key_export_unsupported(node, admin_api):
    client, engine, headers = admin_api

    def handler(path, method, params):
        if method == "getwalletinfo":
            return ok({"walletname": "txwtf-hot", "txcount": 1, "descriptors": True})
        if method == "getbalances":
            return ok({"mine": {"trusted": 0.5}})
        return METHOD_NOT_FOUND

    node.handler = handler
    await ensure_wallet_config(
        engine, "BTC", rpc_port=node.port, wallet_name="txwtf-hot"
    )

    status = await client.get("/wallet/admin/status/BTC", headers=headers)
    assert status.status_code == 200, status.text
    assert status.json()["balance"] == "0.5"
    assert status.json()["capabilities"]["key_dump"] is False

    export = await client.post(
        "/wallet/admin/export/BTC",
        json={"export_path": "/secure/btc-keys.txt"},
        headers=headers,
    )
    assert export.status_code == 422, export.text
    detail = export.json()["detail"]
    assert "dumpwallet is not supported by this Bitcoin Core node/wallet" in detail
    assert "WalletUnsupportedOperation" in detail

    imported = await client.post(
        "/wallet/admin/import/BTC",
        json={"import_path": "/secure/btc-keys.txt"},
        headers=headers,
    )
    assert imported.status_code == 422, imported.text
    assert "importwallet is not supported" in imported.json()["detail"]
