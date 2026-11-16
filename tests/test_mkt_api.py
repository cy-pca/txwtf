import unittest
from decimal import Decimal, getcontext
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core.codes import PermissionGroups, PermissionCode
from txwtf.core import (
    gen_user,
    register_user,
    get_or_create_admin_group,
    add_user_to_group,
    add_group_permission,
)
from txwtf.core.db import get_session
from txwtf.core.errors import GroupError, PermissionError


async def make_user_admin(session, user_id):
    """Helper function to make a user an admin by adding them to the admin group."""
    admin_group = await get_or_create_admin_group(session)
    try:
        await add_user_to_group(session, admin_group.id, user_id, do_commit=False)
        await session.commit()
    except GroupError:
        pass
    return admin_group


class TestMarketAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        pass

    async def _setup_admin_user(self, manager):
        """Register a user and make them admin via core (avoids group name conflicts).

        Returns (admin_fake, admin_token, group_id) tuple.
        """
        admin_fake = gen_user()
        async with get_session(self._app._engine) as session:
            admin_user = await register_user(
                session,
                admin_fake.username,
                admin_fake.password,
                admin_fake.password,
                admin_fake.name,
                admin_fake.email,
                add_user_to_default_group=False,
            )
            admin_group = await make_user_admin(session, admin_user.id)
            group_id = admin_group.id
            # Ensure the admin group has bank_admin permissions (ignore if already set)
            try:
                await add_group_permission(
                    session, group_id, PermissionGroups.bank_admin
                )
            except PermissionError:
                pass  # Permissions already set

        # Login as admin
        async with AsyncClient(
            transport=ASGITransport(app=manager.app), base_url="http://localhost"
        ) as ac:
            response = await ac.post(
                "/user/login",
                json={
                    "username": admin_fake.username,
                    "password": admin_fake.password,
                },
            )
            assert response.status_code == 200, f"Login failed: {response.text}"
            admin_token = response.json()["token"]

        return admin_fake, admin_token, group_id

    async def test_limit_order_book(self):
        getcontext().prec = 5  # for exchange rate testing without tolerance

        # Generate unique currency symbols and account names to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"
        user1_acc = f"user1_{uuid4().hex[:8]}"
        user2_acc = f"user2_{uuid4().hex[:8]}"
        user3_acc = f"user3_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            # Create users
            user1_fake = gen_user()
            user2_fake = gen_user()
            user3_fake = gen_user()
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                for user_fake in [user1_fake, user2_fake, user3_fake]:
                    response = await ac.post(
                        "/user/register",
                        json={
                            "username": user_fake.username,
                            "password": user_fake.password,
                            "verify_password": user_fake.password,
                            "name": user_fake.name,
                            "email": user_fake.email,
                            "add_user_to_default_group": False,
                        },
                    )
                    self.assertEqual(response.status_code, 200)
                    user = response.json()
                    uid = user["id"]
                    response = await ac.post(
                        "/group/user",
                        json={
                            "group_id": group_id,
                            "user_id": uid,
                        },
                    )
                    self.assertEqual(response.status_code, 200)

            # Login as users
            async with AsyncClient(
                transport=ASGITransport(app=manager.app), base_url="http://localhost"
            ) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user1_fake.username,
                        "password": user1_fake.password,
                    },
                )
                self.assertEqual(response.status_code, 200)
                user1_token = response.json()["token"]

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user2_fake.username,
                        "password": user2_fake.password,
                    },
                )
                self.assertEqual(response.status_code, 200)
                user2_token = response.json()["token"]

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user3_fake.username,
                        "password": user3_fake.password,
                    },
                )
                self.assertEqual(response.status_code, 200)
                user3_token = response.json()["token"]

            # Set up currencies USD, BTC
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.put(
                    "/bank/currencies/description",
                    json={
                        "currency_symbol": usd,
                        "currency_desc": "US Dollar",
                    },
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.put(
                    "/bank/currencies/description",
                    json={
                        "currency_symbol": btc,
                        "currency_desc": "Bitcoin",
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Bank account
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get("/bank/account?account_name=__bank__")
                self.assertEqual(response.status_code, 200)
                bank_id = response.json()

            # Allow negative
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": usd,
                        "allow": True,
                        "limit": "1000000",
                    },
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": btc,
                        "allow": True,
                        "limit": "1000",
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Create user accounts
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user1_token}"},
            ) as ac:
                response = await ac.get(f"/bank/account?account_name={user1_acc}")
                self.assertEqual(response.status_code, 200)
                user1_acc_id = response.json()

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user2_token}"},
            ) as ac:
                response = await ac.get(f"/bank/account?account_name={user2_acc}")
                self.assertEqual(response.status_code, 200)
                user2_acc_id = response.json()

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user3_token}"},
            ) as ac:
                response = await ac.get(f"/bank/account?account_name={user3_acc}")
                self.assertEqual(response.status_code, 200)
                user3_acc_id = response.json()

            # Fund users
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": user1_acc_id,
                        "amount": "10000.00",
                        "currency_symbol": usd,
                    },
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": user2_acc_id,
                        "amount": "10.00",
                        "currency_symbol": btc,
                    },
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": user3_acc_id,
                        "amount": "5000.00",
                        "currency_symbol": usd,
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Place order1: user1 buy BTC with USD
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user1_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": user1_acc_id,
                        "currency_symbol": usd,
                        "exchange_currency_symbol": btc,
                        "amount": "4000.00",
                        "exchange_amount": "2.00",
                    },
                )
                self.assertEqual(response.status_code, 200)
                order1 = response.json()

            # Place order2: user2 sell BTC for USD
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user2_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": user2_acc_id,
                        "currency_symbol": btc,
                        "exchange_currency_symbol": usd,
                        "amount": "1.00",
                        "exchange_amount": "1500.00",
                    },
                )
                self.assertEqual(response.status_code, 200)
                order2 = response.json()

            # Check balances after first match
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get(
                    f"/bank/balance?account_id={user1_acc_id}&currency_symbol={usd}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("6000"))

                response = await ac.get(
                    f"/bank/balance?account_id={user1_acc_id}&currency_symbol={btc}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("0.74925"))

                response = await ac.get(
                    f"/bank/balance?account_id={user2_acc_id}&currency_symbol={usd}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("1498.5"))

                response = await ac.get(
                    f"/bank/balance?account_id={user2_acc_id}&currency_symbol={btc}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("9"))

            # Place order3: user3 buy BTC with USD
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user3_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": user3_acc_id,
                        "currency_symbol": usd,
                        "exchange_currency_symbol": btc,
                        "amount": "3600.00",
                        "exchange_amount": "2.00",
                    },
                )
                self.assertEqual(response.status_code, 200)
                order3 = response.json()

            # Fund user2 more BTC
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": user2_acc_id,
                        "amount": "1.00",
                        "currency_symbol": btc,
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Place order4: user2 sell more BTC
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user2_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": user2_acc_id,
                        "currency_symbol": btc,
                        "exchange_currency_symbol": usd,
                        "amount": "1.00",
                        "exchange_amount": "1700.00",
                    },
                )
                self.assertEqual(response.status_code, 200)
                order4 = response.json()

            # Check balances after second match
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get(
                    f"/bank/balance?account_id={user1_acc_id}&currency_symbol={usd}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("6000"))

                response = await ac.get(
                    f"/bank/balance?account_id={user1_acc_id}&currency_symbol={btc}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("1.5984"))

                response = await ac.get(
                    f"/bank/balance?account_id={user2_acc_id}&currency_symbol={usd}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("3196.8"))

                response = await ac.get(
                    f"/bank/balance?account_id={user2_acc_id}&currency_symbol={btc}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("9"))

            # Cancel order3
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user3_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/limit_order/cancel", json={"order_id": order3["id"]}
                )
                self.assertEqual(response.status_code, 200)

            # Check user3 balance after cancel
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get(
                    f"/bank/balance?account_id={user3_acc_id}&currency_symbol={usd}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("5000"))

            # Check last price
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get(
                    f"/market/last_price?symbol1={usd}&symbol2={btc}"
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(Decimal(response.json()), Decimal("2000"))

    async def test_list_orders(self):
        # Generate unique currency symbols and account names to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"
        eur = f"EUR_{uuid4().hex[:8]}"
        user1_acc = f"user1_{uuid4().hex[:8]}"
        user2_acc = f"user2_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            # Create user1 and user2
            user1_fake = gen_user()
            user2_fake = gen_user()
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                for user_fake in [user1_fake, user2_fake]:
                    response = await ac.post(
                        "/user/register",
                        json={
                            "username": user_fake.username,
                            "password": user_fake.password,
                            "verify_password": user_fake.password,
                            "name": user_fake.name,
                            "email": user_fake.email,
                            "add_user_to_default_group": False,
                        },
                    )
                    self.assertEqual(response.status_code, 200)
                    user = response.json()
                    uid = user["id"]
                    response = await ac.post(
                        "/group/user",
                        json={
                            "group_id": group_id,
                            "user_id": uid,
                        },
                    )
                    self.assertEqual(response.status_code, 200)

            # Login as users
            async with AsyncClient(
                transport=ASGITransport(app=manager.app), base_url="http://localhost"
            ) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user1_fake.username,
                        "password": user1_fake.password,
                    },
                )
                self.assertEqual(response.status_code, 200)
                user1_token = response.json()["token"]

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": user2_fake.username,
                        "password": user2_fake.password,
                    },
                )
                self.assertEqual(response.status_code, 200)
                user2_token = response.json()["token"]

            # Set up currencies
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.put(
                    "/bank/currencies/description",
                    json={
                        "currency_symbol": usd,
                        "currency_desc": "US Dollar",
                    },
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.put(
                    "/bank/currencies/description",
                    json={
                        "currency_symbol": btc,
                        "currency_desc": "Bitcoin",
                    },
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.put(
                    "/bank/currencies/description",
                    json={
                        "currency_symbol": eur,
                        "currency_desc": "Euro",
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Bank account
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get("/bank/account?account_name=__bank__")
                self.assertEqual(response.status_code, 200)
                bank_id = response.json()

            # Allow negative
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                for currency in [usd, btc, eur]:
                    response = await ac.put(
                        "/bank/accounts/allow_negative",
                        json={
                            "account_name": "__bank__",
                            "currency_symbol": currency,
                            "allow": True,
                            "limit": "1000000",
                        },
                    )
                    self.assertEqual(response.status_code, 200)

            # Create user accounts
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user1_token}"},
            ) as ac:
                response = await ac.get(f"/bank/account?account_name={user1_acc}")
                self.assertEqual(response.status_code, 200)
                user1_acc_id = response.json()

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user2_token}"},
            ) as ac:
                response = await ac.get(f"/bank/account?account_name={user2_acc}")
                self.assertEqual(response.status_code, 200)
                user2_acc_id = response.json()

            # Fund users
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": user1_acc_id,
                        "amount": "10000.00",
                        "currency_symbol": usd,
                    },
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": user1_acc_id,
                        "amount": "10000.00",
                        "currency_symbol": eur,
                    },
                )
                self.assertEqual(response.status_code, 200)

                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": user2_acc_id,
                        "amount": "10.00",
                        "currency_symbol": btc,
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Place orders for user1
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user1_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": user1_acc_id,
                        "currency_symbol": usd,
                        "exchange_currency_symbol": btc,
                        "amount": "1000.00",
                        "exchange_amount": "1.00",
                    },
                )
                self.assertEqual(response.status_code, 200)
                order1 = response.json()

                response = await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": user1_acc_id,
                        "currency_symbol": eur,
                        "exchange_currency_symbol": btc,
                        "amount": "900.00",
                        "exchange_amount": "1.00",
                    },
                )
                self.assertEqual(response.status_code, 200)
                order2 = response.json()

                response = await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": user1_acc_id,
                        "currency_symbol": usd,
                        "exchange_currency_symbol": eur,
                        "amount": "110.00",
                        "exchange_amount": "100.00",
                    },
                )
                self.assertEqual(response.status_code, 200)
                order3 = response.json()

            # List all orders for user1 using admin token (since admin has permissions)
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get(f"/market/orders?account_id={user1_acc_id}")
                self.assertEqual(response.status_code, 200)
                orders_all = response.json()
                self.assertEqual(len(orders_all), 3)
                all_ids = {o["id"] for o in orders_all}
                self.assertEqual(all_ids, {order1["id"], order2["id"], order3["id"]})

                # List for BTC
                response = await ac.get(
                    f"/market/orders?account_id={user1_acc_id}&currency_symbol={btc}"
                )
                self.assertEqual(response.status_code, 200)
                orders_btc = response.json()
                self.assertEqual(len(orders_btc), 2)
                btc_ids = {o["id"] for o in orders_btc}
                self.assertEqual(btc_ids, {order1["id"], order2["id"]})

                # List for USD
                response = await ac.get(
                    f"/market/orders?account_id={user1_acc_id}&currency_symbol={usd}"
                )
                self.assertEqual(response.status_code, 200)
                orders_usd = response.json()
                self.assertEqual(len(orders_usd), 2)
                usd_ids = {o["id"] for o in orders_usd}
                self.assertEqual(usd_ids, {order1["id"], order3["id"]})

                # List for EUR
                response = await ac.get(
                    f"/market/orders?account_id={user1_acc_id}&currency_symbol={eur}"
                )
                self.assertEqual(response.status_code, 200)
                orders_eur = response.json()
                self.assertEqual(len(orders_eur), 2)
                eur_ids = {o["id"] for o in orders_eur}
                self.assertEqual(eur_ids, {order2["id"], order3["id"]})

            # Cancel order2
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user1_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/limit_order/cancel", json={"order_id": order2["id"]}
                )
                self.assertEqual(response.status_code, 200)

            # List all after cancel
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get(f"/market/orders?account_id={user1_acc_id}")
                self.assertEqual(response.status_code, 200)
                orders_all = response.json()
                self.assertEqual(len(orders_all), 2)
                all_ids = {o["id"] for o in orders_all}
                self.assertEqual(all_ids, {order1["id"], order3["id"]})

                # List for BTC after cancel
                response = await ac.get(
                    f"/market/orders?account_id={user1_acc_id}&currency_symbol={btc}"
                )
                self.assertEqual(response.status_code, 200)
                orders_btc = response.json()
                self.assertEqual(len(orders_btc), 1)
                self.assertEqual(orders_btc[0]["id"], order1["id"])

            # Place matching order to fill order1
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {user2_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": user2_acc_id,
                        "currency_symbol": btc,
                        "exchange_currency_symbol": usd,
                        "amount": "1.00",
                        "exchange_amount": "1000.00",
                    },
                )
                self.assertEqual(response.status_code, 200)
                order4 = response.json()

            # List all, should exclude filled order1
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get(f"/market/orders?account_id={user1_acc_id}")
                self.assertEqual(response.status_code, 200)
                orders_all = response.json()
                self.assertEqual(len(orders_all), 1)
                self.assertEqual(orders_all[0]["id"], order3["id"])

                # List for BTC, none active
                response = await ac.get(
                    f"/market/orders?account_id={user1_acc_id}&currency_symbol={btc}"
                )
                self.assertEqual(response.status_code, 200)
                orders_btc = response.json()
                self.assertEqual(len(orders_btc), 0)

                # List for USD, only order3
                response = await ac.get(
                    f"/market/orders?account_id={user1_acc_id}&currency_symbol={usd}"
                )
                self.assertEqual(response.status_code, 200)
                orders_usd = response.json()
                self.assertEqual(len(orders_usd), 1)
                self.assertEqual(orders_usd[0]["id"], order3["id"])

    async def test_market_order_buy(self):
        """Test market order buy via API."""
        getcontext().prec = 8

        # Generate unique currency symbols and account names to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"
        buyer_acc = f"buyer_{uuid4().hex[:8]}"
        seller_acc = f"seller_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            # Create buyer and seller users
            buyer_fake = gen_user()
            seller_fake = gen_user()
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                for user_fake in [buyer_fake, seller_fake]:
                    response = await ac.post(
                        "/user/register",
                        json={
                            "username": user_fake.username,
                            "password": user_fake.password,
                            "verify_password": user_fake.password,
                            "name": user_fake.name,
                            "email": user_fake.email,
                            "add_user_to_default_group": False,
                        },
                    )
                    self.assertEqual(response.status_code, 200)
                    uid = response.json()["id"]
                    await ac.post(
                        "/group/user", json={"group_id": group_id, "user_id": uid}
                    )

            # Login users
            async with AsyncClient(
                transport=ASGITransport(app=manager.app), base_url="http://localhost"
            ) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": buyer_fake.username,
                        "password": buyer_fake.password,
                    },
                )
                buyer_token = response.json()["token"]

                response = await ac.post(
                    "/user/login",
                    json={
                        "username": seller_fake.username,
                        "password": seller_fake.password,
                    },
                )
                seller_token = response.json()["token"]

            # Set up currencies
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": usd, "currency_desc": "US Dollar"},
                )
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": btc, "currency_desc": "Bitcoin"},
                )

            # Get bank account and allow negative
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get("/bank/account?account_name=__bank__")
                bank_id = response.json()
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": usd,
                        "allow": True,
                        "limit": "1000000",
                    },
                )
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": btc,
                        "allow": True,
                        "limit": "1000",
                    },
                )

            # Create user accounts and fund them
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {buyer_token}"},
            ) as ac:
                response = await ac.get(f"/bank/account?account_name={buyer_acc}")
                buyer_acc_id = response.json()

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {seller_token}"},
            ) as ac:
                response = await ac.get(f"/bank/account?account_name={seller_acc}")
                seller_acc_id = response.json()

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": buyer_acc_id,
                        "amount": "100000",
                        "currency_symbol": usd,
                    },
                )
                self.assertEqual(response.status_code, 200)
                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": seller_acc_id,
                        "amount": "10",
                        "currency_symbol": btc,
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Seller places limit order (ask)
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {seller_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": seller_acc_id,
                        "currency_symbol": btc,
                        "exchange_currency_symbol": usd,
                        "amount": "1",
                        "exchange_amount": "40000",
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Buyer executes market order
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {buyer_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/market_order",
                    json={
                        "account_id": buyer_acc_id,
                        "side": "buy",
                        "base_symbol": btc,
                        "quote_symbol": usd,
                        "amount": "0.5",
                        "slippage_percent": 5.0,
                    },
                )
                self.assertEqual(response.status_code, 200)
                result = response.json()
                self.assertEqual(result["side"], "buy")
                self.assertEqual(result["base_symbol"], btc)
                self.assertIn("fill_amount", result)

    async def test_market_order_sell(self):
        """Test market order sell via API."""
        getcontext().prec = 8

        # Generate unique currency symbols and account names to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"
        buyer_acc = f"buyer_{uuid4().hex[:8]}"
        seller_acc = f"seller_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            # Create users
            buyer_fake = gen_user()
            seller_fake = gen_user()
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                for user_fake in [buyer_fake, seller_fake]:
                    response = await ac.post(
                        "/user/register",
                        json={
                            "username": user_fake.username,
                            "password": user_fake.password,
                            "verify_password": user_fake.password,
                            "name": user_fake.name,
                            "email": user_fake.email,
                            "add_user_to_default_group": False,
                        },
                    )
                    uid = response.json()["id"]
                    await ac.post(
                        "/group/user", json={"group_id": group_id, "user_id": uid}
                    )

            # Login users
            async with AsyncClient(
                transport=ASGITransport(app=manager.app), base_url="http://localhost"
            ) as ac:
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": buyer_fake.username,
                        "password": buyer_fake.password,
                    },
                )
                buyer_token = response.json()["token"]
                response = await ac.post(
                    "/user/login",
                    json={
                        "username": seller_fake.username,
                        "password": seller_fake.password,
                    },
                )
                seller_token = response.json()["token"]

            # Set up currencies and bank
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": usd, "currency_desc": "US Dollar"},
                )
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": btc, "currency_desc": "Bitcoin"},
                )
                response = await ac.get("/bank/account?account_name=__bank__")
                bank_id = response.json()
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": usd,
                        "allow": True,
                        "limit": "1000000",
                    },
                )
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": btc,
                        "allow": True,
                        "limit": "1000",
                    },
                )

            # Create and fund accounts
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {buyer_token}"},
            ) as ac:
                response = await ac.get(f"/bank/account?account_name={buyer_acc}")
                buyer_acc_id = response.json()

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {seller_token}"},
            ) as ac:
                response = await ac.get(f"/bank/account?account_name={seller_acc}")
                seller_acc_id = response.json()

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": buyer_acc_id,
                        "amount": "200000",
                        "currency_symbol": usd,
                    },
                )
                self.assertEqual(response.status_code, 200)
                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": seller_acc_id,
                        "amount": "10",
                        "currency_symbol": btc,
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Buyer places limit order (bid)
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {buyer_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": buyer_acc_id,
                        "currency_symbol": usd,
                        "exchange_currency_symbol": btc,
                        "amount": "40000",
                        "exchange_amount": "1",
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Seller executes market order to sell
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {seller_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/market_order",
                    json={
                        "account_id": seller_acc_id,
                        "side": "sell",
                        "base_symbol": btc,
                        "quote_symbol": usd,
                        "amount": "0.5",
                        "slippage_percent": 5.0,
                    },
                )
                self.assertEqual(response.status_code, 200)
                result = response.json()
                self.assertEqual(result["side"], "sell")
                self.assertIn("fill_amount", result)

    async def test_market_order_no_liquidity(self):
        """Test market order fails with no liquidity."""
        # Generate unique currency symbols and account names to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"
        buyer_acc = f"buyer_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            # Set up currencies
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": usd, "currency_desc": "US Dollar"},
                )
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": btc, "currency_desc": "Bitcoin"},
                )
                response = await ac.get("/bank/account?account_name=__bank__")
                bank_id = response.json()
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": usd,
                        "allow": True,
                        "limit": "1000000",
                    },
                )

            # Get user account and fund
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get(f"/bank/account?account_name={buyer_acc}")
                buyer_acc_id = response.json()
                response = await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": buyer_acc_id,
                        "amount": "100000",
                        "currency_symbol": usd,
                    },
                )
                self.assertEqual(response.status_code, 200)

            # Try market order with no liquidity - should fail
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.post(
                    "/market/market_order",
                    json={
                        "account_id": buyer_acc_id,
                        "side": "buy",
                        "base_symbol": btc,
                        "quote_symbol": usd,
                        "amount": "1",
                    },
                )
                self.assertEqual(response.status_code, 400)

    async def test_all_trades_endpoint(self):
        """Test the /market/trades/all endpoint returns all exchange logs."""
        # Generate unique currency symbols and account names to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"
        seller_acc = f"seller_{uuid4().hex[:8]}"
        buyer_acc = f"buyer_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            # Set up currencies and accounts
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": usd, "currency_desc": "US Dollar"},
                )
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": btc, "currency_desc": "Bitcoin"},
                )

                response = await ac.get("/bank/account?account_name=__bank__")
                bank_id = response.json()
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": usd,
                        "allow": True,
                        "limit": "1000000",
                    },
                )
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": btc,
                        "allow": True,
                        "limit": "1000000",
                    },
                )

                response = await ac.get(f"/bank/account?account_name={seller_acc}")
                seller_id = response.json()
                response = await ac.get(f"/bank/account?account_name={buyer_acc}")
                buyer_id = response.json()

                # Fund accounts
                await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": seller_id,
                        "amount": "10",
                        "currency_symbol": btc,
                    },
                )
                await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": buyer_id,
                        "amount": "100000",
                        "currency_symbol": usd,
                    },
                )

            # Create limit orders and execute trades
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                # Seller places ask order
                await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": seller_id,
                        "currency_symbol": btc,
                        "exchange_currency_symbol": usd,
                        "amount": "1",
                        "exchange_amount": "50000",
                    },
                )

                # Buyer places bid order that matches
                await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": buyer_id,
                        "currency_symbol": usd,
                        "exchange_currency_symbol": btc,
                        "amount": "50000",
                        "exchange_amount": "1",
                    },
                )

            # Test the /market/trades/all endpoint
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                response = await ac.get("/market/trades/all")
                self.assertEqual(response.status_code, 200)
                result = response.json()

                self.assertIn("entries", result)
                self.assertIn("total_count", result)
                self.assertIn("limit", result)
                self.assertIn("offset", result)

                self.assertGreater(result["total_count"], 0)
                self.assertGreater(len(result["entries"]), 0)

                # Check entry structure
                entry = result["entries"][0]
                self.assertIn("id", entry)
                self.assertIn("from_currency", entry)
                self.assertIn("to_currency", entry)
                self.assertIn("from_amount", entry)
                self.assertIn("to_amount", entry)
                self.assertIn("timestamp", entry)

    async def test_all_trades_pagination(self):
        """Test pagination for /market/trades/all endpoint."""
        # Generate unique currency symbols and account names to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"
        seller_acc = f"seller_{uuid4().hex[:8]}"
        buyer_acc = f"buyer_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                # Set up currencies
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": usd, "currency_desc": "US Dollar"},
                )
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": btc, "currency_desc": "Bitcoin"},
                )

                response = await ac.get("/bank/account?account_name=__bank__")
                bank_id = response.json()
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": usd,
                        "allow": True,
                        "limit": "1000000",
                    },
                )
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": btc,
                        "allow": True,
                        "limit": "1000000",
                    },
                )

                response = await ac.get(f"/bank/account?account_name={seller_acc}")
                seller_id = response.json()
                response = await ac.get(f"/bank/account?account_name={buyer_acc}")
                buyer_id = response.json()

                await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": seller_id,
                        "amount": "100",
                        "currency_symbol": btc,
                    },
                )
                await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": buyer_id,
                        "amount": "1000000",
                        "currency_symbol": usd,
                    },
                )

                # Create multiple trades
                for i in range(5):
                    await ac.post(
                        "/market/limit_order",
                        json={
                            "account_id": seller_id,
                            "currency_symbol": btc,
                            "exchange_currency_symbol": usd,
                            "amount": "1",
                            "exchange_amount": "50000",
                        },
                    )
                    await ac.post(
                        "/market/limit_order",
                        json={
                            "account_id": buyer_id,
                            "currency_symbol": usd,
                            "exchange_currency_symbol": btc,
                            "amount": "50000",
                            "exchange_amount": "1",
                        },
                    )

                # Test pagination
                response = await ac.get("/market/trades/all?limit=2&offset=0")
                self.assertEqual(response.status_code, 200)
                result1 = response.json()
                self.assertEqual(len(result1["entries"]), 2)
                self.assertEqual(result1["limit"], 2)
                self.assertEqual(result1["offset"], 0)

                response = await ac.get("/market/trades/all?limit=2&offset=2")
                self.assertEqual(response.status_code, 200)
                result2 = response.json()
                self.assertEqual(len(result2["entries"]), 2)
                self.assertEqual(result2["offset"], 2)

                # Ensure no duplicates
                ids1 = {e["id"] for e in result1["entries"]}
                ids2 = {e["id"] for e in result2["entries"]}
                self.assertEqual(len(ids1 & ids2), 0)

    async def test_price_change_endpoint(self):
        """Test the /market/price_change endpoint."""
        # Generate unique currency symbols and account names to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"
        seller_acc = f"seller_{uuid4().hex[:8]}"
        buyer_acc = f"buyer_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": usd, "currency_desc": "US Dollar"},
                )
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": btc, "currency_desc": "Bitcoin"},
                )

                response = await ac.get("/bank/account?account_name=__bank__")
                bank_id = response.json()
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": usd,
                        "allow": True,
                        "limit": "1000000",
                    },
                )
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": btc,
                        "allow": True,
                        "limit": "1000000",
                    },
                )

                response = await ac.get(f"/bank/account?account_name={seller_acc}")
                seller_id = response.json()
                response = await ac.get(f"/bank/account?account_name={buyer_acc}")
                buyer_id = response.json()

                await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": seller_id,
                        "amount": "10",
                        "currency_symbol": btc,
                    },
                )
                await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": buyer_id,
                        "amount": "1000000",
                        "currency_symbol": usd,
                    },
                )

                # Create a trade
                await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": seller_id,
                        "currency_symbol": btc,
                        "exchange_currency_symbol": usd,
                        "amount": "1",
                        "exchange_amount": "50000",
                    },
                )
                await ac.post(
                    "/market/limit_order",
                    json={
                        "account_id": buyer_id,
                        "currency_symbol": usd,
                        "exchange_currency_symbol": btc,
                        "amount": "50000",
                        "exchange_amount": "1",
                    },
                )

                # Test price_change endpoint
                response = await ac.get(
                    f"/market/price_change?base_symbol={btc}&quote_symbol={usd}"
                )
                self.assertEqual(response.status_code, 200)
                result = response.json()

                self.assertIn("current_price", result)
                self.assertIn("open_price", result)
                self.assertIn("high", result)
                self.assertIn("low", result)
                self.assertIn("change_percent", result)
                self.assertIn("hours", result)

                # Default hours should be 24
                self.assertEqual(result["hours"], 24)

                # Test with custom hours
                response = await ac.get(
                    f"/market/price_change?base_symbol={btc}&quote_symbol={usd}&hours=1"
                )
                self.assertEqual(response.status_code, 200)
                result = response.json()
                self.assertEqual(result["hours"], 1)

    async def test_price_change_no_trades(self):
        """Test price_change endpoint with no trades returns zeros."""
        # Generate unique currency symbols to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": usd, "currency_desc": "US Dollar"},
                )
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": btc, "currency_desc": "Bitcoin"},
                )

                # No trades created - should return zeros
                response = await ac.get(
                    f"/market/price_change?base_symbol={btc}&quote_symbol={usd}"
                )
                self.assertEqual(response.status_code, 200)
                result = response.json()

                self.assertEqual(result["current_price"], "0")
                self.assertEqual(result["open_price"], "0")
                self.assertEqual(result["change_percent"], "0")

    async def test_candlesticks_endpoint(self):
        """Test the /market/candlesticks endpoint returns OHLCV data."""
        # Generate unique currency symbols and account names to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"
        seller_acc = f"seller_{uuid4().hex[:8]}"
        buyer_acc = f"buyer_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": usd, "currency_desc": "US Dollar"},
                )
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": btc, "currency_desc": "Bitcoin"},
                )

                response = await ac.get("/bank/account?account_name=__bank__")
                bank_id = response.json()
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": usd,
                        "allow": True,
                        "limit": "1000000",
                    },
                )
                await ac.put(
                    "/bank/accounts/allow_negative",
                    json={
                        "account_name": "__bank__",
                        "currency_symbol": btc,
                        "allow": True,
                        "limit": "1000000",
                    },
                )

                response = await ac.get(f"/bank/account?account_name={seller_acc}")
                seller_id = response.json()
                response = await ac.get(f"/bank/account?account_name={buyer_acc}")
                buyer_id = response.json()

                await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": seller_id,
                        "amount": "10",
                        "currency_symbol": btc,
                    },
                )
                await ac.post(
                    "/bank/transfer",
                    json={
                        "from_account_id": bank_id,
                        "to_account_id": buyer_id,
                        "amount": "1000000",
                        "currency_symbol": usd,
                    },
                )

                # Create trades
                for i in range(3):
                    await ac.post(
                        "/market/limit_order",
                        json={
                            "account_id": seller_id,
                            "currency_symbol": btc,
                            "exchange_currency_symbol": usd,
                            "amount": "1",
                            "exchange_amount": str(50000 + i * 1000),
                        },
                    )
                    await ac.post(
                        "/market/limit_order",
                        json={
                            "account_id": buyer_id,
                            "currency_symbol": usd,
                            "exchange_currency_symbol": btc,
                            "amount": str(50000 + i * 1000),
                            "exchange_amount": "1",
                        },
                    )

                # Test candlesticks endpoint
                response = await ac.get(
                    f"/market/candlesticks?base_symbol={btc}&quote_symbol={usd}&interval=1h&limit=50"
                )
                self.assertEqual(response.status_code, 200)
                result = response.json()

                self.assertIn("candles", result)
                self.assertIn("interval", result)
                self.assertIn("interval_minutes", result)
                self.assertIn("base_symbol", result)
                self.assertIn("quote_symbol", result)
                self.assertIn("count", result)

                self.assertEqual(result["interval"], "1h")
                self.assertEqual(result["interval_minutes"], 60)
                self.assertEqual(result["base_symbol"], btc)
                self.assertEqual(result["quote_symbol"], usd)

                # Should have at least one candle after trades
                self.assertGreater(len(result["candles"]), 0)

                # Check candle structure
                candle = result["candles"][0]
                self.assertIn("timestamp", candle)
                self.assertIn("open", candle)
                self.assertIn("high", candle)
                self.assertIn("low", candle)
                self.assertIn("close", candle)
                self.assertIn("volume", candle)
                self.assertIn("quote_volume", candle)
                self.assertIn("trade_count", candle)

    async def test_candlesticks_different_intervals(self):
        """Test candlesticks endpoint with different interval values."""
        # Generate unique currency symbols to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": usd, "currency_desc": "US Dollar"},
                )
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": btc, "currency_desc": "Bitcoin"},
                )

                # Test different intervals
                intervals = [
                    ("1m", 1),
                    ("5m", 5),
                    ("15m", 15),
                    ("30m", 30),
                    ("1h", 60),
                    ("4h", 240),
                    ("1d", 1440),
                    ("1w", 10080),
                ]

                for interval, minutes in intervals:
                    response = await ac.get(
                        f"/market/candlesticks?base_symbol={btc}&quote_symbol={usd}&interval={interval}"
                    )
                    self.assertEqual(
                        response.status_code, 200, f"Failed for interval {interval}"
                    )
                    result = response.json()
                    self.assertEqual(result["interval"], interval)
                    self.assertEqual(result["interval_minutes"], minutes)

    async def test_candlesticks_no_trades(self):
        """Test candlesticks endpoint with no trades returns empty candles."""
        # Generate unique currency symbols to avoid collisions
        usd = f"USD_{uuid4().hex[:8]}"
        btc = f"BTC_{uuid4().hex[:8]}"

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Set up admin user via core (avoids group name conflicts)
            admin_fake, admin_token, group_id = await self._setup_admin_user(manager)

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {admin_token}"},
            ) as ac:
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": usd, "currency_desc": "US Dollar"},
                )
                await ac.put(
                    "/bank/currencies/description",
                    json={"currency_symbol": btc, "currency_desc": "Bitcoin"},
                )

                # No trades - should return empty candles
                response = await ac.get(
                    f"/market/candlesticks?base_symbol={btc}&quote_symbol={usd}"
                )
                self.assertEqual(response.status_code, 200)
                result = response.json()

                self.assertEqual(result["candles"], [])
                self.assertEqual(result["count"], 0)


if __name__ == "__main__":
    unittest.main()
