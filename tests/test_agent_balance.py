"""
Tests for the TradingAgent WebSocket-driven balance caching.

Tests cover:
- Balance cache initialization
- Balance updates from WebSocket BANK_BALANCE_CHANGED events
- Cache fallback to API when WebSocket not connected
- Integration with Bank.transfer emitting balance events
"""

import pytest
import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from sqlmodel import SQLModel

from txwtf.core.bank import Bank
from txwtf.core.db import get_engine, get_session
from txwtf.core.events import (
    EventType,
    EventCategory,
    TxEvent,
    init_event_bus,
    shutdown_event_bus,
    get_event_bus,
    is_event_bus_initialized,
    emit_bank_event,
)
from txwtf.agents import TradingAgent, TradingStrategy


async def init_db():
    """Initialize an in-memory test database."""
    db_url = "sqlite+aiosqlite:///:memory:"
    engine = get_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    return engine


def create_test_agent(
    mock_client, use_websocket=False, strategy=TradingStrategy.MOMENTUM
):
    """Helper to create a TradingAgent with default test parameters."""
    return TradingAgent(
        client=mock_client,
        username="test_agent",
        password="password",
        strategy=strategy,
        base_interval=1.0,
        max_retries=3,
        retry_delay=0.1,
        exit_on_error=False,
        use_websocket=use_websocket,
    )


class TestAgentBalanceCache:
    """Tests for TradingAgent balance caching."""

    def test_balance_cache_initialized_empty(self):
        """Test that balance cache starts empty."""
        mock_client = MagicMock()
        agent = create_test_agent(mock_client)

        assert agent._balance_cache == {}
        assert agent._balance_cache_valid is False

    def test_handle_balance_event_updates_cache(self):
        """Test that balance events update the cache."""
        mock_client = MagicMock()
        agent = create_test_agent(mock_client)
        agent.account_id = 123

        # Simulate receiving a balance changed event
        event = {
            "type": "bank.balance_changed",
            "data": {
                "account_id": 123,
                "currency": "USD",
                "balance": "1000.50",
            },
        }

        agent._handle_balance_event(event)

        assert "USD" in agent._balance_cache
        assert agent._balance_cache["USD"] == Decimal("1000.50")

    def test_handle_balance_event_ignores_other_accounts(self):
        """Test that balance events for other accounts are ignored."""
        mock_client = MagicMock()
        agent = create_test_agent(mock_client)
        agent.account_id = 123

        # Event for a different account
        event = {
            "type": "bank.balance_changed",
            "data": {
                "account_id": 999,  # Different account
                "currency": "USD",
                "balance": "5000.00",
            },
        }

        agent._handle_balance_event(event)

        # Cache should not be updated
        assert "USD" not in agent._balance_cache

    def test_handle_balance_event_handles_missing_data(self):
        """Test that malformed events don't crash the handler."""
        mock_client = MagicMock()
        agent = create_test_agent(mock_client)
        agent.account_id = 123

        # Event with missing fields
        event = {"type": "bank.balance_changed", "data": {}}
        agent._handle_balance_event(event)

        # Event with no data
        event = {"type": "bank.balance_changed"}
        agent._handle_balance_event(event)

        # Should not crash and cache should remain empty
        assert agent._balance_cache == {}

    @pytest.mark.asyncio
    async def test_get_balance_uses_cache_when_ws_connected(self):
        """Test that _get_balance uses cache when WebSocket is connected."""
        mock_client = MagicMock()
        mock_client.bank.balance = AsyncMock(return_value=Decimal("500.00"))

        agent = create_test_agent(mock_client, use_websocket=True)
        agent.account_id = 123
        agent._ws_connected = True
        agent._balance_cache = {"USD": Decimal("1000.00")}

        balance = await agent._get_balance("USD")

        # Should return cached value
        assert balance == Decimal("1000.00")
        # API should NOT have been called
        mock_client.bank.balance.assert_not_called()

    @pytest.mark.asyncio
    async def test_get_balance_fetches_from_api_when_cache_miss(self):
        """Test that _get_balance fetches from API on cache miss."""
        mock_client = MagicMock()
        mock_client.bank.balance = AsyncMock(return_value=Decimal("500.00"))

        agent = create_test_agent(mock_client, use_websocket=True)
        agent.account_id = 123
        agent._ws_connected = True
        agent._balance_cache = {}  # Empty cache

        balance = await agent._get_balance("USD")

        # Should return API value
        assert balance == Decimal("500.00")
        # API should have been called
        mock_client.bank.balance.assert_called_once_with(123, "USD")
        # Cache should now be updated
        assert agent._balance_cache["USD"] == Decimal("500.00")

    @pytest.mark.asyncio
    async def test_get_balance_fetches_from_api_when_ws_disconnected(self):
        """Test that _get_balance always fetches from API when WS is disconnected."""
        mock_client = MagicMock()
        mock_client.bank.balance = AsyncMock(return_value=Decimal("750.00"))

        agent = create_test_agent(mock_client, use_websocket=False)
        agent.account_id = 123
        agent._ws_connected = False
        agent._balance_cache = {"USD": Decimal("1000.00")}  # Stale cache

        balance = await agent._get_balance("USD")

        # Should return API value even though cache exists
        assert balance == Decimal("750.00")
        # API should have been called
        mock_client.bank.balance.assert_called_once_with(123, "USD")


@pytest.mark.asyncio
class TestBankBalanceEventEmission:
    """Tests for Bank.transfer emitting BANK_BALANCE_CHANGED events.

    Note: These are integration tests that verify the bank properly emits
    balance change events. They use a real database and event bus.
    For simpler unit tests, see TestAgentBalanceCache above.
    """

    @pytest.fixture
    async def event_bus_fixture(self):
        """Initialize global event bus for tests."""
        if is_event_bus_initialized():
            await shutdown_event_bus()
        bus = await init_event_bus()
        yield bus
        await shutdown_event_bus()

    async def test_transfer_emits_balance_changed_events(self, event_bus_fixture):
        """Test that Bank.transfer emits BANK_BALANCE_CHANGED events for user accounts."""
        received_events = []

        async def capture_event(event: TxEvent):
            if event.event_type == EventType.BANK_BALANCE_CHANGED:
                received_events.append(event)

        # Subscribe to the specific user's bank channel (user_id=1)
        subscription = await event_bus_fixture.subscribe("events.bank.1", capture_event)
        await asyncio.sleep(0.05)  # Give time for subscription to register

        try:
            engine = await init_db()
            async with get_session(engine) as session:
                bank = Bank(session)

                # Create accounts
                bank_account = await bank.account("__bank__")
                user1_account = await bank.account("user1")

                # Allow bank to go negative
                await bank.allow_negative(bank_account, "GLD", True, Decimal("10000"))

                # Associate user IDs with accounts for event targeting
                from txwtf.core.model import BankAccount
                from sqlmodel import select

                result = await session.exec(
                    select(BankAccount).where(BankAccount.id == user1_account)
                )
                user1_acc = result.one()
                user1_acc.user_id = 1
                session.add(user1_acc)
                await session.commit()

                # Clear any events from setup
                received_events.clear()

                # Perform transfer
                await bank.transfer(
                    bank_account, user1_account, Decimal("100.00"), "GLD"
                )

                # Give event bus time to process
                await asyncio.sleep(0.1)

                # Should have received balance changed event for user1
                assert len(received_events) >= 1

                # Verify the event data
                assert received_events[0].data["currency"] == "GLD"
                # Balance is returned with full precision from database
                assert Decimal(received_events[0].data["balance"]) == Decimal("100.00")
                assert received_events[0].data["account_id"] == user1_account

        finally:
            await event_bus_fixture.unsubscribe(subscription)

    async def test_transfer_between_users_emits_two_events(self, event_bus_fixture):
        """Test that transfers between user accounts emit events for both."""
        received_events = []

        async def capture_event(event: TxEvent):
            if event.event_type == EventType.BANK_BALANCE_CHANGED:
                received_events.append(event)

        # Subscribe to both user channels
        sub1 = await event_bus_fixture.subscribe("events.bank.1", capture_event)
        sub2 = await event_bus_fixture.subscribe("events.bank.2", capture_event)
        await asyncio.sleep(0.05)

        try:
            engine = await init_db()
            async with get_session(engine) as session:
                bank = Bank(session)

                # Create accounts
                bank_account = await bank.account("__bank__")
                user1_account = await bank.account("user1")
                user2_account = await bank.account("user2")

                # Allow bank to go negative and fund users
                await bank.allow_negative(bank_account, "GLD", True, Decimal("10000"))

                # Set up user IDs
                from txwtf.core.model import BankAccount
                from sqlmodel import select

                result = await session.exec(
                    select(BankAccount).where(BankAccount.id == user1_account)
                )
                user1_acc = result.one()
                user1_acc.user_id = 1

                result = await session.exec(
                    select(BankAccount).where(BankAccount.id == user2_account)
                )
                user2_acc = result.one()
                user2_acc.user_id = 2

                session.add(user1_acc)
                session.add(user2_acc)
                await session.commit()

                # Fund user1
                await bank.transfer(
                    bank_account, user1_account, Decimal("500.00"), "GLD"
                )

                # Give event bus time to process and clear events from funding
                await asyncio.sleep(0.05)
                received_events.clear()

                # Transfer from user1 to user2
                await bank.transfer(
                    user1_account, user2_account, Decimal("100.00"), "GLD"
                )

                await asyncio.sleep(0.1)

                # Should have 2 events - one for each user
                assert len(received_events) == 2

                # Verify both users received balance updates
                account_ids = {e.data.get("account_id") for e in received_events}
                assert user1_account in account_ids
                assert user2_account in account_ids

        finally:
            await event_bus_fixture.unsubscribe(sub1)
            await event_bus_fixture.unsubscribe(sub2)


class TestAgentEventRegistration:
    """Tests for agent WebSocket event registration."""

    def test_agent_registers_balance_event_handler(self):
        """Test that agent registers handler for balance events when using WebSocket."""
        mock_client = MagicMock()
        mock_ws = MagicMock()
        mock_client.ws = mock_ws

        agent = create_test_agent(mock_client, use_websocket=True)

        # The on_event method should be available for registration
        # This just verifies the agent has the handler method
        assert hasattr(agent, "_handle_balance_event")
        assert callable(agent._handle_balance_event)
