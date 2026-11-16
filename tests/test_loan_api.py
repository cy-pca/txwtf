"""
Tests for the txwtf.api loan endpoints.

Tests cover:
- Loan offer CRUD operations
- Loan acceptance
- Payment processing
- Loan forgiveness
"""

import unittest
from decimal import Decimal
from uuid import uuid4
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core.codes import PermissionGroups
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


class TestLoanAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _setup_test_users_and_bank(self, manager):
        """
        Set up admin user, lender, borrower, currencies, and bank accounts.
        Returns dict with tokens and account info.
        """
        # Generate unique currency symbol to avoid collisions in shared database
        currency_symbol = f"USD_{uuid4().hex[:8]}"

        # Register admin user and make them admin via core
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
            self.assertEqual(response.status_code, 200)
            admin_token = response.json()["token"]

        # Create lender and borrower users
        lender_fake = gen_user()
        borrower_fake = gen_user()

        async with AsyncClient(
            transport=ASGITransport(app=manager.app),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {admin_token}"},
        ) as ac:
            for user_fake in [lender_fake, borrower_fake]:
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
                    "username": lender_fake.username,
                    "password": lender_fake.password,
                },
            )
            self.assertEqual(response.status_code, 200)
            lender_token = response.json()["token"]
            lender_user_id = response.json()["user"]["id"]

            response = await ac.post(
                "/user/login",
                json={
                    "username": borrower_fake.username,
                    "password": borrower_fake.password,
                },
            )
            self.assertEqual(response.status_code, 200)
            borrower_token = response.json()["token"]
            borrower_user_id = response.json()["user"]["id"]

        # Set up currencies
        async with AsyncClient(
            transport=ASGITransport(app=manager.app),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {admin_token}"},
        ) as ac:
            response = await ac.put(
                "/bank/currencies/description",
                json={
                    "currency_symbol": currency_symbol,
                    "currency_desc": "Test Dollar",
                },
            )
            self.assertEqual(response.status_code, 200)

        # Get bank account ID and allow negative
        async with AsyncClient(
            transport=ASGITransport(app=manager.app),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {admin_token}"},
        ) as ac:
            response = await ac.get("/bank/account?account_name=__bank__")
            self.assertEqual(response.status_code, 200)
            bank_acc_id = response.json()

            response = await ac.put(
                "/bank/accounts/allow_negative",
                json={
                    "account_name": "__bank__",
                    "currency_symbol": currency_symbol,
                    "allow": True,
                    "limit": "1000000",
                },
            )
            self.assertEqual(response.status_code, 200)

        # Create user accounts and get their IDs
        async with AsyncClient(
            transport=ASGITransport(app=manager.app),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {lender_token}"},
        ) as ac:
            response = await ac.get(
                f"/bank/account?account_name={lender_fake.username}"
            )
            self.assertEqual(response.status_code, 200)
            lender_acc_id = response.json()

        async with AsyncClient(
            transport=ASGITransport(app=manager.app),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {borrower_token}"},
        ) as ac:
            response = await ac.get(
                f"/bank/account?account_name={borrower_fake.username}"
            )
            self.assertEqual(response.status_code, 200)
            borrower_acc_id = response.json()

        # Transfer funds to lender (so they can offer loans)
        async with AsyncClient(
            transport=ASGITransport(app=manager.app),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {admin_token}"},
        ) as ac:
            response = await ac.post(
                "/bank/transfer",
                json={
                    "from_account_id": bank_acc_id,
                    "to_account_id": lender_acc_id,
                    "amount": "100000.00",
                    "currency_symbol": currency_symbol,
                },
            )
            self.assertEqual(response.status_code, 200)

            # Transfer funds to borrower (so they can make payments)
            response = await ac.post(
                "/bank/transfer",
                json={
                    "from_account_id": bank_acc_id,
                    "to_account_id": borrower_acc_id,
                    "amount": "10000.00",
                    "currency_symbol": currency_symbol,
                },
            )
            self.assertEqual(response.status_code, 200)

        return {
            "admin_token": admin_token,
            "lender_token": lender_token,
            "borrower_token": borrower_token,
            "lender_user_id": lender_user_id,
            "borrower_user_id": borrower_user_id,
            "lender_username": lender_fake.username,
            "borrower_username": borrower_fake.username,
            "currency_symbol": currency_symbol,
        }

    async def test_create_loan_offer(self):
        """Test creating a loan offer via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            ctx = await self._setup_test_users_and_bank(manager)

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['lender_token']}"},
            ) as ac:
                response = await ac.post(
                    "/loan/offer",
                    json={
                        "currency_symbol": ctx["currency_symbol"],
                        "principal_amount": "10000.00",
                        "interest_rate": "0.05",
                        "term_days": 365,
                        "interest_type": 1,
                        "description": "Test loan offer",
                    },
                )
                self.assertEqual(response.status_code, 200)
                offer = response.json()

                self.assertIn("id", offer)
                self.assertEqual(offer["currency_symbol"], ctx["currency_symbol"])
                self.assertEqual(Decimal(offer["principal_amount"]), Decimal("10000"))
                self.assertEqual(Decimal(offer["interest_rate"]), Decimal("0.05"))
                self.assertEqual(offer["term_days"], 365)
                self.assertEqual(offer["status"], "OPEN")

    async def test_list_loan_offers(self):
        """Test listing loan offers via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            ctx = await self._setup_test_users_and_bank(manager)

            # Create some offers
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['lender_token']}"},
            ) as ac:
                for i in range(3):
                    response = await ac.post(
                        "/loan/offer",
                        json={
                            "currency_symbol": ctx["currency_symbol"],
                            "principal_amount": str(1000 * (i + 1)),
                            "interest_rate": "0.05",
                            "term_days": 30,
                        },
                    )
                    self.assertEqual(response.status_code, 200)

            # List offers (filter by currency to only get this test's offers)
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['borrower_token']}"},
            ) as ac:
                response = await ac.get(
                    f"/loan/offers?currency_symbol={ctx['currency_symbol']}"
                )
                self.assertEqual(response.status_code, 200)
                offers = response.json()
                self.assertEqual(len(offers), 3)

    async def test_cancel_loan_offer(self):
        """Test cancelling a loan offer via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            ctx = await self._setup_test_users_and_bank(manager)

            # Create offer
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['lender_token']}"},
            ) as ac:
                response = await ac.post(
                    "/loan/offer",
                    json={
                        "currency_symbol": ctx["currency_symbol"],
                        "principal_amount": "5000.00",
                        "interest_rate": "0.10",
                        "term_days": 90,
                    },
                )
                self.assertEqual(response.status_code, 200)
                offer_id = response.json()["id"]

                # Cancel offer
                response = await ac.request(
                    "DELETE", "/loan/offer", json={"offer_id": offer_id}
                )
                self.assertEqual(response.status_code, 200)
                cancelled = response.json()
                self.assertEqual(cancelled["status"], "CANCELLED")

    async def test_accept_loan_offer(self):
        """Test accepting a loan offer via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            ctx = await self._setup_test_users_and_bank(manager)

            # Create offer as lender
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['lender_token']}"},
            ) as ac:
                response = await ac.post(
                    "/loan/offer",
                    json={
                        "currency_symbol": ctx["currency_symbol"],
                        "principal_amount": "1000.00",
                        "interest_rate": "0.10",
                        "term_days": 30,
                    },
                )
                self.assertEqual(response.status_code, 200)
                offer_id = response.json()["id"]

            # Accept offer as borrower
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['borrower_token']}"},
            ) as ac:
                response = await ac.post(
                    "/loan/accept",
                    json={
                        "offer_id": offer_id,
                    },
                )
                self.assertEqual(response.status_code, 200)
                loan = response.json()

                self.assertIn("id", loan)
                self.assertEqual(loan["status"], "ACTIVE")
                self.assertEqual(Decimal(loan["principal_amount"]), Decimal("1000"))
                self.assertEqual(loan["borrower_user_id"], ctx["borrower_user_id"])
                self.assertEqual(loan["lender_user_id"], ctx["lender_user_id"])

    async def test_get_loan(self):
        """Test getting a loan by ID via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            ctx = await self._setup_test_users_and_bank(manager)

            # Create and accept offer
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['lender_token']}"},
            ) as ac:
                response = await ac.post(
                    "/loan/offer",
                    json={
                        "currency_symbol": ctx["currency_symbol"],
                        "principal_amount": "500.00",
                        "interest_rate": "0.05",
                        "term_days": 30,
                    },
                )
                self.assertEqual(response.status_code, 200)
                offer_id = response.json()["id"]

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['borrower_token']}"},
            ) as ac:
                response = await ac.post("/loan/accept", json={"offer_id": offer_id})
                self.assertEqual(response.status_code, 200)
                loan_id = response.json()["id"]

                # Get loan
                response = await ac.get(f"/loan/?loan_id={loan_id}")
                self.assertEqual(response.status_code, 200)
                loan = response.json()
                self.assertEqual(loan["id"], loan_id)

    async def test_list_loans(self):
        """Test listing loans via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            ctx = await self._setup_test_users_and_bank(manager)

            # Create and accept multiple offers
            for i in range(3):
                async with AsyncClient(
                    transport=ASGITransport(app=manager.app),
                    base_url="http://localhost",
                    headers={"Authorization": f"Bearer {ctx['lender_token']}"},
                ) as ac:
                    response = await ac.post(
                        "/loan/offer",
                        json={
                            "currency_symbol": ctx["currency_symbol"],
                            "principal_amount": str(100 * (i + 1)),
                            "interest_rate": "0.05",
                            "term_days": 30,
                        },
                    )
                    self.assertEqual(response.status_code, 200)
                    offer_id = response.json()["id"]

                async with AsyncClient(
                    transport=ASGITransport(app=manager.app),
                    base_url="http://localhost",
                    headers={"Authorization": f"Bearer {ctx['borrower_token']}"},
                ) as ac:
                    response = await ac.post(
                        "/loan/accept", json={"offer_id": offer_id}
                    )
                    self.assertEqual(response.status_code, 200)

            # List loans as borrower
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['borrower_token']}"},
            ) as ac:
                response = await ac.get("/loan/list?current_user_only=true")
                self.assertEqual(response.status_code, 200)
                loans = response.json()
                self.assertEqual(len(loans), 3)

    async def test_make_payment(self):
        """Test making a loan payment via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            ctx = await self._setup_test_users_and_bank(manager)

            # Create and accept offer
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['lender_token']}"},
            ) as ac:
                response = await ac.post(
                    "/loan/offer",
                    json={
                        "currency_symbol": ctx["currency_symbol"],
                        "principal_amount": "1000.00",
                        "interest_rate": "0",  # No interest for simplicity
                        "term_days": 30,
                    },
                )
                self.assertEqual(response.status_code, 200)
                offer_id = response.json()["id"]

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['borrower_token']}"},
            ) as ac:
                response = await ac.post("/loan/accept", json={"offer_id": offer_id})
                self.assertEqual(response.status_code, 200)
                loan_id = response.json()["id"]

                # Make payment
                response = await ac.post(
                    "/loan/payment", json={"loan_id": loan_id, "amount": "200.00"}
                )
                self.assertEqual(response.status_code, 200)
                payment = response.json()
                self.assertEqual(Decimal(payment["amount"]), Decimal("200"))

    async def test_get_loan_summary(self):
        """Test getting loan summary with payment history via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            ctx = await self._setup_test_users_and_bank(manager)

            # Create and accept offer
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['lender_token']}"},
            ) as ac:
                response = await ac.post(
                    "/loan/offer",
                    json={
                        "currency_symbol": ctx["currency_symbol"],
                        "principal_amount": "500.00",
                        "interest_rate": "0",
                        "term_days": 30,
                    },
                )
                self.assertEqual(response.status_code, 200)
                offer_id = response.json()["id"]

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['borrower_token']}"},
            ) as ac:
                response = await ac.post("/loan/accept", json={"offer_id": offer_id})
                self.assertEqual(response.status_code, 200)
                loan_id = response.json()["id"]

                # Make some payments
                await ac.post(
                    "/loan/payment", json={"loan_id": loan_id, "amount": "100.00"}
                )
                await ac.post(
                    "/loan/payment", json={"loan_id": loan_id, "amount": "150.00"}
                )

                # Get summary
                response = await ac.get(f"/loan/summary?loan_id={loan_id}")
                self.assertEqual(response.status_code, 200)
                summary = response.json()

                self.assertEqual(summary["loan_id"], loan_id)
                self.assertEqual(Decimal(summary["amount_paid"]), Decimal("250"))
                self.assertEqual(len(summary["payments"]), 2)

    async def test_forgive_loan(self):
        """Test forgiving a loan via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            ctx = await self._setup_test_users_and_bank(manager)

            # Create and accept offer
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['lender_token']}"},
            ) as ac:
                response = await ac.post(
                    "/loan/offer",
                    json={
                        "currency_symbol": ctx["currency_symbol"],
                        "principal_amount": "1000.00",
                        "interest_rate": "0.05",
                        "term_days": 30,
                    },
                )
                self.assertEqual(response.status_code, 200)
                offer_id = response.json()["id"]

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['borrower_token']}"},
            ) as ac:
                response = await ac.post("/loan/accept", json={"offer_id": offer_id})
                self.assertEqual(response.status_code, 200)
                loan_id = response.json()["id"]

            # Forgive loan as lender
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['lender_token']}"},
            ) as ac:
                response = await ac.post("/loan/forgive", json={"loan_id": loan_id})
                self.assertEqual(response.status_code, 200)
                loan = response.json()

                self.assertEqual(loan["status"], "PAID_OFF")
                self.assertTrue(loan["forgiven"])

    async def test_full_loan_payoff(self):
        """Test paying off a loan completely via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            ctx = await self._setup_test_users_and_bank(manager)

            # Create and accept offer (no interest)
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['lender_token']}"},
            ) as ac:
                response = await ac.post(
                    "/loan/offer",
                    json={
                        "currency_symbol": ctx["currency_symbol"],
                        "principal_amount": "100.00",
                        "interest_rate": "0",
                        "term_days": 30,
                    },
                )
                self.assertEqual(response.status_code, 200)
                offer_id = response.json()["id"]

            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
                headers={"Authorization": f"Bearer {ctx['borrower_token']}"},
            ) as ac:
                response = await ac.post("/loan/accept", json={"offer_id": offer_id})
                self.assertEqual(response.status_code, 200)
                loan_id = response.json()["id"]

                # Pay off full amount
                response = await ac.post(
                    "/loan/payment", json={"loan_id": loan_id, "amount": "100.00"}
                )
                self.assertEqual(response.status_code, 200)

                # Verify loan is paid off
                response = await ac.get(f"/loan/?loan_id={loan_id}")
                self.assertEqual(response.status_code, 200)
                loan = response.json()
                self.assertEqual(loan["status"], "PAID_OFF")


if __name__ == "__main__":
    unittest.main()
