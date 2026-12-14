"""
TX.WTF Event System

This module provides the core event bus and messaging infrastructure for
real-time event streaming throughout the TX.WTF application.

Features:
- Pluggable backends (Memory, Redis, Kafka)
- Hierarchical channel subscriptions
- Event filtering
- Async-first design

Usage:
    from txwtf.core.events import (
        init_event_bus, get_event_bus, shutdown_event_bus,
        TxEvent, EventType, EventCategory
    )

    # Initialize with memory backend (development)
    await init_event_bus()

    # Publish an event
    event = TxEvent(
        event_type=EventType.USER_LOGIN,
        category=EventCategory.USER,
        channel="events.user.123",
        data={"user_id": 123}
    )
    await get_event_bus().publish(event)

    # Subscribe to events
    async def on_event(event: TxEvent):
        print(f"Received: {event.event_type}")

    await get_event_bus().subscribe("events.user", on_event)
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import (
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Set,
)

from txwtf.core.codes import PermissionCode

logger = logging.getLogger(__name__)


# =============================================================================
# Event Categories and Types
# =============================================================================


class EventCategory(str, Enum):
    """High-level event categories for filtering."""

    SYSTEM = "system"  # System-wide events (settings, startup, shutdown)
    USER = "user"  # User-related events (registration, login, profile)
    GROUP = "group"  # Group management events
    BANK = "bank"  # Banking events (transfers, balances)
    MARKET = "market"  # Market events (orders, trades, prices)
    LOAN = "loan"  # Loan events
    ADMIN = "admin"  # Administrative events
    STREAM = "stream"  # User-created stream events
    SOCIAL = "social"  # Social media events (posts, reactions, follows, DMs)
    CALL = "call"  # Calls: ringing, answering, ending (CALLS_AND_GUESTS.md)


class EventType(str, Enum):
    """Specific event types."""

    # System events
    SYSTEM_STARTUP = "system.startup"
    SYSTEM_SHUTDOWN = "system.shutdown"
    # A setting committed at a new rev (txwtf.core.settings, LC2): {path, rev},
    # on internal.settings.changed only, which no WebSocket reaches.
    SYSTEM_SETTING_CHANGED = "system.setting_changed"
    SESSIONS_REVOKED = "system.sessions_revoked"  # Internal; see emit_sessions_revoked

    # User events
    USER_REGISTERED = "user.registered"
    USER_LOGIN = "user.login"
    USER_LOGOUT = "user.logout"
    USER_UPDATED = "user.updated"
    USER_DELETED = "user.deleted"
    USER_STATUS_CHANGED = "user.status_changed"  # User online status changed

    # Group events
    GROUP_CREATED = "group.created"
    GROUP_DELETED = "group.deleted"
    GROUP_USER_ADDED = "group.user_added"
    GROUP_USER_REMOVED = "group.user_removed"
    GROUP_PERMISSION_ADDED = "group.permission_added"
    GROUP_PERMISSION_REMOVED = "group.permission_removed"

    # Bank events
    BANK_TRANSFER = "bank.transfer"
    BANK_ACCOUNT_CREATED = "bank.account_created"
    BANK_ACCOUNT_UPDATED = "bank.account_updated"
    BANK_CURRENCY_CREATED = "bank.currency_created"
    BANK_CURRENCY_UPDATED = "bank.currency_updated"
    BANK_BALANCE_CHANGED = "bank.balance_changed"

    # Market events
    MARKET_ORDER_PLACED = "market.order_placed"
    MARKET_ORDER_FILLED = "market.order_filled"
    MARKET_ORDER_PARTIALLY_FILLED = "market.order_partially_filled"
    MARKET_ORDER_CANCELLED = "market.order_cancelled"
    MARKET_TRADE_EXECUTED = "market.trade_executed"
    MARKET_PRICE_UPDATE = "market.price_update"

    # Loan events
    LOAN_OFFER_CREATED = "loan.offer_created"
    LOAN_OFFER_CANCELLED = "loan.offer_cancelled"
    LOAN_ACCEPTED = "loan.accepted"
    LOAN_PAYMENT_MADE = "loan.payment_made"
    LOAN_COMPLETED = "loan.completed"
    LOAN_DEFAULTED = "loan.defaulted"

    # Admin events
    ADMIN_ACTION = "admin.action"

    # Stream events (user-created streams)
    STREAM_CREATED = "stream.created"
    STREAM_UPDATED = "stream.updated"
    STREAM_DELETED = "stream.deleted"
    STREAM_SUBSCRIBER_ADDED = "stream.subscriber_added"
    STREAM_SUBSCRIBER_REMOVED = "stream.subscriber_removed"
    STREAM_SUBSCRIBER_PERMISSIONS_CHANGED = "stream.subscriber_permissions_changed"
    STREAM_INVITATION_SENT = "stream.invitation_sent"
    STREAM_INVITATION_ACCEPTED = "stream.invitation_accepted"
    STREAM_INVITATION_DECLINED = "stream.invitation_declined"
    STREAM_MESSAGE = "stream.message"  # User-published message

    # Background job events (system category)
    JOB_STARTED = "system.job_started"
    JOB_COMPLETED = "system.job_completed"
    JOB_FAILED = "system.job_failed"

    # Social media events
    POST_CREATED = "social.post_created"
    POST_UPDATED = "social.post_updated"
    POST_DELETED = "social.post_deleted"
    POST_REPOSTED = "social.post_reposted"
    POST_REPLIED = "social.post_replied"
    POST_REACTION_ADDED = "social.reaction_added"
    POST_REACTION_REMOVED = "social.reaction_removed"
    POST_TIPPED = "social.post_tipped"
    POST_UNLOCKED = "social.post_unlocked"
    POST_EXPIRED = "social.post_expired"
    POST_PROMOTED = "social.post_promoted"

    # Follow events
    FOLLOW_CREATED = "social.user_followed"
    FOLLOW_DELETED = "social.user_unfollowed"

    # Direct message events
    DM_CONVERSATION_CREATED = "social.dm_conversation_created"
    DM_MESSAGE_SENT = "social.dm_message_sent"
    DM_MESSAGE_READ = "social.dm_message_read"
    DM_MESSAGE_DELETED = "social.dm_message_deleted"
    DM_MESSAGE_UNLOCKED = "social.dm_message_unlocked"
    DM_MESSAGE_EXPIRED = "social.dm_message_expired"
    DM_REACTION_ADDED = "social.dm_reaction_added"
    DM_REACTION_REMOVED = "social.dm_reaction_removed"
    DM_PARTICIPANT_ADDED = "social.dm_participant_added"
    DM_PARTICIPANT_REMOVED = "social.dm_participant_removed"
    DM_PARTICIPANT_ROLE_CHANGED = "social.dm_participant_role_changed"
    DM_CONVERSATION_UPDATED = "social.dm_conversation_updated"
    DM_CONVERSATION_DELETED = "social.dm_conversation_deleted"
    # Sent to each participant's own events.user.<id> (not social.dm.<id>,
    # which no client may subscribe to): the conversation is now encrypted.
    DM_CONVERSATION_ENCRYPTED = "social.dm_conversation_encrypted"

    # Account monetization & revenue sharing events (POST_TYPES feature 16)
    ACCOUNT_MONETIZED = "social.account_monetized"
    ACCOUNT_DEMONETIZED = "social.account_demonetized"
    MONETIZATION_PAYOUT_COMPLETED = "social.monetization_payout_completed"

    # Mention events
    USER_MENTIONED = "social.user_mentioned"

    # File upload events
    FILE_UPLOADED = "social.file_uploaded"
    FILE_DELETED = "social.file_deleted"

    # Call events (docs/roadmap/CALLS_AND_GUESTS.md, C1c), each sent on the
    # member's own events.user.<id> so every device of the member gets it.
    CALL_RINGING = "call.ringing"
    CALL_UPDATED = "call.updated"
    CALL_ANSWERED_ELSEWHERE = "call.answered_elsewhere"
    CALL_ENDED = "call.ended"
    # Someone a user follows mutually joined or left a call (their in_call
    # setting permitting).
    USER_IN_CALL = "user.in_call"


# =============================================================================
# Event Data Structure
# =============================================================================


@dataclass
class TxEvent:
    """
    Base event structure for all TX.WTF events.

    Attributes:
        event_type: Specific type of event (EventType enum)
        category: High-level category for filtering (EventCategory enum)
        data: Event-specific payload data
        event_id: Unique identifier for this event instance
        timestamp: When the event occurred (UTC)
        user_id: ID of the user who triggered the event (if applicable)
        target_user_ids: List of user IDs this event is relevant to
        channel: The channel this event should be published to
        permissions_required: Permissions needed to receive this event
        metadata: Additional metadata (request ID, IP, etc.)
    """

    event_type: EventType
    category: EventCategory
    data: Dict[str, Any]
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    user_id: Optional[int] = None
    target_user_ids: List[int] = field(default_factory=list)
    channel: str = "events"
    permissions_required: List[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """Serialize event to dictionary for transmission."""
        return {
            "event_id": self.event_id,
            "event_type": (
                self.event_type.value
                if isinstance(self.event_type, EventType)
                else self.event_type
            ),
            "category": (
                self.category.value
                if isinstance(self.category, EventCategory)
                else self.category
            ),
            "timestamp": (
                self.timestamp.isoformat()
                if isinstance(self.timestamp, datetime)
                else self.timestamp
            ),
            "data": self.data,
            "user_id": self.user_id,
            "target_user_ids": self.target_user_ids,
            "channel": self.channel,
            "permissions_required": self.permissions_required,
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "TxEvent":
        """Deserialize event from dictionary."""
        return cls(
            event_id=d["event_id"],
            event_type=EventType(d["event_type"]),
            category=EventCategory(d["category"]),
            timestamp=(
                datetime.fromisoformat(d["timestamp"])
                if isinstance(d["timestamp"], str)
                else d["timestamp"]
            ),
            data=d["data"],
            user_id=d.get("user_id"),
            target_user_ids=d.get("target_user_ids", []),
            channel=d.get("channel", "events"),
            permissions_required=d.get("permissions_required", []),
            metadata=d.get("metadata", {}),
        )

    def to_json(self) -> str:
        """Serialize event to JSON string."""
        return json.dumps(self.to_dict())

    @classmethod
    def from_json(cls, json_str: str) -> "TxEvent":
        """Deserialize event from JSON string."""
        return cls.from_dict(json.loads(json_str))


# =============================================================================
# Backend Abstraction
# =============================================================================


class BrokerBackend(ABC):
    """
    Abstract base class for message broker backends.

    All backends must implement this interface to be pluggable
    into the EventBus.
    """

    @abstractmethod
    async def connect(self) -> None:
        """Establish connection to the broker."""
        pass

    @abstractmethod
    async def disconnect(self) -> None:
        """Close connection to the broker."""
        pass

    @abstractmethod
    async def publish(self, channel: str, message: str) -> None:
        """
        Publish a message to a channel.

        Args:
            channel: The channel name to publish to
            message: The serialized message (JSON string)
        """
        pass

    @abstractmethod
    async def subscribe(self, channel: str) -> AsyncIterator[str]:
        """
        Subscribe to a channel and yield messages.

        Args:
            channel: The channel name to subscribe to

        Yields:
            Serialized messages (JSON strings) as they arrive
        """
        pass

    @abstractmethod
    async def unsubscribe(self, channel: str) -> None:
        """
        Unsubscribe from a channel.

        Args:
            channel: The channel name to unsubscribe from
        """
        pass

    @property
    @abstractmethod
    def is_connected(self) -> bool:
        """Return True if connected to the broker."""
        pass


class MemoryBackend(BrokerBackend):
    """
    In-memory backend for development and testing.

    Features:
    - Zero external dependencies
    - Single-process only (no cross-process communication)
    - Perfect for unit tests and local development

    Limitations:
    - Messages not persisted
    - Single process only
    - No pattern matching on channels
    """

    def __init__(self):
        self._connected = False
        self._subscribers: Dict[str, Set[asyncio.Queue]] = {}
        self._lock = asyncio.Lock()

    async def connect(self) -> None:
        """Connect the memory backend (no-op, always succeeds)."""
        self._connected = True
        logger.debug("MemoryBackend connected")

    async def disconnect(self) -> None:
        """Disconnect and clear all subscriptions."""
        self._connected = False
        async with self._lock:
            # Signal all queues to stop
            for channel, queues in self._subscribers.items():
                for queue in queues:
                    await queue.put(None)  # Sentinel to stop iteration
            self._subscribers.clear()
        logger.debug("MemoryBackend disconnected")

    async def publish(self, channel: str, message: str) -> None:
        """Publish a message to all subscribers of a channel."""
        if not self._connected:
            raise RuntimeError("MemoryBackend not connected")
        async with self._lock:
            if channel in self._subscribers:
                for queue in self._subscribers[channel]:
                    try:
                        await queue.put(message)
                    except Exception as e:
                        logger.warning(f"Failed to publish to queue: {e}")

    async def subscribe(self, channel: str) -> AsyncIterator[str]:
        """Subscribe to a channel and yield messages as they arrive."""
        if not self._connected:
            raise RuntimeError("MemoryBackend not connected")

        queue: asyncio.Queue = asyncio.Queue()

        async with self._lock:
            if channel not in self._subscribers:
                self._subscribers[channel] = set()
            self._subscribers[channel].add(queue)

        try:
            while self._connected:
                try:
                    message = await asyncio.wait_for(queue.get(), timeout=1.0)
                    if message is None:  # Sentinel for disconnect
                        break
                    yield message
                except asyncio.TimeoutError:
                    continue  # Check connection status and continue
        finally:
            async with self._lock:
                if channel in self._subscribers:
                    self._subscribers[channel].discard(queue)
                    if not self._subscribers[channel]:
                        del self._subscribers[channel]

    async def unsubscribe(self, channel: str) -> None:
        """Unsubscribe is handled by the subscribe generator's finally block."""
        pass

    @property
    def is_connected(self) -> bool:
        """Return connection status."""
        return self._connected


class RedisBackend(BrokerBackend):
    """
    Redis Pub/Sub backend for production multi-process deployments.

    Features:
    - Multi-process communication
    - Low latency
    - Optional persistence with Redis Streams
    - Pattern-based subscriptions

    Requirements:
    - redis[hiredis] package
    - Running Redis server
    """

    def __init__(self, url: str = "redis://localhost:6379"):
        self.url = url
        self._redis = None
        self._pubsub = None
        self._connected = False
        self._pubsub_channels: Set[str] = set()

    @property
    def client(self):
        """The connected ``redis.asyncio`` client, or ``None``.

        Shared with other cross-process state that has to reach every worker
        the bus reaches (WebSocket tickets, see :mod:`txwtf.core.ws_ticket`).
        """
        return self._redis if self._connected else None

    async def connect(self) -> None:
        """Connect to Redis server."""
        try:
            import redis.asyncio as redis
        except ImportError:
            raise ImportError(
                "redis package required for RedisBackend. "
                "Install with: pip install redis[hiredis]"
            )

        self._redis = redis.from_url(self.url)
        self._pubsub = self._redis.pubsub()
        self._connected = True
        logger.info(f"RedisBackend connected to {self.url}")

    async def disconnect(self) -> None:
        """Disconnect from Redis server."""
        if self._pubsub:
            if self._pubsub_channels:
                await self._pubsub.unsubscribe(*self._pubsub_channels)
            await self._pubsub.close()
        if self._redis:
            await self._redis.close()
        self._connected = False
        self._pubsub_channels.clear()
        logger.info("RedisBackend disconnected")

    async def publish(self, channel: str, message: str) -> None:
        """Publish a message to a Redis channel."""
        if not self._connected:
            raise RuntimeError("RedisBackend not connected")
        await self._redis.publish(channel, message)

    async def subscribe(self, channel: str) -> AsyncIterator[str]:
        """Subscribe to a Redis channel and yield messages."""
        if not self._connected:
            raise RuntimeError("RedisBackend not connected")

        # Create a new pubsub for this subscription
        try:
            import redis.asyncio as redis
        except ImportError:
            raise ImportError("redis package required")

        pubsub = self._redis.pubsub()
        await pubsub.subscribe(channel)
        self._pubsub_channels.add(channel)

        try:
            async for message in pubsub.listen():
                if not self._connected:
                    break
                if message["type"] == "message":
                    data = message["data"]
                    if isinstance(data, bytes):
                        data = data.decode("utf-8")
                    yield data
        finally:
            await pubsub.unsubscribe(channel)
            self._pubsub_channels.discard(channel)
            await pubsub.close()

    async def unsubscribe(self, channel: str) -> None:
        """Unsubscribe from a Redis channel."""
        if self._pubsub and channel in self._pubsub_channels:
            await self._pubsub.unsubscribe(channel)
            self._pubsub_channels.discard(channel)

    @property
    def is_connected(self) -> bool:
        """Return connection status."""
        return self._connected


class KafkaBackend(BrokerBackend):
    """
    Apache Kafka backend for high-throughput event streaming.

    Features:
    - Persistent event log
    - Consumer groups for scalability
    - Event replay capability
    - High throughput

    Requirements:
    - aiokafka package
    - Running Kafka cluster

    Note: Channels map to Kafka topics. Channel names are converted
    to valid Kafka topic names (dots replaced with underscores).
    """

    def __init__(
        self, bootstrap_servers: str = "localhost:9092", group_id: str = "txwtf"
    ):
        self.bootstrap_servers = bootstrap_servers
        self.group_id = group_id
        self._producer = None
        self._consumers: Dict[str, Any] = {}
        self._connected = False

    def _channel_to_topic(self, channel: str) -> str:
        """Convert channel name to valid Kafka topic name."""
        return channel.replace(".", "_")

    async def connect(self) -> None:
        """Connect to Kafka cluster."""
        try:
            from aiokafka import AIOKafkaProducer
        except ImportError:
            raise ImportError(
                "aiokafka package required for KafkaBackend. "
                "Install with: pip install 'txwtf[kafka]'"
            )

        self._producer = AIOKafkaProducer(bootstrap_servers=self.bootstrap_servers)
        await self._producer.start()
        self._connected = True
        logger.info(f"KafkaBackend connected to {self.bootstrap_servers}")

    async def disconnect(self) -> None:
        """Disconnect from Kafka cluster."""
        if self._producer:
            await self._producer.stop()
        for consumer in self._consumers.values():
            await consumer.stop()
        self._consumers.clear()
        self._connected = False
        logger.info("KafkaBackend disconnected")

    async def publish(self, channel: str, message: str) -> None:
        """Publish a message to a Kafka topic."""
        if not self._connected:
            raise RuntimeError("KafkaBackend not connected")
        topic = self._channel_to_topic(channel)
        await self._producer.send_and_wait(topic, message.encode("utf-8"))

    async def subscribe(self, channel: str) -> AsyncIterator[str]:
        """Subscribe to a Kafka topic and yield messages."""
        if not self._connected:
            raise RuntimeError("KafkaBackend not connected")

        try:
            from aiokafka import AIOKafkaConsumer
        except ImportError:
            raise ImportError(
                "aiokafka package required for KafkaBackend. "
                "Install with: pip install 'txwtf[kafka]'"
            )

        topic = self._channel_to_topic(channel)
        consumer = AIOKafkaConsumer(
            topic,
            bootstrap_servers=self.bootstrap_servers,
            group_id=f"{self.group_id}_{topic}",
            auto_offset_reset="latest",
        )
        await consumer.start()
        self._consumers[channel] = consumer

        try:
            async for msg in consumer:
                if not self._connected:
                    break
                yield msg.value.decode("utf-8")
        finally:
            await consumer.stop()
            self._consumers.pop(channel, None)

    async def unsubscribe(self, channel: str) -> None:
        """Unsubscribe from a Kafka topic."""
        if channel in self._consumers:
            await self._consumers[channel].stop()
            del self._consumers[channel]

    @property
    def is_connected(self) -> bool:
        """Return connection status."""
        return self._connected


# =============================================================================
# Subscription Management
# =============================================================================


@dataclass(eq=False)
class Subscription:
    """Represents an active subscription to a channel."""

    channel: str
    callback: Callable[[TxEvent], Awaitable[None]]
    filter_func: Optional[Callable[[TxEvent], bool]] = None
    id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def __hash__(self) -> int:
        return hash(self.id)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Subscription):
            return NotImplemented
        return self.id == other.id


# =============================================================================
# Event Bus
# =============================================================================


class EventBus:
    """
    Central event bus for TX.WTF messaging.

    The EventBus provides:
    - Publishing events to channels
    - Subscribing to channels with callbacks
    - Async iteration over channel events
    - Event filtering
    - Backend abstraction (memory, redis, kafka)

    Usage:
        # Create with memory backend (development)
        bus = EventBus(MemoryBackend())
        await bus.start()

        # Publish an event
        event = TxEvent(
            event_type=EventType.USER_LOGIN,
            category=EventCategory.USER,
            data={"user_id": 123}
        )
        await bus.publish(event)

        # Subscribe with callback
        async def on_event(event: TxEvent):
            print(f"Received: {event.event_type}")

        await bus.subscribe("events.user", on_event)

        # Or iterate over events
        async for event in bus.stream("events.user"):
            print(f"Received: {event.event_type}")
    """

    def __init__(self, backend: BrokerBackend):
        self.backend = backend
        self._subscriptions: Dict[str, Set[Subscription]] = {}
        self._running = False
        self._tasks: Set[asyncio.Task] = set()
        self._lock = asyncio.Lock()
        self._channel_listeners: Dict[str, asyncio.Task] = {}

    async def start(self) -> None:
        """Start the event bus and connect to backend."""
        await self.backend.connect()
        self._running = True
        logger.info(f"EventBus started with {type(self.backend).__name__}")

    async def stop(self) -> None:
        """Stop the event bus and disconnect from backend."""
        self._running = False

        # Cancel all channel listener tasks
        for task in self._channel_listeners.values():
            task.cancel()

        if self._channel_listeners:
            await asyncio.gather(
                *self._channel_listeners.values(), return_exceptions=True
            )
        self._channel_listeners.clear()

        # Cancel other tasks
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()

        await self.backend.disconnect()
        logger.info("EventBus stopped")

    async def publish(self, event: TxEvent) -> None:
        """
        Publish an event to its configured channel.

        The event will also be published to parent channels.
        For example, publishing to "events.user.123" will also
        publish to "events.user" and "events".

        Args:
            event: The event to publish
        """
        if not self._running:
            raise RuntimeError("EventBus not running")

        message = event.to_json()

        # Publish to the specific channel
        await self.backend.publish(event.channel, message)

        # Also publish to parent channels for hierarchical subscriptions
        parts = event.channel.split(".")
        for i in range(len(parts) - 1, 0, -1):
            parent_channel = ".".join(parts[:i])
            await self.backend.publish(parent_channel, message)

        logger.debug(f"Published {event.event_type} to {event.channel}")

    async def subscribe(
        self,
        channel: str,
        callback: Callable[[TxEvent], Awaitable[None]],
        filter_func: Optional[Callable[[TxEvent], bool]] = None,
    ) -> Subscription:
        """
        Subscribe to a channel with a callback.

        Args:
            channel: The channel to subscribe to
            callback: Async function called for each event
            filter_func: Optional filter function to filter events

        Returns:
            Subscription object that can be used to unsubscribe
        """
        subscription = Subscription(
            channel=channel, callback=callback, filter_func=filter_func
        )

        async with self._lock:
            if channel not in self._subscriptions:
                self._subscriptions[channel] = set()
            self._subscriptions[channel].add(subscription)

            # Start a listener for this channel if not already listening
            if channel not in self._channel_listeners:
                task = asyncio.create_task(self._channel_listener(channel))
                self._channel_listeners[channel] = task
                self._tasks.add(task)

        logger.debug(f"Subscribed to {channel} (id={subscription.id})")
        return subscription

    async def unsubscribe(self, subscription: Subscription) -> None:
        """Remove a subscription."""
        async with self._lock:
            channel = subscription.channel
            if channel in self._subscriptions:
                self._subscriptions[channel].discard(subscription)

                # If no more subscriptions for this channel, stop the listener
                if not self._subscriptions[channel]:
                    del self._subscriptions[channel]
                    if channel in self._channel_listeners:
                        self._channel_listeners[channel].cancel()
                        del self._channel_listeners[channel]
                    await self.backend.unsubscribe(channel)

        logger.debug(f"Unsubscribed from {subscription.channel} (id={subscription.id})")

    async def stream(
        self, channel: str, filter_func: Optional[Callable[[TxEvent], bool]] = None
    ) -> AsyncIterator[TxEvent]:
        """
        Async iterator for events on a channel.

        Args:
            channel: The channel to subscribe to
            filter_func: Optional filter function

        Yields:
            TxEvent objects as they arrive
        """
        async for message in self.backend.subscribe(channel):
            try:
                event = TxEvent.from_json(message)
                if filter_func is None or filter_func(event):
                    yield event
            except Exception as e:
                logger.error(f"Error parsing event: {e}")

    async def _channel_listener(self, channel: str) -> None:
        """Background task that listens to a channel and dispatches to subscribers."""
        try:
            async for message in self.backend.subscribe(channel):
                if not self._running:
                    break

                try:
                    event = TxEvent.from_json(message)
                except Exception as e:
                    logger.error(f"Error parsing event from {channel}: {e}")
                    continue

                # Get current subscriptions
                async with self._lock:
                    subs = list(self._subscriptions.get(channel, set()))

                # Dispatch to all subscribers
                for sub in subs:
                    if sub.filter_func is None or sub.filter_func(event):
                        try:
                            await sub.callback(event)
                        except Exception as e:
                            logger.error(
                                f"Error in subscription callback for {channel}: {e}"
                            )
        except asyncio.CancelledError:
            logger.debug(f"Channel listener cancelled for {channel}")
        except Exception as e:
            logger.error(f"Error in channel listener for {channel}: {e}")

    @property
    def is_running(self) -> bool:
        """Return True if the event bus is running."""
        return self._running


# =============================================================================
# Global Event Bus Instance
# =============================================================================

_event_bus: Optional[EventBus] = None


def get_event_bus() -> EventBus:
    """
    Get the global EventBus instance.

    Raises:
        RuntimeError: If EventBus has not been initialized
    """
    global _event_bus
    if _event_bus is None:
        raise RuntimeError("EventBus not initialized. Call init_event_bus() first.")
    return _event_bus


async def init_event_bus(
    backend: Optional[BrokerBackend] = None,
    backend_type: str = "memory",
    redis_url: str = "redis://localhost:6379",
    kafka_servers: str = "localhost:9092",
    kafka_group_id: str = "txwtf",
) -> EventBus:
    """
    Initialize the global EventBus.

    Args:
        backend: Explicit backend instance (overrides backend_type)
        backend_type: Type of backend to create ("memory", "redis", "kafka")
        redis_url: Redis connection URL (for redis backend)
        kafka_servers: Kafka bootstrap servers (for kafka backend)
        kafka_group_id: Kafka consumer group ID (for kafka backend)

    Returns:
        The initialized EventBus instance
    """
    global _event_bus

    if backend is None:
        if backend_type == "redis":
            backend = RedisBackend(url=redis_url)
        elif backend_type == "kafka":
            backend = KafkaBackend(
                bootstrap_servers=kafka_servers, group_id=kafka_group_id
            )
        else:
            backend = MemoryBackend()

    _event_bus = EventBus(backend)
    await _event_bus.start()

    logger.info(f"Global EventBus initialized with {type(backend).__name__}")
    return _event_bus


async def shutdown_event_bus() -> None:
    """Shutdown the global EventBus."""
    global _event_bus
    if _event_bus is not None:
        await _event_bus.stop()
        _event_bus = None
        logger.info("Global EventBus shutdown complete")


def is_event_bus_initialized() -> bool:
    """Check if the global EventBus has been initialized."""
    return _event_bus is not None


# =============================================================================
# Event Emission Helpers
# =============================================================================


async def emit_event(event: TxEvent) -> None:
    """
    Emit an event to the global event bus.

    This is a convenience function that handles the case where
    the event bus is not initialized (e.g., in tests).

    Args:
        event: The event to emit
    """
    try:
        bus = get_event_bus()
        await bus.publish(event)
    except RuntimeError:
        # EventBus not initialized, silently skip
        logger.debug(f"EventBus not initialized, skipping event: {event.event_type}")


async def emit_user_event(
    event_type: EventType,
    user_id: int,
    data: Dict[str, Any],
    target_user_ids: Optional[List[int]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Helper to emit user-related events.

    Args:
        event_type: The type of user event
        user_id: The user who triggered the event
        data: Event payload data
        target_user_ids: Users who should receive this event
        metadata: Additional metadata
    """
    event = TxEvent(
        event_type=event_type,
        category=EventCategory.USER,
        channel=f"events.user.{user_id}",
        user_id=user_id,
        target_user_ids=target_user_ids or [user_id],
        data=data,
        metadata=metadata or {},
    )
    await emit_event(event)


async def emit_user_status_event(
    user_id: int,
    username: str,
    old_status: str,
    new_status: str,
    subscriber_user_ids: Optional[List[int]] = None,
) -> None:
    """
    Emit a user status change event.

    This event is sent on a per-user status channel that others can subscribe to.

    Args:
        user_id: The user whose status changed
        username: The username for display
        old_status: Previous status
        new_status: New status
        subscriber_user_ids: List of user IDs subscribed to this user's status
    """
    event = TxEvent(
        event_type=EventType.USER_STATUS_CHANGED,
        category=EventCategory.USER,
        channel=f"events.user.{user_id}.status",
        user_id=user_id,
        target_user_ids=subscriber_user_ids,  # Only subscribers receive this
        data={
            "user_id": user_id,
            "username": username,
            "old_status": old_status,
            "new_status": new_status,
        },
    )
    await emit_event(event)


async def emit_call_event(
    event_type: EventType,
    user_id: int,
    data: Dict[str, Any],
    metadata: Optional[Dict[str, Any]] = None,
    category: EventCategory = EventCategory.CALL,
) -> None:
    """Send a call event to one user, on their own ``events.user.<id>``.

    Every device of the user subscribed to its user channel gets it; nobody
    else does (``target_user_ids`` is the user alone). ``user.in_call`` goes
    the same way with ``category`` USER.
    """
    event = TxEvent(
        event_type=event_type,
        category=category,
        channel=f"events.user.{user_id}",
        user_id=user_id,
        target_user_ids=[user_id],
        data=data,
        metadata=metadata or {},
    )
    await emit_event(event)


async def emit_bank_event(
    event_type: EventType,
    user_id: int,
    data: Dict[str, Any],
    target_user_ids: Optional[List[int]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Helper to emit bank-related events.

    Args:
        event_type: The type of bank event
        user_id: The user who triggered the event
        data: Event payload data
        target_user_ids: Users who should receive this event
        metadata: Additional metadata
    """
    event = TxEvent(
        event_type=event_type,
        category=EventCategory.BANK,
        channel=f"events.bank.{user_id}",
        user_id=user_id,
        target_user_ids=target_user_ids or [user_id],
        data=data,
        metadata=metadata or {},
    )
    await emit_event(event)


async def emit_market_event(
    event_type: EventType,
    data: Dict[str, Any],
    user_id: Optional[int] = None,
    target_user_ids: Optional[List[int]] = None,
    public: bool = False,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Helper to emit market-related events.

    Args:
        event_type: The type of market event
        data: Event payload data
        user_id: The user who triggered the event (if applicable)
        target_user_ids: Users who should receive this event
        public: If True, publish to public price channel
        metadata: Additional metadata
    """
    if public:
        channel = "events.market.prices"
    else:
        channel = "events.market.trades"

    event = TxEvent(
        event_type=event_type,
        category=EventCategory.MARKET,
        channel=channel,
        user_id=user_id,
        target_user_ids=target_user_ids or [],
        data=data,
        metadata=metadata or {},
    )
    await emit_event(event)


async def emit_group_event(
    event_type: EventType,
    group_id: int,
    data: Dict[str, Any],
    user_id: Optional[int] = None,
    target_user_ids: Optional[List[int]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Helper to emit group-related events.

    Args:
        event_type: The type of group event
        group_id: The group this event is about
        data: Event payload data
        user_id: The user who triggered the event
        target_user_ids: Users who should receive this event
        metadata: Additional metadata
    """
    event = TxEvent(
        event_type=event_type,
        category=EventCategory.GROUP,
        channel=f"events.group.{group_id}",
        user_id=user_id,
        target_user_ids=target_user_ids or [],
        data=data,
        metadata=metadata or {},
    )
    await emit_event(event)


async def emit_loan_event(
    event_type: EventType,
    user_id: int,
    data: Dict[str, Any],
    target_user_ids: Optional[List[int]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Helper to emit loan-related events.

    Args:
        event_type: The type of loan event
        user_id: The user who triggered the event
        data: Event payload data
        target_user_ids: Users who should receive this event
        metadata: Additional metadata
    """
    event = TxEvent(
        event_type=event_type,
        category=EventCategory.LOAN,
        channel=f"events.loan.{user_id}",
        user_id=user_id,
        target_user_ids=target_user_ids or [user_id],
        data=data,
        metadata=metadata or {},
    )
    await emit_event(event)


async def emit_system_event(
    event_type: EventType,
    data: Dict[str, Any],
    user_id: Optional[int] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Helper to emit system-related events.

    Args:
        event_type: The type of system event
        data: Event payload data
        user_id: The user who triggered the event (if applicable)
        metadata: Additional metadata
    """
    event = TxEvent(
        event_type=event_type,
        category=EventCategory.SYSTEM,
        channel="events.system",
        user_id=user_id,
        data=data,
        metadata=metadata or {},
    )
    await emit_event(event)


async def emit_stream_event(
    event_type: EventType,
    stream_id: int,
    stream_slug: str,
    data: Dict[str, Any],
    user_id: Optional[int] = None,
    target_user_ids: Optional[List[int]] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Helper to emit user-created stream events.

    Args:
        event_type: The type of stream event
        stream_id: The stream ID
        stream_slug: The stream slug for channel name
        data: Event payload data
        user_id: The user who triggered the event
        target_user_ids: Users who should receive this event
        metadata: Additional metadata
    """
    event = TxEvent(
        event_type=event_type,
        category=EventCategory.STREAM,
        channel=f"streams.{stream_slug}",
        user_id=user_id,
        target_user_ids=target_user_ids or [],
        data={**data, "stream_id": stream_id, "stream_slug": stream_slug},
        metadata=metadata or {},
    )
    await emit_event(event)


# Where session revocations are announced to every worker, so each can close
# the WebSockets it holds on those sessions (txwtf.api.websocket.SessionWatcher).
# Deliberately outside the ``events`` and ``notifications`` trees: no WebSocket
# allow-list reaches it, not even EventsReadAll's root ``events``, so session
# uuids never go out to clients.
SESSION_REVOCATION_CHANNEL = "internal.sessions.revoked"


async def emit_sessions_revoked(session_uuids: Iterable[str]) -> None:
    """
    Announce that these ``AuthorizedSession``s were revoked.

    Only a prompt to re-check: a listener confirms against the database before
    acting, and a periodic re-check catches anything this misses. So this
    never raises; a bus that is down or not set up must not fail a logout.

    Args:
        session_uuids: The revoked sessions' uuids
    """
    session_uuids = sorted(set(session_uuids))
    if not session_uuids:
        return
    event = TxEvent(
        event_type=EventType.SESSIONS_REVOKED,
        category=EventCategory.SYSTEM,
        channel=SESSION_REVOCATION_CHANNEL,
        data={"session_uuids": session_uuids},
    )
    try:
        await emit_event(event)
    except Exception as e:
        logger.warning(
            "Could not announce %d revoked session(s): %s",
            len(session_uuids),
            type(e).__name__,
        )


async def emit_admin_event(
    event_type: EventType,
    data: Dict[str, Any],
    user_id: Optional[int] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    """
    Helper to emit admin-related events.

    These events are typically for administrative actions and go to the
    admin channel with appropriate permission requirements.

    Args:
        event_type: The type of admin event
        data: Event payload data
        user_id: The user who triggered the event (admin user)
        metadata: Additional metadata
    """
    event = TxEvent(
        event_type=event_type,
        category=EventCategory.ADMIN,
        channel="events.admin",
        user_id=user_id,
        data=data,
        metadata=metadata or {},
        permissions_required=[PermissionCode.EventsReadAdmin],
    )
    await emit_event(event)
