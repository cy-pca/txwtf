"""HTTP-level tests for the billing / admin-billing FastAPI routers.

These tests exercise the user-facing flow end-to-end except for the
Square-mediated payment leg, which is mocked out by injecting a fake
:class:`SquareClient` into ``txwtf.api.billing.SquareClient`` so we do
not need a real Square sandbox to run.
"""

from __future__ import annotations

import unittest
import uuid
from decimal import Decimal
from typing import Any, Dict, List

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import (
    add_group_permission,
    add_user_to_group,
    gen_user,
    get_or_create_admin_group,
    register_user,
)
from txwtf.core.bank import Bank
from txwtf.core.codes import PermissionCode, PermissionGroups
from txwtf.core.db import get_session
from txwtf.core.errors import GroupError, PermissionError as TxwtfPermissionError
from txwtf.core.scrip import SCRIP_SYMBOL, ensure_scrip_currency, mint_scrip

# ---------------------------------------------------------------------------
# Fake Square client used by the /pay test
# ---------------------------------------------------------------------------


class _FakeSquareClient:
    def __init__(self, cfg):
        self.cfg = cfg
        self._calls: List[Dict[str, Any]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def list_locations(self):
        return {"locations": [{"id": "L1", "name": "Test Loc"}]}

    async def create_payment(self, **kwargs):
        self._calls.append(("create_payment", kwargs))
        return {
            "payment": {
                "id": "sq-pay-" + uuid.uuid4().hex[:8],
                "status": "COMPLETED",
                "amount_money": {
                    "amount": kwargs["amount_cents"],
                    "currency": kwargs["currency"],
                },
                "receipt_url": "https://example.test/receipt",
            }
        }

    async def refund_payment(self, **kwargs):
        self._calls.append(("refund_payment", kwargs))
        return {
            "refund": {
                "id": "sq-rf-" + uuid.uuid4().hex[:8],
                "status": "COMPLETED",
                "amount_money": {
                    "amount": kwargs["amount_cents"],
                    "currency": kwargs["currency"],
                },
            }
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _make_admin(session, user_id):
    g = await get_or_create_admin_group(session)
    try:
        await add_user_to_group(session, g.id, user_id, do_commit=False)
        await session.commit()
    except GroupError:
        pass
    return g


async def _seed_square_settings(session):
    from txwtf.core import set_setting

    await set_setting(session, "square", "application_id", "app-test")
    await set_setting(session, "square", "access_token", "tok-test")
    await set_setting(session, "square", "location_id", "loc-test")
    await set_setting(session, "square", "webhook_signature_key", "wh-key")
    await set_setting(session, "square", "environment", "sandbox")


# ---------------------------------------------------------------------------
# Test cases
# ---------------------------------------------------------------------------


class TestBillingAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, ac, *, admin: bool = False):
        fake = gen_user()
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                fake.username,
                fake.password,
                fake.password,
                fake.name,
                fake.email,
                add_user_to_default_group=True,
            )
            if admin:
                await _make_admin(session, user.id)
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user, resp.json()["token"]

    # ------------------------------------------------------------------
    # Scrip balance
    # ------------------------------------------------------------------

    async def test_scrip_balance_zero_for_new_user(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac)
                resp = await ac.get(
                    "/billing/scrip/balance",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["symbol"], SCRIP_SYMBOL)
                self.assertEqual(Decimal(body["balance"]), Decimal("0"))
                self.assertEqual(body["cents_equivalent"], 0)

    async def test_scrip_balance_reports_minted_amount(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                async with get_session(self._app._engine) as session:
                    # Make this test order-independent by pinning the rate.
                    from txwtf.core import set_setting

                    await set_setting(session, "scrip", "cents_per_scrip", "100")
                    await ensure_scrip_currency(session)
                    await mint_scrip(
                        session,
                        user_id=user.id,
                        amount=Decimal("25"),
                        reason="test_seed",
                    )
                    await session.commit()
                resp = await ac.get(
                    "/billing/scrip/balance",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(Decimal(body["balance"]), Decimal("25"))
                # Default rate is 100 cents per scrip.
                self.assertEqual(body["cents_equivalent"], 25 * 100)

    # ------------------------------------------------------------------
    # SKUs
    # ------------------------------------------------------------------

    async def test_admin_can_create_sku_and_user_sees_it(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _admin, admin_token = await self._register_and_login(ac, admin=True)
                _user, user_token = await self._register_and_login(ac)

                resp = await ac.put(
                    "/admin/billing/skus/scrip-pack-5usd",
                    json={
                        "code": "scrip-pack-5usd",
                        "kind": "scrip_pack",
                        "name": "$5 Scrip Pack",
                        "price_cents": 500,
                        "currency": "USD",
                        "scrip_amount": "5",
                        "enabled": True,
                    },
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["code"], "scrip-pack-5usd")

                resp = await ac.get(
                    "/billing/skus",
                    headers={"Authorization": f"Bearer {user_token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                codes = [s["code"] for s in resp.json()["skus"]]
                self.assertIn("scrip-pack-5usd", codes)

    # ------------------------------------------------------------------
    # Orders + Square-mediated pay flow
    # ------------------------------------------------------------------

    async def test_create_order_and_pay_credits_scrip(self):
        # Patch SquareClient in both billing routers so we don't hit the network
        from txwtf.api import billing as billing_mod

        original = billing_mod.SquareClient
        billing_mod.SquareClient = _FakeSquareClient
        try:
            async with LifespanManager(
                self._app, startup_timeout=30, shutdown_timeout=60
            ) as manager:
                async with AsyncClient(
                    transport=ASGITransport(app=manager.app),
                    base_url="http://localhost",
                ) as ac:
                    _admin, admin_token = await self._register_and_login(ac, admin=True)
                    user, user_token = await self._register_and_login(ac)

                    # Seed Square config + a scrip-pack SKU
                    async with get_session(self._app._engine) as session:
                        await _seed_square_settings(session)
                        await session.commit()

                    resp = await ac.put(
                        "/admin/billing/skus/scrip-pack-5usd",
                        json={
                            "code": "scrip-pack-5usd",
                            "kind": "scrip_pack",
                            "name": "$5 Scrip Pack",
                            "price_cents": 500,
                            "currency": "USD",
                            "scrip_amount": "5",
                            "enabled": True,
                        },
                        headers={"Authorization": f"Bearer {admin_token}"},
                    )
                    self.assertEqual(resp.status_code, 200, resp.text)

                    resp = await ac.post(
                        "/billing/orders",
                        json={"sku_code": "scrip-pack-5usd"},
                        headers={"Authorization": f"Bearer {user_token}"},
                    )
                    self.assertEqual(resp.status_code, 201, resp.text)
                    order = resp.json()
                    self.assertEqual(order["status"], "draft")

                    resp = await ac.post(
                        f"/billing/orders/{order['id']}/pay",
                        json={"source_id": "cnon:fake-source"},
                        headers={"Authorization": f"Bearer {user_token}"},
                    )
                    self.assertEqual(resp.status_code, 200, resp.text)
                    body = resp.json()
                    self.assertTrue(body["square_payment_id"].startswith("sq-pay-"))
                    self.assertIn(body["order"]["status"], ("paid", "credited"))

                    # Scrip should have been credited to the user.
                    resp = await ac.get(
                        "/billing/scrip/balance",
                        headers={"Authorization": f"Bearer {user_token}"},
                    )
                    self.assertEqual(resp.status_code, 200, resp.text)
                    self.assertEqual(Decimal(resp.json()["balance"]), Decimal("5"))
        finally:
            billing_mod.SquareClient = original

    # ------------------------------------------------------------------
    # Quota contracts
    # ------------------------------------------------------------------

    async def test_create_and_cancel_quota_contract(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _admin, admin_token = await self._register_and_login(ac, admin=True)
                _user, user_token = await self._register_and_login(ac)

                resp = await ac.put(
                    "/admin/billing/skus/mailbox-daily",
                    json={
                        "code": "mailbox-daily",
                        "kind": "quota_mailbox",
                        "name": "Daily Mailbox Quota",
                        "currency": "USD",
                        "daily_scrip_cost": "5",
                        "enabled": True,
                    },
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)

                resp = await ac.post(
                    "/billing/contracts",
                    json={"sku_code": "mailbox-daily"},
                    headers={"Authorization": f"Bearer {user_token}"},
                )
                self.assertEqual(resp.status_code, 201, resp.text)
                contract = resp.json()
                self.assertEqual(Decimal(contract["daily_scrip_cost"]), Decimal("5"))
                self.assertEqual(contract["status"], "active")

                resp = await ac.post(
                    f"/billing/contracts/{contract['id']}/cancel",
                    headers={"Authorization": f"Bearer {user_token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["status"], "cancelled")

                resp = await ac.get(
                    "/billing/contracts",
                    headers={"Authorization": f"Bearer {user_token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                statuses = [c["status"] for c in resp.json()["contracts"]]
                self.assertIn("cancelled", statuses)

    # ------------------------------------------------------------------
    # Admin scrip rate
    # ------------------------------------------------------------------

    async def test_admin_can_update_scrip_rate(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _admin, admin_token = await self._register_and_login(ac, admin=True)
                resp = await ac.put(
                    "/admin/billing/scrip-rate",
                    json={"cents_per_scrip": 250, "grace_days": 7},
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["cents_per_scrip"], 250)
                self.assertEqual(body["grace_days"], 7)

                resp = await ac.get(
                    "/admin/billing/scrip-rate",
                    headers={"Authorization": f"Bearer {admin_token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["cents_per_scrip"], 250)

    async def test_non_admin_cannot_modify_skus(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                # Burn user id 1 first. register_user promotes the genuine
                # first user to instance super-admin (txwtf/core/__init__.py),
                # and this suite does not reset the database, so whether the
                # user below is an ordinary account depends entirely on some
                # earlier test having consumed id 1. Run this test first -- as
                # xdist may schedule it -- and the "non-admin" is an admin, the
                # PUT returns 200, and the test fails. It asserts the opposite
                # of what it claims without this line. Same pattern as
                # tests/test_admin_oidc_api.py::test_ordinary_user_is_refused.
                await self._register_and_login(ac)
                _user, token = await self._register_and_login(ac)
                resp = await ac.put(
                    "/admin/billing/skus/should-fail",
                    json={
                        "code": "should-fail",
                        "kind": "scrip_pack",
                        "name": "X",
                        "price_cents": 100,
                        "scrip_amount": "1",
                    },
                    headers={"Authorization": f"Bearer {token}"},
                )
                # PermissionError -> map_txwtf_errors returns 403
                self.assertIn(resp.status_code, (401, 403))


if __name__ == "__main__":
    unittest.main()
