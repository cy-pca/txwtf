"""
Tests for the WebSocket client and Stream API in txwtf.client.

These tests verify the Python client's WebSocket and Stream API functionality.
"""

import pytest
import asyncio
import json
import logging
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from txwtf.client.txwtf_client import (
    HAS_WEBSOCKETS,
    TxwtfClient,
    WebSocketClient,
    StreamAPI,
)


class TestWebSocketClient:
    """Tests for WebSocketClient class."""

    def test_get_ws_url_http(self):
        """Test URL conversion from http to ws."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)
        assert ws._get_ws_url() == "ws://localhost:8000"

    def test_get_ws_url_https(self):
        """Test URL conversion from https to wss."""
        client = TxwtfClient("https://api.example.com")
        ws = WebSocketClient(client)
        assert ws._get_ws_url() == "wss://api.example.com"

    def test_initial_state(self):
        """Test initial WebSocket client state."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        assert ws._connected is False
        assert ws._websocket is None
        assert ws._channels == []
        assert ws._event_callbacks == {}
        assert ws._channel_callbacks == {}
        assert ws._running is False
        assert ws._listen_task is None

    def test_connected_property(self):
        """Test connected property."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        assert ws.connected is False
        ws._connected = True
        assert ws.connected is True

    def test_on_event_callback(self):
        """Test registering event callbacks."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        callback1 = MagicMock()
        callback2 = MagicMock()

        ws.on_event("user.login", callback1)
        ws.on_event("user.login", callback2)
        ws.on_event("*", callback1)

        assert "user.login" in ws._event_callbacks
        assert callback1 in ws._event_callbacks["user.login"]
        assert callback2 in ws._event_callbacks["user.login"]
        assert "*" in ws._event_callbacks
        assert callback1 in ws._event_callbacks["*"]

    def test_off_event_callback(self):
        """Test removing event callbacks."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        callback1 = MagicMock()
        callback2 = MagicMock()

        ws.on_event("user.login", callback1)
        ws.on_event("user.login", callback2)
        ws.off_event("user.login", callback1)

        assert callback1 not in ws._event_callbacks["user.login"]
        assert callback2 in ws._event_callbacks["user.login"]

    def test_on_channel_callback(self):
        """Test registering channel callbacks."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        callback = MagicMock()
        ws.on_channel("events.user.123", callback)

        assert "events.user.123" in ws._channel_callbacks
        assert callback in ws._channel_callbacks["events.user.123"]

    def test_off_channel_callback(self):
        """Test removing channel callbacks."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        callback = MagicMock()
        ws.on_channel("events.user.123", callback)
        ws.off_channel("events.user.123", callback)

        assert callback not in ws._channel_callbacks.get("events.user.123", set())

    def test_dispatch_to_event_type(self):
        """Test event dispatch to event type callbacks."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        callback = MagicMock()
        ws.on_event("user.login", callback)

        event = {
            "event_type": "user.login",
            "category": "user",
            "channel": "events.user",
            "data": {"user_id": 123},
        }
        ws._dispatch(event)

        callback.assert_called_once_with(event)

    def test_dispatch_to_category(self):
        """Test event dispatch to category callbacks."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        callback = MagicMock()
        ws.on_event("user", callback)

        event = {
            "event_type": "user.login",
            "category": "user",
            "channel": "events.user",
            "data": {"user_id": 123},
        }
        ws._dispatch(event)

        callback.assert_called_once_with(event)

    def test_dispatch_to_channel(self):
        """Test event dispatch to channel callbacks."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        callback = MagicMock()
        ws.on_channel("events.user", callback)

        event = {
            "event_type": "user.login",
            "category": "user",
            "channel": "events.user",
            "data": {"user_id": 123},
        }
        ws._dispatch(event)

        callback.assert_called_once_with(event)

    def test_dispatch_to_wildcard(self):
        """Test event dispatch to wildcard callbacks."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        callback = MagicMock()
        ws.on_event("*", callback)

        event = {
            "event_type": "user.login",
            "category": "user",
            "channel": "events.user",
            "data": {"user_id": 123},
        }
        ws._dispatch(event)

        callback.assert_called_once_with(event)

    def test_dispatch_multiple_callbacks(self):
        """Test event dispatch to multiple callbacks."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        callback1 = MagicMock()
        callback2 = MagicMock()
        callback3 = MagicMock()

        ws.on_event("user.login", callback1)
        ws.on_event("user", callback2)
        ws.on_event("*", callback3)

        event = {
            "event_type": "user.login",
            "category": "user",
            "channel": "events.user",
            "data": {},
        }
        ws._dispatch(event)

        callback1.assert_called_once_with(event)
        callback2.assert_called_once_with(event)
        callback3.assert_called_once_with(event)

    def test_dispatch_callback_error_handled(self):
        """Test that callback errors don't break dispatch."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        def error_callback(event):
            raise ValueError("Test error")

        success_callback = MagicMock()

        ws.on_event("test", error_callback)
        ws.on_event("test", success_callback)

        event = {"event_type": "test", "category": "", "channel": "", "data": {}}
        ws._dispatch(event)

        # Should still call success callback even if error callback fails
        success_callback.assert_called_once_with(event)

    @pytest.mark.asyncio
    async def test_ping_not_connected(self):
        """Test ping when not connected returns False."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        result = await ws.ping()
        assert result is False

    @pytest.mark.asyncio
    async def test_connect_requires_websockets(self):
        """Test that connect raises error when websockets not available."""
        client = TxwtfClient("http://localhost:8000")
        ws = WebSocketClient(client)

        with patch.object(ws, "_get_ws_url", return_value="ws://localhost:8000"):
            # Check if websockets is available
            try:
                import websockets

                # If available, mock it to test actual connection behavior
                pytest.skip("websockets is installed, testing without it not possible")
            except ImportError:
                with pytest.raises(
                    RuntimeError, match="websockets library is required"
                ):
                    await ws.connect(["events.test"])


TOKEN = "header.session-jwt.signature"


@pytest.mark.skipif(not HAS_WEBSOCKETS, reason="needs the websockets library")
class TestWebSocketTicketAuth:
    """connect() authenticates with a single-use ticket from POST /ws/ticket,
    not with the session JWT in the URL (docs/MESSAGING.md, "Authenticating
    a socket")."""

    def _client(self, ticket_status=200, token=TOKEN):
        """A client whose HTTP calls hit a fake /ws/ticket."""
        client = TxwtfClient("http://localhost:8000", token=token)
        requests = []
        issued = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            assert request.method == "POST"
            assert request.url.path == "/ws/ticket"
            if ticket_status != 200:
                return httpx.Response(ticket_status, json={"detail": "nope"})
            ticket = f"wst_ticket{len(issued) + 1}"
            issued.append(ticket)
            return httpx.Response(200, json={"ticket": ticket, "expires_in": 30})

        client.client = httpx.AsyncClient(
            base_url=client.base_url, transport=httpx.MockTransport(handler)
        )
        return client, requests, issued

    @staticmethod
    def _fake_connect():
        """A websockets.connect stand-in that records URLs and confirms."""
        urls = []

        async def connect(url, *args, **kwargs):
            urls.append(url)
            socket = AsyncMock()
            socket.recv.return_value = json.dumps(
                {"type": "connected", "channels": ["events.public"]}
            )
            return socket

        return connect, urls

    @staticmethod
    def _query(url):
        return parse_qs(urlsplit(url).query)

    async def test_connect_uses_ticket_not_token(self):
        client, requests, issued = self._client()
        connect, urls = self._fake_connect()

        with patch("txwtf_client.client.websockets.connect", side_effect=connect):
            data = await client.ws.connect(["events.public"])

        assert data["type"] == "connected"
        assert len(requests) == 1
        assert requests[0].headers["Authorization"] == f"Bearer {TOKEN}"
        assert len(urls) == 1
        query = self._query(urls[0])
        assert query["ticket"] == ["wst_ticket1"]
        assert "token" not in query
        assert TOKEN not in urls[0]

    async def test_every_connect_gets_a_fresh_ticket(self):
        client, requests, issued = self._client()
        connect, urls = self._fake_connect()

        with patch("txwtf_client.client.websockets.connect", side_effect=connect):
            await client.ws.connect(["events.public"])
            await client.ws.connect(["events.public"])

        assert len(requests) == 2
        assert [self._query(url)["ticket"] for url in urls] == [
            ["wst_ticket1"],
            ["wst_ticket2"],
        ]

    async def test_falls_back_to_token_on_servers_without_tickets(self):
        client, requests, issued = self._client(ticket_status=404)
        connect, urls = self._fake_connect()

        with patch("txwtf_client.client.websockets.connect", side_effect=connect):
            await client.ws.connect(["events.public"])

        assert len(requests) == 1
        query = self._query(urls[0])
        assert query["token"] == [TOKEN]
        assert "ticket" not in query

    @pytest.mark.parametrize("status", [401, 503])
    async def test_refused_ticket_request_raises(self, status):
        """Only a 404 means an older server; any other error is not papered
        over with ?token=."""
        client, requests, issued = self._client(ticket_status=status)
        connect, urls = self._fake_connect()

        with patch("txwtf_client.client.websockets.connect", side_effect=connect):
            with pytest.raises(httpx.HTTPStatusError):
                await client.ws.connect(["events.public"])

        assert urls == []

    async def test_anonymous_connect_needs_no_ticket(self):
        client, requests, issued = self._client(token=None)
        connect, urls = self._fake_connect()

        with patch("txwtf_client.client.websockets.connect", side_effect=connect):
            await client.ws.connect(["events.public"])

        assert requests == []
        query = self._query(urls[0])
        assert "ticket" not in query
        assert "token" not in query

    @pytest.mark.parametrize("ticket_status", [200, 404])
    async def test_never_logs_ticket_or_token(self, caplog, ticket_status):
        client, requests, issued = self._client(ticket_status=ticket_status)
        connect, urls = self._fake_connect()

        caplog.set_level(logging.DEBUG)
        with patch("txwtf_client.client.websockets.connect", side_effect=connect):
            await client.ws.connect(["events.public"])

        assert TOKEN not in caplog.text
        for ticket in issued:
            assert ticket not in caplog.text


class TestStreamAPI:
    """Tests for StreamAPI class."""

    def test_init(self):
        """Test StreamAPI initialization."""
        client = TxwtfClient("http://localhost:8000")
        streams = StreamAPI(client)
        assert streams.client is client

    @pytest.mark.asyncio
    async def test_create_minimal(self):
        """Test stream creation with minimal params."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"id": 1, "name": "test"})

        result = await client.streams.create("Test Stream", "test-stream")

        client.request.assert_called_once_with(
            "POST",
            "/streams/",
            json={
                "name": "Test Stream",
                "slug": "test-stream",
                "visibility": "private",
                "allow_anonymous_read": False,
            },
        )

    @pytest.mark.asyncio
    async def test_create_with_all_params(self):
        """Test stream creation with all params."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"id": 1})

        await client.streams.create(
            name="Test Stream",
            slug="test-stream",
            description="A test stream",
            visibility="public",
            owner_group_id=5,
            max_subscribers=100,
            message_retention_hours=24,
            allow_anonymous_read=True,
        )

        client.request.assert_called_once()
        call_args = client.request.call_args
        payload = call_args[1]["json"]
        assert payload["name"] == "Test Stream"
        assert payload["slug"] == "test-stream"
        assert payload["description"] == "A test stream"
        assert payload["visibility"] == "public"
        assert payload["owner_group_id"] == 5
        assert payload["max_subscribers"] == 100
        assert payload["message_retention_hours"] == 24
        assert payload["allow_anonymous_read"] is True

    @pytest.mark.asyncio
    async def test_get(self):
        """Test getting a stream."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"id": 1, "name": "test"})

        result = await client.streams.get(1)

        client.request.assert_called_once_with("GET", "/streams/1")

    @pytest.mark.asyncio
    async def test_update(self):
        """Test updating a stream."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"id": 1})

        await client.streams.update(
            stream_id=1,
            name="Updated Name",
            enabled=False,
        )

        client.request.assert_called_once_with(
            "PUT",
            "/streams/1",
            json={
                "name": "Updated Name",
                "enabled": False,
            },
        )

    @pytest.mark.asyncio
    async def test_delete(self):
        """Test deleting a stream."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"message": "deleted"})

        result = await client.streams.delete(1)

        client.request.assert_called_once_with("DELETE", "/streams/1")

    @pytest.mark.asyncio
    async def test_list(self):
        """Test listing streams."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value=[])

        result = await client.streams.list()

        client.request.assert_called_once_with("GET", "/streams/", params={})

    @pytest.mark.asyncio
    async def test_list_with_filters(self):
        """Test listing streams with filters."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value=[])

        await client.streams.list(
            visibility="public",
            owned_only=True,
            subscribed_only=True,
        )

        client.request.assert_called_once_with(
            "GET",
            "/streams/",
            params={
                "visibility": "public",
                "owned_only": True,
                "subscribed_only": True,
            },
        )

    @pytest.mark.asyncio
    async def test_subscribe(self):
        """Test subscribing to a stream."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"message": "subscribed"})

        result = await client.streams.subscribe(1)

        client.request.assert_called_once_with("POST", "/streams/1/subscribe")

    @pytest.mark.asyncio
    async def test_unsubscribe(self):
        """Test unsubscribing from a stream."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"message": "unsubscribed"})

        result = await client.streams.unsubscribe(1)

        client.request.assert_called_once_with("DELETE", "/streams/1/subscribe")

    @pytest.mark.asyncio
    async def test_list_subscribers(self):
        """Test listing stream subscribers."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value=[])

        result = await client.streams.list_subscribers(1)

        client.request.assert_called_once_with("GET", "/streams/1/subscribers")

    @pytest.mark.asyncio
    async def test_invite(self):
        """Test inviting a user to a stream."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"message": "invited"})

        await client.streams.invite(
            stream_id=1,
            user_id=5,
            grant_read=True,
            grant_write=True,
            grant_invite=False,
            message="Please join!",
            expires_in_hours=48,
        )

        client.request.assert_called_once_with(
            "POST",
            "/streams/1/invite",
            json={
                "user_id": 5,
                "grant_read": True,
                "grant_write": True,
                "grant_invite": False,
                "message": "Please join!",
                "expires_in_hours": 48,
            },
        )

    @pytest.mark.asyncio
    async def test_list_invitations(self):
        """Test listing invitations."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value=[])

        result = await client.streams.list_invitations()

        client.request.assert_called_once_with("GET", "/streams/invitations")

    @pytest.mark.asyncio
    async def test_accept_invitation(self):
        """Test accepting an invitation."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"message": "accepted"})

        result = await client.streams.accept_invitation(1)

        client.request.assert_called_once_with("POST", "/streams/invitations/1/accept")

    @pytest.mark.asyncio
    async def test_decline_invitation(self):
        """Test declining an invitation."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"message": "declined"})

        result = await client.streams.decline_invitation(1)

        client.request.assert_called_once_with("POST", "/streams/invitations/1/decline")

    @pytest.mark.asyncio
    async def test_publish(self):
        """Test publishing to a stream."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"message": "published"})

        await client.streams.publish(
            stream_id=1,
            message="Hello, world!",
            message_type="text",
        )

        client.request.assert_called_once_with(
            "POST",
            "/streams/1/publish",
            json={
                "message": "Hello, world!",
                "message_type": "text",
            },
        )

    @pytest.mark.asyncio
    async def test_publish_with_extra(self):
        """Test publishing with extra metadata."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"message": "published"})

        await client.streams.publish(
            stream_id=1,
            message="Alert!",
            message_type="alert",
            extra={"priority": "high", "source": "system"},
        )

        client.request.assert_called_once_with(
            "POST",
            "/streams/1/publish",
            json={
                "message": "Alert!",
                "message_type": "alert",
                "extra": {"priority": "high", "source": "system"},
            },
        )

    @pytest.mark.asyncio
    async def test_update_subscriber(self):
        """Test updating subscriber permissions."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"message": "updated"})

        await client.streams.update_subscriber(
            stream_id=1,
            user_id=5,
            can_read=True,
            can_write=True,
            can_invite=False,
            can_manage=False,
        )

        client.request.assert_called_once_with(
            "PUT",
            "/streams/1/subscribers/5/permissions",
            json={
                "can_read": True,
                "can_write": True,
                "can_invite": False,
                "can_manage": False,
            },
        )

    @pytest.mark.asyncio
    async def test_remove_subscriber(self):
        """Test removing a subscriber."""
        client = TxwtfClient("http://localhost:8000")
        client.request = AsyncMock(return_value={"message": "removed"})

        result = await client.streams.remove_subscriber(1, 5)

        client.request.assert_called_once_with("DELETE", "/streams/1/subscribers/5")


class TestTxwtfClientIntegration:
    """Integration tests for TxwtfClient with streams and ws."""

    def test_client_has_streams_api(self):
        """Test that client has streams API."""
        client = TxwtfClient("http://localhost:8000")
        assert hasattr(client, "streams")
        assert isinstance(client.streams, StreamAPI)

    def test_client_has_websocket_client(self):
        """Test that client has WebSocket client."""
        client = TxwtfClient("http://localhost:8000")
        assert hasattr(client, "ws")
        assert isinstance(client.ws, WebSocketClient)

    def test_websocket_client_shares_token(self):
        """Test that WebSocket client uses same token as main client."""
        client = TxwtfClient("http://localhost:8000")
        client.set_token("test-token-123")

        # WebSocket client should access token through client reference
        assert client.ws.client.token == "test-token-123"
