"""Wallet integration helper utilities."""

from datetime import datetime, timezone
from typing import Iterable, List, Optional

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.errors import WalletError
from txwtf.core.codes import ErrorCode
from txwtf.core.model import WalletConfig, WalletEndpoint

from .capabilities import NodeCapabilities, capabilities_for
from .rpc import BitcoinRPC, RPCConfig

__all__ = [
    "BitcoinRPC",
    "NodeCapabilities",
    "RPCConfig",
    "capabilities_for",
    "get_wallet_config",
    "select_wallet_endpoint",
    "get_wallet_endpoints",
    "get_rpc_client",
]


async def get_wallet_config(
    session: AsyncSession,
    currency_symbol: str,
    *,
    require_enabled: bool = True,
) -> WalletConfig:
    """Fetch wallet configuration for currency, ensuring it exists."""

    stmt = select(WalletConfig).where(WalletConfig.currency_symbol == currency_symbol)
    result = await session.exec(stmt)
    config = result.first()
    if not config:
        raise WalletError(
            ErrorCode.WalletConfigMissing,
            f"No wallet configuration found for {currency_symbol}",
        )
    if require_enabled and not config.enabled:
        raise WalletError(
            ErrorCode.WalletDisabled,
            f"Wallet for {currency_symbol} is disabled",
        )
    return config


async def get_wallet_endpoints(
    session: AsyncSession,
    config: WalletConfig,
    *,
    include_disabled: bool = False,
) -> List[WalletEndpoint]:
    """Return wallet endpoints for config."""

    stmt = select(WalletEndpoint).where(WalletEndpoint.wallet_config_id == config.id)
    if not include_disabled:
        stmt = stmt.where(
            WalletEndpoint.disabled == False
        )  # noqa: E712 - SQLModel boolean
    result = await session.exec(stmt)
    return list(result.all())


def _cooldown_active(endpoint: WalletEndpoint) -> bool:
    if not endpoint.cooldown_expires_at:
        return False
    cooldown = endpoint.cooldown_expires_at
    if cooldown.tzinfo is None:
        cooldown = cooldown.replace(tzinfo=timezone.utc)
    return cooldown > datetime.now(timezone.utc)


def _endpoint_sort_key(endpoint: WalletEndpoint) -> tuple[int, int, int, int]:
    weight = endpoint.weight if endpoint.weight and endpoint.weight > 0 else 1
    priority = endpoint.priority if endpoint.priority is not None else 0
    healthy_bias = 0 if endpoint.healthy else 1
    return (priority, healthy_bias, -weight, endpoint.id or 0)


def _eligible_endpoints(endpoints: Iterable[WalletEndpoint]) -> List[WalletEndpoint]:
    result: List[WalletEndpoint] = []
    for endpoint in endpoints:
        if endpoint.disabled:
            continue
        if _cooldown_active(endpoint):
            continue
        result.append(endpoint)
    return result


async def select_wallet_endpoint(
    session: AsyncSession,
    config: WalletConfig,
) -> Optional[WalletEndpoint]:
    """Pick the best-fit endpoint for the currency, if any are defined."""

    endpoints = await get_wallet_endpoints(session, config)
    eligible = _eligible_endpoints(endpoints)
    if not eligible:
        return None
    eligible.sort(key=_endpoint_sort_key)
    return eligible[0]


def get_rpc_client(
    config: WalletConfig,
    endpoint: Optional[WalletEndpoint] = None,
) -> BitcoinRPC:
    """Construct an RPC client for the given wallet config."""

    rpc_config = RPCConfig(
        host=endpoint.rpc_host if endpoint else config.rpc_host,
        port=endpoint.rpc_port if endpoint else config.rpc_port,
        user=endpoint.rpc_user if endpoint else config.rpc_user,
        password=endpoint.rpc_password if endpoint else config.rpc_password,
        wallet_name=(
            endpoint.wallet_name
            if endpoint and endpoint.wallet_name
            else config.wallet_name
        ),
        currency_symbol=config.currency_symbol,
        capabilities=capabilities_for(config.currency_symbol),
    )
    return BitcoinRPC(rpc_config)
