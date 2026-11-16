"""
Tests for the platform treasury & monetization/fee settings
(POST_TYPES feature 15).

Covers:
- ``__treasury__`` account is seeded on startup; balance reads as 0.
- Monetization settings defaults are seeded and readable.
- Updating fee/revenue-share/interval/default-monetized settings.
- Validation of out-of-range fee values.
- Revenue breakdown over a window (zeroed when there's no activity).
- Permission enforcement (regular users get 403).
- Core helpers: get_treasury_balance / get_platform_fee_percent.
"""

from contextlib import asynccontextmanager
from decimal import Decimal
import unittest
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI

from txwtf.api import create_app
from txwtf.core.db import get_session
from txwtf.core import (
    gen_user,
    register_user,
    get_or_create_admin_group,
    add_user_to_group,
)
from txwtf.core.errors import GroupError
from txwtf.core.scrip import (
    get_treasury_balance,
    get_platform_fee_percent,
    get_monetization_settings,
    MONETIZATION_SETTINGS_DEFAULTS,
)
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestTreasuryAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for the treasury / monetization admin endpoints."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _create_admin_user(self, manager):
        """Register an admin user (admin group has BillingAdmin) and return headers."""
        fakeuser = gen_user()
        username = f"{fakeuser.username[:20]}_{uuid4().hex[:8]}"
        email = f"{uuid4().hex[:8]}_{fakeuser.email}"

        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                username,
                fakeuser.password,
                fakeuser.password,
                fakeuser.name,
                email,
                add_user_to_default_group=False,
            )
            user_id = user.id

        async with get_session(self._app._engine) as session:
            admin_group = await get_or_create_admin_group(session)
            try:
                await add_user_to_group(session, admin_group.id, user_id)
            except GroupError:
                pass

        async with get_client(manager.app) as ac:
            resp = await ac.post(
                "/user/login",
                json={"username": username, "password": fakeuser.password},
            )
            assert resp.status_code == 200, resp.text
            token = resp.json()["token"]
        return {"Authorization": f"Bearer {token}"}

    async def _create_regular_user(self, manager):
        """Register a non-admin user and return auth headers.

        User id=1 is automatically an admin, so we first register a throwaway
        user to consume that slot, then register the real (non-admin) user.
        """
        async with get_session(self._app._engine) as session:
            first = gen_user()
            await register_user(
                session,
                f"{first.username[:18]}_{uuid4().hex[:8]}",
                first.password,
                first.password,
                first.name,
                f"{uuid4().hex[:8]}_{first.email}",
                add_user_to_default_group=False,
            )

        fakeuser = gen_user()
        username = f"{fakeuser.username[:20]}_{uuid4().hex[:8]}"
        email = f"{uuid4().hex[:8]}_{fakeuser.email}"
        async with get_client(manager.app) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": email,
                    "add_user_to_default_group": True,
                },
            )
            assert reg.status_code == 200, reg.text
            login = await ac.post(
                "/user/login",
                json={"username": username, "password": fakeuser.password},
            )
            assert login.status_code == 200, login.text
            token = login.json()["token"]
        return {"Authorization": f"Bearer {token}"}

    async def test_treasury_balance_starts_zero(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._create_admin_user(manager)
            async with get_client(manager.app, headers) as ac:
                resp = await ac.get("/admin/billing/treasury/balance")
                self.assertEqual(resp.status_code, 200, resp.text)
                data = resp.json()
                self.assertEqual(Decimal(data["balance"]), Decimal("0"))
                self.assertEqual(data["cents_equivalent"], 0)

    async def test_default_monetization_settings_seeded(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._create_admin_user(manager)
            async with get_client(manager.app, headers) as ac:
                resp = await ac.get("/admin/billing/treasury/settings")
                self.assertEqual(resp.status_code, 200, resp.text)
                settings = resp.json()["settings"]
                self.assertEqual(settings["platform_tip_fee_percent"], "0.0")
                self.assertEqual(settings["platform_unlock_fee_percent"], "0.0")
                self.assertEqual(settings["platform_dm_unlock_fee_percent"], "0.0")
                self.assertEqual(settings["revenue_share_percent"], "0.20")
                self.assertEqual(settings["revenue_share_interval_hours"], "24")
                self.assertEqual(settings["default_monetized"], "false")

    async def test_update_monetization_settings(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._create_admin_user(manager)
            async with get_client(manager.app, headers) as ac:
                resp = await ac.put(
                    "/admin/billing/treasury/settings",
                    json={
                        "platform_tip_fee_percent": "0.05",
                        "platform_unlock_fee_percent": "0.1",
                        "revenue_share_percent": "0.30",
                        "revenue_share_interval_hours": 48,
                        "default_monetized": True,
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                settings = resp.json()["settings"]
                self.assertEqual(settings["platform_tip_fee_percent"], "0.05")
                self.assertEqual(settings["platform_unlock_fee_percent"], "0.1")
                self.assertEqual(settings["revenue_share_percent"], "0.30")
                self.assertEqual(settings["revenue_share_interval_hours"], "48")
                self.assertEqual(settings["default_monetized"], "true")

                # Persisted: re-read returns the same values.
                resp2 = await ac.get("/admin/billing/treasury/settings")
                self.assertEqual(resp2.status_code, 200, resp2.text)
                self.assertEqual(
                    resp2.json()["settings"]["platform_tip_fee_percent"], "0.05"
                )

            # Core fee getter reflects the persisted change.
            async with get_session(self._app._engine) as session:
                tip_fee = await get_platform_fee_percent(session, "tip")
                self.assertEqual(tip_fee, Decimal("0.05"))

    async def test_update_rejects_out_of_range_fee(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._create_admin_user(manager)
            async with get_client(manager.app, headers) as ac:
                resp = await ac.put(
                    "/admin/billing/treasury/settings",
                    json={"platform_tip_fee_percent": "0.9"},
                )
                self.assertEqual(resp.status_code, 400, resp.text)

    async def test_revenue_breakdown_zero_when_idle(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._create_admin_user(manager)
            async with get_client(manager.app, headers) as ac:
                resp = await ac.get("/admin/billing/treasury/revenue?hours=720")
                self.assertEqual(resp.status_code, 200, resp.text)
                data = resp.json()
                self.assertEqual(data["hours"], 720)
                self.assertEqual(Decimal(data["tip_fees"]), Decimal("0"))
                self.assertEqual(Decimal(data["unlock_fees"]), Decimal("0"))
                self.assertEqual(Decimal(data["dm_unlock_fees"]), Decimal("0"))
                self.assertEqual(Decimal(data["promotions"]), Decimal("0"))
                self.assertEqual(Decimal(data["total"]), Decimal("0"))

    async def test_revenue_window_validation(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._create_admin_user(manager)
            async with get_client(manager.app, headers) as ac:
                resp = await ac.get("/admin/billing/treasury/revenue?hours=0")
                self.assertEqual(resp.status_code, 400, resp.text)

    async def test_regular_user_forbidden(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._create_regular_user(manager)
            async with get_client(manager.app, headers) as ac:
                for path in (
                    "/admin/billing/treasury/balance",
                    "/admin/billing/treasury/revenue",
                    "/admin/billing/treasury/settings",
                ):
                    resp = await ac.get(path)
                    self.assertIn(resp.status_code, (401, 403), f"{path}: {resp.text}")

                resp = await ac.put(
                    "/admin/billing/treasury/settings",
                    json={"platform_tip_fee_percent": "0.05"},
                )
                self.assertIn(resp.status_code, (401, 403), resp.text)

    async def test_core_treasury_and_settings_after_startup(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_session(self._app._engine) as session:
                bal = await get_treasury_balance(session)
                self.assertEqual(bal, Decimal("0"))

                settings = await get_monetization_settings(session)
                for key in MONETIZATION_SETTINGS_DEFAULTS:
                    self.assertIn(key, settings)


if __name__ == "__main__":
    unittest.main()
