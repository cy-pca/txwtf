import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from decimal import Decimal

import httpx
import urwid

from txwtf.terminal import TUIApp


class TestTUIApp(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.app = TUIApp()
        # Mock client for testing
        self.app.client = MagicMock()
        self.app.client.user = AsyncMock()
        self.app.client.bank = AsyncMock()
        self.app.client.market = AsyncMock()
        self.app.client.group = AsyncMock()
        self.app.client.auth = AsyncMock()
        self.app.show_error = MagicMock()
        self.app.switch_screen = MagicMock()
        self.app.close_error = MagicMock()

    async def test_perform_login_success(self):
        self.app.client.user.login = AsyncMock(return_value={"token": "test_token"})
        self.app.client.bank.account = AsyncMock(return_value=1)
        self.app.client.user.get_self = AsyncMock(
            return_value={
                "username": "test",
                "name": "Test",
                "email": "test@example.com",
            }
        )
        await self.app.perform_login("testuser", "testpass")
        self.assertEqual(self.app.username, "testuser")
        self.assertEqual(self.app.acc_id, 1)
        self.assertEqual(
            self.app.user_data,
            {"username": "test", "name": "Test", "email": "test@example.com"},
        )
        self.app.switch_screen.assert_called_with("main")

    async def test_perform_login_error(self):
        mock_response = MagicMock()
        mock_response.json = lambda: {"detail": "Error message"}
        self.app.client.user.login = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                "error", request=MagicMock(), response=mock_response
            )
        )
        await self.app.perform_login("testuser", "testpass")
        self.app.show_error.assert_called_with("Error message")

    async def test_perform_register_success(self):
        self.app.client.user.register = AsyncMock(return_value={})
        await self.app.perform_register(
            "testuser", "pass", "pass", "Test", "test@example.com"
        )
        self.app.close_error.assert_called_with(None)
        self.app.show_error.assert_called_with("Registration successful. Please login.")

    async def test_perform_register_error(self):
        mock_response = MagicMock()
        mock_response.json = lambda: {"detail": "Error message"}
        self.app.client.user.register = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                "error", request=MagicMock(), response=mock_response
            )
        )
        await self.app.perform_register(
            "testuser", "pass", "pass", "Test", "test@example.com"
        )
        self.app.show_error.assert_called_with("Error message")

    async def test_perform_logout(self):
        self.app.client.user.logout = AsyncMock(return_value={})
        await self.app.perform_logout()
        self.assertIsNone(self.app.token)
        self.app.switch_screen.assert_called_with("login")

    async def test_load_bank_success(self):
        self.app.client.bank.currencies = AsyncMock(return_value=["USD", "EUR"])
        self.app.client.bank.balance = AsyncMock(
            side_effect=[Decimal("100"), Decimal("200")]
        )
        self.app.bank_walker = urwid.SimpleListWalker([])
        await self.app.load_bank()
        texts = [w.text for w in self.app.bank_walker]
        self.assertEqual(texts, ["USD: 100", "EUR: 200"])

    async def test_load_bank_error(self):
        mock_response = MagicMock()
        mock_response.json = lambda: {"detail": "Error message"}
        self.app.client.bank.currencies = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                "error", request=MagicMock(), response=mock_response
            )
        )
        self.app.bank_walker = urwid.SimpleListWalker([])
        await self.app.load_bank()
        texts = [w.text for w in self.app.bank_walker]
        self.assertEqual(texts[0].startswith("Error:"), True)

    async def test_perform_transfer_success(self):
        self.app.client.bank.account = AsyncMock(return_value=2)
        self.app.client.bank.transfer = AsyncMock(return_value={})
        await self.app.perform_transfer("to_user", "USD", "50.00")
        self.app.client.bank.account.assert_called_with("to_user")
        self.app.client.bank.transfer.assert_called_with(
            self.app.acc_id, 2, Decimal("50.00"), "USD"
        )
        self.app.show_error.assert_called_with("Transfer successful")

    async def test_perform_transfer_error(self):
        mock_response = MagicMock()
        mock_response.json = lambda: {"detail": "Error message"}
        self.app.client.bank.account = AsyncMock(
            side_effect=httpx.HTTPStatusError(
                "error", request=MagicMock(), response=mock_response
            )
        )
        await self.app.perform_transfer("to_user", "USD", "50.00")
        self.app.show_error.assert_called_with("Error message")

    async def test_load_ledger_success(self):
        self.app.client.bank.ledger = AsyncMock(
            return_value=[
                {
                    "timestamp": "2023-01-01",
                    "amount": "100",
                    "currency_symbol": "USD",
                    "is_credit": True,
                },
                {
                    "timestamp": "2023-01-02",
                    "amount": "50",
                    "currency_symbol": "USD",
                    "is_credit": False,
                },
            ]
        )
        self.app.ledger_walker = urwid.SimpleListWalker([])
        await self.app.load_ledger()
        texts = [w.original_widget.text for w in self.app.ledger_walker]
        self.assertEqual(
            texts, ["2023-01-01 100 USD Credit", "2023-01-02 50 USD Debit"]
        )

    async def test_load_orders_success(self):
        self.app.client.market.list_orders = AsyncMock(
            return_value=[
                {
                    "id": 1,
                    "amount": "100",
                    "currency_symbol": "USD",
                    "exchange_amount": "1",
                    "exchange_currency_symbol": "BTC",
                    "create_timestamp": "2023-01-01",
                },
                {
                    "id": 2,
                    "amount": "200",
                    "currency_symbol": "EUR",
                    "exchange_amount": "2",
                    "exchange_currency_symbol": "BTC",
                    "create_timestamp": "2023-01-02",
                },
            ]
        )
        self.app.orders_walker = urwid.SimpleListWalker([])
        self.app.sort_desc = True
        self.app.currency = None
        await self.app.load_orders()
        texts = [w.original_widget.text for w in self.app.orders_walker]
        self.assertEqual(texts, ["2 200 EUR for 2 BTC", "1 100 USD for 1 BTC"])

    async def test_perform_cancel_order_success(self):
        self.app.client.market.cancel_limit_order = AsyncMock(return_value={})
        self.app.load_orders = AsyncMock(return_value=None)
        await self.app.perform_cancel_order(1)
        self.app.client.market.cancel_limit_order.assert_called_with(1)
        self.app.load_orders.assert_called_once()
        self.app.show_error.assert_called_with("Order cancelled")

    async def test_load_groups_success(self):
        self.app.client.group.all = AsyncMock(
            return_value=[
                {"id": 1, "name": "group1", "desc": "desc1"},
                {"id": 2, "name": "group2", "desc": "desc2"},
            ]
        )
        self.app.groups_walker = urwid.SimpleListWalker([])
        await self.app.load_groups()
        self.assertEqual(len(self.app.groups_walker), 2)
        self.assertEqual(
            self.app.groups_walker[0].original_widget.label, "group1: desc1"
        )
        self.assertEqual(
            self.app.groups_walker[1].original_widget.label, "group2: desc2"
        )

    async def test_load_group_users_success(self):
        self.app.current_group = {"id": 1}
        self.app.client.group.get_users = AsyncMock(
            return_value=[
                {"id": 1, "username": "user1"},
                {"id": 2, "username": "user2"},
            ]
        )
        self.app.group_users_walker = urwid.SimpleListWalker([])
        await self.app.load_group_users()
        texts = [w.original_widget.text for w in self.app.group_users_walker]
        self.assertEqual(texts, ["1: user1", "2: user2"])

    async def test_perform_add_user_to_group(self):
        self.app.current_group = {"id": 1}
        self.app.add_user_edit = MagicMock(edit_text="3")
        self.app.client.group.add_user = AsyncMock(return_value={})
        self.app.load_group_users = AsyncMock()
        await self.app.perform_add_user_to_group(3)
        self.app.client.group.add_user.assert_called_with(1, 3)
        self.app.load_group_users.assert_called_once()
        self.app.show_error.assert_called_with("User added")

    async def test_perform_remove_user_from_group(self):
        self.app.current_group = {"id": 1}
        self.app.client.group.remove_user = AsyncMock(return_value={})
        self.app.load_group_users = AsyncMock()
        await self.app.perform_remove_user_from_group(3)
        self.app.client.group.remove_user.assert_called_with(1, 3)
        self.app.load_group_users.assert_called_once()
        self.app.show_error.assert_called_with("User removed")

    async def test_load_permissions_success(self):
        self.app.current_group = {"id": 1}
        self.app.client.group.get_permissions = AsyncMock(
            return_value=[{"code": 1, "desc": "perm1"}, {"code": 2, "desc": "perm2"}]
        )
        self.app.perms_walker = urwid.SimpleListWalker([])
        await self.app.load_permissions()
        texts = [w.original_widget.text for w in self.app.perms_walker]
        self.assertEqual(texts, ["1: perm1", "2: perm2"])

    async def test_perform_add_permission(self):
        self.app.current_group = {"id": 1}
        self.app.add_perm_edit = MagicMock(edit_text="3")
        self.app.client.group.add_permission = AsyncMock(return_value={})
        self.app.load_permissions = AsyncMock()
        await self.app.perform_add_permission(3)
        self.app.client.group.add_permission.assert_called_with(1, [3])
        self.app.load_permissions.assert_called_once()
        self.app.show_error.assert_called_with("Permission added")

    async def test_perform_remove_permission(self):
        self.app.current_group = {"id": 1}
        self.app.client.group.remove_permission = AsyncMock(return_value={})
        self.app.load_permissions = AsyncMock()
        await self.app.perform_remove_permission(3)
        self.app.client.group.remove_permission.assert_called_with(1, [3])
        self.app.load_permissions.assert_called_once()
        self.app.show_error.assert_called_with("Permission removed")

    async def test_load_auth_sessions_success(self):
        self.app.client.auth.sessions = AsyncMock(
            return_value=[
                {
                    "uuid": "uuid1",
                    "remote_addr": "ip1",
                    "user_agent": "agent1",
                    "created_time": "time1",
                    "expires_time": "exp1",
                    "active": True,
                },
                {
                    "uuid": "uuid2",
                    "remote_addr": "ip2",
                    "user_agent": "agent2",
                    "created_time": "time2",
                    "expires_time": "exp2",
                    "active": False,
                },
            ]
        )
        self.app.auth_walker = urwid.SimpleListWalker([])
        await self.app.load_auth_sessions()
        # Widget structure is AttrMap(Button(...))
        labels = [w.original_widget.label for w in self.app.auth_walker]
        self.assertEqual(
            labels,
            ["uuid1 ip1 agent1 time1 exp1 True", "uuid2 ip2 agent2 time2 exp2 False"],
        )

    async def test_perform_deactivate_session(self):
        self.app.client.auth.deactivate = AsyncMock(return_value={})
        self.app.load_auth_sessions = AsyncMock()
        await self.app.perform_deactivate_session("uuid1")
        self.app.client.auth.deactivate.assert_called_with("uuid1")
        self.app.load_auth_sessions.assert_called_once()
        self.app.show_error.assert_called_with("Session deactivated")


if __name__ == "__main__":
    unittest.main()
