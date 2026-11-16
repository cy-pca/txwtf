"""
Tests for the loan system.

Tests cover:
- Loan offer creation and management
- Loan acceptance with collateral
- Payment processing
- Default handling
- Loan forgiveness
"""

import pytest
from decimal import Decimal
from datetime import datetime, timedelta

from sqlmodel import SQLModel

from txwtf.core.bank import Bank
from txwtf.core.codes import PermissionGroups
from txwtf.core.loan import LoanService, InterestType, LoanStatus, LoanOfferStatus
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.errors import LoanError
from txwtf.core import (
    gen_user,
    register_user,
    create_group,
    add_user_to_group,
    add_group_permission,
    PermissionCode,
)


async def create_test_engine():
    """Create a fresh in-memory database engine."""
    db_url = "sqlite+aiosqlite:///:memory:"
    engine = get_engine(db_url)
    await init_db(engine)
    return engine


async def setup_test_environment(engine):
    """Set up test users, accounts, and currencies using register_user.

    Uses register_user to create users properly with all system requirements.
    First user (admin) gets ID 1 and is automatically added to admin group.
    Creates a test group with bank_admin permissions for loan operations.

    Args:
        engine: Database engine

    Returns:
        Tuple of (bank_id, lender_acc_id, borrower_acc_id, lender_user_id, borrower_user_id, lender_username, borrower_username)
    """
    # Generate fake user data
    lender_fake = gen_user()
    borrower_fake = gen_user()

    # Register first user (becomes admin with ID 1)
    async with get_session(engine) as session:
        lender_user = await register_user(
            session,
            lender_fake.username,
            lender_fake.password,
            lender_fake.password,
            lender_fake.name,
            lender_fake.email,
            add_user_to_default_group=False,
        )
        lender_user_id = lender_user.id  # Should be 1 (admin)

    # Register second user
    async with get_session(engine) as session:
        borrower_user = await register_user(
            session,
            borrower_fake.username,
            borrower_fake.password,
            borrower_fake.password,
            borrower_fake.name,
            borrower_fake.email,
            add_user_to_default_group=False,
        )
        borrower_user_id = borrower_user.id

    # Create a group with bank_admin permissions and add both users
    # Use admin session (user_id=1 has full permissions)
    async with get_session(engine, user_id=lender_user_id) as session:
        loan_group = await create_group(session, "loan_test_users")

        # Add both users to the group
        await add_user_to_group(session, loan_group.id, lender_user_id)
        await add_user_to_group(session, loan_group.id, borrower_user_id)

        # Add bank_admin permissions (includes all loan permissions)
        await add_group_permission(
            session, loan_group.id, list(PermissionGroups.bank_admin)
        )

    # Set up currencies and bank accounts using root session
    async with get_session(engine) as session:
        bank = Bank(session)

        # Create currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Create bank account with negative balance allowed
        bank_id = await bank.account("__bank__")
        await bank.allow_negative(bank_id, "USD", True, Decimal("10000000"))
        await bank.allow_negative(bank_id, "BTC", True, Decimal("10000000"))

        # Create lender account (matching username)
        lender_acc_id = await bank.account(lender_fake.username)
        await bank.transfer(bank_id, lender_acc_id, Decimal("100000.00"), "USD")

        # Create borrower account (matching username)
        borrower_acc_id = await bank.account(borrower_fake.username)
        await bank.transfer(bank_id, borrower_acc_id, Decimal("5000.00"), "USD")
        await bank.transfer(bank_id, borrower_acc_id, Decimal("10.00"), "BTC")

    return (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_fake.username,
        borrower_fake.username,
    )


@pytest.mark.asyncio
async def test_create_loan_offer():
    """Test creating a loan offer."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    # Create offer as lender
    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)

        offer = await loan_service.create_offer(
            currency_symbol="USD",
            principal_amount=Decimal("10000.00"),
            interest_rate=Decimal("0.05"),  # 5% annual
            term_days=365,
            interest_type=InterestType.SIMPLE,
            min_collateral_amount=Decimal("0"),
            description="Test loan offer",
        )

        assert offer.id is not None
        assert offer.principal_amount == Decimal("10000.00")
        assert offer.interest_rate == Decimal("0.05")
        assert offer.term_days == 365
        assert offer.status == LoanOfferStatus.OPEN


@pytest.mark.asyncio
async def test_list_loan_offers():
    """Test listing loan offers."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)

        # Create multiple offers
        for i in range(3):
            await loan_service.create_offer(
                currency_symbol="USD",
                principal_amount=Decimal(str((i + 1) * 1000)),
                interest_rate=Decimal("0.05"),
                term_days=30,
            )

        offers = await loan_service.list_offers()
        assert len(offers) == 3


@pytest.mark.asyncio
async def test_cancel_loan_offer():
    """Test cancelling a loan offer."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)

        offer = await loan_service.create_offer(
            currency_symbol="USD",
            principal_amount=Decimal("5000.00"),
            interest_rate=Decimal("0.10"),
            term_days=90,
        )

        cancelled = await loan_service.cancel_offer(offer.id)
        assert cancelled.status == LoanOfferStatus.CANCELLED


@pytest.mark.asyncio
async def test_accept_loan_offer_no_collateral():
    """Test accepting a loan offer without collateral."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    # Create offer as lender
    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        offer = await loan_service.create_offer(
            currency_symbol="USD",
            principal_amount=Decimal("1000.00"),
            interest_rate=Decimal("0.10"),
            term_days=30,
        )
        offer_id = offer.id

    # Accept as borrower
    async with get_session(engine, user_id=borrower_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)

        initial_balance = await bank.balance(borrower_acc_id, "USD")

        loan = await loan_service.accept_offer(offer_id)

        assert loan.id is not None
        assert loan.status == LoanStatus.ACTIVE
        assert loan.principal_amount == Decimal("1000.00")

        # Borrower should have received funds
        new_balance = await bank.balance(borrower_acc_id, "USD")
        assert new_balance == initial_balance + Decimal("1000.00")


@pytest.mark.asyncio
async def test_simple_interest_calculation():
    """Test simple interest calculation."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    async with get_session(engine) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)

        # 10% annual rate on $1000 for 365 days = $100 interest
        interest = loan_service._calculate_total_interest(
            principal=Decimal("1000"),
            annual_rate=Decimal("0.10"),
            term_days=365,
            interest_type=InterestType.SIMPLE,
        )

        assert abs(interest - Decimal("100")) < Decimal("0.01")


@pytest.mark.asyncio
async def test_compound_interest_calculation():
    """Test compound interest calculation."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    async with get_session(engine) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)

        # Compound interest should be higher than simple
        simple_interest = loan_service._calculate_total_interest(
            principal=Decimal("1000"),
            annual_rate=Decimal("0.10"),
            term_days=365,
            interest_type=InterestType.SIMPLE,
        )

        compound_interest = loan_service._calculate_total_interest(
            principal=Decimal("1000"),
            annual_rate=Decimal("0.10"),
            term_days=365,
            interest_type=InterestType.COMPOUND,
            compound_period_days=30,
        )

        assert compound_interest > simple_interest


@pytest.mark.asyncio
async def test_loan_payment():
    """Test making a loan payment."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    # Create offer as lender
    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        offer = await loan_service.create_offer(
            currency_symbol="USD",
            principal_amount=Decimal("1000.00"),
            interest_rate=Decimal("0.10"),
            term_days=365,
        )
        offer_id = offer.id

    # Accept offer as borrower
    async with get_session(engine, user_id=borrower_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        loan = await loan_service.accept_offer(offer_id)
        loan_id = loan.id

    # Make a payment as borrower
    async with get_session(engine, user_id=borrower_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        payment = await loan_service.make_payment(loan_id, Decimal("200.00"))

        assert payment.amount == Decimal("200.00")

        # Check loan updated
        updated_loan = await loan_service.get_loan(loan_id)
        assert updated_loan.amount_paid == Decimal("200.00")


@pytest.mark.asyncio
async def test_loan_full_payoff():
    """Test paying off a loan completely."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    # Create offer as lender (no interest for simplicity)
    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        offer = await loan_service.create_offer(
            currency_symbol="USD",
            principal_amount=Decimal("100.00"),
            interest_rate=Decimal("0"),  # No interest for simplicity
            term_days=30,
        )
        offer_id = offer.id

    # Accept offer as borrower
    async with get_session(engine, user_id=borrower_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        loan = await loan_service.accept_offer(offer_id)
        loan_id = loan.id

    # Pay off entire loan as borrower
    async with get_session(engine, user_id=borrower_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        await loan_service.make_payment(loan_id, Decimal("100.00"))

        updated_loan = await loan_service.get_loan(loan_id)
        assert updated_loan.status == LoanStatus.PAID_OFF


@pytest.mark.asyncio
async def test_loan_summary():
    """Test getting loan summary with payment history."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    # Create offer as lender
    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        offer = await loan_service.create_offer(
            currency_symbol="USD",
            principal_amount=Decimal("1000.00"),
            interest_rate=Decimal("0.10"),
            term_days=365,
        )
        offer_id = offer.id

    # Accept offer as borrower
    async with get_session(engine, user_id=borrower_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        loan = await loan_service.accept_offer(offer_id)
        loan_id = loan.id

    # Make some payments as borrower
    async with get_session(engine, user_id=borrower_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        await loan_service.make_payment(loan_id, Decimal("100.00"))
        await loan_service.make_payment(loan_id, Decimal("150.00"))

        summary = await loan_service.get_loan_summary(loan_id)

        assert summary["loan_id"] == loan_id
        assert summary["amount_paid"] == "250.00" or Decimal(
            summary["amount_paid"]
        ) == Decimal("250.00")
        assert len(summary["payments"]) == 2


@pytest.mark.asyncio
async def test_loan_forgiveness():
    """Test forgiving a loan."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    # Create offer as lender
    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        offer = await loan_service.create_offer(
            currency_symbol="USD",
            principal_amount=Decimal("500.00"),
            interest_rate=Decimal("0.05"),
            term_days=30,
        )
        offer_id = offer.id

    # Accept offer as borrower
    async with get_session(engine, user_id=borrower_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        loan = await loan_service.accept_offer(offer_id)
        loan_id = loan.id

    # Forgive the loan as lender
    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        forgiven = await loan_service.forgive_loan(loan_id)

        assert forgiven.status == LoanStatus.PAID_OFF
        assert forgiven.forgiven == True


@pytest.mark.asyncio
async def test_collateralized_loan():
    """Test loan with collateral requirement."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    # Create offer requiring 50% collateral in the same currency (USD)
    # Since there's no price oracle for cross-currency collateral, we use same currency
    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        offer = await loan_service.create_offer(
            currency_symbol="USD",
            principal_amount=Decimal("1000.00"),
            interest_rate=Decimal("0.08"),
            term_days=90,
            min_collateral_amount=Decimal("500"),  # $500 collateral required
            collateral_currency_symbol="USD",  # Same currency
        )
        offer_id = offer.id

    # Accept with sufficient collateral as borrower
    async with get_session(engine, user_id=borrower_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)

        initial_usd = await bank.balance(borrower_acc_id, "USD")

        # Provide $600 collateral (more than 50% minimum)
        loan = await loan_service.accept_offer(
            offer_id, collateral_amount=Decimal("600.00")
        )

        assert loan.collateral_amount == Decimal("600.00")

        # Collateral should be in escrow - borrower loses $600 but gains $1000 from loan
        # Net effect: borrower gains $1000 - $600 = $400
        new_usd = await bank.balance(borrower_acc_id, "USD")
        # borrower started with $5000, gets $1000 loan, puts $600 in escrow
        # expected: $5000 + $1000 - $600 = $5400
        assert new_usd == initial_usd + Decimal("1000.00") - Decimal("600.00")


@pytest.mark.asyncio
async def test_insufficient_collateral_rejected():
    """Test that insufficient collateral is rejected."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    # Create offer requiring 150% collateral
    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        offer = await loan_service.create_offer(
            currency_symbol="USD",
            principal_amount=Decimal("1000.00"),
            interest_rate=Decimal("0.08"),
            term_days=90,
            min_collateral_amount=Decimal("1.5"),  # 1.5 BTC collateral required
            collateral_currency_symbol="BTC",
        )
        offer_id = offer.id

    # Try to accept with insufficient collateral as borrower
    async with get_session(engine, user_id=borrower_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)

        with pytest.raises(LoanError):
            await loan_service.accept_offer(
                offer_id, collateral_amount=Decimal("0.1")  # Too little
            )


@pytest.mark.asyncio
async def test_invalid_amount_rejected():
    """Test that invalid loan amounts are rejected."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    async with get_session(engine, user_id=lender_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)

        # Zero principal
        with pytest.raises(LoanError):
            await loan_service.create_offer(
                currency_symbol="USD",
                principal_amount=Decimal("0"),
                interest_rate=Decimal("0.05"),
                term_days=30,
            )

        # Negative principal
        with pytest.raises(LoanError):
            await loan_service.create_offer(
                currency_symbol="USD",
                principal_amount=Decimal("-100"),
                interest_rate=Decimal("0.05"),
                term_days=30,
            )


@pytest.mark.asyncio
async def test_list_user_loans():
    """Test listing loans for a specific user."""
    engine = await create_test_engine()
    (
        bank_id,
        lender_acc_id,
        borrower_acc_id,
        lender_user_id,
        borrower_user_id,
        lender_username,
        borrower_username,
    ) = await setup_test_environment(engine)

    # Create and accept multiple loans
    for i in range(3):
        async with get_session(engine, user_id=lender_user_id) as session:
            bank = Bank(session)
            loan_service = LoanService(bank)
            offer = await loan_service.create_offer(
                currency_symbol="USD",
                principal_amount=Decimal(str((i + 1) * 500)),
                interest_rate=Decimal("0.05"),
                term_days=30,
            )
            offer_id = offer.id

        async with get_session(engine, user_id=borrower_user_id) as session:
            bank = Bank(session)
            loan_service = LoanService(bank)
            await loan_service.accept_offer(offer_id)

    # List loans as borrower
    async with get_session(engine, user_id=borrower_user_id) as session:
        bank = Bank(session)
        loan_service = LoanService(bank)
        loans = await loan_service.list_loans(current_user_only=True)
        assert len(loans) == 3
