"""Withdrawal handling for external wallets."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import update
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.bank import Bank
from txwtf.core.codes import ErrorCode
from txwtf.core.email import EmailService
from txwtf.core.errors import WalletError, WalletRPCUnavailable
from txwtf.core.model import (
    EmailVerificationPurpose,
    ExternalWithdrawal,
    NotificationType,
    UserWalletSettings,
    WithdrawalStatus,
)
from txwtf.core.notification import create_notification

from . import get_wallet_config, get_rpc_client, select_wallet_endpoint
from .fees import estimate_withdrawal_fee

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    """Return a timezone-naive UTC timestamp for DB columns without tz info."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def get_user_wallet_settings(
    session: AsyncSession,
    user_id: int,
    currency_symbol: str,
) -> UserWalletSettings:
    stmt = select(UserWalletSettings).where(
        UserWalletSettings.user_id == user_id,
        UserWalletSettings.currency_symbol == currency_symbol,
    )
    result = await session.exec(stmt)
    settings = result.first()
    if settings:
        return settings
    settings = UserWalletSettings(user_id=user_id, currency_symbol=currency_symbol)
    session.add(settings)
    await session.commit()
    await session.refresh(settings)
    return settings


async def create_withdrawal_request(
    session: AsyncSession,
    user_id: int,
    account_id: int,
    currency_symbol: str,
    to_address: str,
    amount: Decimal,
    *,
    user_fee_rate: Optional[Decimal] = None,
) -> ExternalWithdrawal:
    config = await get_wallet_config(session, currency_symbol)
    if not config.enabled:
        raise WalletError(
            ErrorCode.WalletDisabled, f"Withdrawals for {currency_symbol} disabled"
        )
    if amount < config.min_withdrawal:
        raise WalletError(ErrorCode.WalletMinAmount, "Amount below minimum withdrawal")
    if config.max_withdrawal > 0 and amount > config.max_withdrawal:
        raise WalletError(
            ErrorCode.WalletMaxAmount, "Amount exceeds maximum withdrawal"
        )

    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        validation = await rpc.validate_address(to_address)
        if not validation.get("isvalid"):
            raise WalletError(
                ErrorCode.WalletAddressInvalid, "Invalid destination address"
            )

    network_fee = await estimate_withdrawal_fee(session, currency_symbol, user_fee_rate)
    total_deducted = amount + network_fee

    bank = Bank(session)
    balance = await bank.balance(account_id, currency_symbol)
    if balance < total_deducted:
        raise WalletError(
            ErrorCode.WalletInsufficientBalance,
            f"Insufficient balance. Need {total_deducted}, have {balance}",
        )

    user_settings = await get_user_wallet_settings(session, user_id, currency_symbol)
    threshold = min(
        user_settings.auto_approve_threshold, config.system_auto_approve_threshold
    )
    requires_2fa = (
        user_settings.require_2fa_for_withdrawals
        or config.verification_required_for_withdrawals
    )

    if amount <= threshold and not requires_2fa:
        status = WithdrawalStatus.APPROVED
        auto_approved = True
    elif requires_2fa:
        status = WithdrawalStatus.PENDING_2FA
        auto_approved = False
    else:
        status = WithdrawalStatus.PENDING_APPROVAL
        auto_approved = False

    withdrawal = ExternalWithdrawal(
        user_id=user_id,
        account_id=account_id,
        currency_symbol=currency_symbol,
        to_address=to_address,
        amount=amount,
        network_fee=network_fee,
        total_deducted=total_deducted,
        estimated_fee_rate=network_fee,
        user_fee_override=user_fee_rate,
        status=status,
        auto_approved=auto_approved,
        requires_2fa=requires_2fa,
    )
    session.add(withdrawal)
    await session.commit()
    await session.refresh(withdrawal)

    await create_notification(
        session,
        user_id,
        NotificationType.WITHDRAWAL_PENDING,
        f"Withdrawal of {amount} {currency_symbol} queued.",
        related_id=withdrawal.id,
        related_type="external_withdrawal",
    )
    await session.commit()

    if requires_2fa and not auto_approved:
        email_service = EmailService(session)
        verification, _ = await email_service.send_verification_email(
            user_id,
            EmailVerificationPurpose.WITHDRAWAL_2FA,
            related_id=withdrawal.id,
            related_type="withdrawal",
        )
        withdrawal.twofa_code_id = verification.id
        session.add(withdrawal)
        await session.commit()

    if auto_approved:
        withdrawal.approved_at = _utcnow()
        session.add(withdrawal)
        await session.commit()
        await process_approved_withdrawal(session, withdrawal)

    return withdrawal


async def verify_withdrawal_2fa(
    session: AsyncSession,
    withdrawal_id: int,
    user_id: int,
    code: str,
) -> ExternalWithdrawal:
    withdrawal = await session.get(ExternalWithdrawal, withdrawal_id)
    if not withdrawal or withdrawal.user_id != user_id:
        raise WalletError(ErrorCode.InvalidInput, "Withdrawal not found")
    if withdrawal.status != WithdrawalStatus.PENDING_2FA:
        raise WalletError(
            ErrorCode.WalletApprovalRequired, "Withdrawal not awaiting 2FA"
        )

    email_service = EmailService(session)
    await email_service.verify_code(
        user_id,
        code,
        EmailVerificationPurpose.WITHDRAWAL_2FA,
        related_id=withdrawal.id,
    )
    withdrawal.twofa_verified = True
    withdrawal.status = WithdrawalStatus.APPROVED
    withdrawal.approved_at = _utcnow()
    session.add(withdrawal)
    await session.commit()
    await process_approved_withdrawal(session, withdrawal)
    return withdrawal


async def approve_withdrawal(
    session: AsyncSession,
    withdrawal_id: int,
    approver_user_id: int,
) -> ExternalWithdrawal:
    withdrawal = await session.get(ExternalWithdrawal, withdrawal_id)
    if not withdrawal:
        raise WalletError(ErrorCode.InvalidInput, "Withdrawal not found")
    if withdrawal.status not in (
        WithdrawalStatus.PENDING_APPROVAL,
        WithdrawalStatus.PENDING_2FA,
    ):
        raise WalletError(
            ErrorCode.WalletApprovalRequired, "Withdrawal not pending approval"
        )
    withdrawal.status = WithdrawalStatus.APPROVED
    withdrawal.approved_by_user_id = approver_user_id
    withdrawal.approved_at = _utcnow()
    session.add(withdrawal)
    await session.commit()
    await process_approved_withdrawal(session, withdrawal)
    return withdrawal


async def reject_withdrawal(
    session: AsyncSession, withdrawal_id: int, approver_user_id: int
) -> ExternalWithdrawal:
    withdrawal = await session.get(ExternalWithdrawal, withdrawal_id)
    if not withdrawal:
        raise WalletError(ErrorCode.InvalidInput, "Withdrawal not found")
    if withdrawal.status not in (
        WithdrawalStatus.PENDING_APPROVAL,
        WithdrawalStatus.PENDING_2FA,
    ):
        raise WalletError(
            ErrorCode.WalletApprovalRequired,
            "Cannot reject withdrawal in current state",
        )
    withdrawal.status = WithdrawalStatus.REJECTED
    withdrawal.approved_by_user_id = approver_user_id
    withdrawal.cancelled_at = _utcnow()
    session.add(withdrawal)
    await session.commit()
    await create_notification(
        session,
        withdrawal.user_id,
        NotificationType.WITHDRAWAL_PENDING,
        "Withdrawal request rejected",
        related_id=withdrawal.id,
        related_type="external_withdrawal",
    )
    await session.commit()
    return withdrawal


async def cancel_withdrawal(
    session: AsyncSession, withdrawal_id: int, user_id: int
) -> ExternalWithdrawal:
    withdrawal = await session.get(ExternalWithdrawal, withdrawal_id)
    if not withdrawal or withdrawal.user_id != user_id:
        raise WalletError(ErrorCode.InvalidInput, "Withdrawal not found")
    if withdrawal.status not in (
        WithdrawalStatus.PENDING_APPROVAL,
        WithdrawalStatus.PENDING_2FA,
    ):
        raise WalletError(
            ErrorCode.WalletApprovalRequired, "Cannot cancel once processing"
        )
    withdrawal.status = WithdrawalStatus.CANCELLED
    withdrawal.cancelled_at = _utcnow()
    session.add(withdrawal)
    await session.commit()
    await create_notification(
        session,
        user_id,
        NotificationType.WITHDRAWAL_PENDING,
        "Withdrawal cancelled",
        related_id=withdrawal.id,
        related_type="external_withdrawal",
    )
    await session.commit()
    return withdrawal


async def _refund_withdrawal_debit(
    session: AsyncSession,
    bank: Bank,
    bank_account_id: int,
    withdrawal: ExternalWithdrawal,
) -> bool:
    """Reverse the user -> __bank__ debit for a withdrawal that failed to
    broadcast, returning ``total_deducted`` to the user's account.

    Runs under ``escrow_context`` so the transfer out of the system
    ``__bank__`` account always has permission regardless of the caller's
    session. Because the refund only ever moves ``__bank__`` back to the state
    it held before the debit and credits the user (which can never breach a
    balance limit), it is inherently balance-safe. Returns ``True`` on success.
    On the rare infrastructure-level failure it logs loudly, rolls the session
    back to a clean state, and returns ``False`` so the caller can still record
    a terminal FAILED state instead of leaving the row stuck in PROCESSING.
    """
    from txwtf.core.mkt import escrow_context

    try:
        async with escrow_context(session):
            await bank.transfer(
                bank_account_id,
                withdrawal.account_id,
                withdrawal.total_deducted,
                withdrawal.currency_symbol,
            )
        return True
    except Exception:
        logger.exception(
            "CRITICAL: refund of failed withdrawal id=%s (%s %s) did not "
            "complete; funds may be stranded in __bank__ and require manual "
            "reconciliation",
            withdrawal.id,
            withdrawal.total_deducted,
            withdrawal.currency_symbol,
        )
        try:
            await session.rollback()
        except Exception:
            logger.exception(
                "rollback after failed withdrawal refund (id=%s) also failed",
                withdrawal.id,
            )
        return False


async def process_approved_withdrawal(
    session: AsyncSession, withdrawal: ExternalWithdrawal
) -> None:
    # Only an APPROVED withdrawal may be processed. PROCESSING is
    # intentionally *not* accepted here: a withdrawal that is already
    # PROCESSING has been claimed by another worker, and re-admitting it
    # would double-debit and double-broadcast.
    if withdrawal.status != WithdrawalStatus.APPROVED:
        return

    # Atomically claim the row: flip APPROVED -> PROCESSING in a single
    # conditional UPDATE and only proceed if exactly one row changed. This
    # serializes concurrent processors (inline auto-approval + the batch job,
    # or two batch workers) without relying on a read-then-write check, so a
    # withdrawal is never debited or broadcast twice.
    claim = (
        update(ExternalWithdrawal)
        .where(
            ExternalWithdrawal.id == withdrawal.id,
            ExternalWithdrawal.status == WithdrawalStatus.APPROVED,
        )
        .values(status=WithdrawalStatus.PROCESSING)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(claim)
    if result.rowcount != 1:
        # Someone else already claimed it (or it is no longer APPROVED). The
        # UPDATE matched no rows, so there is nothing pending to roll back;
        # return without touching the session (rolling back here would expire
        # sibling rows the batch job is still iterating over).
        return
    await session.commit()
    await session.refresh(withdrawal)

    bank = Bank(session)
    bank_account_id = await bank.get_bank_account_id()

    # Debit the user into __bank__. If this fails no funds have moved, so
    # there is nothing to refund — mark FAILED (terminal) and re-raise so the
    # claimed row is not left stuck in PROCESSING.
    try:
        await bank.transfer(
            withdrawal.account_id,
            bank_account_id,
            withdrawal.total_deducted,
            withdrawal.currency_symbol,
        )
    except Exception as exc:
        withdrawal.status = WithdrawalStatus.FAILED
        withdrawal.error_message = f"debit failed: {exc}"
        session.add(withdrawal)
        await session.commit()
        raise

    await create_notification(
        session,
        withdrawal.user_id,
        NotificationType.WITHDRAWAL_APPROVED,
        f"Withdrawal of {withdrawal.amount} {withdrawal.currency_symbol} approved.",
        related_id=withdrawal.id,
        related_type="external_withdrawal",
    )
    await session.commit()

    config = await get_wallet_config(session, withdrawal.currency_symbol)
    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        try:
            tx_hash = await rpc.send_to_address(
                withdrawal.to_address,
                withdrawal.amount,
                subtract_fee=False,
            )
        except Exception as exc:
            # The user was already debited above. Whether it is SAFE to refund
            # depends on whether the transaction was actually broadcast:
            #
            #  * A node-returned RPC error (plain WalletError, NOT
            #    WalletRPCUnavailable) means the node REJECTED the request
            #    (bad address, insufficient funds, fee too high, ...) BEFORE it
            #    created/broadcast anything — so the debit can be safely
            #    reversed. This is the common failure and fixes the original
            #    confiscation bug.
            #
            #  * A transport failure / timeout (WalletRPCUnavailable) or any
            #    other exception is AMBIGUOUS: `sendtoaddress` broadcasts the tx
            #    BEFORE returning the txid, so on a timeout/connection-reset the
            #    tx may already be on-chain. Auto-refunding here would risk a
            #    DOUBLE-SPEND (user credited back AND the coins leave the hot
            #    wallet). So we must NOT refund; the withdrawal is left FAILED
            #    with a clear marker for reconciliation / manual review.
            node_rejected = isinstance(exc, WalletError) and not isinstance(
                exc, WalletRPCUnavailable
            )
            if node_rejected:
                refunded = await _refund_withdrawal_debit(
                    session, bank, bank_account_id, withdrawal
                )
                # Re-load in case the refund path rolled the session back.
                fresh = await session.get(ExternalWithdrawal, withdrawal.id)
                if fresh is not None:
                    withdrawal = fresh
                withdrawal.status = WithdrawalStatus.FAILED
                withdrawal.error_message = (
                    f"broadcast rejected by node: {exc}"
                    if refunded
                    else f"broadcast rejected by node: {exc} "
                    "(automatic refund failed; manual reconciliation required)"
                )
            else:
                # Broadcast status UNKNOWN — do NOT auto-refund (double-spend
                # risk). TODO(security): reconciliation (update_withdrawal_
                # confirmations) should check whether a tx to withdrawal.to_
                # address for this amount reached the chain and either finalize
                # it (BROADCAST) or, after a safe no-tx window, refund; until
                # then the debit is intentionally held.
                logger.critical(
                    "Withdrawal %s: broadcast status UNKNOWN after RPC failure "
                    "(%s). NOT auto-refunding to avoid a double-spend; requires "
                    "reconciliation to confirm whether the tx reached the chain "
                    "before crediting the user.",
                    withdrawal.id,
                    exc,
                )
                fresh = await session.get(ExternalWithdrawal, withdrawal.id)
                if fresh is not None:
                    withdrawal = fresh
                withdrawal.status = WithdrawalStatus.FAILED
                withdrawal.error_message = (
                    f"broadcast status unknown ({exc}); NOT auto-refunded to "
                    "avoid double-spend — awaiting reconciliation / manual review"
                )
            session.add(withdrawal)
            await session.commit()
            raise
    withdrawal.tx_hash = tx_hash
    withdrawal.status = WithdrawalStatus.BROADCAST
    withdrawal.broadcast_at = _utcnow()
    session.add(withdrawal)
    await session.commit()

    await create_notification(
        session,
        withdrawal.user_id,
        NotificationType.WITHDRAWAL_BROADCAST,
        f"Withdrawal of {withdrawal.amount} {withdrawal.currency_symbol} broadcast.",
        related_id=withdrawal.id,
        related_type="external_withdrawal",
    )
    await session.commit()


async def update_withdrawal_confirmations(
    session: AsyncSession, currency_symbol: str
) -> None:
    config = await get_wallet_config(session, currency_symbol, require_enabled=False)
    if not config.enabled:
        return
    endpoint = await select_wallet_endpoint(session, config)

    async with get_rpc_client(config, endpoint) as rpc:
        stmt = select(ExternalWithdrawal).where(
            ExternalWithdrawal.currency_symbol == currency_symbol,
            ExternalWithdrawal.status == WithdrawalStatus.BROADCAST,
        )
        result = await session.exec(stmt)
        withdrawals = result.all()
        for withdrawal in withdrawals:
            tx = await rpc.get_transaction(withdrawal.tx_hash, include_watchonly=True)
            confirmations = tx.get("confirmations", 0)
            withdrawal.confirmations = confirmations
            if confirmations >= config.required_confirmations:
                withdrawal.status = WithdrawalStatus.CONFIRMED
                withdrawal.confirmed_at = _utcnow()
                await create_notification(
                    session,
                    withdrawal.user_id,
                    NotificationType.WITHDRAWAL_CONFIRMED,
                    f"Withdrawal of {withdrawal.amount} {currency_symbol} confirmed.",
                    related_id=withdrawal.id,
                    related_type="external_withdrawal",
                )
            session.add(withdrawal)
        await session.commit()
