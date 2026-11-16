"""Administrative wallet helpers."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Dict, List, Optional

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.bank import Bank
from txwtf.core.errors import WalletError
from txwtf.core.codes import ErrorCode
from txwtf.core.model import WalletConfig

from . import (
    capabilities_for,
    get_wallet_config,
    get_rpc_client,
    select_wallet_endpoint,
)


async def get_wallet_status(
    session: AsyncSession, currency_symbol: str
) -> Dict[str, Optional[str]]:
    config = await get_wallet_config(session, currency_symbol, require_enabled=False)
    capabilities = capabilities_for(config.currency_symbol).as_dict()
    status = {
        "currency_symbol": currency_symbol,
        "enabled": config.enabled,
        "hot_wallet_loaded": config.hot_wallet_loaded,
        "wallet_name": config.wallet_name,
        "capabilities": capabilities,
    }
    if not config.enabled:
        return status

    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        try:
            info = await rpc.get_wallet_info()
        except WalletError as exc:
            status["error"] = str(exc)
        else:
            status.update(
                balance=str(info.get("balance")),
                txcount=str(info.get("txcount")),
                warnings=info.get("warnings"),
            )
            # Whether dumpwallet/importwallet work depends on the wallet type
            # on Bitcoin Core: only legacy wallets support them.
            if capabilities["key_dump"] is None and "descriptors" in info:
                capabilities["key_dump"] = not info["descriptors"]
    return status


async def load_wallet_file(
    session: AsyncSession, currency_symbol: str, wallet_name: str
) -> Dict:
    config = await get_wallet_config(session, currency_symbol, require_enabled=False)
    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        result = await rpc.load_wallet(wallet_name)
    config.wallet_name = wallet_name
    config.hot_wallet_loaded = True
    session.add(config)
    await session.commit()
    return result


async def unload_wallet_file(session: AsyncSession, currency_symbol: str) -> Dict:
    config = await get_wallet_config(session, currency_symbol, require_enabled=False)
    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        result = await rpc.unload_wallet(config.wallet_name)
    config.hot_wallet_loaded = False
    session.add(config)
    await session.commit()
    return result


async def backup_wallet(
    session: AsyncSession, currency_symbol: str, destination: str
) -> Optional[Dict]:
    """Back the hot wallet up on the node host.

    Returns ``{"filename": ...}`` with where the node wrote the file. That is
    not ``destination`` on nodes that only write under their datadir
    (Dogecoin Core 1.14); see ``BitcoinRPC.backup_wallet``.
    """
    config = await get_wallet_config(session, currency_symbol)
    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        return await rpc.backup_wallet(destination)


async def export_wallet_keys(
    session: AsyncSession, currency_symbol: str, export_path: str
) -> Dict:
    config = await get_wallet_config(session, currency_symbol)
    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        return await rpc.dump_wallet(export_path)


async def import_wallet_keys(
    session: AsyncSession, currency_symbol: str, import_path: str
) -> None:
    config = await get_wallet_config(session, currency_symbol)
    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        await rpc.import_wallet(import_path)


async def update_wallet_config(
    session: AsyncSession,
    currency_symbol: str,
    **updates,
) -> WalletConfig:
    stmt = select(WalletConfig).where(WalletConfig.currency_symbol == currency_symbol)
    result = await session.exec(stmt)
    config = result.first()
    if not config:
        config = WalletConfig(currency_symbol=currency_symbol)
        session.add(config)
        await session.commit()
        await session.refresh(config)
    for key, value in updates.items():
        if not hasattr(config, key):
            raise WalletError(
                ErrorCode.InvalidInput, f"Unknown wallet config field {key}"
            )
        setattr(config, key, value)
    session.add(config)
    await session.commit()
    await session.refresh(config)
    return config


async def get_wallet_reserve_snapshot(
    session: AsyncSession,
    currency_symbol: str,
) -> Dict[str, object]:
    """Return hot wallet coverage stats versus bank liabilities."""

    symbol = currency_symbol.upper()
    bank = Bank(session)
    bank_details = await bank.currency_details(symbol)

    bank_balance = Decimal(bank_details["bank_balance"])
    liabilities = Decimal(bank_details["total_issued"])
    max_issuance = Decimal(bank_details["max_issuance"])
    allow_issuance = bool(bank_details["allow_issuance"])

    config = await get_wallet_config(session, symbol, require_enabled=False)
    wallet_enabled = bool(config.enabled)
    hot_wallet_loaded = bool(config.hot_wallet_loaded)

    hot_wallet_balance = Decimal("0")
    notes: List[str] = []

    if wallet_enabled:
        try:
            endpoint = await select_wallet_endpoint(session, config)

            async with get_rpc_client(config, endpoint) as rpc:
                info = await rpc.get_wallet_info()
                raw_balance = info.get("balance", "0")
                hot_wallet_balance = Decimal(str(raw_balance))
        except WalletError as exc:
            notes.append(f"RPC error: {exc}")
        except (
            InvalidOperation,
            TypeError,
            ValueError,
        ) as exc:  # pragma: no cover - defensive
            notes.append(f"Unable to parse wallet balance: {exc}")

    reserve_ratio: Optional[Decimal]
    reserve_percent: Optional[Decimal]
    if liabilities > 0:
        reserve_ratio = (hot_wallet_balance / liabilities).quantize(Decimal("0.0001"))
        reserve_percent = (reserve_ratio * Decimal("100")).quantize(Decimal("0.01"))
    else:
        reserve_ratio = None
        reserve_percent = None

    deficit = liabilities - hot_wallet_balance
    if deficit < Decimal("0"):
        deficit = Decimal("0")

    return {
        "currency_symbol": symbol,
        "wallet_enabled": wallet_enabled,
        "hot_wallet_loaded": hot_wallet_loaded,
        "hot_wallet_balance": hot_wallet_balance,
        "bank_balance": bank_balance,
        "liabilities": liabilities,
        "reserve_ratio": reserve_ratio,
        "reserve_percent": reserve_percent,
        "deficit": deficit,
        "max_issuance": max_issuance,
        "allow_issuance": allow_issuance,
        "notes": notes,
    }
