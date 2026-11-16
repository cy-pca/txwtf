from decimal import getcontext, Decimal

import pytest
from sqlmodel import select, SQLModel

from txwtf.core.bank import Bank
from txwtf.core.db import get_engine, get_session
from txwtf.core.mkt import Market
from txwtf.core.model import ExchangeLog, LimitOrder, User
from txwtf.core.errors import MarketError, PermissionError
from txwtf.core.codes import PermissionCode
from txwtf.core import (
    create_group,
    add_user_to_group,
    add_group_permission,
    set_user_group_admin,
)


async def init_db():
    db_url = "sqlite+aiosqlite:///:memory:"
    engine = get_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    return engine


async def create_admin_user(engine, user_id=1):
    """Create a super-admin user (is_admin=True) with the given id.

    Sessions bound to this user pass authorize_database_session for the
    market/bank operations these tests exercise. This is required because
    the fail-closed authorization change removed the old
    "zero groups => root" fail-open that used to grant any session root
    access on a fresh database. The market ``_exchange`` path lazily creates
    an escrow system user (and group), which closes that bootstrap window
    partway through the test, so callers must now hold real authorization.
    Creating the admin with an explicit id lets the query sessions run as an
    authorized principal (mirroring the admin setup in setup_permissions_db).
    """
    async with get_session(engine) as session:
        admin = User(
            id=user_id,
            username="admin",
            email="admin@test.com",
            password="x",
            name="Admin User",
            is_admin=True,
        )
        session.add(admin)
        await session.commit()
    return engine


@pytest.mark.asyncio
async def test_market_exchange():
    getcontext().prec = 5  # for exchange rate testing without tolerance

    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        user1_id = await bank.account("user1")
        user2_id = await bank.account("user2")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("EUR", "Euro")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000"))
        await bank.allow_negative(bank_id, "EUR", True, Decimal("1000"))

        # Fund users
        await bank.transfer(bank_id, user1_id, Decimal("200.00"), "USD")
        await bank.transfer(bank_id, user2_id, Decimal("300.00"), "EUR")

        # Perform exchange: user1 gives 100 USD for 120 EUR from user2
        await market._exchange(
            user1_id, user2_id, Decimal("100.00"), "USD", Decimal("120.00"), "EUR"
        )

        # Check balances
        user1_usd = await bank.balance(user1_id, "USD")
        user1_eur = await bank.balance(user1_id, "EUR")
        user2_usd = await bank.balance(user2_id, "USD")
        user2_eur = await bank.balance(user2_id, "EUR")
        market_usd = await bank.balance(await bank.account("__market__"), "USD")
        market_eur = await bank.balance(await bank.account("__market__"), "EUR")

        assert user1_usd == Decimal("100.00")  # 200 - 100
        assert user1_eur == Decimal("119.88")  # 0 + 120 - 0.12
        assert user2_usd == Decimal("99.90")  # 0 + 100 - 0.1
        assert user2_eur == Decimal("180.00")  # 300 - 120
        assert market_usd == Decimal("0.10")
        assert market_eur == Decimal("0.12")

        # Check log
        stmt = select(ExchangeLog)
        res = await bank._session.exec(stmt)
        log = res.first()
        assert Decimal(log.from_amount) == Decimal("100")
        assert Decimal(log.to_amount) == Decimal("120")
        assert Decimal(log.from_fee) == Decimal("0.1")
        assert Decimal(log.to_fee) == Decimal("0.12")
        assert Decimal(log.exchange_rate) == Decimal("0.83333")

        # Test failures
        with pytest.raises(MarketError):
            await market._exchange(
                user1_id, user2_id, Decimal("0"), "USD", Decimal("120.00"), "EUR"
            )
        with pytest.raises(MarketError):
            await market._exchange(
                user1_id, user2_id, Decimal("100.00"), "USD", Decimal("120.00"), "USD"
            )


@pytest.mark.asyncio
async def test_limit_order_book():
    getcontext().prec = 5  # for exchange rate testing without tolerance

    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        user1_id = await bank.account("user1")
        user2_id = await bank.account("user2")
        user3_id = await bank.account("user3")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000"))

        # Fund users
        await bank.transfer(bank_id, user1_id, Decimal("10000"), "USD")
        await bank.transfer(bank_id, user2_id, Decimal("10"), "BTC")
        await bank.transfer(bank_id, user3_id, Decimal("5000"), "USD")

        # Place orders
        # User1 buys BTC with USD at max 2000 USD per BTC, max give 4000 USD for 2 BTC (price 2000)
        order1 = await market.add_limit_order(
            user1_id, "USD", "BTC", Decimal("4000"), Decimal("2")
        )

        # User2 sells BTC for USD at min 1500 USD per BTC, give 1 BTC for 1500 USD (price 1500)
        order2 = await market.add_limit_order(
            user2_id, "BTC", "USD", Decimal("1"), Decimal("1500")
        )

        # Check balances
        user1_usd = await bank.balance(user1_id, "USD")
        user1_btc = await bank.balance(user1_id, "BTC")
        user2_usd = await bank.balance(user2_id, "USD")
        user2_btc = await bank.balance(user2_id, "BTC")
        assert user1_usd == Decimal("6000")
        assert user1_btc == Decimal("0.74925")  # check
        assert user2_usd == Decimal("1498.5")
        assert user2_btc == Decimal("9")

        # Check order1 fill
        stmt = select(LimitOrder).where(LimitOrder.id == order1.id)
        res = await bank._session.exec(stmt)
        order1 = res.first()
        assert Decimal(order1.fill_amount) == Decimal("0.75")  # check

        # Check order2 fill
        stmt = select(LimitOrder).where(LimitOrder.id == order2.id)
        res = await bank._session.exec(stmt)
        order2 = res.first()
        assert Decimal(order2.fill_amount) == Decimal("1500")

        # Check escrow balances after first fill
        escrow1_id = await bank.account("escrow_user1")
        escrow1_usd = await bank.balance(escrow1_id, "USD")
        assert escrow1_usd == Decimal("2500")
        escrow1_btc = await bank.balance(escrow1_id, "BTC")
        assert escrow1_btc == Decimal("0")

        escrow2_id = await bank.account("escrow_user2")
        escrow2_btc = await bank.balance(escrow2_id, "BTC")
        assert escrow2_btc == Decimal("0.25")  # check
        escrow2_usd = await bank.balance(escrow2_id, "USD")
        assert escrow2_usd == Decimal("0")

        # Place order3
        order3 = await market.add_limit_order(
            user3_id, "USD", "BTC", Decimal("3600"), Decimal("2")
        )

        # Fund user2 more BTC
        await bank.transfer(bank_id, user2_id, Decimal("1"), "BTC")

        # User2 sells another 1 BTC for 1700 USD (price 1700)
        order4 = await market.add_limit_order(
            user2_id, "BTC", "USD", Decimal("1"), Decimal("1700")
        )

        # Check balances after second match
        user1_usd = await bank.balance(user1_id, "USD")
        user1_btc = await bank.balance(user1_id, "BTC")
        user2_usd = await bank.balance(user2_id, "USD")
        user2_btc = await bank.balance(user2_id, "BTC")
        assert user1_usd == Decimal("6000")
        assert user1_btc == Decimal("1.5984")  # check
        assert user2_usd == Decimal("3196.8")
        assert user2_btc == Decimal("9")

        # Check order1 fill after second
        stmt = select(LimitOrder).where(LimitOrder.id == order1.id)
        res = await bank._session.exec(stmt)
        order1 = res.first()
        assert Decimal(order1.fill_amount) == Decimal("1.6")  # check

        # Check escrow balances after second fill
        escrow1_usd = await bank.balance(escrow1_id, "USD")
        assert escrow1_usd == Decimal("800")
        escrow1_btc = await bank.balance(escrow1_id, "BTC")
        assert escrow1_btc == Decimal("0")

        escrow2_btc = await bank.balance(escrow2_id, "BTC")
        assert escrow2_btc == Decimal("0.4")  # check
        escrow2_usd = await bank.balance(escrow2_id, "USD")
        assert escrow2_usd == Decimal("0")

        # Cancel order3
        await market.cancel_limit_order(order3.id)
        user3_usd = await bank.balance(user3_id, "USD")
        assert user3_usd == Decimal("5000")

        # Check escrow3 after cancel
        escrow3_id = await bank.account("escrow_user3")
        escrow3_usd = await bank.balance(escrow3_id, "USD")
        assert escrow3_usd == Decimal("0")

        # Check last price
        last = await market.last_price("USD", "BTC")
        # if last == Decimal("1700"):
        # print("order1[{}]\norder2[{}]\norder3[{}]\norder4[{}]".format(order1, order2, order3, order4))
        assert last == Decimal("2000")


@pytest.mark.asyncio
async def test_list_orders():
    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        user1_id = await bank.account("user1")
        user2_id = await bank.account("user2")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.set_currency_description("EUR", "Euro")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000000"))
        await bank.allow_negative(bank_id, "EUR", True, Decimal("1000000"))

        # Fund users
        await bank.transfer(bank_id, user1_id, Decimal("10000"), "USD")
        await bank.transfer(bank_id, user1_id, Decimal("10000"), "EUR")
        await bank.transfer(bank_id, user2_id, Decimal("10"), "BTC")

        # Place orders for user1
        order1 = await market.add_limit_order(
            user1_id, "USD", "BTC", Decimal("1000"), Decimal("1")
        )  # price 1000 USD/BTC
        order2 = await market.add_limit_order(
            user1_id, "EUR", "BTC", Decimal("900"), Decimal("1")
        )  # price 900 EUR/BTC
        order3 = await market.add_limit_order(
            user1_id, "USD", "EUR", Decimal("110"), Decimal("100")
        )  # price 1.1 USD/EUR

        # List all orders for user1
        orders_all = await market.list_orders(user1_id)
        assert len(orders_all) == 3
        all_ids = {o.id for o in orders_all}
        assert all_ids == {order1.id, order2.id, order3.id}

        # List orders for BTC
        orders_btc = await market.list_orders(user1_id, "BTC")
        assert len(orders_btc) == 2
        btc_ids = {o.id for o in orders_btc}
        assert btc_ids == {order1.id, order2.id}

        # List orders for USD
        orders_usd = await market.list_orders(user1_id, "USD")
        assert len(orders_usd) == 2
        usd_ids = {o.id for o in orders_usd}
        assert usd_ids == {order1.id, order3.id}

        # List orders for EUR
        orders_eur = await market.list_orders(user1_id, "EUR")
        assert len(orders_eur) == 2
        eur_ids = {o.id for o in orders_eur}
        assert eur_ids == {order2.id, order3.id}

        # Cancel order2
        await market.cancel_limit_order(order2.id)

        # List all after cancel
        orders_all = await market.list_orders(user1_id)
        assert len(orders_all) == 2
        all_ids = {o.id for o in orders_all}
        assert all_ids == {order1.id, order3.id}

        # List for BTC after cancel
        orders_btc = await market.list_orders(user1_id, "BTC")
        assert len(orders_btc) == 1
        assert orders_btc[0].id == order1.id

        # Place matching order to fill order1
        order4 = await market.add_limit_order(
            user2_id, "BTC", "USD", Decimal("1"), Decimal("1000")
        )  # price 1000 USD/BTC

        # After match, order1 should be fully filled
        await session.refresh(order1)
        assert order1.fill_amount == Decimal("1")

        # List all, should exclude filled order1
        orders_all = await market.list_orders(user1_id)
        assert len(orders_all) == 1
        assert orders_all[0].id == order3.id

        # List for BTC, none for user1 active
        orders_btc = await market.list_orders(user1_id, "BTC")
        assert len(orders_btc) == 0

        # List for USD, only order3
        orders_usd = await market.list_orders(user1_id, "USD")
        assert len(orders_usd) == 1
        assert orders_usd[0].id == order3.id


# ==================== Permission Tests ====================


async def setup_permissions_db():
    """
    Initialize database and set up users, groups, and permissions for testing.
    Returns engine and user IDs.
    """
    engine = await init_db()

    async with get_session(engine) as session:
        # Create users in database
        user1 = User(
            id=1, username="root", email="root@test.com", password="x", name="Root User"
        )
        user2 = User(
            id=2,
            username="admin",
            email="admin@test.com",
            password="x",
            name="Admin User",
        )
        user3 = User(
            id=3,
            username="user",
            email="user@test.com",
            password="x",
            name="Regular User",
        )
        user4 = User(
            id=4,
            username="other",
            email="other@test.com",
            password="x",
            name="Other User",
        )
        session.add_all([user1, user2, user3, user4])
        await session.commit()

        # Create groups
        admin_group = await create_group(session, "admins")
        user_group = await create_group(session, "users")

        # Add users to groups
        await add_user_to_group(session, admin_group.id, 2)  # admin in admin group
        await add_user_to_group(session, user_group.id, 2)  # admin also in user group
        await add_user_to_group(session, user_group.id, 3)  # user in user group

        # Make user2 a group admin of user_group
        await set_user_group_admin(session, user_group.id, 2, True)

        # Add permissions to admin group (full market access)
        await add_group_permission(
            session,
            admin_group.id,
            [
                PermissionCode.MarketOrderGet,
                PermissionCode.MarketOrderGetAsGroup,
                PermissionCode.MarketOrderGetAsUser,
                PermissionCode.MarketOrderCreate,
                PermissionCode.MarketOrderCreateAsUser,
                PermissionCode.MarketOrderCancel,
                PermissionCode.MarketOrderCancelAsGroup,
                PermissionCode.MarketOrderCancelAsUser,
                PermissionCode.MarketOrderBookGet,
                PermissionCode.MarketExchangeLogGet,
                PermissionCode.MarketExchangeLogGetAsUser,
                PermissionCode.MarketTradingPairsGet,
                PermissionCode.MarketLastPriceGet,
                PermissionCode.BankAccountsCreate,
                PermissionCode.BankCurrencyCreate,
                PermissionCode.BankAccountTransfer,
                PermissionCode.BankAccountAllowNegative,
            ],
        )

        # Add permissions to user group (AsUser permissions only)
        await add_group_permission(
            session,
            user_group.id,
            [
                PermissionCode.MarketOrderGetAsUser,
                PermissionCode.MarketOrderGetAsGroup,
                PermissionCode.MarketOrderCreateAsUser,
                PermissionCode.MarketOrderCancelAsUser,
                PermissionCode.MarketOrderCancelAsGroup,
                PermissionCode.MarketOrderBookGet,
                PermissionCode.MarketExchangeLogGetAsUser,
                PermissionCode.MarketTradingPairsGet,
                PermissionCode.MarketLastPriceGet,
                PermissionCode.BankAccountsCreate,
                PermissionCode.BankCurrencyCreate,
                PermissionCode.BankAccountTransfer,
                PermissionCode.BankAccountTransferAsUser,
                PermissionCode.BankAccountAllowNegative,
                PermissionCode.BankAccountGetNameAsUser,
                PermissionCode.BankAccountGetName,
            ],
        )

    return engine


async def setup_market_with_user(engine, user_id):
    """Helper to create a market instance with user context."""
    session = get_session(engine, user_id=user_id)
    return session


@pytest.mark.asyncio
async def test_market_permissions_order_book_get():
    """Test MarketOrderBookGet permission."""
    engine = await setup_permissions_db()

    # Set up currencies and accounts first (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

    # User with permission can view order book
    async with get_session(engine, user_id=3) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        # Should succeed - user has MarketOrderBookGet permission
        order_book = await market.get_order_book("USD", "BTC")
        assert "bids" in order_book
        assert "asks" in order_book

    # User without permission cannot view order book
    async with get_session(engine, user_id=4) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        with pytest.raises(PermissionError):
            await market.get_order_book("USD", "BTC")


@pytest.mark.asyncio
async def test_market_permissions_trading_pairs_get():
    """Test MarketTradingPairsGet permission."""
    engine = await setup_permissions_db()

    # Set up currencies first (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

    # User with permission can view trading pairs
    async with get_session(engine, user_id=3) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        pairs = await market.get_trading_pairs()
        assert isinstance(pairs, list)

    # User without permission cannot view trading pairs
    async with get_session(engine, user_id=4) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        with pytest.raises(PermissionError):
            await market.get_trading_pairs()


@pytest.mark.asyncio
async def test_market_permissions_last_price_get():
    """Test MarketLastPriceGet permission."""
    engine = await setup_permissions_db()

    # Set up currencies first (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

    # User with permission can get last price
    async with get_session(engine, user_id=3) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        price = await market.last_price("USD", "BTC")
        # No trades yet, so None
        assert price is None

    # User without permission cannot get last price
    async with get_session(engine, user_id=4) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        with pytest.raises(PermissionError):
            await market.last_price("USD", "BTC")


@pytest.mark.asyncio
async def test_market_permissions_order_create_as_user():
    """Test MarketOrderCreateAsUser permission - user can create order for own account."""
    engine = await setup_permissions_db()

    # Set up currencies and fund account (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        bank_id = await bank.account("__bank__")
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Create account for user3 and fund it
        user3_acc = await bank.account("user3_acc")
        # Associate account with user3
        from txwtf.core.model import BankAccount

        acc = await session.get(BankAccount, user3_acc)
        acc.user_id = 3
        session.add(acc)
        await session.commit()

        await bank.transfer(bank_id, user3_acc, Decimal("10000"), "USD")

    # User can create order for their own account
    async with get_session(engine, user_id=3) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        user3_acc = await bank.account("user3_acc")
        order = await market.add_limit_order(
            user3_acc, "USD", "BTC", Decimal("1000"), Decimal("1")
        )
        assert order is not None
        assert order.account_id == user3_acc


@pytest.mark.asyncio
async def test_market_permissions_order_create_denied():
    """Test that user cannot create order for another user's account without permission."""
    engine = await setup_permissions_db()

    # Set up currencies and fund account (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        bank_id = await bank.account("__bank__")
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Create account for user2 (admin) and fund it
        admin_acc = await bank.account("admin_acc")
        from txwtf.core.model import BankAccount

        acc = await session.get(BankAccount, admin_acc)
        acc.user_id = 2
        session.add(acc)
        await session.commit()

        await bank.transfer(bank_id, admin_acc, Decimal("10000"), "USD")

    # User3 (regular user) cannot create order for admin's account
    async with get_session(engine, user_id=3) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        admin_acc = await bank.account("admin_acc")

        with pytest.raises(PermissionError):
            await market.add_limit_order(
                admin_acc, "USD", "BTC", Decimal("1000"), Decimal("1")
            )


@pytest.mark.asyncio
async def test_market_permissions_order_list_as_user():
    """Test MarketOrderGetAsUser permission - user can list own orders."""
    engine = await setup_permissions_db()

    # Set up currencies and create order (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        bank_id = await bank.account("__bank__")
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Create account for user3 and fund it
        user3_acc = await bank.account("user3_acc")
        from txwtf.core.model import BankAccount

        acc = await session.get(BankAccount, user3_acc)
        acc.user_id = 3
        session.add(acc)
        await session.commit()

        await bank.transfer(bank_id, user3_acc, Decimal("10000"), "USD")

        # Create an order for user3
        market = Market(bank, Decimal("0.001"))
        await market.add_limit_order(
            user3_acc, "USD", "BTC", Decimal("1000"), Decimal("1")
        )

    # User can list their own orders
    async with get_session(engine, user_id=3) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        user3_acc = await bank.account("user3_acc")
        orders = await market.list_orders(user3_acc)
        assert len(orders) == 1


@pytest.mark.asyncio
async def test_market_permissions_order_list_denied():
    """Test that user cannot list orders for another user's account without permission."""
    engine = await setup_permissions_db()

    # Set up currencies and create order (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        bank_id = await bank.account("__bank__")
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Create account for user2 (admin) and fund it
        admin_acc = await bank.account("admin_acc")
        from txwtf.core.model import BankAccount

        acc = await session.get(BankAccount, admin_acc)
        acc.user_id = 2
        session.add(acc)
        await session.commit()

        await bank.transfer(bank_id, admin_acc, Decimal("10000"), "USD")

        # Create an order for admin
        market = Market(bank, Decimal("0.001"))
        await market.add_limit_order(
            admin_acc, "USD", "BTC", Decimal("1000"), Decimal("1")
        )

    # User4 (no permissions at all) cannot list admin's orders
    async with get_session(engine, user_id=4) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        admin_acc = await bank.account("admin_acc")

        with pytest.raises(PermissionError):
            await market.list_orders(admin_acc)


@pytest.mark.asyncio
async def test_market_permissions_order_list_as_group_admin():
    """Test MarketOrderGetAsGroup permission - group admin can list orders for group members."""
    engine = await setup_permissions_db()

    # Set up currencies and create order (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        bank_id = await bank.account("__bank__")
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Create account for user3 (regular user) and fund it
        user3_acc = await bank.account("user3_acc")
        from txwtf.core.model import BankAccount

        acc = await session.get(BankAccount, user3_acc)
        acc.user_id = 3
        session.add(acc)
        await session.commit()

        await bank.transfer(bank_id, user3_acc, Decimal("10000"), "USD")

        # Create an order for user3
        market = Market(bank, Decimal("0.001"))
        await market.add_limit_order(
            user3_acc, "USD", "BTC", Decimal("1000"), Decimal("1")
        )

    # User2 is group admin of user_group which contains user3
    # So user2 should be able to list user3's orders
    async with get_session(engine, user_id=2) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        user3_acc = await bank.account("user3_acc")
        orders = await market.list_orders(user3_acc)
        assert len(orders) == 1


@pytest.mark.asyncio
async def test_market_permissions_order_cancel_as_user():
    """Test MarketOrderCancelAsUser permission - user can cancel own order."""
    engine = await setup_permissions_db()

    # Set up currencies and create order (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        bank_id = await bank.account("__bank__")
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Create account for user3 and fund it
        user3_acc = await bank.account("user3_acc")
        from txwtf.core.model import BankAccount

        acc = await session.get(BankAccount, user3_acc)
        acc.user_id = 3
        session.add(acc)
        await session.commit()

        await bank.transfer(bank_id, user3_acc, Decimal("10000"), "USD")

        # Create an order for user3
        market = Market(bank, Decimal("0.001"))
        order = await market.add_limit_order(
            user3_acc, "USD", "BTC", Decimal("1000"), Decimal("1")
        )
        order_id = order.id

    # User can cancel their own order
    async with get_session(engine, user_id=3) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        await market.cancel_limit_order(order_id)

        # Verify order is cancelled
        stmt = select(LimitOrder).where(LimitOrder.id == order_id)
        res = await session.exec(stmt)
        order = res.first()
        assert order.cancelled == True


@pytest.mark.asyncio
async def test_market_permissions_order_cancel_denied():
    """Test that user cannot cancel another user's order without permission."""
    engine = await setup_permissions_db()

    # Set up currencies and create order (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        bank_id = await bank.account("__bank__")
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Create account for user2 (admin) and fund it
        admin_acc = await bank.account("admin_acc")
        from txwtf.core.model import BankAccount

        acc = await session.get(BankAccount, admin_acc)
        acc.user_id = 2
        session.add(acc)
        await session.commit()

        await bank.transfer(bank_id, admin_acc, Decimal("10000"), "USD")

        # Create an order for admin
        market = Market(bank, Decimal("0.001"))
        order = await market.add_limit_order(
            admin_acc, "USD", "BTC", Decimal("1000"), Decimal("1")
        )
        order_id = order.id

    # User4 (no permissions) cannot cancel admin's order
    async with get_session(engine, user_id=4) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        with pytest.raises(PermissionError):
            await market.cancel_limit_order(order_id)


@pytest.mark.asyncio
async def test_market_permissions_order_cancel_as_group_admin():
    """Test MarketOrderCancelAsGroup permission - group admin can cancel orders for group members."""
    engine = await setup_permissions_db()

    # Set up currencies and create order (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        bank_id = await bank.account("__bank__")
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Create account for user3 (regular user) and fund it
        user3_acc = await bank.account("user3_acc")
        from txwtf.core.model import BankAccount

        acc = await session.get(BankAccount, user3_acc)
        acc.user_id = 3
        session.add(acc)
        await session.commit()

        await bank.transfer(bank_id, user3_acc, Decimal("10000"), "USD")

        # Create an order for user3
        market = Market(bank, Decimal("0.001"))
        order = await market.add_limit_order(
            user3_acc, "USD", "BTC", Decimal("1000"), Decimal("1")
        )
        order_id = order.id

    # User2 is group admin of user_group which contains user3
    # So user2 should be able to cancel user3's order
    async with get_session(engine, user_id=2) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        await market.cancel_limit_order(order_id)

        # Verify order is cancelled
        stmt = select(LimitOrder).where(LimitOrder.id == order_id)
        res = await session.exec(stmt)
        order = res.first()
        assert order.cancelled == True


@pytest.mark.asyncio
async def test_market_permissions_exchange_log_get():
    """Test MarketExchangeLogGetAsUser permission."""
    engine = await setup_permissions_db()

    # Set up currencies first (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

    # User with permission can view exchange logs
    async with get_session(engine, user_id=3) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        logs = await market.get_exchange_logs("USD", "BTC")
        assert isinstance(logs, list)

    # User without permission cannot view exchange logs
    async with get_session(engine, user_id=4) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        with pytest.raises(PermissionError):
            await market.get_exchange_logs("USD", "BTC")


@pytest.mark.asyncio
async def test_market_permissions_admin_full_access():
    """Test that admin (user2) has full access to all market operations."""
    engine = await setup_permissions_db()

    # Set up currencies and create order (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        bank_id = await bank.account("__bank__")
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000"))

        # Create account for user4 (other) and fund it
        other_acc = await bank.account("other_acc")
        from txwtf.core.model import BankAccount

        acc = await session.get(BankAccount, other_acc)
        acc.user_id = 4
        session.add(acc)
        await session.commit()

        await bank.transfer(bank_id, other_acc, Decimal("10000"), "USD")

        # Create an order for user4
        market = Market(bank, Decimal("0.001"))
        order = await market.add_limit_order(
            other_acc, "USD", "BTC", Decimal("1000"), Decimal("1")
        )
        order_id = order.id

    # Admin (user2) should have full access
    async with get_session(engine, user_id=2) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        other_acc = await bank.account("other_acc")

        # Can view order book
        order_book = await market.get_order_book("USD", "BTC")
        assert "bids" in order_book

        # Can view trading pairs
        pairs = await market.get_trading_pairs()
        assert isinstance(pairs, list)

        # Can get last price
        price = await market.last_price("USD", "BTC")

        # Can list orders for any account (user4 is not in admin's group but admin has MarketOrderGet)
        orders = await market.list_orders(other_acc)
        assert len(orders) == 1

        # Can cancel any order
        await market.cancel_limit_order(order_id)

        # Verify cancelled
        stmt = select(LimitOrder).where(LimitOrder.id == order_id)
        res = await session.exec(stmt)
        order = res.first()
        assert order.cancelled == True


@pytest.mark.asyncio
async def test_market_order_buy():
    """Test market order buy functionality."""
    getcontext().prec = 8

    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        buyer_id = await bank.account("buyer")
        seller_id = await bank.account("seller")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000"))

        # Fund users
        await bank.transfer(bank_id, buyer_id, Decimal("100000"), "USD")
        await bank.transfer(bank_id, seller_id, Decimal("10"), "BTC")

        # Seller places limit orders (asks) at different prices
        await market.add_limit_order(
            seller_id, "BTC", "USD", Decimal("2"), Decimal("80000")
        )  # 40000 USD/BTC
        await market.add_limit_order(
            seller_id, "BTC", "USD", Decimal("2"), Decimal("84000")
        )  # 42000 USD/BTC
        await market.add_limit_order(
            seller_id, "BTC", "USD", Decimal("2"), Decimal("88000")
        )  # 44000 USD/BTC

        # Buyer executes market order to buy 1 BTC
        result = await market.market_order(
            buyer_id, "buy", "BTC", "USD", Decimal("1"), slippage_percent=Decimal("5")
        )

        # Check result structure
        assert result["side"] == "buy"
        assert result["base_symbol"] == "BTC"
        assert result["quote_symbol"] == "USD"
        assert Decimal(result["requested_amount"]) == Decimal("1")
        assert Decimal(result["fill_amount"]) >= 0

        # Check buyer received BTC
        buyer_btc = await bank.balance(buyer_id, "BTC")
        assert buyer_btc > 0


@pytest.mark.asyncio
async def test_market_order_sell():
    """Test market order sell functionality."""
    getcontext().prec = 8

    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        buyer_id = await bank.account("buyer")
        seller_id = await bank.account("seller")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000"))

        # Fund users
        await bank.transfer(bank_id, buyer_id, Decimal("500000"), "USD")
        await bank.transfer(bank_id, seller_id, Decimal("10"), "BTC")

        # Buyer places limit orders (bids) at different prices
        await market.add_limit_order(
            buyer_id, "USD", "BTC", Decimal("80000"), Decimal("2")
        )  # 40000 USD/BTC
        await market.add_limit_order(
            buyer_id, "USD", "BTC", Decimal("76000"), Decimal("2")
        )  # 38000 USD/BTC
        await market.add_limit_order(
            buyer_id, "USD", "BTC", Decimal("72000"), Decimal("2")
        )  # 36000 USD/BTC

        # Seller executes market order to sell 1 BTC
        result = await market.market_order(
            seller_id, "sell", "BTC", "USD", Decimal("1"), slippage_percent=Decimal("5")
        )

        # Check result structure
        assert result["side"] == "sell"
        assert result["base_symbol"] == "BTC"
        assert result["quote_symbol"] == "USD"
        assert Decimal(result["requested_amount"]) == Decimal("1")
        assert Decimal(result["fill_amount"]) >= 0

        # Check seller received USD
        seller_usd = await bank.balance(seller_id, "USD")
        assert seller_usd > 0


@pytest.mark.asyncio
async def test_market_order_no_liquidity():
    """Test market order fails when no liquidity."""
    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        buyer_id = await bank.account("buyer")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Fund buyer
        await bank.transfer(bank_id, buyer_id, Decimal("100000"), "USD")

        # Try to buy when there are no asks - should fail
        with pytest.raises(MarketError):
            await market.market_order(buyer_id, "buy", "BTC", "USD", Decimal("1"))


@pytest.mark.asyncio
async def test_market_order_invalid_side():
    """Test market order fails with invalid side."""
    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        user_id = await bank.account("user")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Try invalid side
        with pytest.raises(MarketError):
            await market.market_order(user_id, "invalid", "BTC", "USD", Decimal("1"))


@pytest.mark.asyncio
async def test_order_session_validity_after_resolve():
    """Test that order object remains valid after _resolve_order_book commits.

    This test validates the fix for the SQLAlchemy error:
    'Could not refresh instance <LimitOrder at ...>'

    The issue occurred because _resolve_order_book() calls commit() internally,
    which can expire/detach the order object. The fix captures the order ID
    before calling _resolve_order_book and re-fetches by ID afterward.
    """
    getcontext().prec = 8

    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        buyer_id = await bank.account("buyer")
        seller_id = await bank.account("seller")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000"))

        # Fund users
        await bank.transfer(bank_id, buyer_id, Decimal("100000"), "USD")
        await bank.transfer(bank_id, seller_id, Decimal("10"), "BTC")

        # Seller places a limit order (ask)
        seller_order = await market.add_limit_order(
            seller_id, "BTC", "USD", Decimal("1"), Decimal("40000")
        )

        # Verify seller's order is valid and has expected attributes
        assert seller_order is not None
        assert seller_order.id is not None
        assert seller_order.account_id == seller_id

        # Buyer places a matching order that will trigger _resolve_order_book
        # and cause immediate fill (this is where the bug occurred)
        buyer_order = await market.add_limit_order(
            buyer_id, "USD", "BTC", Decimal("40000"), Decimal("1")
        )

        # The returned order should still be valid and accessible
        # Before the fix, this would fail with "Could not refresh instance"
        assert buyer_order is not None
        assert buyer_order.id is not None
        assert buyer_order.account_id == buyer_id

        # Verify we can access order attributes (would fail if object was detached)
        assert buyer_order.amount == Decimal("40000")
        assert buyer_order.exchange_amount == Decimal("1")

        # Verify the order can be re-fetched from the database
        stmt = select(LimitOrder).where(LimitOrder.id == buyer_order.id)
        res = await session.exec(stmt)
        fetched_order = res.first()
        assert fetched_order is not None
        assert fetched_order.id == buyer_order.id

        # Verify the fill happened (proving _resolve_order_book ran)
        assert fetched_order.fill_amount > 0


@pytest.mark.asyncio
async def test_order_session_validity_after_commit():
    """Test that order object is valid immediately after creation and commit.

    This test validates the fix for the SQLAlchemy errors:
    - 'Could not refresh instance <LimitOrder at ...>'
    - 'MissingGreenlet: greenlet_spawn has not been called'

    The issue occurred because:
    1. commit() can expire session objects
    2. refresh() may fail if the object is in a detached/expired state
    3. Accessing attributes on expired objects triggers lazy loading which fails
       in async context with MissingGreenlet error

    The fix uses SQLAlchemy's inspect() to get the order ID from the identity map
    without triggering lazy loading, then handles refresh() failure gracefully
    since we already have the ID.

    This specifically tests the scenario where an order is placed that does NOT
    immediately match (unlike test_order_session_validity_after_resolve which
    tests immediate matching).
    """
    getcontext().prec = 8

    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        seller_id = await bank.account("seller")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000"))

        # Fund user
        await bank.transfer(bank_id, seller_id, Decimal("10"), "BTC")

        # Place a single order that will NOT be matched immediately
        # (no counterparty orders exist)
        order = await market.add_limit_order(
            seller_id, "BTC", "USD", Decimal("1"), Decimal("50000")
        )

        # The returned order should be valid and accessible immediately
        # Before the fix, this could fail with "Could not refresh instance"
        assert order is not None
        assert order.id is not None
        assert order.account_id == seller_id

        # Verify we can access all order attributes
        assert order.amount == Decimal("1")
        assert order.exchange_amount == Decimal("50000")
        assert order.price == Decimal("1") / Decimal(
            "50000"
        )  # amount / exchange_amount
        assert order.fill_amount == Decimal("0")  # Not matched yet
        assert order.cancelled == False

        # Verify order is in the database
        stmt = select(LimitOrder).where(LimitOrder.id == order.id)
        res = await session.exec(stmt)
        fetched_order = res.first()
        assert fetched_order is not None
        assert fetched_order.id == order.id
        assert fetched_order.amount == order.amount


@pytest.mark.asyncio
async def test_market_order_with_slippage():
    """Test market order respects slippage settings."""
    getcontext().prec = 8

    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        buyer_id = await bank.account("buyer")
        seller_id = await bank.account("seller")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000"))

        # Fund users
        await bank.transfer(bank_id, buyer_id, Decimal("50000"), "USD")
        await bank.transfer(bank_id, seller_id, Decimal("10"), "BTC")

        # Seller places ask at 40000 USD/BTC
        await market.add_limit_order(
            seller_id, "BTC", "USD", Decimal("1"), Decimal("40000")
        )

        # Buyer executes market order with 2% slippage
        result = await market.market_order(
            buyer_id, "buy", "BTC", "USD", Decimal("1"), slippage_percent=Decimal("2")
        )

        # Should succeed
        assert Decimal(result["fill_amount"]) >= 0
        # Execution price should be within slippage of best price
        price_limit = Decimal(result["price_limit"])
        # Best ask is 40000, slippage 2% means max is 40800
        assert price_limit <= Decimal("40800")


@pytest.mark.asyncio
async def test_order_book_binned_basic():
    """Test basic binned order book functionality."""
    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        buyer_id = await bank.account("buyer")
        seller_id = await bank.account("seller")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("10000000"))
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000"))

        # Fund users
        await bank.transfer(bank_id, buyer_id, Decimal("500000"), "USD")
        await bank.transfer(bank_id, seller_id, Decimal("10"), "BTC")

        # Create multiple bids at different prices (buying BTC with USD)
        # Bid format: add_limit_order(account, "USD", "BTC", usd_amount, btc_wanted)
        # Price = usd_amount / btc_wanted
        await market.add_limit_order(
            buyer_id, "USD", "BTC", Decimal("38000"), Decimal("1")
        )  # 38000 USD/BTC
        await market.add_limit_order(
            buyer_id, "USD", "BTC", Decimal("37000"), Decimal("1")
        )  # 37000 USD/BTC
        await market.add_limit_order(
            buyer_id, "USD", "BTC", Decimal("36000"), Decimal("1")
        )  # 36000 USD/BTC

        # Create multiple asks at different prices (selling BTC for USD)
        # Ask format: add_limit_order(account, "BTC", "USD", btc_amount, usd_wanted)
        # Price = usd_wanted / btc_amount
        await market.add_limit_order(
            seller_id, "BTC", "USD", Decimal("1"), Decimal("42000")
        )  # 42000 USD/BTC
        await market.add_limit_order(
            seller_id, "BTC", "USD", Decimal("1"), Decimal("43000")
        )  # 43000 USD/BTC
        await market.add_limit_order(
            seller_id, "BTC", "USD", Decimal("1"), Decimal("44000")
        )  # 44000 USD/BTC

        # Get binned order book
        binned = await market.get_order_book_binned("BTC", "USD", num_bins=5)

        # Verify structure
        assert binned["base"] == "BTC"
        assert binned["quote"] == "USD"
        assert "bid_bins" in binned
        assert "ask_bins" in binned
        assert "num_bids" in binned
        assert "num_asks" in binned
        assert "best_bid" in binned
        assert "best_ask" in binned
        assert "spread" in binned
        assert "mid_price" in binned

        # Verify counts
        assert binned["num_bids"] == 3
        assert binned["num_asks"] == 3

        # Verify best prices (best bid is highest at 38000, best ask is lowest at 42000)
        assert Decimal(binned["best_bid"]) == Decimal("38000")
        assert Decimal(binned["best_ask"]) == Decimal("42000")

        # Verify spread
        assert Decimal(binned["spread"]) == Decimal("4000")  # 42000 - 38000

        # Verify mid price
        assert Decimal(binned["mid_price"]) == Decimal("40000")  # (38000 + 42000) / 2


@pytest.mark.asyncio
async def test_order_book_binned_single_price():
    """Test binned order book when all orders are at the same price."""
    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        user1_id = await bank.account("user1")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Fund user
        await bank.transfer(bank_id, user1_id, Decimal("200000"), "USD")

        # Create multiple bids at the same price
        await market.add_limit_order(
            user1_id, "USD", "BTC", Decimal("40000"), Decimal("1")
        )
        await market.add_limit_order(
            user1_id, "USD", "BTC", Decimal("40000"), Decimal("1")
        )
        await market.add_limit_order(
            user1_id, "USD", "BTC", Decimal("40000"), Decimal("1")
        )

        # Get binned order book
        binned = await market.get_order_book_binned("BTC", "USD", num_bins=5)

        # Should have 1 bin since all orders at same price
        assert len(binned["bid_bins"]) == 1
        assert binned["bid_bins"][0]["order_count"] == 3
        assert Decimal(binned["bid_bins"][0]["price_min"]) == Decimal("40000")
        assert Decimal(binned["bid_bins"][0]["price_max"]) == Decimal("40000")


@pytest.mark.asyncio
async def test_order_book_binned_empty():
    """Test binned order book with no orders."""
    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Get binned order book with no orders
        binned = await market.get_order_book_binned("BTC", "USD", num_bins=10)

        assert binned["base"] == "BTC"
        assert binned["quote"] == "USD"
        assert binned["bid_bins"] == []
        assert binned["ask_bins"] == []
        assert binned["num_bids"] == 0
        assert binned["num_asks"] == 0
        assert binned["best_bid"] is None
        assert binned["best_ask"] is None
        assert binned["spread"] is None
        assert binned["mid_price"] is None


@pytest.mark.asyncio
async def test_order_book_binned_aggregation():
    """Test that binned order book correctly aggregates amounts and values."""
    async with get_session(await init_db()) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        user1_id = await bank.account("user1")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("10000000"))

        # Fund user
        await bank.transfer(bank_id, user1_id, Decimal("1000000"), "USD")

        # Create bids that will fall into bins
        await market.add_limit_order(
            user1_id, "USD", "BTC", Decimal("38000"), Decimal("1")
        )  # 1 BTC @ 38000
        await market.add_limit_order(
            user1_id, "USD", "BTC", Decimal("38500"), Decimal("2")
        )  # 2 BTC @ 38500
        await market.add_limit_order(
            user1_id, "USD", "BTC", Decimal("40000"), Decimal("1")
        )  # 1 BTC @ 40000
        await market.add_limit_order(
            user1_id, "USD", "BTC", Decimal("40500"), Decimal("0.5")
        )  # 0.5 BTC @ 40500

        # Get binned order book with 10 bins to ensure proper distribution
        binned = await market.get_order_book_binned("BTC", "USD", num_bins=10)

        # Verify we have bins
        assert len(binned["bid_bins"]) > 0

        # Total order count across all bins should be 4
        total_orders = sum(b["order_count"] for b in binned["bid_bins"])
        assert total_orders == 4

        # Each bin should have proper structure
        for b in binned["bid_bins"]:
            assert "price_min" in b
            assert "price_max" in b
            assert "price_mid" in b
            assert "total_amount" in b
            assert "total_value" in b
            assert "order_count" in b
            assert b["order_count"] > 0
            assert Decimal(b["price_min"]) <= Decimal(b["price_max"])


@pytest.mark.asyncio
async def test_order_book_binned_permissions():
    """Test that binned order book requires MarketOrderBookGet permission."""
    engine = await setup_permissions_db()

    # Set up currencies first (as root)
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("BTC", "Bitcoin")

    # User with permission can view binned order book
    async with get_session(engine, user_id=3) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        binned = await market.get_order_book_binned("USD", "BTC")
        assert "bid_bins" in binned
        assert "ask_bins" in binned

    # User without permission cannot view binned order book
    async with get_session(engine, user_id=4) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        with pytest.raises(PermissionError):
            await market.get_order_book_binned("USD", "BTC")


@pytest.mark.asyncio
async def test_get_all_exchange_logs():
    """Test paginated retrieval of all exchange logs across currency pairs."""
    engine = await setup_permissions_db()

    # Set up currencies and perform exchanges as root
    async with get_session(engine, user_id=0) as session:
        bank = Bank(session)
        fee = Decimal("0.001")
        market = Market(bank, fee)

        # Set up accounts
        bank_id = await bank.account("__bank__")
        user1_id = await bank.account("test_user1")
        user2_id = await bank.account("test_user2")

        # Set up currencies
        await bank.set_currency_description("USD", "US Dollar")
        await bank.set_currency_description("EUR", "Euro")
        await bank.set_currency_description("GBP", "British Pound")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "USD", True, Decimal("10000"))
        await bank.allow_negative(bank_id, "EUR", True, Decimal("10000"))
        await bank.allow_negative(bank_id, "GBP", True, Decimal("10000"))

        # Fund users
        await bank.transfer(bank_id, user1_id, Decimal("1000.00"), "USD")
        await bank.transfer(bank_id, user2_id, Decimal("1000.00"), "EUR")
        await bank.transfer(bank_id, user2_id, Decimal("500.00"), "GBP")

        # Perform multiple exchanges across different pairs
        await market._exchange(
            user1_id, user2_id, Decimal("100.00"), "USD", Decimal("90.00"), "EUR"
        )
        await market._exchange(
            user1_id, user2_id, Decimal("50.00"), "USD", Decimal("40.00"), "GBP"
        )
        await market._exchange(
            user1_id, user2_id, Decimal("30.00"), "USD", Decimal("27.00"), "EUR"
        )

    # Test admin can get all exchange logs. user_id=2 is the admin-group
    # member holding MarketExchangeLogGet (see setup_permissions_db). This
    # permission is required now that the "zero groups => root" fail-open,
    # which previously let user 1 (root, but with no granted permissions)
    # through on a fresh DB, has been removed.
    async with get_session(engine, user_id=2) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        result = await market.get_all_exchange_logs(limit=10)

        assert "entries" in result
        assert "total_count" in result
        assert "limit" in result
        assert "offset" in result

        assert result["total_count"] == 3
        assert len(result["entries"]) == 3

        # Check entry structure
        entry = result["entries"][0]
        assert "id" in entry
        assert "from_currency" in entry
        assert "to_currency" in entry
        assert "from_amount" in entry
        assert "to_amount" in entry
        assert "timestamp" in entry

    # Test pagination (user_id=2 holds MarketExchangeLogGet)
    async with get_session(engine, user_id=2) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        result1 = await market.get_all_exchange_logs(limit=2, offset=0)
        assert len(result1["entries"]) == 2
        assert result1["total_count"] == 3

        result2 = await market.get_all_exchange_logs(limit=2, offset=2)
        assert len(result2["entries"]) == 1

        # Ensure no duplicates between pages
        ids1 = {e["id"] for e in result1["entries"]}
        ids2 = {e["id"] for e in result2["entries"]}
        assert len(ids1 & ids2) == 0

    # Test that non-admin user (user 4) cannot access all exchange logs
    async with get_session(engine, user_id=4) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        with pytest.raises(PermissionError):
            await market.get_all_exchange_logs()


@pytest.mark.asyncio
async def test_candlestick_cache():
    """Test candlestick caching and retrieval."""
    from datetime import datetime, timedelta, timezone
    from txwtf.core.mkt import CANDLESTICK_INTERVALS

    engine = await init_db()
    # user_id=1 must be a real authorized principal now that the
    # "zero groups => root" fail-open has been removed.
    await create_admin_user(engine, user_id=1)

    # Create test data with admin user
    async with get_session(engine, user_id=1) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        # Set up accounts
        bank_id = await bank.account("__bank__")
        user1_id = await bank.account("user1")
        user2_id = await bank.account("user2")

        # Set up currencies
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.set_currency_description("USD", "US Dollar")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000"))
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Fund users
        await bank.transfer(bank_id, user1_id, Decimal("10"), "BTC")
        await bank.transfer(bank_id, user2_id, Decimal("500000"), "USD")

        # Get currency IDs
        from sqlmodel import select
        from txwtf.core.model import Currency

        stmt = select(Currency).where(Currency.symbol == "BTC")
        btc = (await session.exec(stmt)).first()
        stmt = select(Currency).where(Currency.symbol == "USD")
        usd = (await session.exec(stmt)).first()

        # Perform exchanges at different prices to simulate trading
        await market._exchange(
            user1_id, user2_id, Decimal("1.0"), "BTC", Decimal("42000"), "USD"
        )
        await market._exchange(
            user1_id, user2_id, Decimal("0.5"), "BTC", Decimal("21500"), "USD"
        )
        await market._exchange(
            user1_id, user2_id, Decimal("0.8"), "BTC", Decimal("34400"), "USD"
        )

    # Test candlestick retrieval
    async with get_session(engine, user_id=1) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        # Test with 1 hour interval
        result = await market.get_candlesticks("BTC", "USD", interval="1h", limit=100)

        assert "candles" in result
        assert "interval" in result
        assert "interval_minutes" in result
        assert "base_symbol" in result
        assert "quote_symbol" in result
        assert "count" in result

        assert result["interval"] == "1h"
        assert result["interval_minutes"] == 60
        assert result["base_symbol"] == "BTC"
        assert result["quote_symbol"] == "USD"

        # Should have at least 1 candle (all trades may be in same candle period)
        assert result["count"] >= 1
        assert len(result["candles"]) >= 1

        # Check candle structure
        candle = result["candles"][0]
        assert "timestamp" in candle
        assert "open" in candle
        assert "high" in candle
        assert "low" in candle
        assert "close" in candle
        assert "volume" in candle
        assert "quote_volume" in candle
        assert "trade_count" in candle

        # Verify OHLCV values are reasonable
        assert float(candle["high"]) >= float(candle["low"])
        assert float(candle["open"]) >= float(candle["low"])
        assert float(candle["open"]) <= float(candle["high"])
        assert float(candle["close"]) >= float(candle["low"])
        assert float(candle["close"]) <= float(candle["high"])
        assert float(candle["volume"]) > 0
        assert candle["trade_count"] >= 1


@pytest.mark.asyncio
async def test_candlestick_intervals():
    """Test that all candlestick intervals are supported."""
    from txwtf.core.mkt import CANDLESTICK_INTERVALS

    engine = await init_db()
    # user_id=1 must be a real authorized principal now that the
    # "zero groups => root" fail-open has been removed.
    await create_admin_user(engine, user_id=1)

    # Create minimal test data
    async with get_session(engine, user_id=1) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        # Set up accounts
        bank_id = await bank.account("__bank__")
        user1_id = await bank.account("user1")
        user2_id = await bank.account("user2")

        # Set up currencies
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.set_currency_description("USD", "US Dollar")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000"))
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Fund users
        await bank.transfer(bank_id, user1_id, Decimal("10"), "BTC")
        await bank.transfer(bank_id, user2_id, Decimal("500000"), "USD")

        # Perform one exchange
        await market._exchange(
            user1_id, user2_id, Decimal("1.0"), "BTC", Decimal("42000"), "USD"
        )

    # Test all supported intervals
    async with get_session(engine, user_id=1) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        expected_intervals = {
            "1m": 1,
            "5m": 5,
            "15m": 15,
            "30m": 30,
            "1h": 60,
            "4h": 240,
            "1d": 1440,
            "1w": 10080,
        }

        for interval, expected_minutes in expected_intervals.items():
            result = await market.get_candlesticks("BTC", "USD", interval=interval)
            assert result["interval"] == interval
            assert result["interval_minutes"] == expected_minutes
            assert "candles" in result


@pytest.mark.asyncio
async def test_candlestick_no_trades():
    """Test candlesticks with no trades returns empty array."""
    engine = await init_db()

    # Create currencies but no trades
    async with get_session(engine, user_id=1) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        # Set up currencies only
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.set_currency_description("USD", "US Dollar")

    # Test candlesticks with no trades
    async with get_session(engine, user_id=1) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        result = await market.get_candlesticks("BTC", "USD", interval="1h")

        assert result["candles"] == []
        assert result["count"] == 0
        assert result["interval"] == "1h"


@pytest.mark.asyncio
async def test_price_change():
    """Test price change calculation over time."""
    from datetime import datetime, timedelta

    engine = await init_db()
    # user_id=1 must be a real authorized principal now that the
    # "zero groups => root" fail-open has been removed.
    await create_admin_user(engine, user_id=1)

    # Create test data
    async with get_session(engine, user_id=1) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        # Set up accounts
        bank_id = await bank.account("__bank__")
        user1_id = await bank.account("user1")
        user2_id = await bank.account("user2")

        # Set up currencies
        await bank.set_currency_description("BTC", "Bitcoin")
        await bank.set_currency_description("USD", "US Dollar")

        # Allow negative for bank
        await bank.allow_negative(bank_id, "BTC", True, Decimal("1000"))
        await bank.allow_negative(bank_id, "USD", True, Decimal("1000000"))

        # Fund users
        await bank.transfer(bank_id, user1_id, Decimal("10"), "BTC")
        await bank.transfer(bank_id, user2_id, Decimal("500000"), "USD")

        # Perform trades
        await market._exchange(
            user1_id, user2_id, Decimal("1.0"), "BTC", Decimal("40000"), "USD"
        )
        await market._exchange(
            user1_id, user2_id, Decimal("1.0"), "BTC", Decimal("42000"), "USD"
        )

    # Test price change
    async with get_session(engine, user_id=1) as session:
        bank = Bank(session)
        market = Market(bank, Decimal("0.001"))

        result = await market.get_price_change("BTC", "USD", hours=24)

        assert "current_price" in result
        assert "open_price" in result
        assert "high" in result
        assert "low" in result
        assert "change_percent" in result
        assert "hours" in result

        # Verify prices are returned as strings
        assert result["current_price"] is not None
        assert result["hours"] == 24
        assert Decimal(result["current_price"]) > 0


# pytest test_mkt.py
# pip install pytest-asyncio
