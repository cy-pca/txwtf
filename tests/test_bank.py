import pytest
from decimal import Decimal, getcontext
import random

from sqlmodel import SQLModel

from txwtf.core.bank import Bank
from txwtf.core.db import get_engine, get_session
from txwtf.core.errors import BankError


async def init_db():
    db_url = "sqlite+aiosqlite:///:memory:"
    engine = get_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    return engine


@pytest.mark.asyncio
async def test_bank_transfers_sum_to_zero():
    async with get_session(await init_db()) as session:
        getcontext().prec = 6  # for transfer balance testing without tolerance

        bank = Bank(session)

        # Set up __bank__
        bank_id = await bank.account("__bank__")

        # Create user accounts
        user_accounts = []
        for i in range(1, 6):
            user_id = await bank.account(f"user{i}")
            user_accounts.append(user_id)

        # Currencies
        currencies = ["GLD", "SLV", "PLT"]
        await bank.set_currency_description("GLD", "Gold Coin")
        await bank.set_currency_description("SLV", "Silver Coin")
        await bank.set_currency_description("PLT", "Platinum Coin")

        # Allow negative for bank in each currency
        for cur in currencies:
            await bank.allow_negative(bank_id, cur, True, Decimal("10000000"))

        # Transfer random amounts from __bank__ to users in different currencies
        for cur in currencies:
            for acc in user_accounts:
                amount = Decimal(random.uniform(10, 1000)).quantize(Decimal("0.01"))
                await bank.transfer(bank_id, acc, amount, cur)

        # Transfer random amounts between user accounts in random currencies
        for _ in range(20):  # More transfers for thorough testing
            from_acc = random.choice(user_accounts)
            to_acc = random.choice(user_accounts)
            while to_acc == from_acc:
                to_acc = random.choice(user_accounts)
            cur = random.choice(currencies)
            amount = Decimal(random.uniform(1, 100)).quantize(Decimal("0.01"))
            try:
                await bank.transfer(from_acc, to_acc, amount, cur)
            except BankError:
                pass  # Ignore failures due to negative balances

        # Check total balance per currency is zero
        all_accounts = await bank.accounts()
        all_currencies = await bank.currencies()
        for cur in all_currencies:
            total = Decimal("0")
            for acc in all_accounts:
                bal = await bank.balance(acc, cur)
                total += bal
            assert total == Decimal("0"), f"Total for {cur} is {total}, expected 0"


@pytest.mark.asyncio
async def test_bank_basic_operations():
    async with get_session(await init_db()) as session:
        bank = Bank(session)

        # Test account creation and name
        user_id = await bank.account("test_user")
        name = await bank.get_name(user_id)
        assert name == "test_user"

        await bank.set_name(user_id, "updated_user")
        name = await bank.get_name(user_id)
        assert name == "updated_user"

        # Test currency description
        await bank.set_currency_description("USD", "US Dollar")
        desc = await bank.currency_description("USD")
        assert desc == "US Dollar"

        # Test transfer and balance
        bank_id = await bank.account("__bank__")
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000"))
        await bank.transfer(bank_id, user_id, Decimal("100.00"), "USD")
        bal_bank = await bank.balance(bank_id, "USD")
        bal_user = await bank.balance(user_id, "USD")
        assert bal_bank == Decimal("-100.00")
        assert bal_user == Decimal("100.00")

        # Test ledger
        ledger = await bank.ledger(user_id, "USD")
        assert len(ledger) == 1
        assert ledger[0].amount == Decimal("100.00")
        assert ledger[0].is_credit == True
        assert ledger[0].currency_id == await bank.currency_id("USD")

        # Test disable
        await bank.disable(user_id)
        with pytest.raises(BankError):
            await bank.transfer(bank_id, user_id, Decimal("50.00"), "USD")

        await bank.enable(user_id)

        # Test negative not allowed
        with pytest.raises(BankError):
            await bank.transfer(
                user_id, bank_id, Decimal("200.00"), "USD"
            )  # Would make negative without allow

        await bank.allow_negative(user_id, "USD", True, Decimal("100"))
        await bank.transfer(
            user_id, bank_id, Decimal("150.00"), "USD"
        )  # Now -50, within limit
        bal_user = await bank.balance(user_id, "USD")
        assert bal_user == Decimal("-50.00")

        with pytest.raises(BankError):
            await bank.transfer(
                user_id, bank_id, Decimal("100.00"), "USD"
            )  # Would be -150, exceeds limit


@pytest.mark.asyncio
async def test_currency_decimal_precision():
    """Test currency decimal precision setting and retrieval."""
    async with get_session(await init_db()) as session:
        bank = Bank(session)

        # Test creating currency with default precision (8)
        cur_btc = await bank.create_currency("BTC", "Bitcoin", Decimal("21000000"))
        assert cur_btc.decimal_precision == 8

        # Test creating currency with custom precision
        cur_usd = await bank.create_currency(
            "USD", "US Dollar", Decimal("100000000"), decimal_precision=2
        )
        assert cur_usd.decimal_precision == 2

        cur_xmr = await bank.create_currency(
            "XMR", "Monero", Decimal("18400000"), decimal_precision=12
        )
        assert cur_xmr.decimal_precision == 12

        # Test currency details returns precision
        details = await bank._currency_details_internal("USD")
        assert details["decimal_precision"] == 2

        details = await bank._currency_details_internal("BTC")
        assert details["decimal_precision"] == 8

        details = await bank._currency_details_internal("XMR")
        assert details["decimal_precision"] == 12


@pytest.mark.asyncio
async def test_set_currency_decimal_precision():
    """Test modifying currency decimal precision."""
    async with get_session(await init_db()) as session:
        bank = Bank(session)

        # Create currency with default precision
        await bank.create_currency("ETH", "Ethereum", Decimal("120000000"))

        # Verify default
        details = await bank._currency_details_internal("ETH")
        assert details["decimal_precision"] == 8

        # Update precision
        await bank.set_currency_decimal_precision("ETH", 6)
        details = await bank._currency_details_internal("ETH")
        assert details["decimal_precision"] == 6

        # Update to min value
        await bank.set_currency_decimal_precision("ETH", 0)
        details = await bank._currency_details_internal("ETH")
        assert details["decimal_precision"] == 0

        # Update to max value
        await bank.set_currency_decimal_precision("ETH", 18)
        details = await bank._currency_details_internal("ETH")
        assert details["decimal_precision"] == 18


@pytest.mark.asyncio
async def test_currency_decimal_precision_validation():
    """Test that invalid decimal precision values are rejected."""
    async with get_session(await init_db()) as session:
        bank = Bank(session)

        # Test invalid precision on create (negative)
        with pytest.raises((ValueError, BankError)):
            await bank.create_currency(
                "BAD1", "Bad Currency 1", Decimal("1000"), decimal_precision=-1
            )

        # Test invalid precision on create (too high)
        with pytest.raises((ValueError, BankError)):
            await bank.create_currency(
                "BAD2", "Bad Currency 2", Decimal("1000"), decimal_precision=19
            )

        # Create a valid currency for update tests
        await bank.create_currency("TEST", "Test Currency", Decimal("1000"))

        # Test invalid precision on update (negative)
        with pytest.raises((ValueError, BankError)):
            await bank.set_currency_decimal_precision("TEST", -1)

        # Test invalid precision on update (too high)
        with pytest.raises((ValueError, BankError)):
            await bank.set_currency_decimal_precision("TEST", 19)


@pytest.mark.asyncio
async def test_ledger_paginated():
    """Test paginated ledger retrieval."""
    async with get_session(await init_db()) as session:
        bank = Bank(session)

        # Create accounts
        bank_id = await bank.account("__bank__")
        user_id = await bank.account("test_user")

        # Set up currency
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("EUR", "Euro")
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))
        await bank.allow_negative(bank_id, "EUR", True, Decimal("1000000"))

        # Create multiple transfers to generate ledger entries
        for i in range(15):
            await bank.transfer(bank_id, user_id, Decimal("10.00"), "USD")

        for i in range(5):
            await bank.transfer(bank_id, user_id, Decimal("5.00"), "EUR")

        # Test basic pagination - get all USD entries
        result = await bank.ledger_paginated(user_id, "USD")
        assert result["total_count"] == 15
        assert len(result["entries"]) == 15
        assert result["limit"] == 100
        assert result["offset"] == 0

        # Test with limit
        result = await bank.ledger_paginated(user_id, "USD", limit=5)
        assert result["total_count"] == 15
        assert len(result["entries"]) == 5
        assert result["limit"] == 5
        assert result["offset"] == 0

        # Test with offset
        result = await bank.ledger_paginated(user_id, "USD", limit=5, offset=5)
        assert result["total_count"] == 15
        assert len(result["entries"]) == 5
        assert result["offset"] == 5

        # Test offset beyond entries
        result = await bank.ledger_paginated(user_id, "USD", limit=5, offset=20)
        assert result["total_count"] == 15
        assert len(result["entries"]) == 0

        # Test without currency filter (should get all entries)
        result = await bank.ledger_paginated(user_id)
        assert result["total_count"] == 20  # 15 USD + 5 EUR
        assert len(result["entries"]) == 20

        # Test ordering - descending (newest first, default)
        result = await bank.ledger_paginated(user_id, "USD", limit=3, order_desc=True)
        assert len(result["entries"]) == 3
        # Entries should be in descending timestamp order
        for i in range(len(result["entries"]) - 1):
            assert result["entries"][i].timestamp >= result["entries"][i + 1].timestamp

        # Test ordering - ascending (oldest first)
        result = await bank.ledger_paginated(user_id, "USD", limit=3, order_desc=False)
        assert len(result["entries"]) == 3
        # Entries should be in ascending timestamp order
        for i in range(len(result["entries"]) - 1):
            assert result["entries"][i].timestamp <= result["entries"][i + 1].timestamp

        # Test EUR filter
        result = await bank.ledger_paginated(user_id, "EUR")
        assert result["total_count"] == 5
        assert len(result["entries"]) == 5
        for entry in result["entries"]:
            assert entry.amount == Decimal("5.00")
