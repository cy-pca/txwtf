"""Fee estimation helpers for wallet withdrawals."""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Optional

from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.codes import ErrorCode
from txwtf.core.errors import WalletError
from txwtf.core.model import WalletConfig

from . import get_wallet_config, get_rpc_client, select_wallet_endpoint

logger = logging.getLogger(__name__)


def validate_user_fee_rate(config: WalletConfig, fee_rate: Decimal) -> Decimal:
    """Validate that a user-provided fee rate is within configured bounds."""

    if fee_rate < config.min_fee_rate:
        raise WalletError(
            ErrorCode.WalletFeeOutOfRange,
            f"Fee rate {fee_rate} below minimum {config.min_fee_rate}",
        )
    if fee_rate > config.max_fee_rate:
        raise WalletError(
            ErrorCode.WalletFeeOutOfRange,
            f"Fee rate {fee_rate} above maximum {config.max_fee_rate}",
        )
    return fee_rate


async def estimate_withdrawal_fee(
    session: AsyncSession,
    currency_symbol: str,
    user_fee_rate: Optional[Decimal] = None,
) -> Decimal:
    """Estimate withdrawal fee leveraging node smart-fee data or defaults."""

    config = await get_wallet_config(session, currency_symbol)
    if user_fee_rate is not None:
        return validate_user_fee_rate(config, user_fee_rate)

    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        try:
            estimate = await rpc.estimate_smart_fee(config.required_confirmations)
        except WalletError:
            logger.exception("estimatesmartfee failed; falling back to default fee")
            return config.default_fee_rate

    if not estimate or estimate.get("feerate") is None:
        return config.default_fee_rate

    fee_rate = Decimal(str(estimate["feerate"]))
    if fee_rate <= 0:
        return config.default_fee_rate

    return validate_user_fee_rate(config, fee_rate)
