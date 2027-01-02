# TX.WTF Messaging Architecture

## Implementation Status

| Phase | Component | Status | Files |
|-------|-----------|--------|-------|
| 1 | Core Event System | ✅ Complete | `txwtf/core/events.py` |
| 2 | Event Emission | ✅ Complete | Integration in core modules |
| 3 | WebSocket Bridge | ✅ Complete | `txwtf/api/websocket.py` |
| 4 | User-Created Streams | ✅ Complete | `txwtf/core/streams.py`, `txwtf/api/streams.py` |
| 5 | Client Updates | ✅ Complete | `txwtf/client/txwtf_client.py` |
| 6 | Frontend Integration | ✅ Complete | `txwtf/static/js/txwtf-websocket.js` |
| 7 | Production Backends | 🔄 Planned | Redis, Kafka backends |

### Test Coverage

- `tests/test_websocket.py` - 24 tests for WebSocket functionality
- `tests/test_ws_ticket.py` - WebSocket tickets: issue, single use, expiry, revoked sessions, channel binding, two workers on one Redis, CORS
- `tests/test_ws_session_revocation.py` - open sockets close with 4001 when their session is revoked (announced or not), expires, or its user is disabled; other sessions' sockets stay open
- `tests/test_streams.py` - 53 tests for stream functionality
- `tests/test_client_ws.py` - 38 tests for client WebSocket and Stream API
- `tests/test_stream_messaging.py` - 5 tests for user-to-user stream messaging

## Overview

This document describes the real-time messaging architecture for TX.WTF, providing event-driven communication throughout the system. The architecture supports:

- **Internal pub/sub messaging** within the application core
- **Cross-process communication** for microservice architectures
- **WebSocket bridges** for real-time client updates
- **Pluggable backends** from in-memory (testing) to production brokers (Redis, Kafka)

## Goals

1. **Zero-config development**: Work out of the box with no external services
2. **Production-ready scaling**: Support Redis and Kafka for distributed deployments
3. **Event-driven architecture**: Emit events on all state changes
4. **Real-time UI updates**: Replace polling with push-based updates
5. **Secure channels**: Permission-based access to event streams
6. **Flexible filtering**: Subscribe to specific event types or broad categories

## Architecture

```
┌─────────────────────────────────────────────────────────────────────────────────┐
│                              Clients                                             │
│  ┌─────────────────┐  ┌─────────────────┐  ┌─────────────────────────────────┐ │
│  │  Web Browser    │  │  txwtf.client   │  │    External Microservices       │ │
│  │  (JavaScript)   │  │  (Python)       │  │    (Any Language)               │ │
│  └────────┬────────┘  └────────┬────────┘  └────────────────┬────────────────┘ │
└───────────┼────────────────────┼────────────────────────────┼───────────────────┘
            │ WebSocket          │ WebSocket                  │ AMQP/Redis/Kafka
            ▼                    ▼                            ▼
┌─────────────────────────────────────────────────────────────────────────────────┐
│                           API Layer (FastAPI)                                    │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │                     WebSocket Router (/ws)                               │   │
│  │  ┌─────────────┐  ┌─────────────┐  ┌─────────────┐  ┌─────────────────┐ │   │
│  │  │  /ws/events │  │ /ws/user/{} │  │ /ws/market  │  │  /ws/admin      │ │   │
│  │  │  (public)   │  │ (user-only) │  │  (traders)  │  │  (admin-only)   │ │   │
│  │  └─────────────┘  └─────────────┘  └─────────────┘  └─────────────────┘ │   │
│  └─────────────────────────────────────────────────────────────────────────┘   │
│                                      │                                          │
│                          ┌───────────┴───────────┐                             │
│                          │   WebSocket Bridge    │                             │
│                          │   (Authenticates &    │                             │
│                          │    Filters Events)    │                             │
│                          └───────────┬───────────┘                             │
└──────────────────────────────────────┼──────────────────────────────────────────┘
                                       │
                                       ▼
┌─────────────────────────────────────────────────────────────────────────────────┐
│                           Core Layer (txwtf.core)                                │
│  ┌─────────────────────────────────────────────────────────────────────────┐   │
│  │                         EventBus                                         │   │
│  │  ┌─────────────────────────────────────────────────────────────────┐    │   │
│  │  │  publish(channel, event)  │  subscribe(channel, callback)       │    │   │
│  │  │  unsubscribe(channel)     │  stream(channel) -> AsyncIterator   │    │   │
│  │  └─────────────────────────────────────────────────────────────────┘    │   │
│  │                                    │                                     │   │
│  │                    ┌───────────────┴───────────────┐                    │   │
│  │                    │       Backend Abstraction     │                    │   │
│  │                    │         (BrokerBackend)       │                    │   │
│  │                    └───────────────┬───────────────┘                    │   │
│  └────────────────────────────────────┼─────────────────────────────────────┘   │
└───────────────────────────────────────┼─────────────────────────────────────────┘
                                        │
            ┌───────────────────────────┼───────────────────────────┐
            │                           │                           │
            ▼                           ▼                           ▼
┌───────────────────────┐  ┌───────────────────────┐  ┌───────────────────────┐
│   MemoryBackend       │  │    RedisBackend       │  │    KafkaBackend       │
│   (Development/Test)  │  │    (Production)       │  │    (High-scale)       │
│                       │  │                       │  │                       │
│  - Zero dependencies  │  │  - Pub/Sub + Streams  │  │  - Persistent log     │
│  - Single process     │  │  - Multi-process      │  │  - Consumer groups    │
│  - Fast unit tests    │  │  - Persistence opt.   │  │  - Event sourcing     │
└───────────────────────┘  └───────────────────────┘  └───────────────────────┘
```

## Event Model

### Event Structure

All events share a common structure defined by `TxEvent`:

```python
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Optional
from enum import Enum
import uuid

class EventCategory(str, Enum):
    """High-level event categories for filtering."""
    SYSTEM = "system"          # System-wide events (settings, startup, shutdown)
    USER = "user"              # User-related events (registration, login, profile)
    GROUP = "group"            # Group management events
    BANK = "bank"              # Banking events (transfers, balances)
    MARKET = "market"          # Market events (orders, trades, prices)
    LOAN = "loan"              # Loan events
    ADMIN = "admin"            # Administrative events
    STREAM = "stream"          # User-created stream events

class EventType(str, Enum):
    """Specific event types."""
    # System events
    SYSTEM_STARTUP = "system.startup"
    SYSTEM_SHUTDOWN = "system.shutdown"
    SYSTEM_SETTING_CHANGED = "system.setting_changed"
    
    # User events
    USER_REGISTERED = "user.registered"
    USER_LOGIN = "user.login"
    USER_LOGOUT = "user.logout"
    USER_UPDATED = "user.updated"
    USER_DELETED = "user.deleted"
    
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

@dataclass
class TxEvent:
    """
    Base event structure for all TX.WTF events.
    
    Attributes:
        event_id: Unique identifier for this event instance
        event_type: Specific type of event (EventType enum)
        category: High-level category for filtering (EventCategory enum)
        timestamp: When the event occurred (UTC)
        data: Event-specific payload data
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
    timestamp: datetime = field(default_factory=datetime.utcnow)
    user_id: Optional[int] = None
    target_user_ids: list[int] = field(default_factory=list)
    channel: str = "events"
    permissions_required: list[str] = field(default_factory=list)
    metadata: Dict[str, Any] = field(default_factory=dict)
    
    def to_dict(self) -> Dict[str, Any]:
        """Serialize event to dictionary for transmission."""
        return {
            "event_id": self.event_id,
            "event_type": self.event_type.value,
            "category": self.category.value,
            "timestamp": self.timestamp.isoformat(),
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
            timestamp=datetime.fromisoformat(d["timestamp"]),
            data=d["data"],
            user_id=d.get("user_id"),
            target_user_ids=d.get("target_user_ids", []),
            channel=d.get("channel", "events"),
            permissions_required=d.get("permissions_required", []),
            metadata=d.get("metadata", {}),
        )

    def to_json(self) -> str:
        """Serialize event to JSON string."""
        import json
        return json.dumps(self.to_dict())
    
    @classmethod
    def from_json(cls, json_str: str) -> "TxEvent":
        """Deserialize event from JSON string."""
        import json
        return cls.from_dict(json.loads(json_str))
```

### Channel Structure

Events are published to hierarchical channels allowing flexible subscription patterns:

```
Channel Hierarchy:
─────────────────
events                          # All events (requires admin)
├── events.public               # Public events (announcements, price updates)
├── events.system               # System events (requires admin)
├── events.user                 # All user events (requires admin)
│   └── events.user.{user_id}   # Events for specific user (requires auth as user)
├── events.group                # All group events (requires admin)
│   └── events.group.{group_id} # Events for specific group (requires membership)
├── events.bank                 # All bank events (requires admin)
│   └── events.bank.{user_id}   # Bank events for specific user
├── events.market               # Market events (requires auth)
│   ├── events.market.prices    # Price updates (public)
│   ├── events.market.orders    # Order book updates (public)
│   └── events.market.trades    # Trade execution (requires auth)
├── events.loan                 # All loan events (requires admin)
│   └── events.loan.{user_id}   # Loan events for specific user
└── events.admin                # Admin-only events
```

### Channel Permissions Matrix

| Channel Pattern | Required Permission | Description |
|-----------------|---------------------|-------------|
| `events` | `EventsReadAll` | Subscribe to all events |
| `events.public` | (none) | Public announcements |
| `events.system` | `EventsReadSystem` | System configuration changes |
| `events.user.{id}` | Auth as user OR `EventsReadUser` | User's own events |
| `events.group.{id}` | Group member OR `EventsReadGroup` | Group events |
| `events.bank.{id}` | Auth as user OR `EventsReadBank` | User's bank events |
| `events.market.prices` | (none) | Public price feed |
| `events.market.orders` | (none) | Public order book |
| `events.market.trades` | Auth required | Trade notifications |
| `events.admin` | `EventsReadAdmin` | Admin-only events |
| `streams.{stream_id}` | Stream subscriber OR owner | User-created streams |
| `traffic.live` | `StatsTrafficView` | Live traffic figures every 10 s, not from the bus ([STATISTICS.md](STATISTICS.md#live-push)) |

## Permission Codes

The following permission codes are added for the event/messaging system:

### Event Permission Codes

```python
# Add to txwtf/core/codes.py PermissionCodeInfo

# Event Reading Permissions
"EventsReadAll": "ADMIN: Subscribe to all event channels",
"EventsReadSystem": "Subscribe to system event channels",
"EventsReadUser": "ADMIN: Subscribe to any user's event channels",
"EventsReadGroup": "Subscribe to group event channels for groups user is admin of",
"EventsReadBank": "ADMIN: Subscribe to any user's bank event channels",
"EventsReadMarket": "Subscribe to market event channels",
"EventsReadLoan": "ADMIN: Subscribe to any user's loan event channels",
"EventsReadAdmin": "ADMIN: Subscribe to admin-only event channels",

# Event Publishing Permissions
"EventsPublishSystem": "ADMIN: Publish to system event channels",
"EventsPublishPublic": "Publish to public event channels",
"EventsPublishAdmin": "ADMIN: Publish to admin event channels",

# User Stream Permissions
"StreamCreate": "Create user-owned streams",
"StreamCreatePublic": "Create public streams anyone can subscribe to",
"StreamDelete": "Delete own streams",
"StreamDeleteAny": "ADMIN: Delete any stream",
"StreamInvite": "Invite users to own streams",
"StreamInviteAsGroup": "Invite users to streams owned by group members",
"StreamKick": "Remove users from own streams",
"StreamKickAsGroup": "Remove users from streams owned by group members",
"StreamPublish": "Publish to own streams",
"StreamPublishAsGroup": "Publish to streams owned by group members",
"StreamPublishAny": "ADMIN: Publish to any stream",
"StreamSubscribe": "Subscribe to streams user has been invited to",
"StreamSubscribePublic": "Subscribe to public streams",
"StreamRead": "Read from own streams",
"StreamReadAsGroup": "Read from streams owned by group members",
"StreamReadAny": "ADMIN: Read from any stream",
"StreamManage": "Manage own stream settings (name, description)",
"StreamManageAsGroup": "Manage streams owned by group members",
"StreamManageAny": "ADMIN: Manage any stream settings",
"StreamTransferOwnership": "Transfer ownership of own streams",
"StreamTransferOwnershipAny": "ADMIN: Transfer ownership of any stream",
```

### Permission Groups for Events

```python
# Add to PermissionGroups

"events_admin": [
    "EventsReadAll",
    "EventsReadSystem", 
    "EventsReadUser",
    "EventsReadGroup",
    "EventsReadBank",
    "EventsReadMarket",
    "EventsReadLoan",
    "EventsReadAdmin",
    "EventsPublishSystem",
    "EventsPublishPublic",
    "EventsPublishAdmin",
    "StreamDeleteAny",
    "StreamPublishAny",
    "StreamReadAny",
    "StreamManageAny",
    "StreamTransferOwnershipAny",
],

"stream_user": [
    "StreamCreate",
    "StreamDelete",
    "StreamInvite",
    "StreamKick",
    "StreamPublish",
    "StreamSubscribe",
    "StreamSubscribePublic",
    "StreamRead",
    "StreamManage",
    "StreamTransferOwnership",
],
```

## User-Created Streams

Users can create their own streams (channels) for custom real-time communication. This enables use cases like:

- Private messaging channels between users
- Group collaboration streams
- Custom notification channels
- Application-specific event streams

### Stream Model

```python
# In txwtf/core/model.py

from sqlmodel import SQLModel, Field, Relationship
from typing import Optional, List
from datetime import datetime
from enum import Enum

class StreamVisibility(str, Enum):
    """Stream visibility options."""
    PRIVATE = "private"      # Only invited users can subscribe
    GROUP = "group"          # Only group members can subscribe
    PUBLIC = "public"        # Anyone can subscribe (still requires auth)
    ANONYMOUS = "anonymous"  # Anyone can subscribe without auth


class StreamPermission(str, Enum):
    """Permissions that can be granted to stream subscribers."""
    READ = "read"            # Can receive messages
    WRITE = "write"          # Can publish messages
    INVITE = "invite"        # Can invite other users
    MANAGE = "manage"        # Can modify stream settings


class Stream(SQLModel, table=True):
    """
    User-created event stream.
    
    Streams allow users to create their own channels for real-time
    communication with other users they invite.
    """
    __tablename__ = "streams"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    
    # Stream identification
    name: str = Field(index=True, max_length=100)
    slug: str = Field(index=True, unique=True, max_length=100)  # URL-safe identifier
    description: Optional[str] = Field(default=None, max_length=500)
    
    # Ownership
    owner_id: int = Field(foreign_key="users.id", index=True)
    owner_group_id: Optional[int] = Field(default=None, foreign_key="groups.id")
    
    # Visibility and access
    visibility: StreamVisibility = Field(default=StreamVisibility.PRIVATE)
    
    # Settings
    max_subscribers: Optional[int] = Field(default=None)  # None = unlimited
    message_retention_hours: Optional[int] = Field(default=24)  # None = forever
    allow_anonymous_read: bool = Field(default=False)
    
    # Status
    enabled: bool = Field(default=True)
    
    # Timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)
    
    # Relationships
    owner: "User" = Relationship(back_populates="owned_streams")
    owner_group: Optional["Group"] = Relationship()
    subscribers: List["StreamSubscriber"] = Relationship(back_populates="stream")


class StreamSubscriber(SQLModel, table=True):
    """
    Association between users and streams they're subscribed to.
    
    Tracks who can access a stream and with what permissions.
    """
    __tablename__ = "stream_subscribers"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    
    stream_id: int = Field(foreign_key="streams.id", index=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    
    # Permissions granted to this subscriber
    can_read: bool = Field(default=True)
    can_write: bool = Field(default=False)
    can_invite: bool = Field(default=False)
    can_manage: bool = Field(default=False)
    
    # Invitation tracking
    invited_by_id: Optional[int] = Field(default=None, foreign_key="users.id")
    invited_at: datetime = Field(default_factory=datetime.utcnow)
    
    # Status
    accepted: bool = Field(default=False)  # For invitation-based streams
    accepted_at: Optional[datetime] = Field(default=None)
    
    # Relationships
    stream: Stream = Relationship(back_populates="subscribers")
    user: "User" = Relationship(
        sa_relationship_kwargs={"foreign_keys": "[StreamSubscriber.user_id]"}
    )
    invited_by: Optional["User"] = Relationship(
        sa_relationship_kwargs={"foreign_keys": "[StreamSubscriber.invited_by_id]"}
    )


class StreamInvitation(SQLModel, table=True):
    """
    Pending invitation to join a stream.
    
    Used when stream visibility is PRIVATE and users must be invited.
    """
    __tablename__ = "stream_invitations"
    
    id: Optional[int] = Field(default=None, primary_key=True)
    
    stream_id: int = Field(foreign_key="streams.id", index=True)
    invitee_id: int = Field(foreign_key="users.id", index=True)
    inviter_id: int = Field(foreign_key="users.id")
    
    # Permissions to grant upon acceptance
    grant_read: bool = Field(default=True)
    grant_write: bool = Field(default=False)
    grant_invite: bool = Field(default=False)
    
    # Invitation message
    message: Optional[str] = Field(default=None, max_length=500)
    
    # Status
    status: str = Field(default="pending")  # pending, accepted, declined, expired
    expires_at: Optional[datetime] = Field(default=None)
    
    # Timestamps
    created_at: datetime = Field(default_factory=datetime.utcnow)
    responded_at: Optional[datetime] = Field(default=None)
```

### Stream Channel Naming

User-created streams use the `streams.` prefix:

```
streams.{stream_slug}           # Main stream channel
streams.{stream_slug}.meta      # Stream metadata updates (subscriber changes, etc.)
```

Example:
```
streams.crypto-traders          # A public stream for crypto discussions
streams.project-alpha           # A private team collaboration stream
streams.user-123-notifications  # A user's personal notification stream
```

### Stream API Endpoints

```python
# In txwtf/api/streams.py

from fastapi import APIRouter, Depends, HTTPException
from typing import List, Optional

router = APIRouter(prefix="/streams", tags=["streams"])


# Stream CRUD
@router.post("/", response_model=StreamResponse)
async def create_stream(
    request: StreamCreateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> StreamResponse:
    """Create a new user-owned stream."""
    pass


@router.get("/{stream_id}", response_model=StreamResponse)
async def get_stream(
    stream_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> StreamResponse:
    """Get stream details."""
    pass


@router.put("/{stream_id}", response_model=StreamResponse)
async def update_stream(
    stream_id: int,
    request: StreamUpdateRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> StreamResponse:
    """Update stream settings."""
    pass


@router.delete("/{stream_id}")
async def delete_stream(
    stream_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> ResponseSchema:
    """Delete a stream."""
    pass


# Stream discovery
@router.get("/", response_model=List[StreamResponse])
async def list_streams(
    visibility: Optional[StreamVisibility] = None,
    owned_only: bool = False,
    subscribed_only: bool = False,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> List[StreamResponse]:
    """List streams the user can access."""
    pass


@router.get("/public", response_model=List[StreamResponse])
async def list_public_streams(
    session: AsyncSession = Depends(get_session)
) -> List[StreamResponse]:
    """List all public streams."""
    pass


# Subscription management
@router.post("/{stream_id}/subscribe")
async def subscribe_to_stream(
    stream_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> ResponseSchema:
    """Subscribe to a stream (for public streams or accepted invitations)."""
    pass


@router.delete("/{stream_id}/subscribe")
async def unsubscribe_from_stream(
    stream_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> ResponseSchema:
    """Unsubscribe from a stream."""
    pass


@router.get("/{stream_id}/subscribers", response_model=List[StreamSubscriberResponse])
async def list_subscribers(
    stream_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> List[StreamSubscriberResponse]:
    """List stream subscribers (owner/admin only)."""
    pass


# Invitation management
@router.post("/{stream_id}/invite")
async def invite_to_stream(
    stream_id: int,
    request: StreamInviteRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> ResponseSchema:
    """Invite a user to join a stream."""
    pass


@router.get("/invitations", response_model=List[StreamInvitationResponse])
async def list_invitations(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> List[StreamInvitationResponse]:
    """List pending stream invitations for current user."""
    pass


@router.post("/invitations/{invitation_id}/accept")
async def accept_invitation(
    invitation_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> ResponseSchema:
    """Accept a stream invitation."""
    pass


@router.post("/invitations/{invitation_id}/decline")
async def decline_invitation(
    invitation_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> ResponseSchema:
    """Decline a stream invitation."""
    pass


# Subscriber permission management
@router.put("/{stream_id}/subscribers/{user_id}/permissions")
async def update_subscriber_permissions(
    stream_id: int,
    user_id: int,
    request: SubscriberPermissionsRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> ResponseSchema:
    """Update a subscriber's permissions."""
    pass


@router.delete("/{stream_id}/subscribers/{user_id}")
async def remove_subscriber(
    stream_id: int,
    user_id: int,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> ResponseSchema:
    """Remove a subscriber from a stream (kick)."""
    pass


# Publishing
@router.post("/{stream_id}/publish")
async def publish_to_stream(
    stream_id: int,
    request: StreamPublishRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session)
) -> ResponseSchema:
    """Publish a message to a stream."""
    pass
```

### Stream Event Types

```python
# Add to EventType enum

# Stream events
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
```

### Stream Authorization Flow

```
User wants to subscribe to streams.crypto-traders
                    │
                    ▼
┌─────────────────────────────────────┐
│  Check stream visibility            │
└─────────────────────────────────────┘
                    │
        ┌───────────┼───────────┬───────────────┐
        ▼           ▼           ▼               ▼
    ANONYMOUS    PUBLIC      GROUP          PRIVATE
        │           │           │               │
        │           │           │               │
        ▼           ▼           ▼               ▼
    Allow if    Allow if    Allow if       Allow if
    allow_anon  auth'd      member of      in subscribers
    read=true               owner_group    table with
                                           accepted=true
                    │
                    ▼
┌─────────────────────────────────────┐
│  Check subscriber permissions       │
│  (can_read, can_write, etc.)        │
└─────────────────────────────────────┘
                    │
                    ▼
┌─────────────────────────────────────┐
│  Add to WebSocket subscriptions     │
└─────────────────────────────────────┘
```

### Group-Owned Streams

Streams can be owned by a group instead of (or in addition to) a user:

```python
# When creating a stream
stream = Stream(
    name="Team Alpha Updates",
    slug="team-alpha-updates",
    owner_id=current_user.id,
    owner_group_id=team_alpha_group.id,  # Group ownership
    visibility=StreamVisibility.GROUP,    # Only group members can subscribe
)
```

Group-owned streams allow:
- All group admins to manage the stream
- Group members to subscribe automatically (if visibility=GROUP)
- Permission inheritance from group roles

### User-to-User Messaging with Python Client

The `txwtf.client` module provides a complete API for user-to-user messaging through streams. This enables two or more users to communicate in real-time through a shared channel.

#### Complete Workflow Example

```python
import asyncio
from txwtf.client import TxwtfClient

async def user_messaging_example():
    """
    Demonstrates two users communicating through a shared stream.
    
    Flow:
    1. Alice creates a private stream
    2. Alice invites Bob with read+write permissions
    3. Bob accepts the invitation
    4. Both connect via WebSocket to receive messages
    5. They exchange messages in real-time
    """
    
    # Create clients for both users
    alice_client = TxwtfClient("http://localhost:8000")
    bob_client = TxwtfClient("http://localhost:8000")
    
    # Both users authenticate
    await alice_client.login("alice", "alice_password")
    await bob_client.login("bob", "bob_password")
    
    # === Step 1: Alice creates a private stream ===
    stream = await alice_client.streams.create(
        name="Private Chat with Bob",
        slug="alice-bob-chat",
        description="A private chat room for Alice and Bob",
        visibility="private",
    )
    stream_id = stream["id"]
    stream_slug = stream["slug"]
    print(f"Alice created stream: {stream['name']} (id={stream_id})")
    
    # === Step 2: Alice invites Bob with read+write permissions ===
    # First, get Bob's user ID (assume we know it or look it up)
    bob_user_id = 2  # In practice, look up by username
    
    await alice_client.streams.invite(
        stream_id=stream_id,
        user_id=bob_user_id,
        grant_read=True,
        grant_write=True,  # Bob can send messages
        grant_invite=False,  # Bob cannot invite others
        message="Hey Bob, join my chat room!",
    )
    print("Alice sent invitation to Bob")
    
    # === Step 3: Bob checks and accepts the invitation ===
    invitations = await bob_client.streams.list_invitations()
    if invitations:
        invitation = invitations[0]
        print(f"Bob received invitation: {invitation.get('message', 'No message')}")
        
        await bob_client.streams.accept_invitation(invitation["id"])
        print("Bob accepted the invitation")
    
    # === Step 4: Both connect via WebSocket ===
    # Set up message handlers
    alice_messages = []
    bob_messages = []
    
    def alice_message_handler(event):
        if event.get("event_type") == "stream.message":
            alice_messages.append(event["data"])
            sender = "Alice" if event["data"]["user_id"] == 1 else "Bob"
            print(f"[Alice sees] {sender}: {event['data']['message']}")
    
    def bob_message_handler(event):
        if event.get("event_type") == "stream.message":
            bob_messages.append(event["data"])
            sender = "Alice" if event["data"]["user_id"] == 1 else "Bob"
            print(f"[Bob sees] {sender}: {event['data']['message']}")
    
    # Connect to WebSocket and subscribe to the stream channel
    stream_channel = f"streams.{stream_slug}"
    
    await alice_client.ws.connect([stream_channel])
    alice_client.ws.on_event("stream.message", alice_message_handler)
    
    await bob_client.ws.connect([stream_channel])
    bob_client.ws.on_event("stream.message", bob_message_handler)
    
    # === Step 5: Exchange messages ===
    # Alice sends first message
    await alice_client.streams.publish(
        stream_id=stream_id,
        message="Hey Bob! How's it going?",
        message_type="text",
    )
    
    # Give time for WebSocket delivery
    await asyncio.sleep(0.1)
    
    # Bob responds
    await bob_client.streams.publish(
        stream_id=stream_id,
        message="Hi Alice! All good, just working on some code.",
        message_type="text",
    )
    
    await asyncio.sleep(0.1)
    
    # Alice replies
    await alice_client.streams.publish(
        stream_id=stream_id,
        message="Nice! Want to pair program later?",
        message_type="text",
    )
    
    await asyncio.sleep(0.1)
    
    # Verify both received all messages
    print(f"\nAlice received {len(alice_messages)} messages")
    print(f"Bob received {len(bob_messages)} messages")
    
    # === Cleanup ===
    await alice_client.ws.disconnect()
    await bob_client.ws.disconnect()

# Run the example
asyncio.run(user_messaging_example())
```

#### Stream Client API Reference

The `TxwtfClient.streams` API provides these methods:

**Stream Management:**
```python
# Create a new stream
stream = await client.streams.create(
    name="Stream Name",
    slug="stream-slug",           # URL-safe unique identifier
    description="Optional description",
    visibility="private",         # private, group, public, anonymous
    max_subscribers=100,          # Optional limit
    message_retention_hours=24,   # How long to keep messages
)

# Get stream details
stream = await client.streams.get(stream_id)

# Update stream settings
await client.streams.update(
    stream_id,
    name="New Name",
    enabled=True,
)

# Delete a stream
await client.streams.delete(stream_id)

# List accessible streams
streams = await client.streams.list(
    visibility="private",     # Filter by visibility
    owned_only=True,          # Only streams you own
    subscribed_only=True,     # Only subscribed streams
)
```

**Subscription Management:**
```python
# Subscribe to a public stream
await client.streams.subscribe(stream_id)

# Unsubscribe from a stream
await client.streams.unsubscribe(stream_id)

# List subscribers (owner only)
subscribers = await client.streams.list_subscribers(stream_id)
```

**Invitation Management:**
```python
# Invite a user to your stream
await client.streams.invite(
    stream_id=stream_id,
    user_id=target_user_id,
    grant_read=True,
    grant_write=True,
    grant_invite=False,
    message="Join my stream!",
    expires_in_hours=168,     # 7 days
)

# List pending invitations (as invitee)
invitations = await client.streams.list_invitations()

# Accept an invitation
await client.streams.accept_invitation(invitation_id)

# Decline an invitation
await client.streams.decline_invitation(invitation_id)
```

**Publishing Messages:**
```python
# Publish a message to a stream
await client.streams.publish(
    stream_id=stream_id,
    message="Hello, everyone!",
    message_type="text",          # text, notification, alert, etc.
    extra={"custom": "metadata"}, # Optional extra data
)
```

#### WebSocket Message Format

Stream messages arrive via WebSocket with this structure:

```json
{
    "event_type": "stream.message",
    "category": "stream",
    "channel": "streams.alice-bob-chat",
    "timestamp": "2026-01-28T12:00:00Z",
    "user_id": 1,
    "target_user_ids": [1, 2],
    "data": {
        "stream_id": 1,
        "slug": "alice-bob-chat",
        "user_id": 1,
        "message": "Hey Bob! How's it going?",
        "message_type": "text",
        "metadata": {}
    }
}
```

#### Listening for Messages

There are multiple ways to listen for stream messages:

```python
# Option 1: Event type callback
client.ws.on_event("stream.message", handle_message)

# Option 2: Channel callback (for specific stream)
client.ws.on_channel("streams.alice-bob-chat", handle_message)

# Option 3: Async iterator
async for event in client.ws.stream(["streams.alice-bob-chat"]):
    if event["event_type"] == "stream.message":
        print(f"Message: {event['data']['message']}")
```

#### Testing Stream Messaging

The stream messaging functionality is tested in `tests/test_stream_messaging.py`:

```python
# Run the stream messaging tests
python -m pytest tests/test_stream_messaging.py -v

# Tests include:
# - TestStreamMessagingCore: Core stream workflow (create, invite, publish)
# - TestStreamMessagingAsync: Event delivery to subscribers
# - TestClientStreamMessaging: Client API workflow
# - TestStreamMessagingEndToEnd: Simulated bidirectional chat
```

## Backend Abstraction

### BrokerBackend Interface

```python
from abc import ABC, abstractmethod
from typing import AsyncIterator, Callable, Awaitable, Optional, Set
from contextlib import asynccontextmanager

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
        self._subscribers: dict[str, Set[asyncio.Queue]] = {}
        self._lock = asyncio.Lock()
    
    async def connect(self) -> None:
        self._connected = True
    
    async def disconnect(self) -> None:
        self._connected = False
        async with self._lock:
            self._subscribers.clear()
    
    async def publish(self, channel: str, message: str) -> None:
        if not self._connected:
            raise RuntimeError("Not connected")
        async with self._lock:
            if channel in self._subscribers:
                for queue in self._subscribers[channel]:
                    await queue.put(message)
    
    async def subscribe(self, channel: str) -> AsyncIterator[str]:
        if not self._connected:
            raise RuntimeError("Not connected")
        queue: asyncio.Queue = asyncio.Queue()
        async with self._lock:
            if channel not in self._subscribers:
                self._subscribers[channel] = set()
            self._subscribers[channel].add(queue)
        try:
            while self._connected:
                message = await queue.get()
                yield message
        finally:
            async with self._lock:
                if channel in self._subscribers:
                    self._subscribers[channel].discard(queue)
    
    async def unsubscribe(self, channel: str) -> None:
        # Handled by subscribe's finally block
        pass
    
    @property
    def is_connected(self) -> bool:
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
    - redis-py[hiredis] package
    - Running Redis server
    """
    
    def __init__(self, url: str = "redis://localhost:6379"):
        self.url = url
        self._redis = None
        self._pubsub = None
        self._connected = False
    
    async def connect(self) -> None:
        import redis.asyncio as redis
        self._redis = redis.from_url(self.url)
        self._pubsub = self._redis.pubsub()
        self._connected = True
    
    async def disconnect(self) -> None:
        if self._pubsub:
            await self._pubsub.close()
        if self._redis:
            await self._redis.close()
        self._connected = False
    
    async def publish(self, channel: str, message: str) -> None:
        if not self._connected:
            raise RuntimeError("Not connected")
        await self._redis.publish(channel, message)
    
    async def subscribe(self, channel: str) -> AsyncIterator[str]:
        if not self._connected:
            raise RuntimeError("Not connected")
        await self._pubsub.subscribe(channel)
        try:
            async for message in self._pubsub.listen():
                if message["type"] == "message":
                    yield message["data"].decode("utf-8")
        finally:
            await self._pubsub.unsubscribe(channel)
    
    async def unsubscribe(self, channel: str) -> None:
        if self._pubsub:
            await self._pubsub.unsubscribe(channel)
    
    @property
    def is_connected(self) -> bool:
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
    
    Note: Channels map to Kafka topics. Use a consistent naming
    convention as Kafka topics have naming restrictions.
    """
    
    def __init__(
        self, 
        bootstrap_servers: str = "localhost:9092",
        group_id: str = "txwtf"
    ):
        self.bootstrap_servers = bootstrap_servers
        self.group_id = group_id
        self._producer = None
        self._consumers: dict[str, Any] = {}
        self._connected = False
    
    async def connect(self) -> None:
        from aiokafka import AIOKafkaProducer
        self._producer = AIOKafkaProducer(
            bootstrap_servers=self.bootstrap_servers
        )
        await self._producer.start()
        self._connected = True
    
    async def disconnect(self) -> None:
        if self._producer:
            await self._producer.stop()
        for consumer in self._consumers.values():
            await consumer.stop()
        self._consumers.clear()
        self._connected = False
    
    async def publish(self, channel: str, message: str) -> None:
        if not self._connected:
            raise RuntimeError("Not connected")
        # Convert channel to valid Kafka topic name
        topic = channel.replace(".", "_")
        await self._producer.send_and_wait(topic, message.encode("utf-8"))
    
    async def subscribe(self, channel: str) -> AsyncIterator[str]:
        if not self._connected:
            raise RuntimeError("Not connected")
        from aiokafka import AIOKafkaConsumer
        topic = channel.replace(".", "_")
        consumer = AIOKafkaConsumer(
            topic,
            bootstrap_servers=self.bootstrap_servers,
            group_id=self.group_id,
            auto_offset_reset="latest"
        )
        await consumer.start()
        self._consumers[channel] = consumer
        try:
            async for msg in consumer:
                yield msg.value.decode("utf-8")
        finally:
            await consumer.stop()
            del self._consumers[channel]
    
    async def unsubscribe(self, channel: str) -> None:
        if channel in self._consumers:
            await self._consumers[channel].stop()
            del self._consumers[channel]
    
    @property
    def is_connected(self) -> bool:
        return self._connected
```

## EventBus

The `EventBus` is the central component that coordinates event publishing and subscription:

```python
import asyncio
import logging
from typing import Callable, Awaitable, Optional, Dict, Set, Any, AsyncIterator
from dataclasses import dataclass, field
from contextlib import asynccontextmanager

logger = logging.getLogger(__name__)

@dataclass
class Subscription:
    """Represents an active subscription."""
    channel: str
    callback: Callable[[TxEvent], Awaitable[None]]
    filter_func: Optional[Callable[[TxEvent], bool]] = None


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
            data={"user_id": 123, "username": "alice"}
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
    
    async def start(self) -> None:
        """Start the event bus and connect to backend."""
        await self.backend.connect()
        self._running = True
        logger.info(f"EventBus started with {type(self.backend).__name__}")
    
    async def stop(self) -> None:
        """Stop the event bus and disconnect from backend."""
        self._running = False
        # Cancel all subscription tasks
        for task in self._tasks:
            task.cancel()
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
        filter_func: Optional[Callable[[TxEvent], bool]] = None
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
            channel=channel,
            callback=callback,
            filter_func=filter_func
        )
        
        async with self._lock:
            if channel not in self._subscriptions:
                self._subscriptions[channel] = set()
                # Start listening to this channel
                task = asyncio.create_task(self._channel_listener(channel))
                self._tasks.add(task)
            self._subscriptions[channel].add(subscription)
        
        logger.debug(f"Subscribed to {channel}")
        return subscription
    
    async def unsubscribe(self, subscription: Subscription) -> None:
        """Remove a subscription."""
        async with self._lock:
            channel = subscription.channel
            if channel in self._subscriptions:
                self._subscriptions[channel].discard(subscription)
                if not self._subscriptions[channel]:
                    del self._subscriptions[channel]
                    await self.backend.unsubscribe(channel)
        
        logger.debug(f"Unsubscribed from {subscription.channel}")
    
    async def stream(
        self,
        channel: str,
        filter_func: Optional[Callable[[TxEvent], bool]] = None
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
            event = TxEvent.from_json(message)
            if filter_func is None or filter_func(event):
                yield event
    
    async def _channel_listener(self, channel: str) -> None:
        """Background task that listens to a channel and dispatches to subscribers."""
        try:
            async for message in self.backend.subscribe(channel):
                if not self._running:
                    break
                event = TxEvent.from_json(message)
                
                async with self._lock:
                    subs = list(self._subscriptions.get(channel, set()))
                
                for sub in subs:
                    if sub.filter_func is None or sub.filter_func(event):
                        try:
                            await sub.callback(event)
                        except Exception as e:
                            logger.error(f"Error in subscription callback: {e}")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Error in channel listener for {channel}: {e}")


# Global event bus instance
_event_bus: Optional[EventBus] = None


def get_event_bus() -> EventBus:
    """Get the global EventBus instance."""
    global _event_bus
    if _event_bus is None:
        raise RuntimeError("EventBus not initialized. Call init_event_bus() first.")
    return _event_bus


async def init_event_bus(backend: Optional[BrokerBackend] = None) -> EventBus:
    """
    Initialize the global EventBus.
    
    Args:
        backend: The broker backend to use. Defaults to MemoryBackend.
        
    Returns:
        The initialized EventBus instance
    """
    global _event_bus
    if backend is None:
        backend = MemoryBackend()
    _event_bus = EventBus(backend)
    await _event_bus.start()
    return _event_bus


async def shutdown_event_bus() -> None:
    """Shutdown the global EventBus."""
    global _event_bus
    if _event_bus is not None:
        await _event_bus.stop()
        _event_bus = None
```

## Event Emission Integration

### Core Module Integration

> **Social monetization & DM events:** The monetized post and direct-message
> features emit additional events over this same bus — e.g. `POST_TIPPED`,
> `POST_EXPIRED`, `DM_MESSAGE_UNLOCKED`, `DM_MESSAGE_EXPIRED`,
> `DM_REACTION_ADDED` / `DM_REACTION_REMOVED`, the `DM_PARTICIPANT_*` /
> `DM_CONVERSATION_*` group-management events, and the
> `social.account_monetized` / `social.monetization_payout_completed`
> monetization events. See [Posts, Feed & Monetization](POSTS_AND_FEED.md) for
> the feature behavior behind these events.

Events should be emitted from the core module functions. Example pattern:

```python
# In txwtf/core/__init__.py

async def register_user(
    session: AsyncSession,
    username: str,
    password: str,
    email: str,
    # ... other params
) -> User:
    """Register a new user."""
    # ... existing registration logic ...
    
    user = User(username=username, email=email, ...)
    session.add(user)
    await session.commit()
    
    # Emit event after successful registration
    from txwtf.core.events import get_event_bus, TxEvent, EventType, EventCategory
    
    event = TxEvent(
        event_type=EventType.USER_REGISTERED,
        category=EventCategory.USER,
        channel=f"events.user.{user.id}",
        user_id=user.id,
        target_user_ids=[user.id],
        data={
            "user_id": user.id,
            "username": user.username,
            "email": user.email,
        }
    )
    
    try:
        bus = get_event_bus()
        await bus.publish(event)
    except RuntimeError:
        # EventBus not initialized (e.g., in tests without events)
        pass
    
    return user
```

### Event Helper Functions

```python
# In txwtf/core/events.py

async def emit_user_event(
    event_type: EventType,
    user_id: int,
    data: Dict[str, Any],
    target_user_ids: Optional[List[int]] = None
) -> None:
    """Helper to emit user-related events."""
    event = TxEvent(
        event_type=event_type,
        category=EventCategory.USER,
        channel=f"events.user.{user_id}",
        user_id=user_id,
        target_user_ids=target_user_ids or [user_id],
        data=data,
    )
    try:
        await get_event_bus().publish(event)
    except RuntimeError:
        pass


async def emit_bank_event(
    event_type: EventType,
    user_id: int,
    data: Dict[str, Any],
    target_user_ids: Optional[List[int]] = None
) -> None:
    """Helper to emit bank-related events."""
    event = TxEvent(
        event_type=event_type,
        category=EventCategory.BANK,
        channel=f"events.bank.{user_id}",
        user_id=user_id,
        target_user_ids=target_user_ids or [user_id],
        data=data,
    )
    try:
        await get_event_bus().publish(event)
    except RuntimeError:
        pass


async def emit_market_event(
    event_type: EventType,
    data: Dict[str, Any],
    user_id: Optional[int] = None,
    public: bool = False
) -> None:
    """Helper to emit market-related events."""
    channel = "events.market.prices" if public else "events.market.trades"
    event = TxEvent(
        event_type=event_type,
        category=EventCategory.MARKET,
        channel=channel,
        user_id=user_id,
        data=data,
    )
    try:
        await get_event_bus().publish(event)
    except RuntimeError:
        pass
```

## WebSocket Bridge

### Authenticating a socket

`/ws/events`, `/ws/user/{id}` and `/ws/market` take credentials in the query
string, because a browser cannot set headers on a WebSocket handshake. There
are two ways to do it.

**A single-use ticket (use this from browsers and wasm clients).** First get
a ticket over ordinary HTTP with the session JWT as a Bearer token, then put
the ticket, not the JWT, in the socket URL:

```http
POST /ws/ticket
Authorization: Bearer <session JWT>
Content-Type: application/json

{"channels": ["notifications.user.42"]}
```

```json
{"ticket": "wst_kV3...", "expires_in": 30}
```

```
wss://<instance>/ws/events?ticket=wst_kV3...
```

- The body is optional. Without `channels`, the ticket grants whatever the
  user may subscribe to, the same as a token. With `channels` (1–100 names),
  the socket is limited to those channels and their sub-channels, for the
  initial set and for later `subscribe` messages alike. A bound ticket never
  widens access: the channels are filtered through the user's normal
  allow-list when the socket connects. If the URL has no `channels=`, a
  bound ticket subscribes to its own channels.
- A ticket is bound to the user and to the `AuthorizedSession` that requested
  it. It is consumed by the first handshake that presents it, and it is
  refused if it was already used, if its 30 seconds ran out, or if that
  session has since been revoked or has expired, or the user disabled.
- A refused ticket closes the socket with code **4001** ("Invalid or expired
  ticket"). The socket is accepted first so that a browser actually sees the
  code. A client that gets 4001 should fetch a new ticket and reconnect; don't
  treat it like a network error and back off.
- If both `ticket=` and `token=` are given, the ticket is used and the token is
  ignored.
- `POST /ws/ticket` sends `Cache-Control: no-store`, and like the rest of the
  API it answers CORS preflights for the origins in `TXWTF_CORS_ORIGINS`, so a
  client served from another origin (for example nicotina at
  `https://cyberpcangel.com/nicotina/`) can call it. It is on the generic
  `write` rate-limit tier. A 503 with `Retry-After` means too many tickets are
  outstanding on this node; retry shortly.

Tickets live in Redis when this process shares one with the other workers:
the cluster coordinator's client (`TXWTF_CLUSTER_MODE=1`), or the event bus's
when `TXWTF_BROKER_TYPE=redis`. That is the client that delivers events to a
socket on any worker, so a ticket issued by one worker can be redeemed on
another. They are written with `SET ... EX 30` and redeemed with `GETDEL`, so
two handshakes racing with one ticket on two workers can't both win. The key
is a SHA-256 of the ticket, so a Redis dump does not yield usable tickets.
Without a shared Redis (a standalone, single-process instance), tickets live in
the process. A Redis error on issue falls back to the process; a Redis error on
redemption refuses the ticket. Either way a ticket is accepted at most once.

**A session JWT, `?token=<jwt>` (compatibility).** This still works, and it
authenticates the same way `JWTBearer` does for HTTP. Avoid it from browsers:
it puts a long-lived credential in the URL, where it ends up in reverse-proxy
access logs and browser history. The server logs a deprecation warning, once
per origin, when a browser (a handshake with an `Origin` header) uses it. A
missing or invalid token gives an anonymous connection rather than a refusal,
as before.

The server never logs ticket or token values. uvicorn's own log line for each
handshake includes the full query string, so a log filter on `uvicorn.error`
and `uvicorn.access` replaces `token=` and `ticket=` values with `[redacted]`.
Your reverse proxy's access log is outside the app: with tickets, what it
records is single-use and expires in 30 seconds.

#### When the session ends

An authenticated socket, from either method, stays tied to the
`AuthorizedSession` it authenticated with. When that session is revoked or
expires, or its user is disabled, the server stops streaming to the socket
and closes it with code **4001** ("Session revoked or expired"). The code
is the same one a refused ticket gets. A client that sees 4001 should get a
new ticket with a session that still works, or sign in again; it should not
back off as if the network failed. Anonymous sockets aren't affected.

Two mechanisms do this, both in `SessionWatcher` (`txwtf/api/websocket.py`):

- **Revocation is announced.** `authorized_session_deactivate` (logout,
  `DELETE` on a session, the sessions screen, OIDC logout) and
  `terminate_user_sessions` (a federated logout, a suspended or blocked
  peer) publish the revoked session uuids on the internal bus channel
  `internal.sessions.revoked`. Every process with open sockets listens
  there, so a revoked session's sockets close within moments on every
  worker. In the clustered topology the event bus is Redis, so the
  announcement reaches every worker. (The Kafka backend puts all workers in
  one consumer group per channel, so there an announcement reaches only one
  worker, and the others catch up at their next periodic check.) The
  channel is outside the `events` and `notifications` trees, so no socket
  can subscribe to it, not even one holding `EventsReadAll`.
- **Every process re-checks its sessions periodically.** Every 60 seconds
  (`TXWTF_WS_SESSION_CHECK_SECONDS`), each process re-checks every session
  behind its open sockets. It does this in one batched query per 500
  sessions, with the same checks `authorized_session_verify` makes. This
  catches what is never announced: expiry, a disabled user, or an
  announcement the bus dropped. So none of them keeps a socket open for
  longer than the interval. The cost grows with the number of distinct
  sessions per process, not with the number of sockets. One background
  task per process does this, and only while it has authenticated sockets.

The database decides either way. An announcement only brings the check
forward for the sessions it names, so a stale or forged one can't close a
live session's socket. If a check fails (the database is unreachable), the
sockets stay open until the next check. Otherwise a database outage would
drop every authenticated socket on the process at once.

What the socket may read is still decided once, at connect. Removing a
permission such as `EventsReadAll` from a user doesn't narrow sockets they
already have open; revoking their sessions does close them.

### FastAPI WebSocket Router

The listing below is the original design sketch. The running code is
`txwtf/api/websocket.py`, which authenticates as described above.

```python
# In txwtf/api/websocket.py

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Depends, Query
from fastapi.security import HTTPAuthorizationCredentials
from typing import Optional, Set, Dict
import asyncio
import logging
import json

from txwtf.core.events import (
    get_event_bus,
    TxEvent,
    EventCategory,
)
from txwtf.core import decode_jwt, authorized_session_verify
from txwtf.core.db import get_session
from txwtf.core.codes import PermissionCode

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/ws", tags=["websocket"])


class ConnectionManager:
    """Manages WebSocket connections and their subscriptions."""
    
    def __init__(self):
        self.active_connections: Dict[WebSocket, Set[str]] = {}
        self._lock = asyncio.Lock()
    
    async def connect(self, websocket: WebSocket, channels: Set[str]) -> None:
        await websocket.accept()
        async with self._lock:
            self.active_connections[websocket] = channels
    
    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self.active_connections.pop(websocket, None)
    
    async def send_event(self, websocket: WebSocket, event: TxEvent) -> None:
        try:
            await websocket.send_json(event.to_dict())
        except Exception as e:
            logger.error(f"Error sending event: {e}")
    
    def get_channels(self, websocket: WebSocket) -> Set[str]:
        return self.active_connections.get(websocket, set())


manager = ConnectionManager()


async def authenticate_websocket(
    websocket: WebSocket,
    token: Optional[str] = Query(None)
) -> Optional[int]:
    """
    Authenticate a WebSocket connection.
    
    Returns the user_id if authenticated, None otherwise.
    Token can be passed as a query parameter since WebSocket
    doesn't support Authorization headers in browsers.
    """
    if not token:
        return None
    
    try:
        # Get secret from app state
        secret = websocket.app.state.secret
        
        payload = decode_jwt(token, secret)
        session_id = payload.get("session_id")
        
        if not session_id:
            return None
        
        async with get_session(websocket.app.state.engine) as session:
            auth_session = await authorized_session_verify(session, session_id)
            if auth_session and auth_session.user_id:
                return auth_session.user_id
    except Exception as e:
        logger.warning(f"WebSocket auth failed: {e}")
    
    return None


def get_allowed_channels(user_id: Optional[int], user_permissions: Set[str]) -> Set[str]:
    """
    Determine which channels a user can subscribe to.
    
    Returns a set of channel patterns the user is allowed to access.
    """
    allowed = {"events.public", "events.market.prices", "events.market.orders"}
    
    if user_id is not None:
        # Authenticated users can access their own channels
        allowed.add(f"events.user.{user_id}")
        allowed.add(f"events.bank.{user_id}")
        allowed.add(f"events.loan.{user_id}")
        allowed.add("events.market.trades")
    
    # Check for admin permissions
    if "EventsReadAll" in user_permissions:
        allowed.add("events")
    if "EventsReadSystem" in user_permissions:
        allowed.add("events.system")
    if "EventsReadAdmin" in user_permissions:
        allowed.add("events.admin")
    
    return allowed


@router.websocket("/events")
async def websocket_events(
    websocket: WebSocket,
    channels: str = Query("events.public"),  # Comma-separated channels
    token: Optional[str] = Query(None)
):
    """
    Main WebSocket endpoint for event streaming.
    
    Query Parameters:
        channels: Comma-separated list of channels to subscribe to
        token: JWT token for authentication (optional)
    
    Example:
        ws://localhost:8086/ws/events?channels=events.public,events.market.prices
        ws://localhost:8086/ws/events?channels=events.user.123&token=<jwt>
    """
    # Authenticate
    user_id = await authenticate_websocket(websocket, token)
    
    # Get user permissions if authenticated
    user_permissions: Set[str] = set()
    if user_id:
        async with get_session(websocket.app.state.engine) as session:
            from txwtf.core import user_permissions as get_perms
            perms = await get_perms(session, user_id)
            user_permissions = set(perms)
    
    # Determine allowed channels
    allowed_channels = get_allowed_channels(user_id, user_permissions)
    
    # Parse requested channels and filter to allowed ones
    requested = set(c.strip() for c in channels.split(","))
    subscribed = set()
    
    for channel in requested:
        # Check if channel is allowed
        if channel in allowed_channels:
            subscribed.add(channel)
        # Check if it's a sub-channel of an allowed channel
        elif any(channel.startswith(allowed + ".") for allowed in allowed_channels):
            subscribed.add(channel)
    
    if not subscribed:
        await websocket.close(code=4003, reason="No valid channels")
        return
    
    await manager.connect(websocket, subscribed)
    
    try:
        # Send initial connection message
        await websocket.send_json({
            "type": "connected",
            "channels": list(subscribed),
            "user_id": user_id
        })
        
        # Create tasks to stream from each subscribed channel
        bus = get_event_bus()
        
        async def stream_channel(channel: str):
            async for event in bus.stream(channel):
                # Additional authorization check for target_user_ids
                if event.target_user_ids and user_id not in event.target_user_ids:
                    # Check if user has admin permission
                    if "EventsReadAll" not in user_permissions:
                        continue
                await manager.send_event(websocket, event)
        
        tasks = [
            asyncio.create_task(stream_channel(ch))
            for ch in subscribed
        ]
        
        # Also listen for client messages (ping/pong, unsubscribe, etc.)
        async def handle_client_messages():
            try:
                while True:
                    data = await websocket.receive_json()
                    if data.get("type") == "ping":
                        await websocket.send_json({"type": "pong"})
                    elif data.get("type") == "unsubscribe":
                        # Handle unsubscribe
                        pass
            except WebSocketDisconnect:
                pass
        
        tasks.append(asyncio.create_task(handle_client_messages()))
        
        # Wait for any task to complete (usually disconnect)
        done, pending = await asyncio.wait(
            tasks,
            return_when=asyncio.FIRST_COMPLETED
        )
        
        # Cancel remaining tasks
        for task in pending:
            task.cancel()
    
    except WebSocketDisconnect:
        logger.debug(f"WebSocket disconnected: user_id={user_id}")
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
    finally:
        await manager.disconnect(websocket)


@router.websocket("/user/{user_id}")
async def websocket_user_events(
    websocket: WebSocket,
    user_id: int,
    token: Optional[str] = Query(None)
):
    """
    WebSocket endpoint for user-specific events.
    
    Convenience endpoint that subscribes to:
    - events.user.{user_id}
    - events.bank.{user_id}
    - events.loan.{user_id}
    """
    auth_user_id = await authenticate_websocket(websocket, token)
    
    # User must be authenticated as the requested user or have admin perms
    if auth_user_id != user_id:
        async with get_session(websocket.app.state.engine) as session:
            from txwtf.core import user_permissions as get_perms
            perms = await get_perms(session, auth_user_id) if auth_user_id else []
            if "EventsReadAll" not in perms:
                await websocket.close(code=4003, reason="Unauthorized")
                return
    
    channels = f"events.user.{user_id},events.bank.{user_id},events.loan.{user_id}"
    await websocket_events(websocket, channels=channels, token=token)
```

## Client Module Integration

### Python Client WebSocket Support

The listing below is the original design sketch. The running code is
`WebSocketClient` in `clients/python/txwtf_client/client.py`. Its `connect()`
gets a ticket from `POST /ws/ticket` for every handshake and falls back to
`?token=` only when the server answers 404 (a server older than tickets).

```python
# In txwtf/client/txwtf_client.py (additions)

import asyncio
import json
from typing import AsyncIterator, Callable, Awaitable, Optional, Set, Dict, Any
import websockets
from websockets.client import WebSocketClientProtocol

class WebSocketClient:
    """
    WebSocket client for real-time event streaming.
    
    Usage:
        client = TxwtfClient("http://localhost:8086")
        await client.user.login("alice", "password")
        
        # Subscribe to events
        async for event in client.ws.stream(["events.market.prices"]):
            print(f"Price update: {event}")
        
        # Or use callbacks
        async def on_event(event):
            print(f"Received: {event}")
        
        await client.ws.subscribe(["events.user.123"], on_event)
    """
    
    def __init__(self, client: "TxwtfClient"):
        self.client = client
        self._ws: Optional[WebSocketClientProtocol] = None
        self._subscriptions: Dict[str, Callable] = {}
        self._running = False
        self._task: Optional[asyncio.Task] = None
    
    def _get_ws_url(self) -> str:
        """Convert HTTP URL to WebSocket URL."""
        base = self.client.base_url
        if base.startswith("https://"):
            return base.replace("https://", "wss://")
        return base.replace("http://", "ws://")
    
    async def connect(self, channels: list[str]) -> None:
        """
        Connect to the WebSocket server.
        
        Args:
            channels: List of channels to subscribe to
        """
        ws_url = self._get_ws_url()
        channel_str = ",".join(channels)
        url = f"{ws_url}/ws/events?channels={channel_str}"
        
        if self.client.token:
            url += f"&token={self.client.token}"
        
        self._ws = await websockets.connect(url)
        self._running = True
        
        # Wait for connection confirmation
        response = await self._ws.recv()
        data = json.loads(response)
        if data.get("type") != "connected":
            raise ConnectionError(f"Unexpected response: {data}")
    
    async def disconnect(self) -> None:
        """Disconnect from the WebSocket server."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        if self._ws:
            await self._ws.close()
            self._ws = None
    
    async def stream(
        self,
        channels: list[str],
        filter_func: Optional[Callable[[Dict], bool]] = None
    ) -> AsyncIterator[Dict[str, Any]]:
        """
        Stream events from the server.
        
        Args:
            channels: Channels to subscribe to
            filter_func: Optional filter function
            
        Yields:
            Event dictionaries as they arrive
        """
        await self.connect(channels)
        try:
            while self._running and self._ws:
                try:
                    message = await self._ws.recv()
                    event = json.loads(message)
                    
                    # Skip internal messages
                    if event.get("type") in ("connected", "pong"):
                        continue
                    
                    if filter_func is None or filter_func(event):
                        yield event
                except websockets.ConnectionClosed:
                    break
        finally:
            await self.disconnect()
    
    async def subscribe(
        self,
        channels: list[str],
        callback: Callable[[Dict], Awaitable[None]]
    ) -> None:
        """
        Subscribe to events with a callback.
        
        This runs in the background and calls the callback for each event.
        
        Args:
            channels: Channels to subscribe to
            callback: Async function to call for each event
        """
        await self.connect(channels)
        
        async def listener():
            try:
                while self._running and self._ws:
                    message = await self._ws.recv()
                    event = json.loads(message)
                    if event.get("type") not in ("connected", "pong"):
                        await callback(event)
            except websockets.ConnectionClosed:
                pass
            except asyncio.CancelledError:
                pass
        
        self._task = asyncio.create_task(listener())
    
    async def ping(self) -> bool:
        """Send a ping and wait for pong."""
        if not self._ws:
            return False
        await self._ws.send(json.dumps({"type": "ping"}))
        response = await asyncio.wait_for(self._ws.recv(), timeout=5.0)
        data = json.loads(response)
        return data.get("type") == "pong"


# Add to TxwtfClient.__init__:
# self.ws = WebSocketClient(self)
```

## JavaScript Client

The listing below is the original design sketch. The running code is
`txwtf/static/js/txwtf-websocket.js`. When the SPA has a session token, every
connect and reconnect gets a new ticket from `POST /ws/ticket`; on close code
4001 it gets another ticket and reconnects at once (up to
`maxTicketRetries` times) instead of backing off. Anonymous sockets connect
without one.

```javascript
// In txwtf/static/js/websocket.js

/**
 * TX.WTF WebSocket Client
 * Provides real-time event streaming for the web UI
 */

class TxwtfWebSocket {
    constructor(api) {
        this.api = api;
        this.ws = null;
        this.reconnectAttempts = 0;
        this.maxReconnectAttempts = 5;
        this.reconnectDelay = 1000;
        this.listeners = new Map();  // event_type -> Set<callback>
        this.channelListeners = new Map();  // channel -> Set<callback>
        this.connected = false;
    }

    /**
     * Get WebSocket URL from API base URL
     */
    getWsUrl() {
        const base = this.api.baseUrl;
        if (base.startsWith('https://')) {
            return base.replace('https://', 'wss://');
        }
        return base.replace('http://', 'ws://');
    }

    /**
     * Connect to WebSocket server
     * @param {string[]} channels - Channels to subscribe to
     */
    async connect(channels = ['events.public', 'events.market.prices']) {
        return new Promise((resolve, reject) => {
            const wsUrl = this.getWsUrl();
            const channelStr = channels.join(',');
            let url = `${wsUrl}/ws/events?channels=${channelStr}`;
            
            if (this.api.token) {
                url += `&token=${this.api.token}`;
            }
            
            this.ws = new WebSocket(url);
            
            this.ws.onopen = () => {
                console.log('WebSocket connected');
                this.reconnectAttempts = 0;
            };
            
            this.ws.onmessage = (event) => {
                const data = JSON.parse(event.data);
                
                if (data.type === 'connected') {
                    this.connected = true;
                    resolve(data);
                    return;
                }
                
                if (data.type === 'pong') {
                    return;
                }
                
                // Dispatch to listeners
                this.dispatch(data);
            };
            
            this.ws.onclose = (event) => {
                console.log('WebSocket closed:', event.code, event.reason);
                this.connected = false;
                this.handleReconnect(channels);
            };
            
            this.ws.onerror = (error) => {
                console.error('WebSocket error:', error);
                reject(error);
            };
        });
    }

    /**
     * Disconnect from WebSocket server
     */
    disconnect() {
        this.maxReconnectAttempts = 0;  // Prevent reconnect
        if (this.ws) {
            this.ws.close();
            this.ws = null;
        }
        this.connected = false;
    }

    /**
     * Handle automatic reconnection
     */
    handleReconnect(channels) {
        if (this.reconnectAttempts < this.maxReconnectAttempts) {
            this.reconnectAttempts++;
            const delay = this.reconnectDelay * Math.pow(2, this.reconnectAttempts - 1);
            console.log(`Reconnecting in ${delay}ms (attempt ${this.reconnectAttempts})`);
            setTimeout(() => this.connect(channels), delay);
        }
    }

    /**
     * Dispatch event to listeners
     */
    dispatch(event) {
        // Dispatch to event type listeners
        const typeListeners = this.listeners.get(event.event_type);
        if (typeListeners) {
            typeListeners.forEach(callback => {
                try {
                    callback(event);
                } catch (e) {
                    console.error('Error in event listener:', e);
                }
            });
        }
        
        // Dispatch to category listeners
        const categoryListeners = this.listeners.get(event.category);
        if (categoryListeners) {
            categoryListeners.forEach(callback => {
                try {
                    callback(event);
                } catch (e) {
                    console.error('Error in event listener:', e);
                }
            });
        }
        
        // Dispatch to channel listeners
        const channelListeners = this.channelListeners.get(event.channel);
        if (channelListeners) {
            channelListeners.forEach(callback => {
                try {
                    callback(event);
                } catch (e) {
                    console.error('Error in event listener:', e);
                }
            });
        }
        
        // Dispatch to wildcard listeners
        const wildcardListeners = this.listeners.get('*');
        if (wildcardListeners) {
            wildcardListeners.forEach(callback => {
                try {
                    callback(event);
                } catch (e) {
                    console.error('Error in event listener:', e);
                }
            });
        }
    }

    /**
     * Add event listener
     * @param {string} eventType - Event type, category, or '*' for all
     * @param {function} callback - Callback function
     */
    on(eventType, callback) {
        if (!this.listeners.has(eventType)) {
            this.listeners.set(eventType, new Set());
        }
        this.listeners.get(eventType).add(callback);
    }

    /**
     * Remove event listener
     */
    off(eventType, callback) {
        const listeners = this.listeners.get(eventType);
        if (listeners) {
            listeners.delete(callback);
        }
    }

    /**
     * Add channel listener
     */
    onChannel(channel, callback) {
        if (!this.channelListeners.has(channel)) {
            this.channelListeners.set(channel, new Set());
        }
        this.channelListeners.get(channel).add(callback);
    }

    /**
     * Send ping
     */
    ping() {
        if (this.ws && this.connected) {
            this.ws.send(JSON.stringify({ type: 'ping' }));
        }
    }
}

// Add to TxwtfAPI class
TxwtfAPI.prototype.initWebSocket = function() {
    this.ws = new TxwtfWebSocket(this);
    return this.ws;
};
```

## Configuration

### Environment Variables

```bash
# Message broker configuration
TXWTF_BROKER_TYPE=memory  # memory, redis, kafka
TXWTF_REDIS_URL=redis://localhost:6379
TXWTF_KAFKA_SERVERS=localhost:9092
TXWTF_KAFKA_GROUP_ID=txwtf
```

### Initialization

```python
# In txwtf/api/__init__.py (lifespan)

from txwtf.core.events import init_event_bus, shutdown_event_bus, MemoryBackend, RedisBackend, KafkaBackend
from decouple import config

@asynccontextmanager
async def lifespan(app: FastAPI):
    # ... existing startup code ...
    
    # Initialize event bus
    broker_type = config("TXWTF_BROKER_TYPE", default="memory")
    
    if broker_type == "redis":
        redis_url = config("TXWTF_REDIS_URL", default="redis://localhost:6379")
        backend = RedisBackend(url=redis_url)
    elif broker_type == "kafka":
        kafka_servers = config("TXWTF_KAFKA_SERVERS", default="localhost:9092")
        kafka_group = config("TXWTF_KAFKA_GROUP_ID", default="txwtf")
        backend = KafkaBackend(bootstrap_servers=kafka_servers, group_id=kafka_group)
    else:
        backend = MemoryBackend()
    
    await init_event_bus(backend)
    
    yield
    
    # Shutdown
    await shutdown_event_bus()
    # ... existing shutdown code ...
```

## Testing

### Unit Tests

```python
# In tests/test_events.py

import pytest
import asyncio
from txwtf.core.events import (
    EventBus,
    MemoryBackend,
    TxEvent,
    EventType,
    EventCategory,
    init_event_bus,
    get_event_bus,
    shutdown_event_bus,
)


@pytest.fixture
async def event_bus():
    """Create a fresh event bus for each test."""
    bus = await init_event_bus(MemoryBackend())
    yield bus
    await shutdown_event_bus()


@pytest.mark.asyncio
async def test_publish_subscribe(event_bus):
    """Test basic publish/subscribe."""
    received = []
    
    async def callback(event: TxEvent):
        received.append(event)
    
    await event_bus.subscribe("events.test", callback)
    
    event = TxEvent(
        event_type=EventType.USER_LOGIN,
        category=EventCategory.USER,
        channel="events.test",
        data={"user_id": 123}
    )
    
    await event_bus.publish(event)
    await asyncio.sleep(0.1)  # Allow time for delivery
    
    assert len(received) == 1
    assert received[0].event_type == EventType.USER_LOGIN


@pytest.mark.asyncio
async def test_hierarchical_channels(event_bus):
    """Test that events publish to parent channels."""
    received = []
    
    async def callback(event: TxEvent):
        received.append(event)
    
    # Subscribe to parent channel
    await event_bus.subscribe("events.user", callback)
    
    # Publish to child channel
    event = TxEvent(
        event_type=EventType.USER_LOGIN,
        category=EventCategory.USER,
        channel="events.user.123",
        data={"user_id": 123}
    )
    
    await event_bus.publish(event)
    await asyncio.sleep(0.1)
    
    assert len(received) == 1


@pytest.mark.asyncio
async def test_event_filtering(event_bus):
    """Test event filtering."""
    received = []
    
    async def callback(event: TxEvent):
        received.append(event)
    
    # Only receive login events
    await event_bus.subscribe(
        "events.user",
        callback,
        filter_func=lambda e: e.event_type == EventType.USER_LOGIN
    )
    
    # Publish login event
    login_event = TxEvent(
        event_type=EventType.USER_LOGIN,
        category=EventCategory.USER,
        channel="events.user",
        data={"user_id": 123}
    )
    await event_bus.publish(login_event)
    
    # Publish logout event
    logout_event = TxEvent(
        event_type=EventType.USER_LOGOUT,
        category=EventCategory.USER,
        channel="events.user",
        data={"user_id": 123}
    )
    await event_bus.publish(logout_event)
    
    await asyncio.sleep(0.1)
    
    assert len(received) == 1
    assert received[0].event_type == EventType.USER_LOGIN


@pytest.mark.asyncio
async def test_stream(event_bus):
    """Test async iteration over events."""
    events_to_send = [
        TxEvent(
            event_type=EventType.USER_LOGIN,
            category=EventCategory.USER,
            channel="events.test",
            data={"i": i}
        )
        for i in range(3)
    ]
    
    received = []
    
    async def publisher():
        for event in events_to_send:
            await event_bus.publish(event)
            await asyncio.sleep(0.01)
    
    async def subscriber():
        count = 0
        async for event in event_bus.stream("events.test"):
            received.append(event)
            count += 1
            if count >= 3:
                break
    
    await asyncio.gather(
        publisher(),
        asyncio.wait_for(subscriber(), timeout=1.0)
    )
    
    assert len(received) == 3
```

### Integration Tests

```python
# In tests/test_websocket.py

import pytest
import asyncio
import json
from httpx import AsyncClient, ASGITransport
from websockets.sync.client import connect as ws_connect
from txwtf.api import create_app
from txwtf.core.events import init_event_bus, shutdown_event_bus, MemoryBackend


@pytest.fixture
async def app():
    """Create test app with event bus."""
    app = create_app(testing=True)
    await init_event_bus(MemoryBackend())
    yield app
    await shutdown_event_bus()


@pytest.mark.asyncio
async def test_websocket_connection(app):
    """Test WebSocket connection and event receiving."""
    # This would require running the app in a test server
    # For now, this is a placeholder for integration testing
    pass


@pytest.mark.asyncio
async def test_websocket_auth(app):
    """Test WebSocket authentication."""
    pass


@pytest.mark.asyncio
async def test_websocket_channel_permissions(app):
    """Test that unauthorized channels are rejected."""
    pass
```

## Implementation Plan

### Phase 1: Core Event System
1. Create `txwtf/core/events.py` with `TxEvent`, `EventBus`, `MemoryBackend`
2. Add event permission codes to `txwtf/core/codes.py`
3. Add event bus initialization to API lifespan
4. Write unit tests for core event system

### Phase 2: Event Emission
1. Add event emission to core functions (register, login, transfer, etc.)
2. Create helper functions for common event patterns
3. Add tests verifying events are emitted

### Phase 3: WebSocket Bridge
1. Create `txwtf/api/websocket.py` with WebSocket router
2. Implement authentication for WebSocket connections
3. Add channel permission checking
4. Register router in FastAPI app

### Phase 4: User-Created Streams
1. Add `Stream`, `StreamSubscriber`, `StreamInvitation` models to `txwtf/core/model.py`
2. Create database migration for stream tables
3. Implement stream core functions in `txwtf/core/streams.py`
4. Create `txwtf/api/streams.py` API router
5. Add stream permission codes and groups
6. Write tests for stream CRUD, invitations, and permissions

### Phase 5: Client Updates
1. Add `WebSocketClient` to `txwtf.client`
2. Add stream API methods to `txwtf.client`
3. Create JavaScript WebSocket client
4. Add tests for client WebSocket functionality

### Phase 6: UI Integration
1. Initialize WebSocket in `app.js`
2. Add real-time updates for balances, orders, etc.
3. Add connection status indicator
4. Implement graceful reconnection
5. Add stream management UI (create, invite, subscribe)

### Phase 7: Production Backends
1. Implement `RedisBackend`
2. Implement `KafkaBackend`
3. Add configuration for backend selection
4. Integration tests with real brokers

## Security Considerations

1. **Token Validation**: WebSocket connections validate a single-use ticket from `POST /ws/ticket`, or a session JWT, on connect. Browsers should use tickets so no long-lived credential is put in a URL (see [Authenticating a socket](#authenticating-a-socket)). A socket is closed with 4001 once its session is revoked or expires, or its user is disabled (see [When the session ends](#when-the-session-ends))
2. **Channel Authorization**: Users can only subscribe to channels they're authorized for
3. **Event Filtering**: Events with `target_user_ids` are only sent to those users
4. **Rate Limiting**: Consider adding rate limits on WebSocket message frequency
5. **Connection Limits**: Limit concurrent WebSocket connections per user
6. **TLS**: Use WSS (WebSocket Secure) in production
7. **Stream Isolation**: User streams are isolated; only invited users can access private streams
8. **Invitation Expiry**: Stream invitations should have configurable expiration
9. **Audit Logging**: Log stream creation, invitation, and subscription events

## Performance Considerations

1. **Backend Selection**: Use Redis for multi-process, Kafka for high-scale
2. **Message Size**: Keep event payloads small; reference IDs, not full objects
3. **Channel Granularity**: More specific channels reduce unnecessary message routing
4. **Connection Pooling**: Reuse backend connections where possible
5. **Heartbeats**: Use ping/pong to detect stale connections
6. **Stream Limits**: Enforce max_subscribers to prevent resource exhaustion
7. **Message Retention**: Clean up old stream messages based on retention settings
