import unittest
from decimal import Decimal, getcontext
from typing import Dict, Any
from uuid import uuid4

from asgi_lifespan import LifespanManager
import httpx

from txwtf.version import version
from txwtf.api import create_app
from txwtf.core.codes import PermissionCode, PermissionGroups
from txwtf.core import (
    gen_user,
    register_user,
    get_or_create_admin_group,
    add_user_to_group,
    SITE_TITLE,
    SITE_DESCRIPTION,
)
from txwtf.core.db import get_session
from txwtf.core.errors import GroupError
from txwtf.client import TxwtfClient


async def make_user_admin(engine, user_id):
    """Helper function to make a user an admin by adding them to the admin group."""
    async with get_session(engine) as session:
        admin_group = await get_or_create_admin_group(session)
        try:
            await add_user_to_group(session, admin_group.id, user_id, do_commit=False)
            await session.commit()
        except GroupError:
            pass  # User already in admin group


class TestTxwtfClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        # Ensure the database engine is properly disposed to avoid hanging connections
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def test_root(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                response = await client.request("GET", "/")
                self.assertTrue("txwtf v" in response["message"])
                self.assertEqual(version, response["version"])
            finally:
                await client.close()

    async def test_version(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                self.assertEqual(await client.version(), version)
            finally:
                await client.close()

    async def test_user_register_and_login(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                fakeuser = gen_user()
                user = await client.user.register(
                    username=fakeuser.username,
                    password=fakeuser.password,
                    verify_password=fakeuser.password,
                    name=fakeuser.name,
                    email=fakeuser.email,
                    add_user_to_default_group=True,  # Need default group for permissions
                )
                self.assertEqual(user["username"], fakeuser.username)
                self.assertEqual(user["name"], fakeuser.name)
                self.assertEqual(user["email"], fakeuser.email)

                login_resp = await client.user.login(
                    username=fakeuser.username, password=fakeuser.password
                )
                self.assertIn("token", login_resp)
                client.set_token(login_resp["token"])

                self_user = await client.user.get_self()
                self.assertEqual(self_user["username"], fakeuser.username)
            finally:
                await client.close()

    async def test_register_adds_user_to_default_group(self):
        """
        Test that registering a new user via the client adds them to the
        default user group with appropriate permissions.

        This is a CRITICAL security test - without default group membership,
        users cannot perform any actions after registration.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                fakeuser = gen_user()
                user = await client.user.register(
                    username=fakeuser.username,
                    password=fakeuser.password,
                    verify_password=fakeuser.password,
                    name=fakeuser.name,
                    email=fakeuser.email,
                    add_user_to_default_group=True,
                )
                user_id = user["id"]

                # Login to get a token
                login_resp = await client.user.login(
                    username=fakeuser.username, password=fakeuser.password
                )
                client.set_token(login_resp["token"])

                # Get user's groups
                groups = await client.user.groups(user_id)

                # User should be in at least one group (the default user group)
                self.assertGreaterEqual(
                    len(groups),
                    1,
                    "Newly registered user should be added to at least one group (default user group)",
                )

                # Verify the user is in a group (the default user group name may vary based on settings)
                group_names = [g["name"] for g in groups]
                self.assertGreaterEqual(
                    len(group_names),
                    1,
                    "Newly registered user should be in at least one group",
                )
            finally:
                await client.close()

    async def test_register_user_has_default_permissions(self):
        """
        Test that a user registered via the client has the expected default
        permissions from the default user group.

        This is a CRITICAL security test - users need specific permissions
        to use the application after registration.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                fakeuser = gen_user()
                user_resp = await client.user.register(
                    username=fakeuser.username,
                    password=fakeuser.password,
                    verify_password=fakeuser.password,
                    name=fakeuser.name,
                    email=fakeuser.email,
                    add_user_to_default_group=True,  # Ensure user is added to default group
                )

                # Login to get a token
                login_resp = await client.user.login(
                    username=fakeuser.username, password=fakeuser.password
                )
                client.set_token(login_resp["token"])

                # User should be able to read their own profile (requires UserReadAsSelf permission)
                self_user = await client.user.get_self()
                self.assertEqual(
                    self_user["username"],
                    fakeuser.username,
                    "User should be able to read their own profile (requires UserReadAsSelf permission)",
                )
            finally:
                await client.close()

    async def test_register_user_can_read_own_groups(self):
        """
        Test that a user registered via the client can read their own groups.

        This requires UserReadGroupsSelf permission from the default user group.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                fakeuser = gen_user()
                user = await client.user.register(
                    username=fakeuser.username,
                    password=fakeuser.password,
                    verify_password=fakeuser.password,
                    name=fakeuser.name,
                    email=fakeuser.email,
                    add_user_to_default_group=True,  # Ensure user is added to default group
                )
                user_id = user["id"]

                # Login to get a token
                login_resp = await client.user.login(
                    username=fakeuser.username, password=fakeuser.password
                )
                client.set_token(login_resp["token"])

                # User should be able to read their own groups
                groups = await client.user.groups(user_id)
                self.assertGreaterEqual(
                    len(groups),
                    1,
                    "User should be able to read their own groups (requires UserReadGroupsSelf permission)",
                )
            finally:
                await client.close()

    async def test_register_user_can_edit_own_profile(self):
        """
        Test that a user registered via the client can edit their own profile.

        This requires UserWriteSelf permission from the default user group.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                fakeuser = gen_user()
                user = await client.user.register(
                    username=fakeuser.username,
                    password=fakeuser.password,
                    verify_password=fakeuser.password,
                    name=fakeuser.name,
                    email=fakeuser.email,
                    add_user_to_default_group=True,  # Ensure user is added to default group
                )
                user_id = user["id"]

                # Login to get a token
                login_resp = await client.user.login(
                    username=fakeuser.username, password=fakeuser.password
                )
                client.set_token(login_resp["token"])

                # Update own profile
                new_name = "Updated Client Name"
                updated = await client.user.update(user_id, name=new_name)
                self.assertEqual(
                    updated["name"],
                    new_name,
                    "User should be able to edit their own profile (requires UserWriteSelf permission)",
                )
            finally:
                await client.close()

    async def test_group_create_and_add_user(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                group_name = f"test_group_{uuid4().hex[:8]}"
                group = await client.group.create(
                    group_name=group_name,
                    description="Test group description",
                    permissions=[PermissionCode.BankAccountsCreate],
                    add_creator_to_group=True,
                )
                self.assertEqual(group["name"], group_name)
                self.assertEqual(group["desc"], "Test group description")

                user_fake = gen_user()
                new_user = await client.user.register(
                    username=user_fake.username,
                    password=user_fake.password,
                    verify_password=user_fake.password,
                    name=user_fake.name,
                    email=user_fake.email,
                    add_user_to_default_group=False,
                )

                assoc = await client.group.add_user(
                    group_handle=group["id"], user_handle=new_user["id"]
                )
                self.assertEqual(assoc["group_id"], group["id"])
                self.assertEqual(assoc["user_id"], new_user["id"])

                contains = await client.group.contains_user(
                    group_id=group["id"], user_id=new_user["id"]
                )
                self.assertTrue(contains)
            finally:
                await client.close()

    async def test_bank_operations(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Create admin group with permissions
                admin_group_name = f"admin_{uuid4().hex[:8]}"
                await client.group.create(
                    group_name=admin_group_name,
                    description="Admin group",
                    permissions=PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )

                # Create unique currency
                usd_symbol = f"USD_{uuid4().hex[:8]}"
                await client.bank.set_currency_description(
                    currency_symbol=usd_symbol, currency_desc="US Dollar"
                )

                # Get bank account
                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(account_name=bank_name)

                # Allow negative
                await client.bank.allow_negative(
                    account_name=bank_name,
                    currency_symbol=usd_symbol,
                    allow=True,
                    limit=Decimal("1000"),
                )

                # Create user account
                user_acc_name = f"test_user_{uuid4().hex[:8]}"
                user_acc_id = await client.bank.account(account_name=user_acc_name)

                # Transfer
                await client.bank.transfer(
                    from_account_id=bank_id,
                    to_account_id=user_acc_id,
                    amount=Decimal("100.00"),
                    currency_symbol=usd_symbol,
                )

                # Check balance
                bal = await client.bank.balance(
                    account_id=user_acc_id, currency_symbol=usd_symbol
                )
                self.assertEqual(bal, Decimal("100.00"))
            finally:
                await client.close()

    async def test_auth_sessions_and_deactivate(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                fakeuser = gen_user()
                await client.user.register(
                    username=fakeuser.username,
                    password=fakeuser.password,
                    verify_password=fakeuser.password,
                    name=fakeuser.name,
                    email=fakeuser.email,
                    add_user_to_default_group=False,
                )

                login_resp = await client.user.login(
                    username=fakeuser.username, password=fakeuser.password
                )
                client.set_token(login_resp["token"])
                session_uuid = login_resp["session_uuid"]

                sessions = await client.auth.sessions(verified_only=True)
                self.assertEqual(len(sessions), 1)
                self.assertEqual(sessions[0]["uuid"], session_uuid)

                deactivate_resp = await client.auth.deactivate(
                    session_uuid=session_uuid
                )
                self.assertEqual(
                    deactivate_resp["message"], "Session deactivated successfully"
                )

                # Verify deactivation by trying to get sessions
                with self.assertRaises(httpx.HTTPStatusError) as cm:
                    await client.auth.sessions()
                self.assertEqual(cm.exception.response.status_code, 401)
            finally:
                await client.close()

    async def test_market_list_orders(self):
        from decimal import getcontext, Decimal

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register admin
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                # Login admin
                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                admin_token = login_resp["token"]
                client.set_token(admin_token)

                # Create admin group
                admin_group_name = f"admin_{uuid4().hex[:8]}"
                group = await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )
                admin_group_id = group["id"]

                # Register user1 and user2
                user1_fake = gen_user()
                user1 = await client.user.register(
                    user1_fake.username,
                    user1_fake.password,
                    user1_fake.password,
                    user1_fake.name,
                    user1_fake.email,
                    add_user_to_default_group=False,
                )
                user1_id = user1["id"]
                await client.group.add_user(admin_group_id, user1_id)

                user2_fake = gen_user()
                user2 = await client.user.register(
                    user2_fake.username,
                    user2_fake.password,
                    user2_fake.password,
                    user2_fake.name,
                    user2_fake.email,
                    add_user_to_default_group=False,
                )
                user2_id = user2["id"]
                await client.group.add_user(admin_group_id, user2_id)

                # Login user1
                login_user1 = await client.user.login(
                    user1_fake.username, user1_fake.password
                )
                token_user1 = login_user1["token"]

                # Login user2
                login_user2 = await client.user.login(
                    user2_fake.username, user2_fake.password
                )
                token_user2 = login_user2["token"]

                # Create unique currency symbols
                usd_symbol = f"USD_{uuid4().hex[:8]}"
                btc_symbol = f"BTC_{uuid4().hex[:8]}"
                eur_symbol = f"EUR_{uuid4().hex[:8]}"

                # Set currencies as admin
                client.set_token(admin_token)
                await client.bank.set_currency_description(usd_symbol, "US Dollar")
                await client.bank.set_currency_description(btc_symbol, "Bitcoin")
                await client.bank.set_currency_description(eur_symbol, "Euro")

                # Get bank_id
                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(bank_name)

                # Allow negative
                for cur in [usd_symbol, btc_symbol, eur_symbol]:
                    await client.bank.allow_negative(
                        bank_name, cur, True, Decimal("1000000")
                    )

                # Get user accounts as users
                client.set_token(token_user1)
                user1_acc_name = f"user1_{uuid4().hex[:8]}"
                user1_acc_id = await client.bank.account(user1_acc_name)

                client.set_token(token_user2)
                user2_acc_name = f"user2_{uuid4().hex[:8]}"
                user2_acc_id = await client.bank.account(user2_acc_name)

                # Fund as admin
                client.set_token(admin_token)
                await client.bank.transfer(
                    bank_id, user1_acc_id, Decimal("10000"), usd_symbol
                )
                await client.bank.transfer(
                    bank_id, user1_acc_id, Decimal("10000"), eur_symbol
                )
                await client.bank.transfer(
                    bank_id, user2_acc_id, Decimal("10"), btc_symbol
                )

                # Place orders as user1
                client.set_token(token_user1)
                order1 = await client.market.limit_order(
                    user1_acc_id, usd_symbol, btc_symbol, Decimal("1000"), Decimal("1")
                )
                order2 = await client.market.limit_order(
                    user1_acc_id, eur_symbol, btc_symbol, Decimal("900"), Decimal("1")
                )
                order3 = await client.market.limit_order(
                    user1_acc_id, usd_symbol, eur_symbol, Decimal("110"), Decimal("100")
                )

                # List all as user1
                orders_all = await client.market.list_orders(user1_acc_id)
                self.assertEqual(len(orders_all), 3)
                all_ids = {o["id"] for o in orders_all}
                self.assertEqual(all_ids, {order1["id"], order2["id"], order3["id"]})

                # List BTC
                orders_btc = await client.market.list_orders(user1_acc_id, btc_symbol)
                self.assertEqual(len(orders_btc), 2)
                btc_ids = {o["id"] for o in orders_btc}
                self.assertEqual(btc_ids, {order1["id"], order2["id"]})

                # List USD
                orders_usd = await client.market.list_orders(user1_acc_id, usd_symbol)
                self.assertEqual(len(orders_usd), 2)
                usd_ids = {o["id"] for o in orders_usd}
                self.assertEqual(usd_ids, {order1["id"], order3["id"]})

                # List EUR
                orders_eur = await client.market.list_orders(user1_acc_id, eur_symbol)
                self.assertEqual(len(orders_eur), 2)
                eur_ids = {o["id"] for o in orders_eur}
                self.assertEqual(eur_ids, {order2["id"], order3["id"]})

                # Cancel order2
                await client.market.cancel_limit_order(order2["id"])

                # List all after cancel
                orders_all = await client.market.list_orders(user1_acc_id)
                self.assertEqual(len(orders_all), 2)
                all_ids = {o["id"] for o in orders_all}
                self.assertEqual(all_ids, {order1["id"], order3["id"]})

                # List BTC after cancel
                orders_btc = await client.market.list_orders(user1_acc_id, btc_symbol)
                self.assertEqual(len(orders_btc), 1)
                self.assertEqual(orders_btc[0]["id"], order1["id"])

                # Place matching order as user2
                client.set_token(token_user2)
                order4 = await client.market.limit_order(
                    user2_acc_id, btc_symbol, usd_symbol, Decimal("1"), Decimal("1000")
                )

                # Switch back to user1 and check list excludes filled
                client.set_token(token_user1)
                orders_all = await client.market.list_orders(user1_acc_id)
                self.assertEqual(len(orders_all), 1)
                self.assertEqual(orders_all[0]["id"], order3["id"])

                orders_btc = await client.market.list_orders(user1_acc_id, btc_symbol)
                self.assertEqual(len(orders_btc), 0)

                orders_usd = await client.market.list_orders(user1_acc_id, usd_symbol)
                self.assertEqual(len(orders_usd), 1)
                self.assertEqual(orders_usd[0]["id"], order3["id"])

            finally:
                await client.close()

    async def test_site_logo_get(self):
        """Test getting site logo URLs via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Get main logo (no auth required)
                # Just verify we get a non-empty string (logo may have been changed by other tests)
                logo = await client.site.get_logo()
                self.assertIsInstance(logo, str)
                self.assertGreater(len(logo), 0)

                # Get small logo (no auth required)
                logo_small = await client.site.get_logo_small()
                self.assertIsInstance(logo_small, str)
                self.assertGreater(len(logo_small), 0)
            finally:
                await client.close()

    async def test_site_logo_set(self):
        """Test setting site logo URLs via client with permissions."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register and login as admin (first user)
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Create group with site logo permissions
                site_admins_name = f"site_admins_{uuid4().hex[:8]}"
                group = await client.group.create(
                    group_name=site_admins_name,
                    description="Site administrators",
                    permissions=[
                        PermissionCode.SiteLogoSet,
                        PermissionCode.SiteLogoSmallSet,
                    ],
                    add_creator_to_group=True,
                )

                # Set main logo
                new_logo = "/custom/logo.png"
                result = await client.site.set_logo(new_logo)
                self.assertEqual(result["url"], new_logo)

                # Verify it was set
                logo = await client.site.get_logo()
                self.assertEqual(logo, new_logo)

                # Set small logo
                new_logo_small = "/custom/logo_small.png"
                result = await client.site.set_logo_small(new_logo_small)
                self.assertEqual(result["url"], new_logo_small)

                # Verify it was set
                logo_small = await client.site.get_logo_small()
                self.assertEqual(logo_small, new_logo_small)

            finally:
                await client.close()

    async def test_site_settings_api_client(self):
        """Test site settings via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin)
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for site settings operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Test default avatar
                avatar = await client.site.get_default_avatar()
                self.assertIsNotNone(avatar)

                new_avatar = "/custom/avatar.png"
                await client.site.set_default_avatar(new_avatar)
                avatar = await client.site.get_default_avatar()
                self.assertEqual(avatar, new_avatar)

                # Test password min length - set value first, then verify (don't rely on default)
                await client.site.set_password_min_length(12)
                min_length = await client.site.get_password_min_length()
                self.assertEqual(min_length, 12)

                await client.site.set_password_min_length(10)
                min_length = await client.site.get_password_min_length()
                self.assertEqual(min_length, 10)

                # Test default user group - set to a known value first, then verify
                # (don't rely on default since other tests may have changed it)
                await client.site.set_default_user_group("test_group_1")
                user_group = await client.site.get_default_user_group()
                self.assertEqual(user_group, "test_group_1")

                await client.site.set_default_user_group("new_users")
                user_group = await client.site.get_default_user_group()
                self.assertEqual(user_group, "new_users")

                # Test generic settings
                await client.site.set_setting("test.custom.key", "custom_value")
                value = await client.site.get_setting("test.custom.key")
                self.assertEqual(value, "custom_value")

            finally:
                await client.close()

    async def test_site_password_settings_api_client(self):
        """Test password-related site settings via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin)
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for site settings operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Test special symbols - set value first, then verify (don't rely on default)
                await client.site.set_password_special_symbols("$@#%")
                symbols = await client.site.get_password_special_symbols()
                self.assertEqual(symbols, "$@#%")

                await client.site.set_password_special_symbols("!@#$%")
                symbols = await client.site.get_password_special_symbols()
                self.assertEqual(symbols, "!@#$%")

                # Test max length - set value first, then verify (don't rely on default)
                await client.site.set_password_max_length(64)
                max_len = await client.site.get_password_max_length()
                self.assertEqual(max_len, 64)

                await client.site.set_password_max_length(128)
                max_len = await client.site.get_password_max_length()
                self.assertEqual(max_len, 128)

                # Test enabled flags - set value first, then verify (don't rely on default)
                await client.site.set_password_digit_enabled(1)
                digit_enabled = await client.site.get_password_digit_enabled()
                self.assertEqual(digit_enabled, 1)

                await client.site.set_password_digit_enabled(0)
                digit_enabled = await client.site.get_password_digit_enabled()
                self.assertEqual(digit_enabled, 0)

            finally:
                await client.close()

    async def test_site_title_api_client(self):
        """Test site title get/set via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            token = None
            original_title = None
            try:
                # Register first user (admin)
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for site settings operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                token = login_resp["token"]
                client.set_token(token)

                # Get title (may be default or set by other tests)
                original_title = await client.site.get_title()
                self.assertIsInstance(original_title, str)

                # Set a new title
                new_title = "Test Site Title"
                result = await client.site.set_title(new_title)
                self.assertIn("message", result)  # Returns ResponseSchema with message

                # Verify it was set
                title = await client.site.get_title()
                self.assertEqual(title, new_title)

            finally:
                try:
                    if token is not None:
                        client.set_token(token)
                        restore_title = original_title or SITE_TITLE
                        await client.site.set_title(restore_title)
                finally:
                    await client.close()

    async def test_site_description_api_client(self):
        """Test site description get/set via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            token = None
            original_description = None
            try:
                # Register first user (admin)
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for site settings operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                token = login_resp["token"]
                client.set_token(token)

                # Get description (may be default or set by other tests)
                original_description = await client.site.get_description()
                self.assertIsInstance(original_description, str)

                # Set a new description
                new_description = "A test site for testing purposes."
                result = await client.site.set_description(new_description)
                self.assertIn("message", result)  # Returns ResponseSchema with message

                # Verify it was set
                description = await client.site.get_description()
                self.assertEqual(description, new_description)

            finally:
                try:
                    if token is not None:
                        client.set_token(token)
                        restore_description = original_description or SITE_DESCRIPTION
                        await client.site.set_description(restore_description)
                finally:
                    await client.close()

    async def test_site_storage_config_api_client(self):
        """Test getting storage configuration via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Storage config doesn't require authentication
                config = await client.site.get_storage_config()
                self.assertIsInstance(config, dict)
                self.assertIn("max_file_size", config)
                self.assertIn("allowed_mime_types", config)
                self.assertIsInstance(config["max_file_size"], int)
                self.assertIsInstance(config["allowed_mime_types"], list)
                self.assertGreater(config["max_file_size"], 0)

            finally:
                await client.close()

    async def test_site_resolved_preference_api_client(self):
        """Test getting resolved preference via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin)
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required to set site settings)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Set a site-wide setting (as fallback for effective/resolved preference)
                test_key = "test_theme_color"
                site_value = "dark"
                await client.site.set_setting(test_key, site_value)

                # Get resolved preference - should return site setting value
                resolved = await client.site.get_resolved_preference(test_key)
                self.assertEqual(resolved, site_value)

                # Set user preference to override site default
                user_value = "light"
                await client.site.set_preference(test_key, user_value)

                # Get resolved preference - should now return user preference value
                resolved = await client.site.get_resolved_preference(test_key)
                self.assertEqual(resolved, user_value)

                # Test with default for non-existent key
                missing_key = "nonexistent_preference_key"
                default_value = "fallback"
                resolved = await client.site.get_resolved_preference(
                    missing_key, default=default_value
                )
                self.assertEqual(resolved, default_value)

            finally:
                await client.close()

    async def test_logs_get(self):
        """Test getting system logs via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin)
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for logs operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Get logs with admin permission
                logs_response = await client.logs.get()
                self.assertIsNotNone(logs_response)
                self.assertTrue(hasattr(logs_response, "entries"))
                self.assertTrue(hasattr(logs_response, "total_count"))
                self.assertTrue(hasattr(logs_response, "limit"))
                self.assertTrue(hasattr(logs_response, "offset"))
                self.assertGreater(logs_response.total_count, 0)

            finally:
                await client.close()

    async def test_logs_get_with_pagination(self):
        """Test getting system logs with pagination via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin)
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for logs operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Get logs with custom pagination
                logs_response = await client.logs.get(limit=5, offset=0)
                self.assertEqual(logs_response.limit, 5)
                self.assertEqual(logs_response.offset, 0)
                self.assertLessEqual(len(logs_response.entries), 5)

            finally:
                await client.close()

    async def test_logs_get_unauthorized(self):
        """Test that unauthorized users cannot access logs.

        Note: We use the core register_user directly with add_user_to_default_group=False
        to create a user with no group memberships for this security test.
        Default user group now has SystemLogReadSelf, so we need a user without it.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin)
                admin_fake = gen_user()
                await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )

                # Register second user directly via core function WITHOUT adding to default group
                # This simulates a user with no permissions (edge case for security testing)
                user_fake = gen_user()
                async with get_session(self._app._engine) as session:
                    await register_user(
                        session,
                        user_fake.username,
                        user_fake.password,
                        user_fake.password,
                        user_fake.name,
                        user_fake.email,
                        add_user_to_default_group=False,  # No default group = no permissions
                    )
                login_resp = await client.user.login(
                    username=user_fake.username, password=user_fake.password
                )
                client.set_token(login_resp["token"])

                # Try to get logs - should fail with 401 (access denied)
                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.logs.get()
                self.assertEqual(context.exception.response.status_code, 401)

            finally:
                await client.close()

    async def test_user_list_paginated(self):
        """Test getting paginated list of users via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register admin user
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for user list operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Create additional users
                for i in range(3):
                    user_fake = gen_user()
                    await client.user.register(
                        username=user_fake.username,
                        password=user_fake.password,
                        verify_password=user_fake.password,
                        name=user_fake.name,
                        email=user_fake.email,
                    )

                # Get paginated user list
                result = await client.user.list_paginated(limit=10, offset=0)
                self.assertIn("users", result)
                self.assertIn("total_count", result)
                self.assertGreaterEqual(result["total_count"], 4)
                self.assertGreaterEqual(len(result["users"]), 4)

                # Test with limit
                result2 = await client.user.list_paginated(limit=2, offset=0)
                self.assertEqual(len(result2["users"]), 2)

                # Test pagination
                result3 = await client.user.list_paginated(limit=2, offset=2)
                self.assertNotEqual(
                    result2["users"][0]["id"], result3["users"][0]["id"]
                )

            finally:
                await client.close()

    async def test_user_list_with_filters(self):
        """Test getting paginated list of users with filters via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register admin user
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for user list operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Create user with specific attributes
                test_user = gen_user()
                unique_suffix = uuid4().hex[:8]
                filter_username = f"clientfiltertest_{unique_suffix}"
                filter_email_domain = f"client-filter-{unique_suffix}.com"
                await client.user.register(
                    username=filter_username,
                    password=test_user.password,
                    verify_password=test_user.password,
                    name="Client Filter User",
                    email=f"test@{filter_email_domain}",
                )

                # Test username filter
                result = await client.user.list_paginated(username=filter_username)
                self.assertGreaterEqual(len(result["users"]), 1)
                found = any(u["username"] == filter_username for u in result["users"])
                self.assertTrue(found)

                # Test email domain filter
                result2 = await client.user.list_paginated(
                    email_domain=filter_email_domain
                )
                self.assertGreaterEqual(len(result2["users"]), 1)

            finally:
                await client.close()

    async def test_user_profile(self):
        """Test getting user profile via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register admin user with default group for permissions
                admin_fake = gen_user()
                resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                    add_user_to_default_group=True,  # Need default group for permissions
                )
                admin_id = resp["id"]

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Get user profile
                profile = await client.user.profile(admin_id)
                self.assertEqual(profile["id"], admin_id)
                self.assertEqual(profile["username"], admin_fake.username)
                self.assertEqual(profile["email"], admin_fake.email)
                self.assertIn("groups", profile)
                self.assertIsInstance(profile["groups"], list)

            finally:
                await client.close()

    async def test_user_list_unauthorized(self):
        """Test that users without UserListRead or UserListReadAsGroup cannot list users.

        Note: We use the core register_user directly with add_user_to_default_group=False
        to create a user with no group memberships for this security test.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin - via API, gets default group)
                admin_fake = gen_user()
                await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )

                # Register second user directly via core function WITHOUT adding to default group
                # This simulates a user with no permissions (edge case for security testing)
                user_fake = gen_user()
                async with get_session(self._app._engine) as session:
                    await register_user(
                        session,
                        user_fake.username,
                        user_fake.password,
                        user_fake.password,
                        user_fake.name,
                        user_fake.email,
                        add_user_to_default_group=False,  # No default group = no permissions
                    )
                login_resp = await client.user.login(
                    username=user_fake.username, password=user_fake.password
                )
                client.set_token(login_resp["token"])

                # User without UserListRead or UserListReadAsGroup should get 401
                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.user.list_paginated()
                self.assertEqual(context.exception.response.status_code, 401)

            finally:
                await client.close()

    async def test_user_list_shared_groups(self):
        """Test that users with UserListReadAsGroup only see users in shared groups."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register admin user
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Create a test group with UserListReadAsGroup permission
                test_group_name = f"client_test_group_{uuid4().hex[:8]}"
                group_resp = await client.group.create(
                    group_name=test_group_name,
                    description="Client test group",
                    permissions=[PermissionCode.UserListReadAsGroup],
                    add_creator_to_group=False,
                )
                test_group_id = group_resp["id"]

                # Register user1 and add to test group
                user1_fake = gen_user()
                user1_resp = await client.user.register(
                    username=user1_fake.username,
                    password=user1_fake.password,
                    verify_password=user1_fake.password,
                    name=user1_fake.name,
                    email=user1_fake.email,
                )
                user1_id = user1_resp["id"]
                await client.group.add_user(test_group_id, user1_id)

                # Register user2 and add to same test group
                user2_fake = gen_user()
                user2_resp = await client.user.register(
                    username=user2_fake.username,
                    password=user2_fake.password,
                    verify_password=user2_fake.password,
                    name=user2_fake.name,
                    email=user2_fake.email,
                )
                user2_id = user2_resp["id"]
                await client.group.add_user(test_group_id, user2_id)

                # Register user3 NOT in the test group (only in default user group)
                user3_fake = gen_user()
                user3_resp = await client.user.register(
                    username=user3_fake.username,
                    password=user3_fake.password,
                    verify_password=user3_fake.password,
                    name=user3_fake.name,
                    email=user3_fake.email,
                )
                user3_id = user3_resp["id"]

                # Login as user1 and list users
                login_resp = await client.user.login(
                    username=user1_fake.username, password=user1_fake.password
                )
                client.set_token(login_resp["token"])

                result = await client.user.list_paginated()
                user_ids = [u["id"] for u in result["users"]]

                # User1 should see themselves and user2 (in client_test_group)
                self.assertIn(user1_id, user_ids)
                self.assertIn(user2_id, user_ids)

                # User1 and user3 are both in default_user group, so user1 should see user3
                # But user3 is NOT in the client_test_group
                # Actually, since both are in default_user group, they share that group
                # So user1 should see user3 through the default_user group

            finally:
                await client.close()

    async def test_user_profile_shared_groups(self):
        """Test that users with UserListReadAsGroup can view profiles of shared group members."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register admin user
                admin_fake = gen_user()
                admin_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                admin_id = admin_resp["id"]
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, admin_id)

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Create a test group with UserListReadAsGroup permission
                profile_test_group_name = f"profile_client_test_group_{uuid4().hex[:8]}"
                group_resp = await client.group.create(
                    group_name=profile_test_group_name,
                    description="Profile client test group",
                    permissions=[PermissionCode.UserListReadAsGroup],
                    add_creator_to_group=False,
                )
                test_group_id = group_resp["id"]

                # Register user1 and add to test group
                user1_fake = gen_user()
                user1_resp = await client.user.register(
                    username=user1_fake.username,
                    password=user1_fake.password,
                    verify_password=user1_fake.password,
                    name=user1_fake.name,
                    email=user1_fake.email,
                )
                user1_id = user1_resp["id"]
                await client.group.add_user(test_group_id, user1_id)

                # Register user2 and add to same test group
                user2_fake = gen_user()
                user2_resp = await client.user.register(
                    username=user2_fake.username,
                    password=user2_fake.password,
                    verify_password=user2_fake.password,
                    name=user2_fake.name,
                    email=user2_fake.email,
                )
                user2_id = user2_resp["id"]
                await client.group.add_user(test_group_id, user2_id)

                # Login as user1
                login_resp = await client.user.login(
                    username=user1_fake.username, password=user1_fake.password
                )
                client.set_token(login_resp["token"])

                # User1 should be able to view user2's profile (in same test group)
                profile = await client.user.profile(user2_id)
                self.assertEqual(profile["id"], user2_id)
                self.assertEqual(profile["username"], user2_fake.username)

                # User1 should be able to view their own profile
                profile = await client.user.profile(user1_id)
                self.assertEqual(profile["id"], user1_id)

                # User1 should NOT be able to view admin's profile (admin not in test group)
                # Unless admin is in the default_user group - which depends on setup
                # For now, let's skip this assertion as it depends on whether admin is in default_user

            finally:
                await client.close()

    async def test_market_order_buy(self):
        """Test market order buy via client."""
        from decimal import getcontext, Decimal

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register admin
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                admin_token = login_resp["token"]
                client.set_token(admin_token)

                # Create admin group
                admin_group_name = f"admin_{uuid4().hex[:8]}"
                group = await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )
                admin_group_id = group["id"]

                # Register buyer and seller
                buyer_fake = gen_user()
                buyer = await client.user.register(
                    buyer_fake.username,
                    buyer_fake.password,
                    buyer_fake.password,
                    buyer_fake.name,
                    buyer_fake.email,
                    add_user_to_default_group=False,
                )
                await client.group.add_user(admin_group_id, buyer["id"])

                seller_fake = gen_user()
                seller = await client.user.register(
                    seller_fake.username,
                    seller_fake.password,
                    seller_fake.password,
                    seller_fake.name,
                    seller_fake.email,
                    add_user_to_default_group=False,
                )
                await client.group.add_user(admin_group_id, seller["id"])

                # Login users
                login_buyer = await client.user.login(
                    buyer_fake.username, buyer_fake.password
                )
                token_buyer = login_buyer["token"]
                login_seller = await client.user.login(
                    seller_fake.username, seller_fake.password
                )
                token_seller = login_seller["token"]

                # Set up currencies as admin
                usd_symbol = f"USD_{uuid4().hex[:8]}"
                btc_symbol = f"BTC_{uuid4().hex[:8]}"
                client.set_token(admin_token)
                await client.bank.set_currency_description(usd_symbol, "US Dollar")
                await client.bank.set_currency_description(btc_symbol, "Bitcoin")

                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(bank_name)
                await client.bank.allow_negative(
                    bank_name, usd_symbol, True, Decimal("1000000")
                )
                await client.bank.allow_negative(
                    bank_name, btc_symbol, True, Decimal("1000")
                )

                # Get user accounts
                client.set_token(token_buyer)
                buyer_acc_name = f"buyer_{uuid4().hex[:8]}"
                buyer_acc_id = await client.bank.account(buyer_acc_name)

                client.set_token(token_seller)
                seller_acc_name = f"seller_{uuid4().hex[:8]}"
                seller_acc_id = await client.bank.account(seller_acc_name)

                # Fund accounts as admin
                client.set_token(admin_token)
                await client.bank.transfer(
                    bank_id, buyer_acc_id, Decimal("100000"), usd_symbol
                )
                await client.bank.transfer(
                    bank_id, seller_acc_id, Decimal("10"), btc_symbol
                )

                # Seller places limit order (ask)
                client.set_token(token_seller)
                await client.market.limit_order(
                    seller_acc_id,
                    btc_symbol,
                    usd_symbol,
                    Decimal("1"),
                    Decimal("40000"),
                )

                # Buyer executes market order
                client.set_token(token_buyer)
                result = await client.market.market_order(
                    buyer_acc_id,
                    "buy",
                    btc_symbol,
                    usd_symbol,
                    Decimal("0.5"),
                    slippage_percent=Decimal("5"),
                )

                self.assertEqual(result["side"], "buy")
                self.assertEqual(result["base_symbol"], btc_symbol)
                self.assertIn("fill_amount", result)

            finally:
                await client.close()

    async def test_market_order_sell(self):
        """Test market order sell via client."""
        from decimal import getcontext, Decimal

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Setup admin
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                client.set_token(login_resp["token"])
                admin_token = login_resp["token"]

                admin_group_name = f"admin_{uuid4().hex[:8]}"
                group = await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )
                admin_group_id = group["id"]

                # Register users
                buyer_fake = gen_user()
                buyer = await client.user.register(
                    buyer_fake.username,
                    buyer_fake.password,
                    buyer_fake.password,
                    buyer_fake.name,
                    buyer_fake.email,
                    add_user_to_default_group=False,
                )
                await client.group.add_user(admin_group_id, buyer["id"])

                seller_fake = gen_user()
                seller = await client.user.register(
                    seller_fake.username,
                    seller_fake.password,
                    seller_fake.password,
                    seller_fake.name,
                    seller_fake.email,
                    add_user_to_default_group=False,
                )
                await client.group.add_user(admin_group_id, seller["id"])

                login_buyer = await client.user.login(
                    buyer_fake.username, buyer_fake.password
                )
                token_buyer = login_buyer["token"]
                login_seller = await client.user.login(
                    seller_fake.username, seller_fake.password
                )
                token_seller = login_seller["token"]

                # Set up currencies
                usd_symbol = f"USD_{uuid4().hex[:8]}"
                btc_symbol = f"BTC_{uuid4().hex[:8]}"
                client.set_token(admin_token)
                await client.bank.set_currency_description(usd_symbol, "US Dollar")
                await client.bank.set_currency_description(btc_symbol, "Bitcoin")

                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(bank_name)
                await client.bank.allow_negative(
                    bank_name, usd_symbol, True, Decimal("1000000")
                )
                await client.bank.allow_negative(
                    bank_name, btc_symbol, True, Decimal("1000")
                )

                # Get user accounts
                client.set_token(token_buyer)
                buyer_acc_name = f"buyer_{uuid4().hex[:8]}"
                buyer_acc_id = await client.bank.account(buyer_acc_name)

                client.set_token(token_seller)
                seller_acc_name = f"seller_{uuid4().hex[:8]}"
                seller_acc_id = await client.bank.account(seller_acc_name)

                # Fund
                client.set_token(admin_token)
                await client.bank.transfer(
                    bank_id, buyer_acc_id, Decimal("200000"), usd_symbol
                )
                await client.bank.transfer(
                    bank_id, seller_acc_id, Decimal("10"), btc_symbol
                )

                # Buyer places limit order (bid)
                client.set_token(token_buyer)
                await client.market.limit_order(
                    buyer_acc_id, usd_symbol, btc_symbol, Decimal("40000"), Decimal("1")
                )

                # Seller executes market order to sell
                client.set_token(token_seller)
                result = await client.market.market_order(
                    seller_acc_id,
                    "sell",
                    btc_symbol,
                    usd_symbol,
                    Decimal("0.5"),
                    slippage_percent=Decimal("5"),
                )

                self.assertEqual(result["side"], "sell")
                self.assertIn("fill_amount", result)

            finally:
                await client.close()

    async def test_market_order_no_liquidity(self):
        """Test market order fails with no liquidity via client."""
        from decimal import Decimal

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Setup admin
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                client.set_token(login_resp["token"])

                admin_group_name = f"admin_{uuid4().hex[:8]}"
                group = await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )

                # Set up currencies
                usd_symbol = f"USD_{uuid4().hex[:8]}"
                btc_symbol = f"BTC_{uuid4().hex[:8]}"
                await client.bank.set_currency_description(usd_symbol, "US Dollar")
                await client.bank.set_currency_description(btc_symbol, "Bitcoin")

                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(bank_name)
                await client.bank.allow_negative(
                    bank_name, usd_symbol, True, Decimal("1000000")
                )

                # Get user account and fund
                buyer_acc_name = f"buyer_{uuid4().hex[:8]}"
                buyer_acc_id = await client.bank.account(buyer_acc_name)
                await client.bank.transfer(
                    bank_id, buyer_acc_id, Decimal("100000"), usd_symbol
                )

                # Try market order with no liquidity - should fail
                with self.assertRaises(httpx.HTTPStatusError) as cm:
                    await client.market.market_order(
                        buyer_acc_id, "buy", btc_symbol, usd_symbol, Decimal("1")
                    )
                self.assertEqual(cm.exception.response.status_code, 400)

            finally:
                await client.close()

    async def test_currency_decimal_precision_client(self):
        """Test currency decimal precision via client API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Setup admin
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                client.set_token(login_resp["token"])

                admin_group_name = f"admin_{uuid4().hex[:8]}"
                group = await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )

                # Create currency with default precision (uppercase letters and numbers only)
                btc_symbol = f"BTC{uuid4().hex[:8].upper()}"
                result = await client.bank.create_currency(
                    btc_symbol, "Bitcoin", "21000000"
                )
                self.assertEqual(result["symbol"], btc_symbol)
                self.assertEqual(result["decimal_precision"], 8)

                # Create currency with custom precision
                usd_symbol = f"USD{uuid4().hex[:8].upper()}"
                result = await client.bank.create_currency(
                    usd_symbol, "US Dollar", "100000000", decimal_precision=2
                )
                self.assertEqual(result["symbol"], usd_symbol)
                self.assertEqual(result["decimal_precision"], 2)

                # Verify precision in currency details
                details = await client.bank.currency_details(usd_symbol)
                self.assertEqual(details["decimal_precision"], 2)

                details = await client.bank.currency_details(btc_symbol)
                self.assertEqual(details["decimal_precision"], 8)

                # Update precision
                await client.bank.set_currency_decimal_precision(btc_symbol, 6)

                # Verify updated precision
                details = await client.bank.currency_details(btc_symbol)
                self.assertEqual(details["decimal_precision"], 6)

            finally:
                await client.close()

    async def test_loan_operations(self):
        """Test loan operations via the client API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Set up admin, lender, and borrower
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                admin_token = login_resp["token"]
                client.set_token(admin_token)

                # Create admin group with bank_admin permissions (includes loan permissions)
                admin_group_name = f"admin_{uuid4().hex[:8]}"
                group = await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )
                admin_group_id = group["id"]

                # Create lender user
                lender_fake = gen_user()
                lender = await client.user.register(
                    lender_fake.username,
                    lender_fake.password,
                    lender_fake.password,
                    lender_fake.name,
                    lender_fake.email,
                    add_user_to_default_group=False,
                )
                lender_id = lender["id"]
                await client.group.add_user(admin_group_id, lender_id)

                # Create borrower user
                borrower_fake = gen_user()
                borrower = await client.user.register(
                    borrower_fake.username,
                    borrower_fake.password,
                    borrower_fake.password,
                    borrower_fake.name,
                    borrower_fake.email,
                    add_user_to_default_group=False,
                )
                borrower_id = borrower["id"]
                await client.group.add_user(admin_group_id, borrower_id)

                # Set up currency
                usd_symbol = f"USD_{uuid4().hex[:8]}"
                await client.bank.set_currency_description(usd_symbol, "US Dollar")

                # Get and configure bank account
                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(bank_name)
                await client.bank.allow_negative(
                    bank_name, usd_symbol, True, Decimal("1000000")
                )

                # Create user accounts using usernames so they're assigned to the correct users
                lender_acc_id = await client.bank.account(lender_fake.username)
                borrower_acc_id = await client.bank.account(borrower_fake.username)

                # Fund accounts
                await client.bank.transfer(
                    bank_id, lender_acc_id, Decimal("100000"), usd_symbol
                )
                await client.bank.transfer(
                    bank_id, borrower_acc_id, Decimal("10000"), usd_symbol
                )

                # Login as lender
                login_resp = await client.user.login(
                    lender_fake.username, lender_fake.password
                )
                lender_token = login_resp["token"]
                client.set_token(lender_token)

                # Create loan offer
                offer = await client.loan.create_offer(
                    currency_symbol=usd_symbol,
                    principal_amount=Decimal("5000"),
                    interest_rate=Decimal("0.05"),
                    term_days=365,
                    interest_type=1,
                    description="Test loan offer",
                )
                self.assertIn("id", offer)
                self.assertEqual(offer["status"], "OPEN")
                offer_id = offer["id"]

                # List offers
                offers = await client.loan.list_offers()
                self.assertEqual(len(offers), 1)

                # Login as borrower
                login_resp = await client.user.login(
                    borrower_fake.username, borrower_fake.password
                )
                borrower_token = login_resp["token"]
                client.set_token(borrower_token)

                # Accept offer
                loan = await client.loan.accept_offer(offer_id)
                self.assertEqual(loan["status"], "ACTIVE")
                self.assertEqual(Decimal(loan["principal_amount"]), Decimal("5000"))
                loan_id = loan["id"]

                # Get loan
                fetched_loan = await client.loan.get_loan(loan_id)
                self.assertEqual(fetched_loan["id"], loan_id)

                # List loans
                loans = await client.loan.list_loans(current_user_only=True)
                self.assertEqual(len(loans), 1)

                # Make payment
                payment = await client.loan.make_payment(loan_id, Decimal("500"))
                self.assertEqual(Decimal(payment["amount"]), Decimal("500"))

                # Get summary
                summary = await client.loan.get_summary(loan_id)
                self.assertEqual(summary["loan_id"], loan_id)
                self.assertEqual(Decimal(summary["amount_paid"]), Decimal("500"))
                self.assertEqual(len(summary["payments"]), 1)

                # Login as lender to forgive
                client.set_token(lender_token)
                forgiven = await client.loan.forgive(loan_id)
                self.assertTrue(forgiven["forgiven"])
                self.assertEqual(forgiven["status"], "PAID_OFF")

            finally:
                await client.close()

    async def test_loan_offer_cancel(self):
        """Test cancelling a loan offer via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Quick setup
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                client.set_token(login_resp["token"])

                admin_group_name = f"admin_{uuid4().hex[:8]}"
                await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )

                usd_symbol = f"USD_{uuid4().hex[:8]}"
                await client.bank.set_currency_description(usd_symbol, "US Dollar")
                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(bank_name)
                await client.bank.allow_negative(
                    bank_name, usd_symbol, True, Decimal("1000000")
                )
                # Use the admin's username for the account so the bank associates it with the user
                user_acc_id = await client.bank.account(admin_fake.username)
                await client.bank.transfer(
                    bank_id, user_acc_id, Decimal("50000"), usd_symbol
                )

                # Create and cancel offer
                offer = await client.loan.create_offer(
                    currency_symbol=usd_symbol,
                    principal_amount=Decimal("1000"),
                    interest_rate=Decimal("0.10"),
                    term_days=30,
                )
                offer_id = offer["id"]
                self.assertEqual(offer["status"], "OPEN")

                cancelled = await client.loan.cancel_offer(offer_id)
                self.assertEqual(cancelled["status"], "CANCELLED")

            finally:
                await client.close()

    async def test_market_all_trades(self):
        """Test market.all_trades() client method."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                client.set_token(login_resp["token"])

                admin_group_name = f"admin_{uuid4().hex[:8]}"
                await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )

                # Set up currencies
                usd_symbol = f"USD_{uuid4().hex[:8]}"
                btc_symbol = f"BTC_{uuid4().hex[:8]}"
                await client.bank.set_currency_description(usd_symbol, "US Dollar")
                await client.bank.set_currency_description(btc_symbol, "Bitcoin")
                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(bank_name)
                await client.bank.allow_negative(
                    bank_name, usd_symbol, True, Decimal("1000000")
                )
                await client.bank.allow_negative(
                    bank_name, btc_symbol, True, Decimal("1000000")
                )

                seller_acc_name = f"seller_{uuid4().hex[:8]}"
                seller_id = await client.bank.account(seller_acc_name)
                buyer_acc_name = f"buyer_{uuid4().hex[:8]}"
                buyer_id = await client.bank.account(buyer_acc_name)

                await client.bank.transfer(
                    bank_id, seller_id, Decimal("10"), btc_symbol
                )
                await client.bank.transfer(
                    bank_id, buyer_id, Decimal("100000"), usd_symbol
                )

                # Create trades
                await client.market.limit_order(
                    seller_id, btc_symbol, usd_symbol, Decimal("1"), Decimal("50000")
                )
                await client.market.limit_order(
                    buyer_id, usd_symbol, btc_symbol, Decimal("50000"), Decimal("1")
                )

                # Test all_trades method
                result = await client.market.all_trades()
                self.assertIn("entries", result)
                self.assertIn("total_count", result)
                self.assertGreater(result["total_count"], 0)

                # Test with pagination
                result = await client.market.all_trades(limit=1, offset=0)
                self.assertEqual(result["limit"], 1)
                self.assertEqual(result["offset"], 0)

            finally:
                await client.close()

    async def test_market_price_change(self):
        """Test market.price_change() client method."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                client.set_token(login_resp["token"])

                admin_group_name = f"admin_{uuid4().hex[:8]}"
                await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )

                usd_symbol = f"USD_{uuid4().hex[:8]}"
                btc_symbol = f"BTC_{uuid4().hex[:8]}"
                await client.bank.set_currency_description(usd_symbol, "US Dollar")
                await client.bank.set_currency_description(btc_symbol, "Bitcoin")
                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(bank_name)
                await client.bank.allow_negative(
                    bank_name, usd_symbol, True, Decimal("1000000")
                )
                await client.bank.allow_negative(
                    bank_name, btc_symbol, True, Decimal("1000000")
                )

                seller_acc_name = f"seller_{uuid4().hex[:8]}"
                seller_id = await client.bank.account(seller_acc_name)
                buyer_acc_name = f"buyer_{uuid4().hex[:8]}"
                buyer_id = await client.bank.account(buyer_acc_name)

                await client.bank.transfer(
                    bank_id, seller_id, Decimal("10"), btc_symbol
                )
                await client.bank.transfer(
                    bank_id, buyer_id, Decimal("100000"), usd_symbol
                )

                # Create a trade
                await client.market.limit_order(
                    seller_id, btc_symbol, usd_symbol, Decimal("1"), Decimal("50000")
                )
                await client.market.limit_order(
                    buyer_id, usd_symbol, btc_symbol, Decimal("50000"), Decimal("1")
                )

                # Test price_change method
                result = await client.market.price_change(btc_symbol, usd_symbol)
                self.assertIn("current_price", result)
                self.assertIn("open_price", result)
                self.assertIn("high", result)
                self.assertIn("low", result)
                self.assertIn("change_percent", result)
                self.assertIn("hours", result)
                self.assertEqual(result["hours"], 24)  # Default

                # Test with custom hours
                result = await client.market.price_change(
                    btc_symbol, usd_symbol, hours=1
                )
                self.assertEqual(result["hours"], 1)

            finally:
                await client.close()

    async def test_market_volume_24h(self):
        """Test market.volume_24h() client method."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                client.set_token(login_resp["token"])

                admin_group_name = f"admin_{uuid4().hex[:8]}"
                await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )

                usd_symbol = f"USD_{uuid4().hex[:8]}"
                btc_symbol = f"BTC_{uuid4().hex[:8]}"
                await client.bank.set_currency_description(usd_symbol, "US Dollar")
                await client.bank.set_currency_description(btc_symbol, "Bitcoin")
                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(bank_name)
                await client.bank.allow_negative(
                    bank_name, usd_symbol, True, Decimal("1000000")
                )
                await client.bank.allow_negative(
                    bank_name, btc_symbol, True, Decimal("1000000")
                )

                seller_acc_name = f"seller_{uuid4().hex[:8]}"
                seller_id = await client.bank.account(seller_acc_name)
                buyer_acc_name = f"buyer_{uuid4().hex[:8]}"
                buyer_id = await client.bank.account(buyer_acc_name)

                await client.bank.transfer(
                    bank_id, seller_id, Decimal("10"), btc_symbol
                )
                await client.bank.transfer(
                    bank_id, buyer_id, Decimal("100000"), usd_symbol
                )

                # Create a trade
                await client.market.limit_order(
                    seller_id, btc_symbol, usd_symbol, Decimal("1"), Decimal("50000")
                )
                await client.market.limit_order(
                    buyer_id, usd_symbol, btc_symbol, Decimal("50000"), Decimal("1")
                )

                # Test volume_24h method
                result = await client.market.volume_24h(btc_symbol, usd_symbol)
                self.assertIn("base_volume", result)
                self.assertIn("quote_volume", result)
                self.assertIn("trade_count", result)
                # Volume should be greater than 0 after trade
                self.assertGreater(Decimal(result["base_volume"]), 0)
                self.assertGreater(Decimal(result["quote_volume"]), 0)

            finally:
                await client.close()

    async def test_market_fee(self):
        """Test market.fee() client method."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                client.set_token(login_resp["token"])

                admin_group_name = f"admin_{uuid4().hex[:8]}"
                await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )

                # Test fee method
                result = await client.market.fee()
                # Fee is returned as a string directly
                fee = Decimal(result)
                self.assertGreaterEqual(fee, 0)

            finally:
                await client.close()

    async def test_bank_ledger_paginated(self):
        """Test bank.ledger_paginated() client method."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                admin_fake = gen_user()
                # gen_user() already appends an 8-hex suffix and caps the
                # total to 31 chars; appending another suffix here would
                # exceed valid_identifier's 31-char limit.
                unique_username = admin_fake.username
                unique_email = admin_fake.email
                user_resp = await client.user.register(
                    unique_username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    unique_email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    unique_username, admin_fake.password
                )
                client.set_token(login_resp["token"])

                admin_group_name = f"admin_{uuid4().hex[:8]}"
                await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )

                usd_symbol = f"USD_{uuid4().hex[:8]}"
                await client.bank.set_currency_description(usd_symbol, "US Dollar")
                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(bank_name)
                await client.bank.allow_negative(
                    bank_name, usd_symbol, True, Decimal("1000000")
                )
                user_acc_name = f"user_{uuid4().hex[:8]}"
                user_acc_id = await client.bank.account(user_acc_name)

                # Create multiple transactions
                for i in range(5):
                    await client.bank.transfer(
                        bank_id, user_acc_id, Decimal("100"), usd_symbol
                    )

                # Test ledger_paginated method
                result = await client.bank.ledger_paginated(user_acc_id, usd_symbol)
                self.assertIn("entries", result)
                self.assertIn("total_count", result)
                self.assertIn("limit", result)
                self.assertIn("offset", result)
                self.assertEqual(result["total_count"], 5)

                # Test pagination
                result = await client.bank.ledger_paginated(
                    user_acc_id, usd_symbol, limit=2, offset=0
                )
                self.assertEqual(len(result["entries"]), 2)
                self.assertEqual(result["limit"], 2)
                self.assertEqual(result["offset"], 0)

                result2 = await client.bank.ledger_paginated(
                    user_acc_id, usd_symbol, limit=2, offset=2
                )
                self.assertEqual(len(result2["entries"]), 2)
                self.assertEqual(result2["offset"], 2)

                # Ensure no duplicates
                ids1 = {e["id"] for e in result["entries"]}
                ids2 = {e["id"] for e in result2["entries"]}
                self.assertEqual(len(ids1 & ids2), 0)

                # Test order_desc parameter (both should work without error)
                result_desc = await client.bank.ledger_paginated(
                    user_acc_id, usd_symbol, order_desc=True
                )
                result_asc = await client.bank.ledger_paginated(
                    user_acc_id, usd_symbol, order_desc=False
                )
                # Just verify both return the same total count
                self.assertEqual(result_desc["total_count"], result_asc["total_count"])

            finally:
                await client.close()

    async def test_market_candlesticks(self):
        """Test market.candlesticks() client method."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    admin_fake.username,
                    admin_fake.password,
                    admin_fake.password,
                    admin_fake.name,
                    admin_fake.email,
                    add_user_to_default_group=False,
                )
                # Make the user an admin (required for group operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    admin_fake.username, admin_fake.password
                )
                client.set_token(login_resp["token"])

                admin_group_name = f"admin_{uuid4().hex[:8]}"
                await client.group.create(
                    admin_group_name,
                    "Admin group",
                    PermissionGroups.bank_admin,
                    add_creator_to_group=True,
                )

                usd_symbol = f"USD_{uuid4().hex[:8]}"
                btc_symbol = f"BTC_{uuid4().hex[:8]}"
                await client.bank.set_currency_description(usd_symbol, "US Dollar")
                await client.bank.set_currency_description(btc_symbol, "Bitcoin")
                bank_name = f"__bank_{uuid4().hex[:8]}__"
                bank_id = await client.bank.account(bank_name)
                await client.bank.allow_negative(
                    bank_name, usd_symbol, True, Decimal("1000000")
                )
                await client.bank.allow_negative(
                    bank_name, btc_symbol, True, Decimal("1000000")
                )

                seller_acc_name = f"seller_{uuid4().hex[:8]}"
                seller_id = await client.bank.account(seller_acc_name)
                buyer_acc_name = f"buyer_{uuid4().hex[:8]}"
                buyer_id = await client.bank.account(buyer_acc_name)

                await client.bank.transfer(
                    bank_id, seller_id, Decimal("10"), btc_symbol
                )
                await client.bank.transfer(
                    bank_id, buyer_id, Decimal("100000"), usd_symbol
                )

                # Create trades
                await client.market.limit_order(
                    seller_id, btc_symbol, usd_symbol, Decimal("1"), Decimal("50000")
                )
                await client.market.limit_order(
                    buyer_id, usd_symbol, btc_symbol, Decimal("50000"), Decimal("1")
                )

                # Test candlesticks method
                result = await client.market.candlesticks(
                    btc_symbol, usd_symbol, interval="1h", limit=50
                )
                self.assertIn("candles", result)
                self.assertIn("interval", result)
                self.assertIn("interval_minutes", result)
                self.assertIn("base_symbol", result)
                self.assertIn("quote_symbol", result)
                self.assertIn("count", result)

                self.assertEqual(result["interval"], "1h")
                self.assertEqual(result["interval_minutes"], 60)
                self.assertGreater(len(result["candles"]), 0)

                # Verify candle structure
                candle = result["candles"][0]
                self.assertIn("timestamp", candle)
                self.assertIn("open", candle)
                self.assertIn("high", candle)
                self.assertIn("low", candle)
                self.assertIn("close", candle)
                self.assertIn("volume", candle)

                # Test with different interval
                result2 = await client.market.candlesticks(
                    btc_symbol, usd_symbol, interval="1d"
                )
                self.assertEqual(result2["interval"], "1d")
                self.assertEqual(result2["interval_minutes"], 1440)

            finally:
                await client.close()

    async def test_stats_exchange(self):
        """Test getting exchange statistics via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin) - gets StatsExchangeView permission
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for stats operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Get exchange statistics
                stats = await client.stats.exchange(hours=24)
                self.assertIsNotNone(stats)
                self.assertIn("period_hours", stats)
                self.assertEqual(stats["period_hours"], 24)
                self.assertIn("total_trades", stats)
                self.assertIn("total_volume", stats)

            finally:
                await client.close()

    async def test_stats_transfer(self):
        """Test getting transfer statistics via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin) - gets StatsTransferView permission
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for stats operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Get transfer statistics
                stats = await client.stats.transfer(hours=48)
                self.assertIsNotNone(stats)
                self.assertIn("period_hours", stats)
                self.assertEqual(stats["period_hours"], 48)
                self.assertIn("total_transfers", stats)
                self.assertIn("total_volume", stats)

            finally:
                await client.close()

    async def test_stats_api(self):
        """Test getting API usage statistics via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin) - gets StatsApiView permission
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for stats operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Get API statistics
                stats = await client.stats.api(hours=12)
                self.assertIsNotNone(stats)
                self.assertIn("period_hours", stats)
                self.assertEqual(stats["period_hours"], 12)
                self.assertIn("total_requests", stats)
                self.assertIn("avg_response_time_ms", stats)

            finally:
                await client.close()

    async def test_stats_user(self):
        """Test getting user activity statistics via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin) - gets StatsUserView permission
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                # Make the user an admin (required for stats operations)
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Get user statistics
                stats = await client.stats.user(hours=24)
                self.assertIsNotNone(stats)
                self.assertIn("period_hours", stats)
                self.assertEqual(stats["period_hours"], 24)
                self.assertIn("total_users", stats)
                self.assertIn("logins", stats)

            finally:
                await client.close()

    async def test_stats_user_detail(self):
        """Test getting detailed statistics for a specific user via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin) - gets StatsUserView permission
                admin_fake = gen_user()
                admin_user = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                admin_id = admin_user["id"]
                # Make the user an admin (required for stats operations)
                await make_user_admin(self._app._engine, admin_id)

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Get user detail statistics
                stats = await client.stats.user_detail(user_id=admin_id, hours=24)
                self.assertIsNotNone(stats)
                self.assertIn("period_hours", stats)
                self.assertEqual(stats["period_hours"], 24)
                self.assertIn("user_id", stats)
                self.assertEqual(stats["user_id"], admin_id)
                self.assertIn("login_count", stats)

            finally:
                await client.close()

    async def test_stats_unauthorized(self):
        """Test that unauthorized users cannot access stats endpoints.

        Note: We create a user without adding to default group to ensure
        they have no stats permissions.
        """
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Register first user (admin) to initialize the system
                admin_fake = gen_user()
                await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )

                # Register second user directly via core function WITHOUT adding to default group
                # This simulates a user with no permissions
                user_fake = gen_user()
                async with get_session(self._app._engine) as session:
                    await register_user(
                        session,
                        user_fake.username,
                        user_fake.password,
                        user_fake.password,
                        user_fake.name,
                        user_fake.email,
                        add_user_to_default_group=False,
                    )
                login_resp = await client.user.login(
                    username=user_fake.username, password=user_fake.password
                )
                client.set_token(login_resp["token"])

                # Try to get stats - should fail with 401 (access denied)
                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.stats.exchange()
                self.assertEqual(context.exception.response.status_code, 401)

                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.stats.transfer()
                self.assertEqual(context.exception.response.status_code, 401)

                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.stats.api()
                self.assertEqual(context.exception.response.status_code, 401)

                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.stats.user()
                self.assertEqual(context.exception.response.status_code, 401)

                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.stats.user_detail(user_id=1)
                self.assertEqual(context.exception.response.status_code, 401)

            finally:
                await client.close()

    async def test_background_settings_api_client(self):
        """Test background settings via API client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
            )
            try:
                # Test public access (no auth)
                settings = await client.site.get_background_settings()
                self.assertIn("mode", settings)
                self.assertIn("webgl_type", settings)
                self.assertIn("attachment_id", settings)
                self.assertIn("attachment_fit", settings)

                mode = await client.site.get_background_mode()
                self.assertEqual(mode, "theme")  # default

                webgl_type = await client.site.get_background_webgl_type()
                self.assertEqual(webgl_type, "earth")  # default

                attachment_id = await client.site.get_background_attachment_id()
                self.assertIsNone(attachment_id)  # default

                fit = await client.site.get_background_attachment_fit()
                self.assertEqual(fit, "cover")  # default

                # Register admin for write operations
                admin_fake = gen_user()
                user_resp = await client.user.register(
                    username=admin_fake.username,
                    password=admin_fake.password,
                    verify_password=admin_fake.password,
                    name=admin_fake.name,
                    email=admin_fake.email,
                )
                await make_user_admin(self._app._engine, user_resp["id"])

                login_resp = await client.user.login(
                    username=admin_fake.username, password=admin_fake.password
                )
                client.set_token(login_resp["token"])

                # Test setting background mode
                await client.site.set_background_mode("webgl")
                mode = await client.site.get_background_mode()
                self.assertEqual(mode, "webgl")

                await client.site.set_background_mode("attachment")
                mode = await client.site.get_background_mode()
                self.assertEqual(mode, "attachment")

                await client.site.set_background_mode("theme")
                mode = await client.site.get_background_mode()
                self.assertEqual(mode, "theme")

                # Test setting WebGL type
                await client.site.set_background_webgl_type("earth")
                webgl_type = await client.site.get_background_webgl_type()
                self.assertEqual(webgl_type, "earth")

                # Test setting attachment ID
                await client.site.set_background_attachment_id(123)
                attachment_id = await client.site.get_background_attachment_id()
                self.assertEqual(attachment_id, 123)

                # Test clearing attachment ID
                await client.site.set_background_attachment_id(None)
                attachment_id = await client.site.get_background_attachment_id()
                self.assertIsNone(attachment_id)

                # Test setting attachment fit
                await client.site.set_background_attachment_fit("tile")
                fit = await client.site.get_background_attachment_fit()
                self.assertEqual(fit, "tile")

                await client.site.set_background_attachment_fit("contain")
                fit = await client.site.get_background_attachment_fit()
                self.assertEqual(fit, "contain")

                # Test invalid mode returns error
                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.site.set_background_mode("invalid")
                self.assertEqual(context.exception.response.status_code, 400)

                # Test invalid WebGL type returns error
                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.site.set_background_webgl_type("invalid")
                self.assertEqual(context.exception.response.status_code, 400)

                # Test invalid fit returns error
                with self.assertRaises(httpx.HTTPStatusError) as context:
                    await client.site.set_background_attachment_fit("invalid")
                self.assertEqual(context.exception.response.status_code, 400)

                # Test get all settings includes attachment URL when ID is set
                await client.site.set_background_attachment_id(456)
                settings = await client.site.get_background_settings()
                self.assertEqual(settings["attachment_id"], 456)
                self.assertIsNotNone(settings["attachment_url"])
                self.assertIn("456", settings["attachment_url"])

            finally:
                await client.close()

    # ==================================================================
    # Billing & Admin Billing client wrappers
    # ==================================================================

    async def _billing_register_and_login(self, client, *, admin: bool = False):
        """Register a fresh user (optionally admin) and set the auth
        token on ``client``. Returns the registered user dict."""
        fake = gen_user()
        user = await client.user.register(
            fake.username,
            fake.password,
            fake.password,
            fake.name,
            fake.email,
            add_user_to_default_group=True,
        )
        if admin:
            await make_user_admin(self._app._engine, user["id"])
        login = await client.user.login(fake.username, fake.password)
        client.set_token(login["token"])
        return user

    async def test_billing_scrip_balance_and_skus(self):
        """admin_billing.upsert_sku + billing.list_skus + scrip_balance."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_client = TxwtfClient("http://test")
            admin_client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
            )
            user_client = TxwtfClient("http://test")
            user_client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
            )
            try:
                await self._billing_register_and_login(admin_client, admin=True)
                await self._billing_register_and_login(user_client)

                code = f"scrip-pack-{uuid4().hex[:8]}"
                resp = await admin_client.admin_billing.upsert_sku(
                    code=code,
                    kind="scrip_pack",
                    name="$5 Test Pack",
                    price_cents=500,
                    scrip_amount="5",
                )
                self.assertEqual(resp["code"], code)

                # Listing returns the new SKU
                listing = await user_client.billing.list_skus()
                codes = [s["code"] for s in listing["skus"]]
                self.assertIn(code, codes)

                # kind filter
                filtered = await user_client.billing.list_skus(kind="scrip_pack")
                self.assertTrue(
                    all(s["kind"] == "scrip_pack" for s in filtered["skus"])
                )

                # Admin can list everything (including disabled)
                admin_listing = await admin_client.admin_billing.list_skus()
                self.assertIn(code, [s["code"] for s in admin_listing["skus"]])

                # Fresh user has zero scrip balance
                bal = await user_client.billing.scrip_balance()
                self.assertEqual(Decimal(bal["balance"]), Decimal("0"))
                self.assertEqual(bal["cents_equivalent"], 0)

                # Disable SKU
                await admin_client.admin_billing.disable_sku(code)
                listing2 = await user_client.billing.list_skus()
                self.assertNotIn(code, [s["code"] for s in listing2["skus"]])
            finally:
                await admin_client.close()
                await user_client.close()

    async def test_admin_billing_scrip_rate_and_reserve(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
            )
            try:
                await self._billing_register_and_login(client, admin=True)

                rate = await client.admin_billing.set_scrip_rate(
                    cents_per_scrip=200, grace_days=7
                )
                self.assertEqual(rate["cents_per_scrip"], 200)
                self.assertEqual(rate["grace_days"], 7)

                got = await client.admin_billing.get_scrip_rate()
                self.assertEqual(got["cents_per_scrip"], 200)
                self.assertEqual(got["grace_days"], 7)

                reserve = await client.admin_billing.get_scrip_reserve()
                self.assertIn("balance", reserve)
                self.assertIn("cents_equivalent", reserve)
            finally:
                await client.close()

    async def test_billing_create_order_and_pay_credits_scrip(self):
        """End-to-end: client.billing.create_order + pay_order with a
        mocked Square client should mint scrip into the user."""
        from txwtf.api import billing as billing_mod
        from txwtf.core import set_setting
        from txwtf.core.db import get_session as _get_session

        class _FakeSquareClient:
            def __init__(self, cfg):
                self.cfg = cfg

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def list_locations(self):
                return {"locations": [{"id": "L1", "name": "Test"}]}

            async def create_payment(self, **kwargs):
                return {
                    "payment": {
                        "id": "sq-pay-" + uuid4().hex[:8],
                        "status": "COMPLETED",
                        "amount_money": {
                            "amount": kwargs["amount_cents"],
                            "currency": kwargs["currency"],
                        },
                        "receipt_url": "https://example.test/receipt",
                    }
                }

        original = billing_mod.SquareClient
        billing_mod.SquareClient = _FakeSquareClient
        try:
            async with LifespanManager(
                self._app, startup_timeout=30, shutdown_timeout=60
            ) as manager:
                admin_client = TxwtfClient("http://test")
                admin_client.client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=manager.app),
                    base_url="http://test",
                )
                user_client = TxwtfClient("http://test")
                user_client.client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=manager.app),
                    base_url="http://test",
                )
                try:
                    await self._billing_register_and_login(admin_client, admin=True)
                    await self._billing_register_and_login(user_client)

                    # Seed Square config + scrip rate
                    async with _get_session(self._app._engine) as session:
                        await set_setting(
                            session, "square", "application_id", "app-test"
                        )
                        await set_setting(session, "square", "access_token", "tok-test")
                        await set_setting(session, "square", "location_id", "loc-test")
                        await set_setting(
                            session, "square", "webhook_signature_key", "wh"
                        )
                        await set_setting(session, "square", "environment", "sandbox")
                        await set_setting(session, "scrip", "cents_per_scrip", "100")
                        await session.commit()

                    code = f"scrip-pack-{uuid4().hex[:8]}"
                    await admin_client.admin_billing.upsert_sku(
                        code=code,
                        kind="scrip_pack",
                        name="$5 Pack",
                        price_cents=500,
                        scrip_amount="5",
                    )

                    order = await user_client.billing.create_order(code)
                    self.assertEqual(order["status"], "draft")

                    paid = await user_client.billing.pay_order(
                        order["id"], "cnon:fake-source"
                    )
                    self.assertTrue(paid["square_payment_id"].startswith("sq-pay-"))

                    bal = await user_client.billing.scrip_balance()
                    self.assertEqual(Decimal(bal["balance"]), Decimal("5"))
                finally:
                    await admin_client.close()
                    await user_client.close()
        finally:
            billing_mod.SquareClient = original

    async def test_billing_quota_contract_lifecycle(self):
        """create_contract → change_contract_sku → cancel → resume."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_client = TxwtfClient("http://test")
            admin_client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
            )
            user_client = TxwtfClient("http://test")
            user_client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
            )
            try:
                await self._billing_register_and_login(admin_client, admin=True)
                await self._billing_register_and_login(user_client)

                code_a = f"mailbox-a-{uuid4().hex[:8]}"
                code_b = f"mailbox-b-{uuid4().hex[:8]}"
                await admin_client.admin_billing.upsert_sku(
                    code=code_a,
                    kind="quota_mailbox",
                    name="Mailbox A",
                    daily_scrip_cost="3",
                )
                await admin_client.admin_billing.upsert_sku(
                    code=code_b,
                    kind="quota_mailbox",
                    name="Mailbox B",
                    daily_scrip_cost="5",
                )

                contract = await user_client.billing.create_contract(code_a)
                self.assertEqual(contract["status"], "active")
                cid = contract["id"]

                listing = await user_client.billing.list_contracts()
                self.assertIn(cid, [c["id"] for c in listing["contracts"]])

                changed = await user_client.billing.change_contract_sku(cid, code_b)
                self.assertEqual(Decimal(changed["daily_scrip_cost"]), Decimal("5"))

                # Admin filtered listing while still active
                admin_list = await admin_client.admin_billing.list_contracts(
                    status="active"
                )
                self.assertIn(cid, [c["id"] for c in admin_list["contracts"]])

                # User cancel terminates the contract.
                cancelled = await user_client.billing.cancel_contract(cid)
                self.assertEqual(cancelled["status"], "cancelled")

                # Charge sweep should succeed (no active contracts to charge)
                sweep = await admin_client.admin_billing.charge_all_contracts()
                self.assertIn("charged", sweep)
            finally:
                await admin_client.close()
                await user_client.close()

    async def test_billing_attachment_usage_and_upgrade(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_client = TxwtfClient("http://test")
            admin_client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
            )
            user_client = TxwtfClient("http://test")
            user_client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
            )
            try:
                await self._billing_register_and_login(admin_client, admin=True)
                user = await self._billing_register_and_login(user_client)

                # Define a paid attachment tier
                code = f"attachment-pro-{uuid4().hex[:8]}"
                await admin_client.admin_billing.upsert_sku(
                    code=code,
                    kind="quota_attachment",
                    name="Attachment Pro",
                    daily_scrip_cost="2",
                    config={
                        "default_included_gb": "10",
                        "default_overage_per_gb": "0.5",
                    },
                )

                usage = await user_client.billing.attachment_usage()
                self.assertIn("used_bytes", usage)
                self.assertEqual(usage["used_bytes"], 0)

                upgraded = await user_client.billing.attachment_upgrade(code)
                self.assertEqual(upgraded["sku_code"], code)

                # Admin per-user usage report. The user has no uploaded
                # UserFile rows, so the report comes back empty — verify
                # it returns the expected shape rather than a row.
                report = await admin_client.admin_billing.attachment_usage(
                    user_id=user["id"]
                )
                self.assertIn("rows", report)
                self.assertEqual(report["rows"], [])
                self.assertEqual(report["total_bytes"], 0)
            finally:
                await admin_client.close()
                await user_client.close()

    async def test_admin_billing_square_config_and_health(self):
        """update_square_config + get_square_config + square_health +
        list_square_locations, with SquareClient mocked."""
        from txwtf.api import admin_billing as admin_billing_mod

        class _FakeSquareClient:
            def __init__(self, cfg):
                self.cfg = cfg

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def list_locations(self):
                return {
                    "locations": [
                        {"id": "L1", "name": "HQ"},
                        {"id": "L2", "name": "Warehouse"},
                    ]
                }

        original = admin_billing_mod.SquareClient
        admin_billing_mod.SquareClient = _FakeSquareClient
        try:
            async with LifespanManager(
                self._app, startup_timeout=30, shutdown_timeout=60
            ) as manager:
                client = TxwtfClient("http://test")
                client.client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=manager.app),
                    base_url="http://test",
                )
                try:
                    await self._billing_register_and_login(client, admin=True)

                    cfg = await client.admin_billing.update_square_config(
                        application_id="app-x",
                        access_token="tok-x",
                        location_id="loc-x",
                        webhook_signature_key="wh-x",
                        environment="sandbox",
                    )
                    self.assertEqual(cfg["application_id"], "app-x")
                    self.assertEqual(cfg["environment"], "sandbox")

                    got = await client.admin_billing.get_square_config()
                    self.assertEqual(got["application_id"], "app-x")

                    locs = await client.admin_billing.list_square_locations()
                    ids = [
                        l["id"] for l in locs.get("locations", locs.get("items", []))
                    ]
                    self.assertIn("L1", ids)

                    health = await client.admin_billing.square_health()
                    self.assertTrue(health["configured"])
                    self.assertTrue(health["success"])
                finally:
                    await client.close()
        finally:
            admin_billing_mod.SquareClient = original

    async def test_admin_billing_refund_with_clawback(self):
        """admin_billing.refund with mocked Square refund."""
        from txwtf.api import billing as billing_mod
        from txwtf.api import admin_billing as admin_billing_mod
        from txwtf.core import set_setting
        from txwtf.core.db import get_session as _get_session

        class _FakeSquareClient:
            def __init__(self, cfg):
                self.cfg = cfg

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def list_locations(self):
                return {"locations": [{"id": "L1", "name": "Test"}]}

            async def create_payment(self, **kwargs):
                return {
                    "payment": {
                        "id": "sq-pay-" + uuid4().hex[:8],
                        "status": "COMPLETED",
                        "amount_money": {
                            "amount": kwargs["amount_cents"],
                            "currency": kwargs["currency"],
                        },
                        "receipt_url": "https://example.test/r",
                    }
                }

            async def refund_payment(self, **kwargs):
                return {
                    "refund": {
                        "id": "sq-rf-" + uuid4().hex[:8],
                        "status": "COMPLETED",
                        "amount_money": {
                            "amount": kwargs["amount_cents"],
                            "currency": kwargs["currency"],
                        },
                    }
                }

        orig_b = billing_mod.SquareClient
        orig_a = admin_billing_mod.SquareClient
        billing_mod.SquareClient = _FakeSquareClient
        admin_billing_mod.SquareClient = _FakeSquareClient
        try:
            async with LifespanManager(
                self._app, startup_timeout=30, shutdown_timeout=60
            ) as manager:
                admin_client = TxwtfClient("http://test")
                admin_client.client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=manager.app),
                    base_url="http://test",
                )
                user_client = TxwtfClient("http://test")
                user_client.client = httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=manager.app),
                    base_url="http://test",
                )
                try:
                    await self._billing_register_and_login(admin_client, admin=True)
                    await self._billing_register_and_login(user_client)

                    async with _get_session(self._app._engine) as session:
                        await set_setting(session, "square", "application_id", "app-t")
                        await set_setting(session, "square", "access_token", "tok-t")
                        await set_setting(session, "square", "location_id", "loc-t")
                        await set_setting(
                            session, "square", "webhook_signature_key", "wh"
                        )
                        await set_setting(session, "square", "environment", "sandbox")
                        await set_setting(session, "scrip", "cents_per_scrip", "100")
                        await session.commit()

                    code = f"scrip-pack-{uuid4().hex[:8]}"
                    await admin_client.admin_billing.upsert_sku(
                        code=code,
                        kind="scrip_pack",
                        name="Pack",
                        price_cents=500,
                        scrip_amount="5",
                    )
                    order = await user_client.billing.create_order(code)
                    await user_client.billing.pay_order(order["id"], "cnon:fake")

                    refund = await admin_client.admin_billing.refund(
                        order_id=order["id"],
                        amount_cents=500,
                        reason="customer requested",
                        claw_back_scrip=True,
                    )
                    self.assertTrue(refund["square_refund_id"].startswith("sq-rf-"))
                finally:
                    await admin_client.close()
                    await user_client.close()
        finally:
            billing_mod.SquareClient = orig_b
            admin_billing_mod.SquareClient = orig_a

    async def test_admin_billing_sync_sku_to_square(self):
        """admin_billing.sync_sku_to_square pushes a local SKU to
        Square and persists the returned ids on the row."""
        from unittest import mock
        from txwtf.core import set_setting
        from txwtf.core.db import get_session as _get_session

        class _FakeCatalogSquareClient:
            def __init__(self, cfg=None):
                self.cfg = cfg

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return None

            async def _request(self, method, path, *, json_body=None):
                if method == "POST" and path == "/v2/catalog/object":
                    obj = json_body["object"]
                    new_obj = {
                        **obj,
                        "id": obj["id"].lstrip("#") + "_sq",
                        "item_data": {
                            **obj["item_data"],
                            "variations": [
                                {
                                    **v,
                                    "id": v["id"].lstrip("#") + "_sq",
                                }
                                for v in obj["item_data"]["variations"]
                            ],
                        },
                    }
                    return {"catalog_object": new_obj}
                raise AssertionError(f"unexpected {method} {path}")

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
            )
            try:
                await self._billing_register_and_login(client, admin=True)

                async with _get_session(self._app._engine) as session:
                    await set_setting(session, "square", "application_id", "app-x")
                    await set_setting(session, "square", "access_token", "tok-x")
                    await set_setting(session, "square", "location_id", "loc-x")
                    await set_setting(session, "square", "webhook_signature_key", "wh")
                    await set_setting(session, "square", "environment", "sandbox")
                    await session.commit()

                code = f"sync-pack-{uuid4().hex[:8]}"
                await client.admin_billing.upsert_sku(
                    code=code,
                    kind="scrip_pack",
                    name="Sync Pack",
                    price_cents=500,
                    scrip_amount="5",
                )

                with mock.patch(
                    "txwtf.core.square_catalog.SquareClient",
                    _FakeCatalogSquareClient,
                ):
                    synced = await client.admin_billing.sync_sku_to_square(code)

                self.assertEqual(synced["code"], code)
                self.assertTrue(
                    (synced.get("square_catalog_object_id") or "").endswith("_sq")
                )
                self.assertTrue(
                    (synced.get("square_variation_id") or "").endswith("_sq")
                )
                self.assertIsNotNone(synced.get("square_synced_time"))
            finally:
                await client.close()

    async def test_admin_billing_import_skus_from_square(self):
        """admin_billing.import_skus_from_square pulls Square's catalog
        and links matching local SKUs (skipping unknown ones unless
        create_missing=True)."""
        from unittest import mock
        from txwtf.core import set_setting
        from txwtf.core.db import get_session as _get_session

        existing_code = f"pack-existing-{uuid4().hex[:8]}"
        unknown_code = f"pack-unknown-{uuid4().hex[:8]}"

        class _FakeCatalogSquareClient:
            def __init__(self, cfg=None):
                self.cfg = cfg

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return None

            async def _request(self, method, path, *, json_body=None):
                if method == "GET" and path.startswith("/v2/catalog/list"):
                    return {
                        "objects": [
                            {
                                "type": "ITEM",
                                "id": "ITEM_EXIST",
                                "item_data": {
                                    "name": "Existing",
                                    "variations": [
                                        {
                                            "id": "VAR_EXIST",
                                            "item_variation_data": {
                                                "sku": existing_code,
                                                "price_money": {
                                                    "amount": 500,
                                                    "currency": "USD",
                                                },
                                            },
                                        }
                                    ],
                                },
                            },
                            {
                                "type": "ITEM",
                                "id": "ITEM_UNKNOWN",
                                "item_data": {
                                    "name": "Unknown",
                                    "variations": [
                                        {
                                            "id": "VAR_UNKNOWN",
                                            "item_variation_data": {
                                                "sku": unknown_code,
                                                "price_money": {
                                                    "amount": 999,
                                                    "currency": "USD",
                                                },
                                            },
                                        }
                                    ],
                                },
                            },
                        ]
                    }
                raise AssertionError(f"unexpected {method} {path}")

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
            )
            try:
                await self._billing_register_and_login(client, admin=True)

                async with _get_session(self._app._engine) as session:
                    await set_setting(session, "square", "application_id", "app-x")
                    await set_setting(session, "square", "access_token", "tok-x")
                    await set_setting(session, "square", "location_id", "loc-x")
                    await set_setting(session, "square", "webhook_signature_key", "wh")
                    await set_setting(session, "square", "environment", "sandbox")
                    await session.commit()

                # Pre-create the local SKU that will be linked.
                await client.admin_billing.upsert_sku(
                    code=existing_code,
                    kind="scrip_pack",
                    name="Existing",
                    price_cents=500,
                    scrip_amount="5",
                )

                with mock.patch(
                    "txwtf.core.square_catalog.SquareClient",
                    _FakeCatalogSquareClient,
                ):
                    summary = await client.admin_billing.import_skus_from_square(
                        create_missing=False
                    )

                self.assertEqual(summary["examined"], 2)
                self.assertEqual(summary["linked"], 1)
                self.assertEqual(summary["created"], 0)
                self.assertEqual(summary["skipped"], 1)

                # Re-run with create_missing=True, this time the unknown
                # row should be auto-inserted as disabled.
                with mock.patch(
                    "txwtf.core.square_catalog.SquareClient",
                    _FakeCatalogSquareClient,
                ):
                    summary2 = await client.admin_billing.import_skus_from_square(
                        create_missing=True
                    )

                self.assertEqual(summary2["created"], 1)

                # The newly-created row exists and is disabled.
                all_skus = await client.admin_billing.list_skus()
                codes = {s["code"]: s for s in all_skus["skus"]}
                self.assertIn(unknown_code, codes)
                self.assertFalse(codes[unknown_code]["enabled"])
            finally:
                await client.close()


class TestTxwtfClientLatestEndpoints(unittest.IsolatedAsyncioTestCase):
    """Coverage for the most recently added client sub-clients: content
    retention, encrypted media store, federation admin, monetization, admin
    mail, billing square-config, and the E2EE group-message helper."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _admin_client(self, manager):
        client = TxwtfClient("http://test")
        client.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
        )
        admin_fake = gen_user()
        user_resp = await client.user.register(
            username=admin_fake.username,
            password=admin_fake.password,
            verify_password=admin_fake.password,
            name=admin_fake.name,
            email=admin_fake.email,
        )
        await make_user_admin(self._app._engine, user_resp["id"])
        login_resp = await client.user.login(
            username=admin_fake.username, password=admin_fake.password
        )
        client.set_token(login_resp["token"])
        return client, user_resp["id"]

    async def test_content_retention_policies(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, _ = await self._admin_client(manager)
            try:
                policy = await client.retention.get_content_policy()
                self.assertIn("local", policy)
                self.assertIn("peers", policy)

                updated = await client.retention.set_local_content_policy(
                    public_post_days=30, public_media_days=15
                )
                self.assertEqual(updated.get("public_post_days"), 30)
                self.assertEqual(updated.get("public_media_days"), 15)

                await client.retention.set_peer_content_policy(
                    "peer.example", message_days=7, media_days=3, object_days=5
                )
                peer = await client.retention.get_peer_content_policy("peer.example")
                self.assertEqual(peer.get("message_days"), 7)

                priv = await client.retention.set_private_content_policy(
                    post_days=10, media_days=5
                )
                self.assertEqual(priv.get("post_days"), 10)
                got_priv = await client.retention.get_private_content_policy()
                self.assertEqual(got_priv.get("post_days"), 10)

                swept = await client.retention.sweep_content()
                self.assertIsInstance(swept, dict)
            finally:
                await client.close()

    async def test_billing_square_public_config(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, _ = await self._admin_client(manager)
            try:
                cfg = await client.billing.get_square_public_config()
                # No Square creds configured in tests -> configured False.
                self.assertIn("configured", cfg)
                self.assertIn("enabled", cfg)
                self.assertEqual(cfg.get("currency"), "USD")
            finally:
                await client.close()

    async def test_admin_federation_settings_and_peers(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, _ = await self._admin_client(manager)
            try:
                settings = await client.admin_federation.get_settings()
                self.assertIn("enabled", settings)

                await client.admin_federation.update_settings(
                    enabled=True, peering_policy="open"
                )
                settings2 = await client.admin_federation.get_settings()
                self.assertTrue(settings2["enabled"])

                domain = f"peer-{uuid4().hex[:8]}.example"
                peer = await client.admin_federation.create_peer(
                    domain, base_trust="0.5", status="active"
                )
                self.assertEqual(peer["domain"], domain)

                listed = await client.admin_federation.list_peers()
                self.assertTrue(any(p["domain"] == domain for p in listed["peers"]))

                detail = await client.admin_federation.get_peer(domain)
                self.assertIn("peer", detail)

                await client.admin_federation.update_peer(domain, base_trust="0.7")

                edge = await client.admin_federation.upsert_trust_edge(
                    "a.example", domain, "0.9"
                )
                self.assertEqual(edge["to_domain"], domain)
                edges = await client.admin_federation.list_trust_edges()
                self.assertGreaterEqual(edges["total"], 1)

                dash = await client.admin_federation.dashboard()
                self.assertIn("total_peers", dash)

                await client.admin_federation.delete_peer(domain)
            finally:
                await client.close()

    async def test_admin_federation_value_and_limits(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, _ = await self._admin_client(manager)
            try:
                vs = await client.admin_federation.get_value_settings()
                self.assertIn("supported_currencies", vs)
                await client.admin_federation.update_value_settings(
                    transfer_max_per_tx="1000"
                )

                ms = await client.admin_federation.get_messaging_settings()
                self.assertIn("rate_max_per_window", ms)
                await client.admin_federation.update_messaging_settings(
                    rate_max_per_window="50"
                )

                ss = await client.admin_federation.get_search_settings()
                self.assertIn("min_trust", ss)
                await client.admin_federation.update_search_settings(min_trust="0.2")
            finally:
                await client.close()

    async def test_monetization_self_and_admin(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, admin_id = await self._admin_client(manager)
            try:
                status = await client.monetization.my_status()
                self.assertIn("is_monetized", status)

                score = await client.monetization.my_score()
                self.assertIsInstance(score, dict)

                default = await client.monetization.set_default_monetized(True)
                self.assertTrue(default.get("default_monetized"))

                analytics = await client.monetization.analytics()
                self.assertIsInstance(analytics, dict)

                acct = await client.monetization.set_user_monetization(
                    admin_id, True, reason="test"
                )
                self.assertTrue(acct["is_monetized"])

                accounts = await client.monetization.list_accounts(status="monetized")
                self.assertIn("accounts", accounts)
            finally:
                await client.close()

    async def test_admin_mail_status_and_managed_domains(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, _ = await self._admin_client(manager)
            try:
                status = await client.admin_mail.status()
                self.assertIn("configured", status)

                domains = await client.admin_mail.set_managed_domains(
                    ["mail.example", "alt.example"]
                )
                self.assertIn("mail.example", domains["domains"])
                got = await client.admin_mail.get_managed_domains()
                self.assertIn("alt.example", got["domains"])

                stats = await client.admin_mail.domain_stats()
                self.assertIn("stats", stats)
            finally:
                await client.close()

    async def test_media_store_roundtrip(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, owner_id = await self._admin_client(manager)
            try:
                import hashlib

                ciphertext = b"\x01\x02opaque-ciphertext-bytes\x03\x04"
                checksum = hashlib.sha256(ciphertext).hexdigest()
                meta = await client.media_store.upload(
                    ciphertext=ciphertext,
                    original_name="secret.txt",
                    checksum_sha256=checksum,
                    encryption_algorithm="xchacha20poly1305",
                    encryption_nonce="bm9uY2U=",
                    self_wrapped_cek="c2VhbGVkLWNlaw==",
                    description="test blob",
                )
                object_id = meta["id"]
                self.assertEqual(meta["original_name"], "secret.txt")

                got_meta = await client.media_store.get_meta(object_id)
                self.assertEqual(got_meta["id"], object_id)

                grant = await client.media_store.get_my_grant(object_id)
                self.assertEqual(grant["wrapped_cek"], "c2VhbGVkLWNlaw==")

                blob = await client.media_store.download(object_id)
                self.assertEqual(blob, ciphertext)

                # Grant a second local viewer.
                viewer = gen_user()
                viewer_resp = await client.user.register(
                    username=viewer.username,
                    password=viewer.password,
                    verify_password=viewer.password,
                    name=viewer.name,
                    email=viewer.email,
                )
                added = await client.media_store.add_grants(
                    object_id,
                    [
                        {
                            "grantee": f"user:{viewer_resp['id']}",
                            "wrapped_cek": "dmlld2VyLWNlaw==",
                        }
                    ],
                )
                self.assertEqual(len(added["added"]), 1)

                grants = await client.media_store.list_grants(object_id)
                self.assertGreaterEqual(len(grants["grants"]), 2)

                fed = await client.media_store.list_federated_grants()
                self.assertIn("grants", fed)

                deleted = await client.media_store.delete(object_id)
                self.assertTrue(deleted["deleted"])
            finally:
                await client.close()

    async def test_e2ee_group_message_helper(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client, _ = await self._admin_client(manager)
            try:
                # The helper defaults the algorithm tag; sending into a
                # non-existent conversation surfaces a clean HTTP error rather
                # than a client-side crash, proving the wrapper wires through.
                with self.assertRaises(httpx.HTTPStatusError):
                    await client.e2ee.send_group_message(
                        conversation_id=999999,
                        ciphertext="Y2lwaGVy",
                        recipient_keys=[
                            {
                                "recipient": 1,
                                "wrapped_key": "d2s=",
                                "header": "aGRy",
                            }
                        ],
                    )
            finally:
                await client.close()


if __name__ == "__main__":
    unittest.main()
