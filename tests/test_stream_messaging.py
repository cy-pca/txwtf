"""
Tests for user-to-user messaging via user-created streams.

This test demonstrates how two txwtf.client instances can send messages
back and forth through a stream that one user created and invited another to.

The flow is:
1. Alice creates a private stream
2. Alice invites Bob with read+write permissions
3. Bob accepts the invitation
4. Both connect via WebSocket to the stream channel
5. Alice sends a message, Bob receives it
6. Bob sends a response, Alice receives it
"""

import asyncio
import pytest
from decimal import Decimal
from unittest.mock import MagicMock, AsyncMock, patch
from typing import List, Dict, Any

from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from txwtf.core.model import (
    Stream,
    StreamSubscriber,
    StreamInvitation,
    StreamVisibility,
    StreamInvitationStatus,
    User,
    Group,
    GroupAssociation,
    BankAccount,
)
from txwtf.core.streams import (
    create_stream,
    subscribe_to_stream,
    publish_to_stream,
    invite_to_stream,
    accept_invitation,
    list_pending_invitations,
    update_subscriber_permissions,
)
from txwtf.core.events import (
    EventType,
    EventCategory,
    TxEvent,
    EventBus,
    init_event_bus,
    shutdown_event_bus,
    is_event_bus_initialized,
    get_event_bus,
    emit_stream_event,
)
from txwtf.client.txwtf_client import TxwtfClient, WebSocketClient


@pytest.fixture
async def engine():
    """Create an in-memory SQLite database on the async engine the core uses."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def session(engine):
    """Create a database session (expire_on_commit=False, like get_session)."""
    async with AsyncSession(engine, expire_on_commit=False) as session:
        yield session


@pytest.fixture
async def test_users(session):
    """Create test users Alice and Bob."""
    alice = User(
        id=1,
        username="alice",
        email="alice@example.com",
        password="hashed_password",
        name="Alice",
    )
    bob = User(
        id=2,
        username="bob",
        email="bob@example.com",
        password="hashed_password",
        name="Bob",
    )
    session.add(alice)
    session.add(bob)
    await session.commit()
    return {"alice": alice, "bob": bob}


class TestStreamMessagingCore:
    """
    Core tests for stream-based messaging between users.

    These tests verify the stream creation, invitation, and message
    publication flow using the core txwtf.core.streams module.
    """

    async def test_complete_messaging_flow(self, session, test_users):
        """
        Test the complete flow of creating a stream, inviting a user,
        accepting the invitation, and exchanging messages.

        This exercises the core stream logic directly against an AsyncSession.
        """
        alice = test_users["alice"]
        bob = test_users["bob"]

        # 1. Alice creates a private stream
        stream = await create_stream(
            session=session,
            owner_id=alice.id,
            name="Alice's Chat Room",
            slug="alice-chat",
            description="A private chat room for Alice and Bob",
            visibility=StreamVisibility.PRIVATE,
        )
        assert stream is not None
        assert stream.owner_id == alice.id

        # 2. Alice invites Bob with read+write permissions
        invitation = await invite_to_stream(
            session=session,
            stream_id=stream.id,
            inviter_id=alice.id,
            invitee_id=bob.id,
            grant_read=True,
            grant_write=True,
            grant_invite=False,
        )
        assert invitation is not None
        assert invitation.invitee_id == bob.id
        assert invitation.status == StreamInvitationStatus.PENDING

        # 3. Bob sees the pending invitation
        bob_invitations = await list_pending_invitations(session, bob.id)
        assert len(bob_invitations) == 1
        assert bob_invitations[0].id == invitation.id

        # 4. Bob accepts the invitation
        subscriber = await accept_invitation(session, invitation.id, bob.id)
        assert subscriber is not None
        assert subscriber.user_id == bob.id
        assert subscriber.can_read is True
        assert subscriber.can_write is True

        # 5. Mock event bus for message publishing
        event_bus = MagicMock(spec=EventBus)
        event_bus.publish = AsyncMock()

        # 6. Alice sends a message
        result = await publish_to_stream(
            session=session,
            stream_id=stream.id,
            user_id=alice.id,
            message="Hello Bob! Welcome to my chat room.",
            message_type="text",
            event_bus=event_bus,
        )
        assert result is True

        # Verify the event was published
        event_bus.publish.assert_called_once()
        call_args = event_bus.publish.call_args
        event = call_args[0][0]  # First positional argument
        assert event.event_type == EventType.STREAM_MESSAGE
        assert event.channel == f"streams.{stream.slug}"
        assert event.data["message"] == "Hello Bob! Welcome to my chat room."
        assert event.data["user_id"] == alice.id

        # 7. Bob sends a response
        event_bus.publish.reset_mock()
        result = await publish_to_stream(
            session=session,
            stream_id=stream.id,
            user_id=bob.id,
            message="Thanks Alice! Great to be here.",
            message_type="text",
            event_bus=event_bus,
        )
        assert result is True

        # Verify Bob's message was published
        event_bus.publish.assert_called_once()
        call_args = event_bus.publish.call_args
        event = call_args[0][0]
        assert event.data["message"] == "Thanks Alice! Great to be here."
        assert event.data["user_id"] == bob.id


@pytest.mark.asyncio
class TestStreamMessagingAsync:
    """
    Async tests for stream messaging with the event bus.

    These tests verify that messages are properly routed through
    the event system to subscribers.
    """

    @pytest.fixture
    async def event_bus_fixture(self):
        """Initialize global event bus for tests."""
        if is_event_bus_initialized():
            await shutdown_event_bus()
        bus = await init_event_bus()
        yield bus
        await shutdown_event_bus()

    async def test_messages_delivered_to_subscribers(
        self, session, test_users, event_bus_fixture
    ):
        """
        Test that messages published through the core reach every
        subscriber via the event bus.
        """
        alice = test_users["alice"]
        bob = test_users["bob"]

        # Create stream and add Bob
        stream = await create_stream(
            session=session,
            owner_id=alice.id,
            name="Chat Room",
            slug="chat-room",
            visibility=StreamVisibility.PRIVATE,
        )

        # Invite and accept
        invitation = await invite_to_stream(
            session=session,
            stream_id=stream.id,
            inviter_id=alice.id,
            invitee_id=bob.id,
            grant_read=True,
            grant_write=True,
        )
        await accept_invitation(session, invitation.id, bob.id)

        # Track received messages for each user
        alice_messages: List[TxEvent] = []
        bob_messages: List[TxEvent] = []

        async def alice_callback(event: TxEvent):
            if event.event_type == EventType.STREAM_MESSAGE:
                alice_messages.append(event)

        async def bob_callback(event: TxEvent):
            if event.event_type == EventType.STREAM_MESSAGE:
                bob_messages.append(event)

        # Subscribe to the stream channel
        stream_channel = f"streams.{stream.slug}"
        alice_sub = await event_bus_fixture.subscribe(stream_channel, alice_callback)
        bob_sub = await event_bus_fixture.subscribe(stream_channel, bob_callback)
        await asyncio.sleep(0.05)

        try:
            # Publish through the core: it awaits EventBus.publish, so the
            # message must reach every subscriber of the stream channel.
            assert await publish_to_stream(
                session=session,
                stream_id=stream.id,
                user_id=alice.id,
                message="Hello everyone!",
                message_type="text",
                event_bus=event_bus_fixture,
            )
            await asyncio.sleep(0.1)

            # Both Alice and Bob should receive the message
            assert len(alice_messages) == 1
            assert len(bob_messages) == 1
            assert alice_messages[0].data["message"] == "Hello everyone!"
            assert bob_messages[0].data["message"] == "Hello everyone!"
            assert alice_messages[0].user_id == alice.id
            assert sorted(alice_messages[0].target_user_ids) == [alice.id, bob.id]

            # Bob sends a response
            assert await publish_to_stream(
                session=session,
                stream_id=stream.id,
                user_id=bob.id,
                message="Hi Alice!",
                message_type="text",
                event_bus=event_bus_fixture,
            )
            await asyncio.sleep(0.1)

            # Both should now have 2 messages
            assert len(alice_messages) == 2
            assert len(bob_messages) == 2
            assert alice_messages[1].data["message"] == "Hi Alice!"
            assert alice_messages[1].user_id == bob.id

        finally:
            await event_bus_fixture.unsubscribe(alice_sub)
            await event_bus_fixture.unsubscribe(bob_sub)


class TestClientStreamMessaging:
    """
    Tests for stream messaging using the TxwtfClient class.

    These tests mock the HTTP layer but verify that the client
    correctly formats stream API requests.
    """

    @pytest.mark.asyncio
    async def test_client_stream_workflow(self):
        """
        Test the complete client workflow for stream messaging.

        This test mocks the API responses but verifies the client
        correctly orchestrates the stream creation, invitation,
        and publishing flow.
        """
        # Create mock clients for Alice and Bob
        alice_client = TxwtfClient("http://localhost:8000")
        bob_client = TxwtfClient("http://localhost:8000")

        # Mock tokens
        alice_client.token = "alice_token"
        bob_client.token = "bob_token"

        # Mock Alice's stream creation
        alice_client.request = AsyncMock()
        alice_client.request.return_value = {
            "id": 1,
            "name": "Alice's Chat",
            "slug": "alice-chat",
            "owner_id": 1,
        }

        # Alice creates a stream
        stream = await alice_client.streams.create(
            name="Alice's Chat",
            slug="alice-chat",
            description="Private chat room",
            visibility="private",
        )

        assert stream["id"] == 1
        alice_client.request.assert_called_with(
            "POST",
            "/streams/",
            json={
                "name": "Alice's Chat",
                "slug": "alice-chat",
                "description": "Private chat room",
                "visibility": "private",
                "allow_anonymous_read": False,
            },
        )

        # Alice invites Bob
        alice_client.request.reset_mock()
        alice_client.request.return_value = {"message": "Invitation sent"}

        await alice_client.streams.invite(
            stream_id=1,
            user_id=2,  # Bob's ID
            grant_read=True,
            grant_write=True,
            message="Join my chat room!",
        )

        alice_client.request.assert_called_with(
            "POST",
            "/streams/1/invite",
            json={
                "user_id": 2,
                "grant_read": True,
                "grant_write": True,
                "grant_invite": False,
                "message": "Join my chat room!",
            },
        )

        # Bob checks his invitations
        bob_client.request = AsyncMock()
        bob_client.request.return_value = [
            {
                "id": 1,
                "stream_id": 1,
                "stream_name": "Alice's Chat",
                "inviter_username": "alice",
                "message": "Join my chat room!",
            }
        ]

        invitations = await bob_client.streams.list_invitations()
        assert len(invitations) == 1
        assert invitations[0]["stream_name"] == "Alice's Chat"

        # Bob accepts the invitation
        bob_client.request.reset_mock()
        bob_client.request.return_value = {"message": "Invitation accepted"}

        await bob_client.streams.accept_invitation(invitation_id=1)
        bob_client.request.assert_called_with("POST", "/streams/invitations/1/accept")

        # Alice publishes a message
        alice_client.request.reset_mock()
        alice_client.request.return_value = {"message": "Message published"}

        await alice_client.streams.publish(
            stream_id=1,
            message="Hello Bob!",
            message_type="text",
        )

        alice_client.request.assert_called_with(
            "POST",
            "/streams/1/publish",
            json={
                "message": "Hello Bob!",
                "message_type": "text",
            },
        )

        # Bob publishes a response
        bob_client.request.reset_mock()
        bob_client.request.return_value = {"message": "Message published"}

        await bob_client.streams.publish(
            stream_id=1,
            message="Hi Alice!",
            message_type="text",
        )

        bob_client.request.assert_called_with(
            "POST",
            "/streams/1/publish",
            json={
                "message": "Hi Alice!",
                "message_type": "text",
            },
        )

    @pytest.mark.asyncio
    async def test_client_stream_paths_are_served_by_router(self):
        """
        Every StreamAPI request must hit a (method, path) the /streams router
        serves, resolved the way Starlette does (first registered match).

        The client used to send PUT /streams/{id}/subscribers/{uid} (the
        router wants a /permissions suffix) and GET /streams/search (no such
        route, so GET /streams/{stream_id} captured it and answered 422).
        """
        from fastapi.routing import APIRoute
        from txwtf.api.streams import get_stream_router

        client = TxwtfClient("http://localhost:8000")
        client.token = "token"
        calls: List[tuple] = []

        async def record(method, path, **kwargs):
            calls.append((method, path))
            return {}

        client.request = record
        streams = client.streams

        await streams.create(name="Chat", slug="chat")
        await streams.get(1)
        await streams.update(1, name="Renamed")
        await streams.delete(1)
        await streams.list(owned_only=True)
        await streams.search(query="chat", visibility="public")
        await streams.subscribe(1)
        await streams.unsubscribe(1)
        await streams.list_subscribers(1)
        await streams.update_subscriber(1, 2, can_write=False)
        await streams.remove_subscriber(1, 2)
        await streams.invite(1, user_id=2)
        await streams.list_invitations()
        await streams.accept_invitation(3)
        await streams.decline_invitation(3)
        await streams.publish(1, message="hi")

        assert ("PUT", "/streams/1/subscribers/2/permissions") in calls
        assert ("GET", "/streams/search") in calls

        # Build the router the way create_app does; its routes carry the
        # /streams prefix. (app.include_router is lazy in FastAPI >= 0.13x, so
        # the routes are not visible on an app until it serves a request.)
        router = get_stream_router(None, "test-secret", "HS256")
        routes = [r for r in router.routes if isinstance(r, APIRoute)]
        assert routes and all(r.path.startswith("/streams") for r in routes)

        for method, path in calls:
            hit = None
            for route in routes:
                match = route.path_regex.match(path)
                if match and method in route.methods:
                    hit = (route, match)
                    break
            assert hit, f"{method} {path} is not served by the /streams router"
            route, match = hit
            # Every path parameter on this router is an int, so a literal
            # segment captured here means the request would be 422.
            captured = match.groupdict()
            assert all(value.isdigit() for value in captured.values()), (
                f"{method} {path} is captured by {route.path} "
                f"({captured}) and would be rejected by its int parameter"
            )

    @pytest.mark.asyncio
    async def test_websocket_message_dispatch(self):
        """
        Test that WebSocket client correctly dispatches stream messages
        to registered callbacks.
        """
        # Create a client with WebSocket
        client = TxwtfClient("http://localhost:8000")
        ws = client.ws

        # Track received messages
        received_messages: List[Dict[str, Any]] = []

        def on_stream_message(event: Dict[str, Any]):
            received_messages.append(event)

        # Register callback for stream messages
        ws.on_event("stream.message", on_stream_message)

        # Also register for channel-based delivery
        ws.on_channel("streams.alice-chat", on_stream_message)

        # Simulate receiving a stream message event
        stream_event = {
            "event_type": "stream.message",
            "category": "stream",
            "channel": "streams.alice-chat",
            "data": {
                "stream_id": 1,
                "slug": "alice-chat",
                "user_id": 2,
                "message": "Hello from Bob!",
                "message_type": "text",
            },
            "user_id": 2,
        }

        # Dispatch the event (simulates WebSocket receive)
        ws._dispatch(stream_event)

        # Should receive the message twice (event type + channel)
        assert len(received_messages) == 2
        assert received_messages[0]["data"]["message"] == "Hello from Bob!"
        assert received_messages[1]["data"]["message"] == "Hello from Bob!"


class TestStreamMessagingEndToEnd:
    """
    Simulated end-to-end tests for stream messaging.

    These tests simulate the full flow of two clients communicating
    through a shared stream, with mocked network layer.
    """

    @pytest.mark.asyncio
    async def test_bidirectional_chat_simulation(self):
        """
        Simulate a bidirectional chat between Alice and Bob.

        This test creates mock clients that simulate the full
        request/response flow for stream messaging.
        """
        # Simulated state
        streams: Dict[int, Dict] = {}
        subscriptions: Dict[int, List[int]] = {}  # stream_id -> [user_ids]
        invitations: Dict[int, Dict] = {}
        message_log: List[Dict] = []

        # Mock event dispatch - both clients receive
        alice_inbox: List[Dict] = []
        bob_inbox: List[Dict] = []

        def broadcast_to_stream(stream_id: int, message: Dict):
            """Simulate broadcasting message to stream subscribers."""
            subscriber_ids = subscriptions.get(stream_id, [])
            if 1 in subscriber_ids:  # Alice
                alice_inbox.append(message)
            if 2 in subscriber_ids:  # Bob
                bob_inbox.append(message)
            message_log.append(message)

        # === Alice creates a stream ===
        stream_id = 1
        streams[stream_id] = {
            "id": stream_id,
            "name": "Private Chat",
            "slug": "private-chat",
            "owner_id": 1,
        }
        subscriptions[stream_id] = [1]  # Owner is auto-subscribed

        # === Alice invites Bob ===
        invitation_id = 1
        invitations[invitation_id] = {
            "id": invitation_id,
            "stream_id": stream_id,
            "inviter_id": 1,
            "invitee_id": 2,
            "grant_write": True,
        }

        # === Bob accepts ===
        subscriptions[stream_id].append(2)
        del invitations[invitation_id]

        # === Both clients connect to WebSocket ===
        # (Simulated by both being in the subscriptions list)

        # === Alice sends first message ===
        alice_message = {
            "stream_id": stream_id,
            "user_id": 1,
            "username": "alice",
            "message": "Hey Bob, what's up?",
            "message_type": "text",
            "timestamp": "2026-01-28T12:00:00Z",
        }
        broadcast_to_stream(stream_id, alice_message)

        # Both should receive
        assert len(alice_inbox) == 1
        assert len(bob_inbox) == 1
        assert alice_inbox[0]["message"] == "Hey Bob, what's up?"
        assert bob_inbox[0]["message"] == "Hey Bob, what's up?"

        # === Bob responds ===
        bob_message = {
            "stream_id": stream_id,
            "user_id": 2,
            "username": "bob",
            "message": "Hey Alice! Not much, just coding.",
            "message_type": "text",
            "timestamp": "2026-01-28T12:00:05Z",
        }
        broadcast_to_stream(stream_id, bob_message)

        # Both should have 2 messages now
        assert len(alice_inbox) == 2
        assert len(bob_inbox) == 2
        assert alice_inbox[1]["message"] == "Hey Alice! Not much, just coding."

        # === Alice sends another message ===
        alice_message2 = {
            "stream_id": stream_id,
            "user_id": 1,
            "username": "alice",
            "message": "Nice! Want to review my PR?",
            "message_type": "text",
            "timestamp": "2026-01-28T12:00:10Z",
        }
        broadcast_to_stream(stream_id, alice_message2)

        # Final state
        assert len(message_log) == 3
        assert len(alice_inbox) == 3
        assert len(bob_inbox) == 3

        # Verify message order
        assert message_log[0]["username"] == "alice"
        assert message_log[1]["username"] == "bob"
        assert message_log[2]["username"] == "alice"
