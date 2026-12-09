"""
Tests for the TX.WTF Event System.

Tests cover:
- Event creation and serialization
- EventBus publish/subscribe
- Memory backend functionality
- Hierarchical channel publishing
- Event filtering
- Global event bus initialization
"""

import pytest
import asyncio
import json
from datetime import datetime
from typing import List

from txwtf.core.events import (
    # Event types and categories
    EventType,
    EventCategory,
    TxEvent,
    # Backend classes
    BrokerBackend,
    MemoryBackend,
    # EventBus
    EventBus,
    Subscription,
    # Global event bus
    init_event_bus,
    get_event_bus,
    shutdown_event_bus,
    is_event_bus_initialized,
    # Event emission helpers
    emit_event,
    emit_user_event,
    emit_bank_event,
    emit_market_event,
    emit_group_event,
    emit_loan_event,
    emit_system_event,
    emit_stream_event,
)

# =============================================================================
# TxEvent Tests
# =============================================================================


class TestTxEvent:
    """Tests for TxEvent data structure."""

    def test_create_event(self):
        """Test creating a basic event."""
        event = TxEvent(
            event_type=EventType.USER_LOGIN,
            category=EventCategory.USER,
            data={"user_id": 123, "username": "alice"},
        )

        assert event.event_type == EventType.USER_LOGIN
        assert event.category == EventCategory.USER
        assert event.data["user_id"] == 123
        assert event.event_id is not None
        assert isinstance(event.timestamp, datetime)
        assert event.channel == "events"
        assert event.user_id is None
        assert event.target_user_ids == []
        assert event.permissions_required == []
        assert event.metadata == {}

    def test_create_event_with_all_fields(self):
        """Test creating an event with all fields specified."""
        event = TxEvent(
            event_type=EventType.BANK_TRANSFER,
            category=EventCategory.BANK,
            data={"amount": 100, "currency": "USD"},
            event_id="test-event-123",
            user_id=1,
            target_user_ids=[1, 2],
            channel="events.bank.1",
            permissions_required=["BankAccountBalance"],
            metadata={"request_id": "req-456"},
        )

        assert event.event_id == "test-event-123"
        assert event.user_id == 1
        assert event.target_user_ids == [1, 2]
        assert event.channel == "events.bank.1"
        assert event.permissions_required == ["BankAccountBalance"]
        assert event.metadata["request_id"] == "req-456"

    def test_event_to_dict(self):
        """Test serializing an event to dictionary."""
        event = TxEvent(
            event_type=EventType.USER_REGISTERED,
            category=EventCategory.USER,
            data={"username": "bob"},
            user_id=42,
        )

        d = event.to_dict()

        assert d["event_type"] == "user.registered"
        assert d["category"] == "user"
        assert d["data"]["username"] == "bob"
        assert d["user_id"] == 42
        assert "event_id" in d
        assert "timestamp" in d

    def test_event_from_dict(self):
        """Test deserializing an event from dictionary."""
        d = {
            "event_id": "test-123",
            "event_type": "user.login",
            "category": "user",
            "timestamp": "2024-01-15T10:30:00",
            "data": {"user_id": 1},
            "user_id": 1,
            "target_user_ids": [1],
            "channel": "events.user.1",
            "permissions_required": [],
            "metadata": {},
        }

        event = TxEvent.from_dict(d)

        assert event.event_id == "test-123"
        assert event.event_type == EventType.USER_LOGIN
        assert event.category == EventCategory.USER
        assert event.data["user_id"] == 1

    def test_event_to_json(self):
        """Test serializing an event to JSON."""
        event = TxEvent(
            event_type=EventType.MARKET_PRICE_UPDATE,
            category=EventCategory.MARKET,
            data={"pair": "BTC/USD", "price": 50000},
        )

        json_str = event.to_json()

        assert isinstance(json_str, str)
        parsed = json.loads(json_str)
        assert parsed["event_type"] == "market.price_update"
        assert parsed["data"]["pair"] == "BTC/USD"

    def test_event_from_json(self):
        """Test deserializing an event from JSON."""
        json_str = json.dumps(
            {
                "event_id": "json-test",
                "event_type": "group.created",
                "category": "group",
                "timestamp": "2024-01-15T12:00:00",
                "data": {"group_name": "traders"},
                "user_id": None,
                "target_user_ids": [],
                "channel": "events.group",
                "permissions_required": [],
                "metadata": {},
            }
        )

        event = TxEvent.from_json(json_str)

        assert event.event_id == "json-test"
        assert event.event_type == EventType.GROUP_CREATED
        assert event.data["group_name"] == "traders"

    def test_event_roundtrip(self):
        """Test that serialization/deserialization is lossless."""
        original = TxEvent(
            event_type=EventType.LOAN_PAYMENT_MADE,
            category=EventCategory.LOAN,
            data={"loan_id": 1, "amount": 500},
            user_id=10,
            target_user_ids=[10, 20],
            channel="events.loan.10",
            permissions_required=["LoanGetAsUser"],
            metadata={"ip": "127.0.0.1"},
        )

        json_str = original.to_json()
        restored = TxEvent.from_json(json_str)

        assert restored.event_id == original.event_id
        assert restored.event_type == original.event_type
        assert restored.category == original.category
        assert restored.data == original.data
        assert restored.user_id == original.user_id
        assert restored.target_user_ids == original.target_user_ids
        assert restored.channel == original.channel
        assert restored.permissions_required == original.permissions_required
        assert restored.metadata == original.metadata


# =============================================================================
# MemoryBackend Tests
# =============================================================================


class TestMemoryBackend:
    """Tests for the in-memory message broker backend."""

    @pytest.mark.asyncio
    async def test_connect_disconnect(self):
        """Test connecting and disconnecting."""
        backend = MemoryBackend()

        assert not backend.is_connected

        await backend.connect()
        assert backend.is_connected

        await backend.disconnect()
        assert not backend.is_connected

    @pytest.mark.asyncio
    async def test_publish_without_subscribers(self):
        """Test publishing when no subscribers exist."""
        backend = MemoryBackend()
        await backend.connect()

        # Should not raise
        await backend.publish("test.channel", '{"test": "message"}')

        await backend.disconnect()

    @pytest.mark.asyncio
    async def test_publish_subscribe(self):
        """Test basic publish/subscribe."""
        backend = MemoryBackend()
        await backend.connect()

        received = []

        async def subscriber():
            async for msg in backend.subscribe("test.channel"):
                received.append(msg)
                if len(received) >= 2:
                    break

        # Start subscriber in background
        task = asyncio.create_task(subscriber())

        # Give subscriber time to register
        await asyncio.sleep(0.05)

        # Publish messages
        await backend.publish("test.channel", '{"n": 1}')
        await backend.publish("test.channel", '{"n": 2}')

        # Wait for subscriber to receive
        await asyncio.wait_for(task, timeout=2.0)

        assert len(received) == 2
        assert '{"n": 1}' in received
        assert '{"n": 2}' in received

        await backend.disconnect()

    @pytest.mark.asyncio
    async def test_multiple_subscribers(self):
        """Test multiple subscribers to the same channel."""
        backend = MemoryBackend()
        await backend.connect()

        received1 = []
        received2 = []

        async def subscriber1():
            async for msg in backend.subscribe("shared"):
                received1.append(msg)
                if len(received1) >= 1:
                    break

        async def subscriber2():
            async for msg in backend.subscribe("shared"):
                received2.append(msg)
                if len(received2) >= 1:
                    break

        task1 = asyncio.create_task(subscriber1())
        task2 = asyncio.create_task(subscriber2())

        await asyncio.sleep(0.05)
        await backend.publish("shared", '{"broadcast": true}')

        await asyncio.wait_for(asyncio.gather(task1, task2), timeout=2.0)

        assert len(received1) == 1
        assert len(received2) == 1
        assert received1[0] == '{"broadcast": true}'
        assert received2[0] == '{"broadcast": true}'

        await backend.disconnect()

    @pytest.mark.asyncio
    async def test_channel_isolation(self):
        """Test that different channels are isolated."""
        backend = MemoryBackend()
        await backend.connect()

        received_a = []
        received_b = []

        async def sub_a():
            async for msg in backend.subscribe("channel.a"):
                received_a.append(msg)
                if len(received_a) >= 1:
                    break

        async def sub_b():
            async for msg in backend.subscribe("channel.b"):
                received_b.append(msg)
                if len(received_b) >= 1:
                    break

        task_a = asyncio.create_task(sub_a())
        task_b = asyncio.create_task(sub_b())

        await asyncio.sleep(0.05)

        await backend.publish("channel.a", '{"for": "a"}')
        await backend.publish("channel.b", '{"for": "b"}')

        await asyncio.wait_for(asyncio.gather(task_a, task_b), timeout=2.0)

        assert received_a == ['{"for": "a"}']
        assert received_b == ['{"for": "b"}']

        await backend.disconnect()

    @pytest.mark.asyncio
    async def test_publish_not_connected_raises(self):
        """Test that publishing when not connected raises an error."""
        backend = MemoryBackend()

        with pytest.raises(RuntimeError, match="not connected"):
            await backend.publish("test", "{}")

    @pytest.mark.asyncio
    async def test_subscribe_not_connected_raises(self):
        """Test that subscribing when not connected raises an error."""
        backend = MemoryBackend()

        with pytest.raises(RuntimeError, match="not connected"):
            async for _ in backend.subscribe("test"):
                pass


# =============================================================================
# EventBus Tests
# =============================================================================


class TestEventBus:
    """Tests for the EventBus class."""

    @pytest.fixture
    async def bus(self):
        """Create and start an EventBus with memory backend."""
        backend = MemoryBackend()
        bus = EventBus(backend)
        await bus.start()
        yield bus
        await bus.stop()

    @pytest.mark.asyncio
    async def test_start_stop(self):
        """Test starting and stopping the event bus."""
        backend = MemoryBackend()
        bus = EventBus(backend)

        assert not bus.is_running

        await bus.start()
        assert bus.is_running
        assert backend.is_connected

        await bus.stop()
        assert not bus.is_running
        assert not backend.is_connected

    @pytest.mark.asyncio
    async def test_publish_event(self, bus):
        """Test publishing an event."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        await bus.subscribe("events.test", callback)
        await asyncio.sleep(0.05)

        event = TxEvent(
            event_type=EventType.USER_LOGIN,
            category=EventCategory.USER,
            channel="events.test",
            data={"user_id": 1},
        )

        await bus.publish(event)
        await asyncio.sleep(0.1)

        assert len(received) == 1
        assert received[0].event_type == EventType.USER_LOGIN

    @pytest.mark.asyncio
    async def test_hierarchical_publish(self, bus):
        """Test that events are published to parent channels."""
        received_specific = []
        received_parent = []
        received_root = []

        async def cb_specific(event: TxEvent):
            received_specific.append(event)

        async def cb_parent(event: TxEvent):
            received_parent.append(event)

        async def cb_root(event: TxEvent):
            received_root.append(event)

        await bus.subscribe("events.user.123", cb_specific)
        await bus.subscribe("events.user", cb_parent)
        await bus.subscribe("events", cb_root)
        await asyncio.sleep(0.05)

        event = TxEvent(
            event_type=EventType.USER_LOGIN,
            category=EventCategory.USER,
            channel="events.user.123",
            data={"user_id": 123},
        )

        await bus.publish(event)
        await asyncio.sleep(0.1)

        # All three should receive the event
        assert len(received_specific) == 1
        assert len(received_parent) == 1
        assert len(received_root) == 1

    @pytest.mark.asyncio
    async def test_subscribe_with_filter(self, bus):
        """Test subscribing with a filter function."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        # Only receive login events
        await bus.subscribe(
            "events.user",
            callback,
            filter_func=lambda e: e.event_type == EventType.USER_LOGIN,
        )
        await asyncio.sleep(0.05)

        # Publish login event
        login = TxEvent(
            event_type=EventType.USER_LOGIN,
            category=EventCategory.USER,
            channel="events.user",
            data={"user_id": 1},
        )
        await bus.publish(login)

        # Publish logout event
        logout = TxEvent(
            event_type=EventType.USER_LOGOUT,
            category=EventCategory.USER,
            channel="events.user",
            data={"user_id": 1},
        )
        await bus.publish(logout)

        await asyncio.sleep(0.1)

        # Only login should be received
        assert len(received) == 1
        assert received[0].event_type == EventType.USER_LOGIN

    @pytest.mark.asyncio
    async def test_unsubscribe(self, bus):
        """Test unsubscribing from a channel."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        subscription = await bus.subscribe("events.test", callback)
        await asyncio.sleep(0.05)

        # Publish first event
        event1 = TxEvent(
            event_type=EventType.USER_LOGIN,
            category=EventCategory.USER,
            channel="events.test",
            data={"n": 1},
        )
        await bus.publish(event1)
        await asyncio.sleep(0.1)

        assert len(received) == 1

        # Unsubscribe
        await bus.unsubscribe(subscription)
        await asyncio.sleep(0.05)

        # Publish second event
        event2 = TxEvent(
            event_type=EventType.USER_LOGIN,
            category=EventCategory.USER,
            channel="events.test",
            data={"n": 2},
        )
        await bus.publish(event2)
        await asyncio.sleep(0.1)

        # Should still only have the first event
        assert len(received) == 1

    @pytest.mark.asyncio
    async def test_stream(self, bus):
        """Test async iteration over events."""
        events_to_send = [
            TxEvent(
                event_type=EventType.MARKET_PRICE_UPDATE,
                category=EventCategory.MARKET,
                channel="events.market.prices",
                data={"price": i * 100},
            )
            for i in range(3)
        ]

        received = []

        async def publisher():
            await asyncio.sleep(0.05)
            for event in events_to_send:
                await bus.publish(event)
                await asyncio.sleep(0.01)

        async def subscriber():
            count = 0
            async for event in bus.stream("events.market.prices"):
                received.append(event)
                count += 1
                if count >= 3:
                    break

        await asyncio.gather(publisher(), asyncio.wait_for(subscriber(), timeout=2.0))

        assert len(received) == 3

    @pytest.mark.asyncio
    async def test_publish_not_running_raises(self):
        """Test that publishing when not running raises an error."""
        backend = MemoryBackend()
        bus = EventBus(backend)

        event = TxEvent(
            event_type=EventType.USER_LOGIN,
            category=EventCategory.USER,
            data={},
        )

        with pytest.raises(RuntimeError, match="not running"):
            await bus.publish(event)


# =============================================================================
# Global EventBus Tests
# =============================================================================


class TestGlobalEventBus:
    """Tests for global event bus initialization."""

    @pytest.mark.asyncio
    async def test_init_and_get(self):
        """Test initializing and getting the global event bus."""
        # Ensure clean state
        if is_event_bus_initialized():
            await shutdown_event_bus()

        assert not is_event_bus_initialized()

        bus = await init_event_bus()

        assert is_event_bus_initialized()
        assert get_event_bus() is bus
        assert bus.is_running

        await shutdown_event_bus()
        assert not is_event_bus_initialized()

    @pytest.mark.asyncio
    async def test_get_without_init_raises(self):
        """Test that getting the bus without init raises an error."""
        if is_event_bus_initialized():
            await shutdown_event_bus()

        with pytest.raises(RuntimeError, match="not initialized"):
            get_event_bus()

    @pytest.mark.asyncio
    async def test_init_with_backend_type(self):
        """Test initializing with different backend types."""
        if is_event_bus_initialized():
            await shutdown_event_bus()

        bus = await init_event_bus(backend_type="memory")

        assert isinstance(bus.backend, MemoryBackend)

        await shutdown_event_bus()

    @pytest.mark.asyncio
    async def test_init_with_explicit_backend(self):
        """Test initializing with an explicit backend instance."""
        if is_event_bus_initialized():
            await shutdown_event_bus()

        backend = MemoryBackend()
        bus = await init_event_bus(backend=backend)

        assert bus.backend is backend

        await shutdown_event_bus()


# =============================================================================
# Event Emission Helper Tests
# =============================================================================


class TestEventEmissionHelpers:
    """Tests for event emission helper functions."""

    @pytest.fixture
    async def event_bus(self):
        """Initialize global event bus for tests."""
        if is_event_bus_initialized():
            await shutdown_event_bus()
        bus = await init_event_bus()
        yield bus
        await shutdown_event_bus()

    @pytest.mark.asyncio
    async def test_emit_event(self, event_bus):
        """Test the emit_event helper."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        await event_bus.subscribe("events.user.1", callback)
        await asyncio.sleep(0.05)

        event = TxEvent(
            event_type=EventType.USER_LOGIN,
            category=EventCategory.USER,
            channel="events.user.1",
            data={"user_id": 1},
        )

        await emit_event(event)
        await asyncio.sleep(0.1)

        assert len(received) == 1

    @pytest.mark.asyncio
    async def test_emit_user_event(self, event_bus):
        """Test the emit_user_event helper."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        await event_bus.subscribe("events.user.42", callback)
        await asyncio.sleep(0.05)

        await emit_user_event(
            event_type=EventType.USER_UPDATED,
            user_id=42,
            data={"field": "email", "value": "new@example.com"},
        )
        await asyncio.sleep(0.1)

        assert len(received) == 1
        assert received[0].event_type == EventType.USER_UPDATED
        assert received[0].category == EventCategory.USER
        assert received[0].channel == "events.user.42"
        assert received[0].user_id == 42

    @pytest.mark.asyncio
    async def test_emit_bank_event(self, event_bus):
        """Test the emit_bank_event helper."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        await event_bus.subscribe("events.bank.10", callback)
        await asyncio.sleep(0.05)

        await emit_bank_event(
            event_type=EventType.BANK_TRANSFER,
            user_id=10,
            data={"amount": 100, "currency": "USD"},
            target_user_ids=[10, 20],
        )
        await asyncio.sleep(0.1)

        assert len(received) == 1
        assert received[0].category == EventCategory.BANK
        assert received[0].target_user_ids == [10, 20]

    @pytest.mark.asyncio
    async def test_emit_market_event_public(self, event_bus):
        """Test the emit_market_event helper for public events."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        await event_bus.subscribe("events.market.prices", callback)
        await asyncio.sleep(0.05)

        await emit_market_event(
            event_type=EventType.MARKET_PRICE_UPDATE,
            data={"pair": "BTC/USD", "price": 50000},
            public=True,
        )
        await asyncio.sleep(0.1)

        assert len(received) == 1
        assert received[0].channel == "events.market.prices"

    @pytest.mark.asyncio
    async def test_emit_market_event_private(self, event_bus):
        """Test the emit_market_event helper for private events."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        await event_bus.subscribe("events.market.trades", callback)
        await asyncio.sleep(0.05)

        await emit_market_event(
            event_type=EventType.MARKET_TRADE_EXECUTED,
            data={"order_id": 123, "filled": 10},
            public=False,
        )
        await asyncio.sleep(0.1)

        assert len(received) == 1
        assert received[0].channel == "events.market.trades"

    @pytest.mark.asyncio
    async def test_emit_group_event(self, event_bus):
        """Test the emit_group_event helper."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        await event_bus.subscribe("events.group.5", callback)
        await asyncio.sleep(0.05)

        await emit_group_event(
            event_type=EventType.GROUP_USER_ADDED,
            group_id=5,
            data={"user_id": 100},
            user_id=1,  # Admin who added the user
            target_user_ids=[100],
        )
        await asyncio.sleep(0.1)

        assert len(received) == 1
        assert received[0].category == EventCategory.GROUP
        assert received[0].channel == "events.group.5"

    @pytest.mark.asyncio
    async def test_emit_loan_event(self, event_bus):
        """Test the emit_loan_event helper."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        await event_bus.subscribe("events.loan.7", callback)
        await asyncio.sleep(0.05)

        await emit_loan_event(
            event_type=EventType.LOAN_PAYMENT_MADE,
            user_id=7,
            data={"loan_id": 99, "amount": 500},
        )
        await asyncio.sleep(0.1)

        assert len(received) == 1
        assert received[0].category == EventCategory.LOAN

    @pytest.mark.asyncio
    async def test_emit_system_event(self, event_bus):
        """Test the emit_system_event helper."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        await event_bus.subscribe("events.system", callback)
        await asyncio.sleep(0.05)

        await emit_system_event(
            event_type=EventType.SYSTEM_SETTING_CHANGED,
            data={"setting": "site_logo", "value": "/new/logo.png"},
            user_id=1,
        )
        await asyncio.sleep(0.1)

        assert len(received) == 1
        assert received[0].category == EventCategory.SYSTEM

    @pytest.mark.asyncio
    async def test_emit_stream_event(self, event_bus):
        """Test the emit_stream_event helper."""
        received = []

        async def callback(event: TxEvent):
            received.append(event)

        await event_bus.subscribe("streams.my-stream", callback)
        await asyncio.sleep(0.05)

        await emit_stream_event(
            event_type=EventType.STREAM_MESSAGE,
            stream_id=123,
            stream_slug="my-stream",
            data={"message": "Hello, world!"},
            user_id=42,
        )
        await asyncio.sleep(0.1)

        assert len(received) == 1
        assert received[0].category == EventCategory.STREAM
        assert received[0].channel == "streams.my-stream"
        assert received[0].data["stream_id"] == 123
        assert received[0].data["stream_slug"] == "my-stream"

    @pytest.mark.asyncio
    async def test_emit_without_bus_silently_skips(self):
        """Test that emitting without initialized bus doesn't raise."""
        if is_event_bus_initialized():
            await shutdown_event_bus()

        # Should not raise
        await emit_user_event(
            event_type=EventType.USER_LOGIN,
            user_id=1,
            data={},
        )


# =============================================================================
# Event Type and Category Tests
# =============================================================================


class TestEventTypes:
    """Tests for event types and categories."""

    def test_all_event_types_have_values(self):
        """Test that all event types have string values."""
        for event_type in EventType:
            assert isinstance(event_type.value, str)
            assert "." in event_type.value  # e.g., "user.login"

    def test_all_categories_have_values(self):
        """Test that all categories have string values."""
        for category in EventCategory:
            assert isinstance(category.value, str)

    def test_event_type_categories_match(self):
        """Test that event type prefixes match their intended categories."""
        category_prefixes = {
            EventCategory.SYSTEM: "system.",
            EventCategory.USER: "user.",
            EventCategory.GROUP: "group.",
            EventCategory.BANK: "bank.",
            EventCategory.MARKET: "market.",
            EventCategory.LOAN: "loan.",
            EventCategory.ADMIN: "admin.",
            EventCategory.STREAM: "stream.",
            EventCategory.SOCIAL: "social.",
            EventCategory.CALL: "call.",
        }

        for event_type in EventType:
            # Find which category prefix this event type starts with
            found = False
            for category, prefix in category_prefixes.items():
                if event_type.value.startswith(prefix):
                    found = True
                    break
            assert found, f"Event type {event_type} doesn't match any category prefix"
