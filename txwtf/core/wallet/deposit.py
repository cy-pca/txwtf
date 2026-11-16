"""Deposit handling for external wallets."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Dict

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.bank import Bank
from txwtf.core.codes import ErrorCode
from txwtf.core.errors import WalletError
from txwtf.core.model import (
    BankAccount,
    DepositAddress,
    DepositStatus,
    ExternalDeposit,
    NotificationType,
)
from txwtf.core.notification import create_notification

from . import get_wallet_config, get_rpc_client, select_wallet_endpoint

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    """Return a timezone-naive UTC timestamp for DB columns without tz info."""

    return datetime.now(timezone.utc).replace(tzinfo=None)


async def get_or_create_deposit_address(
    session: AsyncSession,
    user_id: int,
    currency_symbol: str,
) -> DepositAddress:
    """Return an active deposit address, provisioning via RPC if needed."""

    stmt = select(DepositAddress).where(
        DepositAddress.user_id == user_id,
        DepositAddress.currency_symbol == currency_symbol,
        DepositAddress.active
        == True,  # noqa: E712 - SQLAlchemy expects bool comparison
    )
    result = await session.exec(stmt)
    existing = result.first()
    if existing:
        return existing

    config = await get_wallet_config(session, currency_symbol)
    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        address = await rpc.get_new_address(f"user_{user_id}")

    deposit_address = DepositAddress(
        user_id=user_id,
        currency_symbol=currency_symbol,
        address=address,
    )
    session.add(deposit_address)
    await session.commit()
    await session.refresh(deposit_address)
    return deposit_address


async def process_incoming_deposits(
    session: AsyncSession, currency_symbol: str
) -> None:
    """Scan RPC transactions and synchronize deposit records."""

    config = await get_wallet_config(session, currency_symbol, require_enabled=False)
    if not config.enabled:
        return

    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        transactions = await rpc.list_transactions(
            "*", count=100, include_watchonly=True
        )
        for tx in transactions:
            if tx.get("category") != "receive":
                continue
            await _process_incoming_transaction(session, currency_symbol, tx, config)
        await update_deposit_confirmations(session, currency_symbol, rpc)


async def _process_incoming_transaction(
    session: AsyncSession,
    currency_symbol: str,
    tx: Dict,
    config,
) -> None:
    address = tx.get("address")
    if not address:
        return
    stmt = select(DepositAddress).where(
        DepositAddress.address == address,
        DepositAddress.currency_symbol == currency_symbol,
    )
    result = await session.exec(stmt)
    deposit_address = result.first()
    if not deposit_address:
        return

    amount = Decimal(str(tx.get("amount", 0)))
    if amount < config.min_deposit:
        return

    tx_hash = tx.get("txid")
    vout_index = tx.get("vout")
    if vout_index is None:
        # Litecoin MWEB receives carry no "vout". Deposits are keyed on
        # (txid, vout), so defaulting to 0 could fold several outputs into one
        # deposit. txwtf only hands out bech32 deposit addresses, so this is
        # not expected to happen; skip loudly rather than mis-credit.
        logger.warning(
            "Skipping %s receive %s to %s: no vout (MWEB output?)",
            currency_symbol,
            tx_hash,
            address,
        )
        return
    stmt = select(ExternalDeposit).where(
        ExternalDeposit.tx_hash == tx_hash,
        ExternalDeposit.vout_index == vout_index,
    )
    result = await session.exec(stmt)
    deposit = result.first()
    if not deposit:
        deposit = ExternalDeposit(
            user_id=deposit_address.user_id,
            deposit_address_id=deposit_address.id,
            currency_symbol=currency_symbol,
            tx_hash=tx_hash,
            vout_index=vout_index,
            amount=amount,
            confirmations=tx.get("confirmations", 0),
            required_confirmations=config.required_confirmations,
            status=DepositStatus.PENDING_CONFIRMATION,
        )
        session.add(deposit)
        await session.commit()
        await session.refresh(deposit)
        await create_notification(
            session,
            deposit.user_id,
            NotificationType.DEPOSIT_DETECTED,
            f"Deposit of {amount} {currency_symbol} detected.",
            related_id=deposit.id,
            related_type="external_deposit",
        )
        await session.commit()
    else:
        updated = False
        confirmations = tx.get("confirmations")
        if confirmations is not None and confirmations > deposit.confirmations:
            deposit.confirmations = confirmations
            updated = True
        if tx.get("blockhash") and not deposit.block_hash:
            deposit.block_hash = tx["blockhash"]
            # Dogecoin Core 1.14 reports no blockheight; it stays None there.
            deposit.block_height = tx.get("blockheight")
            updated = True
        if updated:
            session.add(deposit)
            await session.commit()


async def update_deposit_confirmations(
    session: AsyncSession,
    currency_symbol: str,
    rpc,
) -> None:
    """Refresh confirmation counts and credit eligible deposits."""

    stmt = select(ExternalDeposit).where(
        ExternalDeposit.currency_symbol == currency_symbol,
        ExternalDeposit.status != DepositStatus.CREDITED,
    )
    result = await session.exec(stmt)
    deposits = result.all()
    for deposit in deposits:
        try:
            tx = await rpc.get_transaction(deposit.tx_hash, include_watchonly=True)
        except WalletError as exc:
            deposit.error_message = str(exc)
            session.add(deposit)
            await session.commit()
            continue
        confirmations = tx.get("confirmations", 0)
        changed = confirmations != deposit.confirmations
        deposit.confirmations = confirmations
        if (
            confirmations >= deposit.required_confirmations
            and deposit.status == DepositStatus.PENDING_CONFIRMATION
        ):
            deposit.status = DepositStatus.CONFIRMED
            deposit.confirmed_at = _utcnow()
            changed = True
            await create_notification(
                session,
                deposit.user_id,
                NotificationType.DEPOSIT_CONFIRMED,
                f"Deposit of {deposit.amount} {currency_symbol} confirmed.",
                related_id=deposit.id,
                related_type="external_deposit",
            )
        if deposit.status == DepositStatus.CONFIRMED:
            await credit_confirmed_deposit(session, deposit)
            changed = True
        if changed:
            session.add(deposit)
            await session.commit()


async def credit_confirmed_deposit(
    session: AsyncSession, deposit: ExternalDeposit
) -> None:
    """Issue internal currency for a confirmed deposit."""

    if deposit.status == DepositStatus.CREDITED:
        return

    bank = Bank(session)
    user_account_id = await _get_or_create_user_account(session, deposit.user_id)
    bank_account_id = await bank.get_bank_account_id()
    await bank.transfer(
        bank_account_id,
        user_account_id,
        deposit.amount,
        deposit.currency_symbol,
    )
    deposit.status = DepositStatus.CREDITED
    deposit.credited_at = _utcnow()
    deposit.credited_account_id = user_account_id
    session.add(deposit)
    await session.commit()
    await create_notification(
        session,
        deposit.user_id,
        NotificationType.DEPOSIT_CREDITED,
        f"Deposit of {deposit.amount} {deposit.currency_symbol} credited.",
        related_id=deposit.id,
        related_type="external_deposit",
    )
    await session.commit()


async def _get_or_create_user_account(session: AsyncSession, user_id: int) -> int:
    stmt = select(BankAccount).where(BankAccount.user_id == user_id).limit(1)
    result = await session.exec(stmt)
    account = result.first()
    if account:
        return account.id
    account = BankAccount(user_id=user_id, name=f"user{user_id}", enabled=True)
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return account.id
