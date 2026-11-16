"""
Tests for WebSocket event streaming API.
"""

import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from decimal import Decimal

from starlette.testclient import TestClient
from starlette.websockets import WebSocketState

from txwtf.api.websocket import (
    ConnectionManager,
    get_allowed_channels,
    filter_channels,
    get_websocket_router,
)
from txwtf.core.events import TxEvent, EventType, EventCategory


class TestConnectionManager:
    """Tests for the ConnectionManager class."""

    @pytest.fixture
    def manager(self):
        return ConnectionManager()

    @pytest.fixture
    def mock_websocket(self):
        ws = AsyncMock()
        ws.client_state = WebSocketState.CONNECTED
        return ws

    async def test_connect_accepts_websocket(self, manager, mock_websocket):
        """Test that connect accepts the websocket and registers it."""
        channels = {"events.public"}
        await manager.connect(mock_websocket, channels, user_id=1)

        mock_websocket.accept.assert_called_once()
        assert mock_websocket in manager.active_connections
        assert manager.get_channels(mock_websocket) == channels

    async def test_disconnect_removes_connection(self, manager, mock_websocket):
        """Test that disconnect removes the connection."""
        await manager.connect(mock_websocket, {"events.public"}, user_id=1)
        assert mock_websocket in manager.active_connections

        await manager.disconnect(mock_websocket)
        assert mock_websocket not in manager.active_connections

    async def test_disconnect_nonexistent_is_safe(self, manager, mock_websocket):
        """Test that disconnecting a non-existent connection is safe."""
        await manager.disconnect(mock_websocket)  # Should not raise

    async def test_send_event(self, manager, mock_websocket):
        """Test sending an event to a websocket."""
        await manager.connect(mock_websocket, {"events.public"}, user_id=1)

        event = TxEvent(
            event_type=EventType.USER_REGISTERED,
            category=EventCategory.USER,
            channel="events.user.1",
            user_id=1,
            data={"username": "alice"},
        )

        success = await manager.send_event(mock_websocket, event)
        assert success
        mock_websocket.send_json.assert_called_once()

    async def test_send_event_fails_gracefully(self, manager, mock_websocket):
        """Test that send_event handles errors gracefully."""
        await manager.connect(mock_websocket, {"events.public"}, user_id=1)
        mock_websocket.send_json.side_effect = Exception("Connection closed")

        event = TxEvent(
            event_type=EventType.USER_REGISTERED,
            category=EventCategory.USER,
            channel="events.user.1",
            user_id=1,
            data={},
        )

        success = await manager.send_event(mock_websocket, event)
        assert not success

    async def test_send_json(self, manager, mock_websocket):
        """Test sending JSON to a websocket."""
        await manager.connect(mock_websocket, {"events.public"}, user_id=1)

        success = await manager.send_json(mock_websocket, {"type": "pong"})
        assert success
        mock_websocket.send_json.assert_called_once_with({"type": "pong"})

    async def test_add_channel(self, manager, mock_websocket):
        """Test adding a channel subscription."""
        await manager.connect(mock_websocket, {"events.public"}, user_id=1)

        await manager.add_channel(mock_websocket, "events.market")
        assert "events.market" in manager.get_channels(mock_websocket)

    async def test_remove_channel(self, manager, mock_websocket):
        """Test removing a channel subscription."""
        await manager.connect(
            mock_websocket, {"events.public", "events.market"}, user_id=1
        )

        await manager.remove_channel(mock_websocket, "events.market")
        assert "events.market" not in manager.get_channels(mock_websocket)

    async def test_connection_count(self, manager):
        """Test connection count property."""
        ws1 = AsyncMock()
        ws1.client_state = WebSocketState.CONNECTED
        ws2 = AsyncMock()
        ws2.client_state = WebSocketState.CONNECTED

        assert manager.connection_count == 0

        await manager.connect(ws1, {"events.public"})
        assert manager.connection_count == 1

        await manager.connect(ws2, {"events.public"})
        assert manager.connection_count == 2

        await manager.disconnect(ws1)
        assert manager.connection_count == 1


class TestGetAllowedChannels:
    """Tests for the get_allowed_channels function."""

    def test_unauthenticated_user(self):
        """Test channels available to unauthenticated users."""
        allowed = get_allowed_channels(None, set())

        assert "events.public" in allowed
        assert "events.market.prices" in allowed
        assert "events.market.orders" in allowed
        # Should not have user-specific channels
        assert "events.user.1" not in allowed
        assert "events.market.trades" not in allowed

    def test_authenticated_user(self):
        """Test channels available to authenticated users."""
        allowed = get_allowed_channels(user_id=42, user_permissions=set())

        # Public channels
        assert "events.public" in allowed
        assert "events.market.prices" in allowed

        # User-specific channels
        assert "events.user.42" in allowed
        assert "events.bank.42" in allowed
        assert "events.loan.42" in allowed
        assert "events.market.trades" in allowed

        # Should not have other user's channels
        assert "events.user.1" not in allowed
        assert "events.admin" not in allowed

    def test_admin_permissions(self):
        """Test channels available with admin permissions."""
        allowed = get_allowed_channels(
            user_id=1,
            user_permissions={"EventsReadAll", "EventsReadAdmin", "EventsReadSystem"},
        )

        assert "events" in allowed  # Root channel
        assert "events.admin" in allowed
        assert "events.system" in allowed

    def test_specific_read_permissions(self):
        """Test channels available with specific read permissions."""
        allowed = get_allowed_channels(
            user_id=1, user_permissions={"EventsReadUser", "EventsReadBank"}
        )

        assert "events.user" in allowed  # All user events
        assert "events.bank" in allowed  # All bank events
        assert "events.market" not in allowed  # Not granted


class TestFilterChannels:
    """Tests for the filter_channels function."""

    def test_direct_match(self):
        """Test filtering with direct channel match."""
        allowed = {"events.public", "events.market.prices"}
        requested = {"events.public", "events.admin"}

        filtered = filter_channels(requested, allowed)

        assert "events.public" in filtered
        assert "events.admin" not in filtered

    def test_subchannel_access(self):
        """Test filtering with subchannel access."""
        allowed = {"events.user"}  # Access to all user events
        requested = {"events.user.1", "events.user.2", "events.admin.1"}

        filtered = filter_channels(requested, allowed)

        assert "events.user.1" in filtered
        assert "events.user.2" in filtered
        assert "events.admin.1" not in filtered

    def test_root_access(self):
        """Test filtering with root channel access."""
        allowed = {"events"}  # Access to everything
        requested = {"events.user.1", "events.admin", "events.system.logs"}

        filtered = filter_channels(requested, allowed)

        assert "events.user.1" in filtered
        assert "events.admin" in filtered
        assert "events.system.logs" in filtered

    def test_empty_allowed(self):
        """Test filtering with no allowed channels."""
        allowed: set = set()
        requested = {"events.public", "events.admin"}

        filtered = filter_channels(requested, allowed)

        assert len(filtered) == 0

    def test_empty_requested(self):
        """Test filtering with no requested channels."""
        allowed = {"events.public", "events.admin"}
        requested: set = set()

        filtered = filter_channels(requested, allowed)

        assert len(filtered) == 0


class TestWebSocketRouter:
    """Integration tests for WebSocket endpoints."""

    @pytest.fixture
    def mock_engine(self):
        return AsyncMock()

    @pytest.fixture
    def router(self, mock_engine):
        return get_websocket_router(mock_engine, "secret", "HS256")

    def test_router_has_events_endpoint(self, router):
        """Test that router has /ws/events endpoint."""
        paths = [r.path for r in router.routes]
        assert "/ws/events" in paths

    def test_router_has_user_endpoint(self, router):
        """Test that router has /ws/user/{target_user_id} endpoint."""
        paths = [r.path for r in router.routes]
        assert "/ws/user/{target_user_id}" in paths

    def test_router_has_market_endpoint(self, router):
        """Test that router has /ws/market endpoint."""
        paths = [r.path for r in router.routes]
        assert "/ws/market" in paths


class TestChannelAuthorization:
    """Test channel authorization scenarios."""

    def test_user_cannot_access_other_user_channels(self):
        """Test that users cannot access other users' channels."""
        allowed = get_allowed_channels(user_id=1, user_permissions=set())
        requested = {"events.user.2", "events.bank.2"}

        filtered = filter_channels(requested, allowed)

        assert len(filtered) == 0

    def test_admin_can_access_all_user_channels(self):
        """Test that admins with EventsReadUser can access all user channels."""
        allowed = get_allowed_channels(user_id=1, user_permissions={"EventsReadUser"})
        requested = {"events.user.1", "events.user.2", "events.user.999"}

        filtered = filter_channels(requested, allowed)

        assert len(filtered) == 3

    def test_full_admin_can_access_everything(self):
        """Test that admins with EventsReadAll can access everything."""
        allowed = get_allowed_channels(user_id=1, user_permissions={"EventsReadAll"})
        requested = {
            "events.user.1",
            "events.bank.999",
            "events.admin",
            "events.system",
            "events.market.internal",
        }

        filtered = filter_channels(requested, allowed)

        assert len(filtered) == 5  # All channels accessible


class TestJobEventsWebSocket:
    """Test that job events propagate correctly to WebSocket."""

    def test_job_events_channel_access_with_system_permission(self):
        """Test that users with EventsReadSystem can access job events channel."""
        allowed = get_allowed_channels(user_id=1, user_permissions={"EventsReadSystem"})

        # Job events are published to events.system.jobs
        requested = {"events.system.jobs"}
        filtered = filter_channels(requested, allowed)

        # User with EventsReadSystem should be able to access events.system.*
        assert "events.system.jobs" in filtered

    def test_job_events_channel_denied_without_permission(self):
        """Test that users without EventsReadSystem cannot access job events."""
        allowed = get_allowed_channels(user_id=1, user_permissions=set())

        requested = {"events.system.jobs"}
        filtered = filter_channels(requested, allowed)

        # Regular user should not be able to access system events
        assert "events.system.jobs" not in filtered

    def test_admin_can_subscribe_to_job_events(self):
        """Test that admin can subscribe to events.system for job updates."""
        allowed = get_allowed_channels(user_id=1, user_permissions={"EventsReadAll"})

        # Admin should be able to subscribe to root channel
        requested = {"events"}
        filtered = filter_channels(requested, allowed)

        assert "events" in filtered  # Can receive all events including jobs
