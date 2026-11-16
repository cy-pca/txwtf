"""
Loan module for TXWTF banking system.

This module provides peer-to-peer lending functionality with support for:
- Loan offers: Lenders can create offers with terms (principal, rate, duration)
- Collateralized loans: Optional collateral held in escrow during loan term
- Interest calculation: Simple or compound interest with configurable periods
- Payment tracking: Track payments with principal/interest breakdown
- Default handling: Automatic default detection with collateral liquidation

Permission model follows the existing AsUser/AsGroup/Admin pattern:
- AsUser: Operate on own loans (borrow/lend)
- AsGroup: Operate on loans for users in groups where current user is admin
- Admin: Operate on any loan in the system
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext
from enum import IntEnum
from typing import List, Optional, Dict, Any

from sqlalchemy import update
from sqlmodel import select, col
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.bank import Bank
from txwtf.core.model import Loan, LoanOffer, LoanPayment, BankAccount, User
from txwtf.core.errors import LoanError
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core import authorize_database_session, _is_user_group_admin_of
from txwtf.core.mkt import escrow_context
from txwtf.core.events import emit_loan_event, EventType
from txwtf.core.notification import (
    notify_loan_offer_submitted,
    notify_loan_offer_accepted,
    notify_loan_offer_cancelled,
    notify_loan_request_submitted,
    notify_loan_request_accepted,
)


class InterestType(IntEnum):
    """Interest calculation method."""

    SIMPLE = 1
    COMPOUND = 2


class LoanStatus(IntEnum):
    """Status of a loan."""

    PENDING = 1  # Loan accepted but not yet funded
    ACTIVE = 2  # Loan is active and accruing interest
    PAID_OFF = 3  # Loan fully repaid
    DEFAULTED = 4  # Borrower defaulted
    CANCELLED = 5  # Loan cancelled before funding


class LoanOfferStatus(IntEnum):
    """Status of a loan offer."""

    OPEN = 1  # Offer is available for acceptance
    ACCEPTED = 2  # Offer accepted, loan created
    CANCELLED = 3  # Offer cancelled by lender
    EXPIRED = 4  # Offer expired


# Escrow account for loan collateral
LOAN_ESCROW_ACCOUNT_NAME = "__loan_escrow__"


class LoanService:
    """
    Service class for loan operations.

    Similar to Bank and Market classes, this wraps database operations
    with permission checks and business logic.
    """

    def __init__(self, bank: Bank):
        """
        Initialize loan service with a Bank instance.

        Args:
            bank: Bank instance for currency transfers
        """
        self._bank = bank
        self._session = bank._session

    async def _get_loan_escrow_account_id(self) -> int:
        """Get or create the loan escrow account."""
        return await self._bank.account(LOAN_ESCROW_ACCOUNT_NAME)

    async def _get_user_account_id(self, user_id: int) -> int:
        """Get the bank account ID for a user."""
        user = await self._session.get(User, user_id)
        if not user:
            raise LoanError(ErrorCode.LoanInvalidUser, f"User {user_id} does not exist")
        return await self._bank.account(user.username)

    async def _check_loan_access(
        self, loan: "Loan", require_borrower: bool = False, require_lender: bool = False
    ) -> None:
        """
        Check if current user has access to a loan.

        Permission hierarchy (tries in order):
        1. Admin permission (full access)
        2. AsGroup permission (access to loans in admin's groups)
        3. AsUser permission (access to own loans only)
        """
        current_user_id = getattr(self._session, "__user_id", None)
        if current_user_id is None:
            return  # No user context, allow access

        # Root users always have access
        if current_user_id in (0, 1):
            return

        # Check if user is borrower or lender
        is_borrower = loan.borrower_user_id == current_user_id
        is_lender = loan.lender_user_id == current_user_id

        if require_borrower and not is_borrower:
            raise LoanError(
                ErrorCode.LoanAccessDenied, "Only the borrower can perform this action"
            )

        if require_lender and not is_lender:
            raise LoanError(
                ErrorCode.LoanAccessDenied, "Only the lender can perform this action"
            )

        # If user is participant, they have access
        if is_borrower or is_lender:
            return

        # Check group admin access
        borrower_in_group = await _is_user_group_admin_of(
            self._session, current_user_id, loan.borrower_user_id
        )
        lender_in_group = await _is_user_group_admin_of(
            self._session, current_user_id, loan.lender_user_id
        )

        if borrower_in_group or lender_in_group:
            return

        # No access
        raise LoanError(ErrorCode.LoanAccessDenied, "Access denied to this loan")

    # =========================================================================
    # Loan Offer Operations
    # =========================================================================

    async def create_offer(
        self,
        currency_symbol: str,
        principal_amount: Decimal,
        interest_rate: Decimal,
        term_days: int,
        interest_type: InterestType = InterestType.SIMPLE,
        compound_period_days: int = 30,
        min_collateral_amount: Decimal = Decimal("0"),
        collateral_currency_symbol: Optional[str] = None,
        description: str = "",
        expires_at: Optional[datetime] = None,
    ) -> LoanOffer:
        """
        Create a loan offer as a lender.

        The lender specifies terms and waits for a borrower to accept.
        Funds are held in escrow only when the offer is accepted.

        Args:
            currency_symbol: Currency to lend
            principal_amount: Amount to lend
            interest_rate: Annual interest rate as decimal (e.g., 0.05 for 5%)
            term_days: Loan duration in days
            interest_type: SIMPLE or COMPOUND interest calculation
            compound_period_days: For compound interest, period between compounding
            min_collateral_amount: Minimum collateral amount in collateral currency units
            collateral_currency_symbol: Required currency for collateral (None = same as principal)
            description: Optional description of the offer
            expires_at: When the offer expires (None = never)

        Returns:
            The created LoanOffer

        Permission: LoanOfferCreate or LoanOfferCreateAsUser
        """
        await authorize_database_session(
            self._session, PermissionCode.LoanOfferCreateAsUser
        )

        if principal_amount <= 0:
            raise LoanError(
                ErrorCode.LoanInvalidAmount, "Principal amount must be positive"
            )

        if interest_rate < 0:
            raise LoanError(
                ErrorCode.LoanInvalidRate, "Interest rate cannot be negative"
            )

        if term_days <= 0:
            raise LoanError(
                ErrorCode.LoanInvalidTerm, "Loan term must be at least 1 day"
            )

        if min_collateral_amount < 0:
            raise LoanError(
                ErrorCode.LoanInvalidCollateral, "Collateral amount cannot be negative"
            )

        # Validate currencies exist
        currency_id = await self._bank._get_currency_id_by_symbol(currency_symbol)
        collateral_currency_id = None
        if collateral_currency_symbol:
            collateral_currency_id = await self._bank._get_currency_id_by_symbol(
                collateral_currency_symbol
            )

        current_user_id = getattr(self._session, "__user_id", 1)
        lender_account_id = await self._get_user_account_id(current_user_id)

        # Check lender has sufficient balance
        balance = await self._bank._get_balance(lender_account_id, currency_symbol)
        if balance < principal_amount:
            raise LoanError(
                ErrorCode.LoanInsufficientFunds,
                f"Insufficient balance. Have {balance}, need {principal_amount}",
            )

        offer = LoanOffer(
            lender_user_id=current_user_id,
            lender_account_id=lender_account_id,
            currency_id=currency_id,
            principal_amount=principal_amount,
            interest_rate=interest_rate,
            term_days=term_days,
            interest_type=int(interest_type),
            compound_period_days=compound_period_days,
            min_collateral_amount=min_collateral_amount,
            collateral_currency_id=collateral_currency_id or currency_id,
            description=description,
            status=int(LoanOfferStatus.OPEN),
            expires_at=expires_at,
        )

        self._session.add(offer)
        await self._session.commit()
        await self._session.refresh(offer)

        # Emit loan offer created event
        await emit_loan_event(
            EventType.LOAN_OFFER_CREATED,
            user_id=current_user_id,
            data={
                "offer_id": offer.id,
                "currency": currency_symbol,
                "principal": str(principal_amount),
                "interest_rate": str(interest_rate),
                "term_days": term_days,
            },
        )

        # Create notification for loan offer submitted
        await notify_loan_offer_submitted(
            session=self._session,
            user_id=current_user_id,
            offer_id=offer.id,
            principal=str(principal_amount),
            currency=currency_symbol,
            interest_rate=str(interest_rate * 100),  # Convert to percentage
            term_days=term_days,
        )

        return offer

    async def cancel_offer(self, offer_id: int) -> LoanOffer:
        """
        Cancel a loan offer.

        Can only be cancelled if status is OPEN.

        Args:
            offer_id: ID of the offer to cancel

        Returns:
            The updated LoanOffer

        Permission: LoanOfferCancel or LoanOfferCancelAsUser (own offers)
        """
        offer = await self._session.get(LoanOffer, offer_id)
        if not offer:
            raise LoanError(
                ErrorCode.LoanOfferNotFound, f"Loan offer {offer_id} not found"
            )

        # Check permission - must be lender or admin
        current_user_id = getattr(self._session, "__user_id", None)
        if current_user_id and current_user_id not in (0, 1):
            if offer.lender_user_id != current_user_id:
                # Check if admin
                await authorize_database_session(
                    self._session, PermissionCode.LoanOfferCancel
                )

        if offer.status != LoanOfferStatus.OPEN:
            raise LoanError(
                ErrorCode.LoanOfferInvalidStatus,
                f"Cannot cancel offer with status {offer.status}",
            )

        offer.status = int(LoanOfferStatus.CANCELLED)
        await self._session.commit()
        await self._session.refresh(offer)

        # Create notification for loan offer cancelled
        currency_symbol = await self._bank.currency_symbol(offer.currency_id)
        await notify_loan_offer_cancelled(
            session=self._session,
            user_id=offer.lender_user_id,
            offer_id=offer.id,
            principal=str(offer.principal_amount),
            currency=currency_symbol,
        )

        return offer

    async def list_offers(
        self,
        currency_symbol: Optional[str] = None,
        lender_user_id: Optional[int] = None,
        status: Optional[LoanOfferStatus] = LoanOfferStatus.OPEN,
        min_principal: Optional[Decimal] = None,
        max_principal: Optional[Decimal] = None,
        max_interest_rate: Optional[Decimal] = None,
        limit: int = 50,
        offset: int = 0,
    ) -> List[LoanOffer]:
        """
        List loan offers with optional filters.

        Args:
            currency_symbol: Filter by currency
            lender_user_id: Filter by lender
            status: Filter by status (default: OPEN)
            min_principal: Minimum principal amount
            max_principal: Maximum principal amount
            max_interest_rate: Maximum interest rate
            limit: Max results to return
            offset: Results offset for pagination

        Returns:
            List of matching LoanOffers

        Permission: LoanOfferList or LoanOfferListAsUser
        """
        await authorize_database_session(
            self._session, PermissionCode.LoanOfferListAsUser
        )

        stmt = select(LoanOffer)

        if currency_symbol:
            currency_id = await self._bank._get_currency_id_by_symbol(currency_symbol)
            stmt = stmt.where(LoanOffer.currency_id == currency_id)

        if lender_user_id is not None:
            stmt = stmt.where(LoanOffer.lender_user_id == lender_user_id)

        if status is not None:
            stmt = stmt.where(LoanOffer.status == int(status))

        if min_principal is not None:
            stmt = stmt.where(LoanOffer.principal_amount >= min_principal)

        if max_principal is not None:
            stmt = stmt.where(LoanOffer.principal_amount <= max_principal)

        if max_interest_rate is not None:
            stmt = stmt.where(LoanOffer.interest_rate <= max_interest_rate)

        # Filter expired offers
        now = datetime.now(timezone.utc)
        stmt = stmt.where((LoanOffer.expires_at == None) | (LoanOffer.expires_at > now))

        stmt = stmt.order_by(LoanOffer.created_at.desc())
        stmt = stmt.offset(offset).limit(max(1, min(limit, 1000)))

        result = await self._session.exec(stmt)
        return result.all()

    async def accept_offer(
        self, offer_id: int, collateral_amount: Optional[Decimal] = None
    ) -> "Loan":
        """
        Accept a loan offer as a borrower.

        This creates a loan and:
        1. Transfers principal from lender to borrower
        2. If collateral required, transfers collateral to escrow

        Args:
            offer_id: ID of the offer to accept
            collateral_amount: Amount of collateral to provide (must meet minimum)

        Returns:
            The created Loan

        Permission: LoanAcceptOffer or LoanAcceptOfferAsUser
        """
        await authorize_database_session(
            self._session, PermissionCode.LoanAcceptOfferAsUser
        )

        offer = await self._session.get(LoanOffer, offer_id)
        if not offer:
            raise LoanError(
                ErrorCode.LoanOfferNotFound, f"Loan offer {offer_id} not found"
            )

        if offer.status != LoanOfferStatus.OPEN:
            raise LoanError(
                ErrorCode.LoanOfferInvalidStatus, f"Offer is not open for acceptance"
            )

        # Check if expired
        if offer.expires_at and offer.expires_at < datetime.now(timezone.utc):
            offer.status = int(LoanOfferStatus.EXPIRED)
            await self._session.commit()
            raise LoanError(ErrorCode.LoanOfferExpired, "This offer has expired")

        current_user_id = getattr(self._session, "__user_id", 1)

        # Can't accept your own offer
        if offer.lender_user_id == current_user_id:
            raise LoanError(ErrorCode.LoanSelfLoan, "Cannot accept your own loan offer")

        borrower_account_id = await self._get_user_account_id(current_user_id)

        # Get currency symbols
        currency_symbol = await self._bank.currency_symbol(offer.currency_id)
        collateral_currency_symbol = await self._bank.currency_symbol(
            offer.collateral_currency_id
        )

        # Check minimum collateral
        min_collateral = offer.min_collateral_amount

        if min_collateral > 0:
            if collateral_amount is None or collateral_amount < min_collateral:
                raise LoanError(
                    ErrorCode.LoanInsufficientCollateral,
                    f"Minimum collateral required: {min_collateral} {collateral_currency_symbol}",
                )

        collateral_amount = collateral_amount or Decimal("0")

        # Check borrower has collateral
        if collateral_amount > 0:
            borrower_collateral_balance = await self._bank._get_balance(
                borrower_account_id, collateral_currency_symbol
            )
            if borrower_collateral_balance < collateral_amount:
                raise LoanError(
                    ErrorCode.LoanInsufficientFunds, f"Insufficient collateral balance"
                )

        # Check lender still has funds
        lender_balance = await self._bank._get_balance(
            offer.lender_account_id, currency_symbol
        )
        if lender_balance < offer.principal_amount:
            raise LoanError(
                ErrorCode.LoanInsufficientFunds, "Lender no longer has sufficient funds"
            )

        escrow_account_id = await self._get_loan_escrow_account_id()

        # Calculate interest and total due
        total_interest = self._calculate_total_interest(
            offer.principal_amount,
            offer.interest_rate,
            offer.term_days,
            offer.interest_type,
            offer.compound_period_days,
        )

        now = datetime.now(timezone.utc)
        due_date = now + timedelta(days=offer.term_days)

        # Create the loan
        loan = Loan(
            offer_id=offer_id,
            borrower_user_id=current_user_id,
            borrower_account_id=borrower_account_id,
            lender_user_id=offer.lender_user_id,
            lender_account_id=offer.lender_account_id,
            currency_id=offer.currency_id,
            principal_amount=offer.principal_amount,
            interest_rate=offer.interest_rate,
            term_days=offer.term_days,
            interest_type=int(offer.interest_type),
            compound_period_days=offer.compound_period_days,
            collateral_currency_id=offer.collateral_currency_id,
            collateral_amount=collateral_amount,
            escrow_account_id=escrow_account_id,
            total_interest=total_interest,
            total_due=offer.principal_amount + total_interest,
            amount_paid=Decimal("0"),
            status=int(LoanStatus.ACTIVE),
            funded_at=now,
            due_at=due_date,
        )

        self._session.add(loan)

        # Atomically claim the offer OPEN -> ACCEPTED. This is a conditional
        # UPDATE gated on the offer still being OPEN: if a concurrent borrower
        # already accepted it, exactly one of the racing transactions changes a
        # row and the loser sees rowcount 0. Doing this in the same transaction
        # as the loan insert (committed together below) prevents two loans from
        # being created and funded against a single offer.
        claim = (
            update(LoanOffer)
            .where(
                LoanOffer.id == offer_id,
                LoanOffer.status == int(LoanOfferStatus.OPEN),
            )
            .values(status=int(LoanOfferStatus.ACCEPTED))
            .execution_options(synchronize_session=False)
        )
        result = await self._session.execute(claim)
        if result.rowcount != 1:
            # Another borrower claimed this offer first — discard the pending
            # loan insert and reject.
            await self._session.rollback()
            raise LoanError(
                ErrorCode.LoanOfferInvalidStatus,
                "Offer is no longer open for acceptance",
            )

        # Reflect the claimed status on the in-memory object (the conditional
        # UPDATE ran with synchronize_session=False).
        offer.status = int(LoanOfferStatus.ACCEPTED)

        await self._session.commit()
        await self._session.refresh(loan)

        # Use escrow context for internal transfers (similar to market operations)
        # This elevates permissions to allow cross-user transfers
        async with escrow_context(self._session):
            # Transfer principal from lender to borrower
            await self._bank.transfer(
                offer.lender_account_id,
                borrower_account_id,
                offer.principal_amount,
                currency_symbol,
            )

            # Transfer collateral to escrow if applicable
            if collateral_amount > 0:
                await self._bank.transfer(
                    borrower_account_id,
                    escrow_account_id,
                    collateral_amount,
                    collateral_currency_symbol,
                )

        await self._session.refresh(loan)

        # Emit loan funded event
        await emit_loan_event(
            EventType.LOAN_ACCEPTED,
            user_id=current_user_id,
            data={
                "loan_id": loan.id,
                "borrower_id": current_user_id,
                "lender_id": offer.lender_user_id,
                "principal": str(offer.principal_amount),
                "currency": currency_symbol,
            },
            target_user_ids=[offer.lender_user_id],
        )

        # Get usernames for notification messages
        borrower = await self._session.get(User, current_user_id)
        lender = await self._session.get(User, offer.lender_user_id)
        borrower_username = borrower.username if borrower else "Unknown"
        lender_username = lender.username if lender else "Unknown"

        # Notify the borrower (who accepted the offer)
        await notify_loan_request_submitted(
            session=self._session,
            user_id=current_user_id,
            loan_id=loan.id,
            principal=str(offer.principal_amount),
            currency=currency_symbol,
            lender_username=lender_username,
        )

        # Notify the lender (whose offer was accepted)
        await notify_loan_offer_accepted(
            session=self._session,
            user_id=offer.lender_user_id,
            offer_id=offer.id,
            loan_id=loan.id,
            borrower_username=borrower_username,
            principal=str(offer.principal_amount),
            currency=currency_symbol,
        )

        return loan

    # =========================================================================
    # Loan Operations
    # =========================================================================

    async def get_loan(self, loan_id: int) -> Loan:
        """
        Get a loan by ID.

        Permission: LoanGet, LoanGetAsGroup, or LoanGetAsUser
        """
        loan = await self._session.get(Loan, loan_id)
        if not loan:
            raise LoanError(ErrorCode.LoanNotFound, f"Loan {loan_id} not found")

        await self._check_loan_access(loan)
        return loan

    async def list_loans(
        self,
        borrower_user_id: Optional[int] = None,
        lender_user_id: Optional[int] = None,
        status: Optional[LoanStatus] = None,
        currency_symbol: Optional[str] = None,
        current_user_only: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> List[Loan]:
        """
        List loans with optional filters.

        Args:
            borrower_user_id: Filter by borrower
            lender_user_id: Filter by lender
            status: Filter by status
            currency_symbol: Filter by currency
            current_user_only: Only show loans where current user is participant
            limit: Max results
            offset: Pagination offset

        Returns:
            List of Loans

        Permission: LoanList, LoanListAsGroup, or LoanListAsUser
        """
        current_user_id = getattr(self._session, "__user_id", None)

        if current_user_only:
            await authorize_database_session(
                self._session, PermissionCode.LoanListAsUser
            )
        else:
            await authorize_database_session(self._session, PermissionCode.LoanList)

        stmt = select(Loan)

        if borrower_user_id is not None:
            stmt = stmt.where(Loan.borrower_user_id == borrower_user_id)

        if lender_user_id is not None:
            stmt = stmt.where(Loan.lender_user_id == lender_user_id)

        if status is not None:
            stmt = stmt.where(Loan.status == int(status))

        if currency_symbol:
            currency_id = await self._bank._get_currency_id_by_symbol(currency_symbol)
            stmt = stmt.where(Loan.currency_id == currency_id)

        if current_user_only and current_user_id:
            stmt = stmt.where(
                (Loan.borrower_user_id == current_user_id)
                | (Loan.lender_user_id == current_user_id)
            )

        stmt = stmt.order_by(Loan.created_at.desc())
        stmt = stmt.offset(offset).limit(max(1, min(limit, 1000)))

        result = await self._session.exec(stmt)
        return result.all()

    async def make_payment(self, loan_id: int, amount: Decimal) -> LoanPayment:
        """
        Make a payment on a loan.

        Payment is applied first to accrued interest, then to principal.
        If payment covers total remaining balance, loan is marked as PAID_OFF
        and collateral is released.

        Args:
            loan_id: ID of the loan
            amount: Payment amount

        Returns:
            The LoanPayment record

        Permission: Must be the borrower or have admin permission
        """
        loan = await self._session.get(Loan, loan_id)
        if not loan:
            raise LoanError(ErrorCode.LoanNotFound, f"Loan {loan_id} not found")

        await self._check_loan_access(loan, require_borrower=True)

        if loan.status != LoanStatus.ACTIVE:
            raise LoanError(
                ErrorCode.LoanInvalidStatus,
                f"Cannot make payment on loan with status {loan.status}",
            )

        if amount <= 0:
            raise LoanError(
                ErrorCode.LoanInvalidAmount, "Payment amount must be positive"
            )

        currency_symbol = await self._bank.currency_symbol(loan.currency_id)

        # Check borrower has funds
        balance = await self._bank._get_balance(
            loan.borrower_account_id, currency_symbol
        )
        if balance < amount:
            raise LoanError(
                ErrorCode.LoanInsufficientFunds, f"Insufficient balance for payment"
            )

        # Calculate remaining balance
        remaining = loan.total_due - loan.amount_paid

        # Cap payment at remaining balance
        actual_payment = min(amount, remaining)

        # Calculate interest/principal split
        # For simplicity, we apply to interest first, then principal
        accrued_interest = loan.total_interest - loan.interest_paid
        interest_portion = min(actual_payment, accrued_interest)
        principal_portion = actual_payment - interest_portion

        now = datetime.now(timezone.utc)

        # Create payment record
        payment = LoanPayment(
            loan_id=loan_id,
            amount=actual_payment,
            principal_portion=principal_portion,
            interest_portion=interest_portion,
            paid_at=now,
        )
        self._session.add(payment)

        # Update loan
        loan.amount_paid += actual_payment
        loan.principal_paid += principal_portion
        loan.interest_paid += interest_portion
        loan.last_payment_at = now

        # Check if fully paid
        if loan.amount_paid >= loan.total_due:
            loan.status = int(LoanStatus.PAID_OFF)
            loan.paid_off_at = now

        await self._session.commit()
        await self._session.refresh(payment)

        # Use escrow context for internal transfers
        async with escrow_context(self._session):
            # Transfer payment to lender
            await self._bank.transfer(
                loan.borrower_account_id,
                loan.lender_account_id,
                actual_payment,
                currency_symbol,
            )

            # Release collateral if paid off
            if loan.status == LoanStatus.PAID_OFF and loan.collateral_amount > 0:
                collateral_currency = await self._bank.currency_symbol(
                    loan.collateral_currency_id
                )
                await self._bank.transfer(
                    loan.escrow_account_id,
                    loan.borrower_account_id,
                    loan.collateral_amount,
                    collateral_currency,
                )

        await self._session.refresh(loan)

        # Emit loan payment event
        current_user_id = getattr(self._session, "__user_id", loan.borrower_user_id)
        await emit_loan_event(
            EventType.LOAN_PAYMENT_MADE,
            user_id=current_user_id,
            data={
                "loan_id": loan_id,
                "payment_id": payment.id,
                "amount": str(actual_payment),
                "principal_portion": str(principal_portion),
                "interest_portion": str(interest_portion),
                "remaining": str(loan.total_due - loan.amount_paid),
                "paid_off": loan.status == LoanStatus.PAID_OFF,
            },
            target_user_ids=[loan.lender_user_id],
        )

        return payment

    async def get_loan_summary(self, loan_id: int) -> Dict[str, Any]:
        """
        Get a detailed summary of a loan including payment history.

        Args:
            loan_id: ID of the loan

        Returns:
            Dictionary with loan details and calculated values
        """
        loan = await self.get_loan(loan_id)

        currency_symbol = await self._bank.currency_symbol(loan.currency_id)
        collateral_currency = await self._bank.currency_symbol(
            loan.collateral_currency_id
        )

        # Get payment history
        stmt = (
            select(LoanPayment)
            .where(LoanPayment.loan_id == loan_id)
            .order_by(LoanPayment.paid_at)
        )
        result = await self._session.exec(stmt)
        payments = result.all()

        remaining = loan.total_due - loan.amount_paid

        return {
            "loan_id": loan.id,
            "status": LoanStatus(loan.status).name,
            "currency": currency_symbol,
            "principal": str(loan.principal_amount),
            "interest_rate": str(loan.interest_rate),
            "interest_type": InterestType(loan.interest_type).name,
            "term_days": loan.term_days,
            "total_interest": str(loan.total_interest),
            "total_due": str(loan.total_due),
            "amount_paid": str(loan.amount_paid),
            "principal_paid": str(loan.principal_paid),
            "interest_paid": str(loan.interest_paid),
            "remaining": str(remaining),
            "collateral_currency": collateral_currency,
            "collateral_amount": str(loan.collateral_amount),
            "funded_at": loan.funded_at.isoformat() if loan.funded_at else None,
            "due_at": loan.due_at.isoformat() if loan.due_at else None,
            "paid_off_at": loan.paid_off_at.isoformat() if loan.paid_off_at else None,
            "last_payment_at": (
                loan.last_payment_at.isoformat() if loan.last_payment_at else None
            ),
            "payments": [
                {
                    "id": p.id,
                    "amount": str(p.amount),
                    "principal": str(p.principal_portion),
                    "interest": str(p.interest_portion),
                    "paid_at": p.paid_at.isoformat() if p.paid_at else None,
                }
                for p in payments
            ],
            "borrower_user_id": loan.borrower_user_id,
            "lender_user_id": loan.lender_user_id,
        }

    async def check_defaults(self) -> List[Loan]:
        """
        Check for defaulted loans and process them.

        A loan is considered defaulted if:
        - It's past due date
        - Status is still ACTIVE

        On default:
        - Loan status is set to DEFAULTED
        - Collateral is transferred to lender

        Returns:
            List of newly defaulted loans

        Permission: LoanProcessDefaults (admin only)
        """
        await authorize_database_session(
            self._session, PermissionCode.LoanProcessDefaults
        )

        now = datetime.now(timezone.utc)

        # Find active loans past due date
        stmt = select(Loan).where(
            Loan.status == int(LoanStatus.ACTIVE), Loan.due_at < now
        )
        result = await self._session.exec(stmt)
        overdue_loans = result.all()

        defaulted = []

        for loan in overdue_loans:
            loan.status = int(LoanStatus.DEFAULTED)
            loan.defaulted_at = now

            # Transfer collateral to lender if exists (use escrow context)
            if loan.collateral_amount > 0:
                collateral_currency = await self._bank.currency_symbol(
                    loan.collateral_currency_id
                )
                try:
                    async with escrow_context(self._session):
                        await self._bank.transfer(
                            loan.escrow_account_id,
                            loan.lender_account_id,
                            loan.collateral_amount,
                            collateral_currency,
                        )
                except Exception:
                    # Log but continue - collateral transfer failure shouldn't block default
                    pass

            defaulted.append(loan)

            # Emit loan defaulted event
            await emit_loan_event(
                EventType.LOAN_DEFAULTED,
                user_id=loan.borrower_user_id,
                data={
                    "loan_id": loan.id,
                    "borrower_id": loan.borrower_user_id,
                    "lender_id": loan.lender_user_id,
                    "remaining_balance": str(loan.total_due - loan.amount_paid),
                    "collateral_liquidated": loan.collateral_amount > 0,
                },
                target_user_ids=[loan.lender_user_id],
            )

        await self._session.commit()
        return defaulted

    async def forgive_loan(self, loan_id: int) -> Loan:
        """
        Forgive a loan (lender action).

        This marks the loan as paid off without requiring full payment.
        Collateral is returned to borrower.

        Args:
            loan_id: ID of the loan to forgive

        Returns:
            The updated Loan

        Permission: Must be the lender or have admin permission
        """
        loan = await self._session.get(Loan, loan_id)
        if not loan:
            raise LoanError(ErrorCode.LoanNotFound, f"Loan {loan_id} not found")

        await self._check_loan_access(loan, require_lender=True)

        if loan.status not in (LoanStatus.ACTIVE, LoanStatus.DEFAULTED):
            raise LoanError(
                ErrorCode.LoanInvalidStatus,
                "Can only forgive active or defaulted loans",
            )

        now = datetime.now(timezone.utc)
        loan.status = int(LoanStatus.PAID_OFF)
        loan.paid_off_at = now
        loan.forgiven = True

        # Return collateral to borrower (use escrow context)
        if loan.collateral_amount > 0:
            collateral_currency = await self._bank.currency_symbol(
                loan.collateral_currency_id
            )
            async with escrow_context(self._session):
                await self._bank.transfer(
                    loan.escrow_account_id,
                    loan.borrower_account_id,
                    loan.collateral_amount,
                    collateral_currency,
                )

        await self._session.commit()
        await self._session.refresh(loan)
        return loan

    # =========================================================================
    # Interest Calculation Helpers
    # =========================================================================

    def _calculate_total_interest(
        self,
        principal: Decimal,
        annual_rate: Decimal,
        term_days: int,
        interest_type: int,
        compound_period_days: int = 30,
    ) -> Decimal:
        """
        Calculate total interest for the loan term.

        Args:
            principal: Loan principal amount
            annual_rate: Annual interest rate as decimal (0.05 = 5%)
            term_days: Loan term in days
            interest_type: SIMPLE or COMPOUND
            compound_period_days: For compound, days between compounding

        Returns:
            Total interest amount
        """
        if annual_rate == 0:
            return Decimal("0")

        # Use local context with high precision to avoid InvalidOperation
        # when quantizing results with many decimal places
        with localcontext() as ctx:
            ctx.prec = 50  # High precision for intermediate calculations

            # Daily rate
            daily_rate = annual_rate / Decimal("365")

            if interest_type == InterestType.SIMPLE:
                # Simple interest: I = P * r * t
                interest = principal * daily_rate * term_days
            else:
                # Compound interest: A = P(1 + r/n)^(nt) where n = compounds per year
                compounds_per_year = Decimal("365") / Decimal(str(compound_period_days))
                rate_per_period = annual_rate / compounds_per_year
                num_periods = Decimal(str(term_days)) / Decimal(
                    str(compound_period_days)
                )

                # Calculate compound amount using float for exponentiation
                # (Decimal ** Decimal with non-integer exponent causes InvalidOperation)
                # A = P * (1 + r/n)^n
                base = float(1 + rate_per_period)
                exponent = float(num_periods)
                compound_factor = Decimal(str(base**exponent))
                final_amount = principal * compound_factor
                interest = final_amount - principal

            # Round to 10 decimal places
            return interest.quantize(Decimal("0.0000000001"), rounding=ROUND_HALF_UP)

    def _calculate_daily_interest(
        self, principal: Decimal, annual_rate: Decimal
    ) -> Decimal:
        """Calculate daily interest amount."""
        daily_rate = annual_rate / Decimal("365")
        return principal * daily_rate
