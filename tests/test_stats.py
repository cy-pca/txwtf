"""
Tests for the txwtf statistics module.

Tests cover:
- Core stats functions (get_exchange_stats, get_transfer_stats, etc.)
- Stats API endpoints
- Background job manager
- Request logging middleware
- Permission-based access control
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest
import json
import uuid

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI

from txwtf.api import create_app
from txwtf.core.codes import PermissionCode, PermissionGroups
from txwtf.core.db import get_session, get_engine, init_db
from txwtf.core.model import (
    ExchangeLog,
    LedgerEntry,
    SystemLog,
    RequestLog,
    CachedStatistic,
    Currency,
    BankAccount,
)
from txwtf.core.stats import (
    get_exchange_stats,
    get_transfer_stats,
    get_api_stats,
    get_user_stats,
    get_cached_stat,
    set_cached_stat,
    compute_all_stats,
)
from txwtf.core.jobs import StatsJobManager
from txwtf.core import (
    gen_user,
    register_user,
    get_or_create_admin_group,
    create_group,
    add_user_to_group,
    add_group_permission,
)
from txwtf.core.errors import GroupError, PermissionError


@asynccontextmanager
async def get_client(app: FastAPI, headers={}):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestStatsCore(unittest.IsolatedAsyncioTestCase):
    """Test core statistics functions."""

    async def asyncSetUp(self):
        self.engine = get_engine("sqlite+aiosqlite://")
        await init_db(self.engine)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_get_cached_stat_not_found(self):
        """Test getting a non-existent cached stat returns None."""
        async with get_session(self.engine) as session:
            result = await get_cached_stat(session, "test", "nonexistent")
            self.assertIsNone(result)

    async def test_set_and_get_cached_stat(self):
        """Test setting and retrieving a cached stat."""
        async with get_session(self.engine) as session:
            # Set a stat
            stat = await set_cached_stat(
                session,
                category="test",
                stat_key="my_stat",
                numeric_value=Decimal("42.5"),
                ttl_seconds=3600,
            )
            self.assertIsNotNone(stat.id)
            self.assertEqual(stat.category, "test")
            self.assertEqual(stat.stat_key, "my_stat")
            self.assertEqual(stat.numeric_value, Decimal("42.5"))

        # Retrieve it
        async with get_session(self.engine) as session:
            result = await get_cached_stat(session, "test", "my_stat")
            self.assertIsNotNone(result)
            self.assertEqual(result.numeric_value, Decimal("42.5"))

    async def test_set_cached_stat_with_json(self):
        """Test setting a cached stat with JSON value."""
        async with get_session(self.engine) as session:
            data = {"items": [1, 2, 3], "name": "test"}
            stat = await set_cached_stat(
                session,
                category="test",
                stat_key="json_stat",
                json_value=data,
                ttl_seconds=3600,
            )
            self.assertIsNotNone(stat.json_value)

        # Retrieve and parse JSON
        async with get_session(self.engine) as session:
            result = await get_cached_stat(session, "test", "json_stat")
            parsed = json.loads(result.json_value)
            self.assertEqual(parsed["items"], [1, 2, 3])
            self.assertEqual(parsed["name"], "test")

    async def test_get_exchange_stats_empty(self):
        """Test exchange stats with no data."""
        async with get_session(self.engine) as session:
            stats = await get_exchange_stats(session, hours=24, use_cache=False)
            self.assertEqual(stats["total_trades"], 0)
            self.assertEqual(stats["total_volume"], 0)
            self.assertEqual(stats["volume_by_pair"], [])

    async def test_get_transfer_stats_empty(self):
        """Test transfer stats with no data."""
        async with get_session(self.engine) as session:
            stats = await get_transfer_stats(session, hours=24, use_cache=False)
            self.assertEqual(stats["total_transfers"], 0)
            self.assertEqual(stats["total_volume"], 0)
            self.assertEqual(stats["volume_by_currency"], [])

    async def test_get_api_stats_empty(self):
        """Test API stats with no data."""
        async with get_session(self.engine) as session:
            stats = await get_api_stats(session, hours=24, use_cache=False)
            self.assertEqual(stats["total_requests"], 0)
            self.assertEqual(stats["avg_response_time_ms"], 0)
            self.assertEqual(stats["unique_hosts"], 0)

    async def test_get_user_stats_empty(self):
        """Test user stats with no data."""
        async with get_session(self.engine) as session:
            stats = await get_user_stats(session, hours=24, use_cache=False)
            self.assertEqual(stats["total_users"], 0)
            self.assertEqual(stats["new_users"], 0)
            self.assertEqual(stats["active_sessions"], 0)


class TestStatsWithData(unittest.IsolatedAsyncioTestCase):
    """Test statistics with sample data."""

    async def asyncSetUp(self):
        self.engine = get_engine("sqlite+aiosqlite://")
        await init_db(self.engine)

        # Create sample data using register_user
        # Generate fake user data
        user_fake = gen_user()

        # Register user (first user becomes admin)
        async with get_session(self.engine) as session:
            user = await register_user(
                session,
                user_fake.username,
                user_fake.password,
                user_fake.password,
                user_fake.name,
                user_fake.email,
                add_user_to_default_group=False,
            )
            self.user_id = user.id

        async with get_session(self.engine) as session:
            # Create currencies
            currency1 = Currency(symbol="USD", description="US Dollar")
            currency2 = Currency(symbol="BTC", description="Bitcoin")
            session.add(currency1)
            session.add(currency2)
            await session.commit()
            await session.refresh(currency1)
            await session.refresh(currency2)
            self.currency1_id = currency1.id
            self.currency2_id = currency2.id

            # Create bank account
            account = BankAccount(user_id=self.user_id)
            session.add(account)
            await session.commit()
            await session.refresh(account)
            self.account_id = account.id

            # Create exchange logs
            now = datetime.now(timezone.utc)
            for i in range(5):
                log = ExchangeLog(
                    timestamp=now - timedelta(hours=i),
                    from_account_id=account.id,
                    to_account_id=account.id,
                    from_currency_id=currency1.id,
                    to_currency_id=currency2.id,
                    from_amount=Decimal("100.0"),
                    to_amount=Decimal("0.005"),
                    exchange_rate=Decimal("0.00005"),
                )
                session.add(log)

            # Create ledger entries (transfers)
            for i in range(10):
                entry = LedgerEntry(
                    timestamp=now - timedelta(hours=i),
                    account_id=account.id,
                    currency_id=currency1.id,
                    is_credit=True,
                    amount=Decimal("50.0"),
                )
                session.add(entry)

            # Create request logs
            for i in range(20):
                req = RequestLog(
                    timestamp=now - timedelta(hours=i % 24),
                    endpoint="/user/info",
                    method="GET",
                    status_code=200,
                    response_time_ms=float(10 + i),
                    user_id=user.id,
                    remote_addr="127.0.0.1",
                )
                session.add(req)

            await session.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_get_exchange_stats_with_data(self):
        """Test exchange stats with sample data."""
        async with get_session(self.engine) as session:
            stats = await get_exchange_stats(session, hours=24, use_cache=False)
            self.assertEqual(stats["total_trades"], 5)
            self.assertEqual(stats["total_volume"], 500.0)  # 5 trades x 100
            self.assertEqual(len(stats["volume_by_pair"]), 1)
            self.assertEqual(stats["volume_by_pair"][0]["trade_count"], 5)

    async def test_get_transfer_stats_with_data(self):
        """Test transfer stats with sample data."""
        async with get_session(self.engine) as session:
            stats = await get_transfer_stats(session, hours=24, use_cache=False)
            self.assertEqual(stats["total_transfers"], 10)
            self.assertEqual(stats["total_volume"], 500.0)  # 10 transfers x 50
            self.assertEqual(len(stats["volume_by_currency"]), 1)

    async def test_get_api_stats_with_data(self):
        """Test API stats with sample data."""
        async with get_session(self.engine) as session:
            stats = await get_api_stats(session, hours=24, use_cache=False)
            self.assertEqual(stats["total_requests"], 20)
            self.assertGreater(stats["avg_response_time_ms"], 0)
            self.assertEqual(stats["unique_hosts"], 1)

    async def test_compute_all_stats(self):
        """Test computing all stats at once."""
        async with get_session(self.engine) as session:
            results = await compute_all_stats(session, hours_list=[24])
            self.assertIn("exchange_24h", results)
            self.assertIn("transfer_24h", results)
            self.assertIn("api_24h", results)
            self.assertIn("user_24h", results)


class TestStatsJobManager(unittest.IsolatedAsyncioTestCase):
    """Test the background stats job manager."""

    async def asyncSetUp(self):
        self.engine = get_engine("sqlite+aiosqlite://")
        await init_db(self.engine)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_job_manager_creation(self):
        """Test creating a job manager."""
        manager = StatsJobManager(self.engine, interval_seconds=60)
        self.assertEqual(manager.interval_seconds, 60)
        self.assertEqual(manager.hours_list, [1, 24, 168])
        self.assertFalse(manager.is_running)

    async def test_job_manager_run_once(self):
        """Test running stats computation once."""
        manager = StatsJobManager(self.engine, interval_seconds=60)

        # Should not raise
        await manager.run_once()

        # Check that stats were cached
        async with get_session(self.engine) as session:
            cached = await get_cached_stat(session, "exchange", "summary_24h")
            self.assertIsNotNone(cached)


class TestStatsAPI(unittest.IsolatedAsyncioTestCase):
    """Test the statistics API endpoints with permission-based access control."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _setup_users_and_permissions(self, manager):
        """Create test users with different permission levels using register_user and API.

        Following the pattern from test_loan_api.py:
        1. Register first user via core register_user (becomes admin)
        2. Login to get token
        3. Create groups/users via API
        """
        # Generate fake user data
        admin_fake = gen_user()
        exchange_fake = gen_user()
        basic_fake = gen_user()

        engine = self._app._engine

        # Register admin user and explicitly make them an admin
        async with get_session(engine) as session:
            admin_user = await register_user(
                session,
                admin_fake.username,
                admin_fake.password,
                admin_fake.password,
                admin_fake.name,
                admin_fake.email,
                add_user_to_default_group=False,
            )
            admin_user_id = admin_user.id
            # Make this user an admin via core
            admin_group = await get_or_create_admin_group(session)
            try:
                await add_user_to_group(session, admin_group.id, admin_user_id)
            except GroupError:
                pass  # Already in group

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
            assert response.status_code == 200, f"Admin login failed: {response.text}"
            admin_token = response.json()["token"]

        # Generate unique suffixes for group names to avoid conflicts
        unique_suffix = uuid.uuid4().hex[:8]

        # Create stats_admin group with all stats permissions
        async with AsyncClient(
            transport=ASGITransport(app=manager.app),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {admin_token}"},
        ) as ac:
            response = await ac.post(
                "/group/",
                json={
                    "group_name": f"stats_admins_{unique_suffix}",
                    "description": "Stats Admin group",
                    "permissions": [
                        PermissionCode.StatsExchangeView,
                        PermissionCode.StatsTransferView,
                        PermissionCode.StatsApiView,
                        PermissionCode.StatsUserView,
                    ],
                    "add_creator_to_group": True,
                },
            )
            assert (
                response.status_code == 200
            ), f"Group creation failed: {response.text}"
            admin_group_id = response.json()["id"]

        # Create exchange viewer group
        async with AsyncClient(
            transport=ASGITransport(app=manager.app),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {admin_token}"},
        ) as ac:
            response = await ac.post(
                "/group/",
                json={
                    "group_name": f"exchange_viewers_{unique_suffix}",
                    "description": "Exchange viewers group",
                    "permissions": [PermissionCode.StatsExchangeView],
                    "add_creator_to_group": False,
                },
            )
            assert (
                response.status_code == 200
            ), f"Exchange group creation failed: {response.text}"
            exchange_group_id = response.json()["id"]

        # Create basic group (no stats permissions)
        async with AsyncClient(
            transport=ASGITransport(app=manager.app),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {admin_token}"},
        ) as ac:
            response = await ac.post(
                "/group/",
                json={
                    "group_name": f"basic_users_{unique_suffix}",
                    "description": "Basic users group",
                    "permissions": [],
                    "add_creator_to_group": False,
                },
            )
            assert (
                response.status_code == 200
            ), f"Basic group creation failed: {response.text}"
            basic_group_id = response.json()["id"]

        # Register exchange and basic users directly via core helpers to avoid API race conditions
        async with get_session(engine) as session:
            exchange_user = await register_user(
                session,
                exchange_fake.username,
                exchange_fake.password,
                exchange_fake.password,
                exchange_fake.name,
                exchange_fake.email,
                add_user_to_default_group=False,
            )
            basic_user = await register_user(
                session,
                basic_fake.username,
                basic_fake.password,
                basic_fake.password,
                basic_fake.name,
                basic_fake.email,
                add_user_to_default_group=False,
            )
            exchange_user_id = exchange_user.id
            basic_user_id = basic_user.id

        # Add the users to their groups via API (still exercising the endpoints)
        async with AsyncClient(
            transport=ASGITransport(app=manager.app),
            base_url="http://localhost",
            headers={"Authorization": f"Bearer {admin_token}"},
        ) as ac:
            response = await ac.post(
                "/group/user",
                json={
                    "group_id": exchange_group_id,
                    "user_id": exchange_user_id,
                },
            )
            assert (
                response.status_code == 200
            ), f"Add to exchange group failed: {response.text}"

            response = await ac.post(
                "/group/user",
                json={
                    "group_id": basic_group_id,
                    "user_id": basic_user_id,
                },
            )
            assert (
                response.status_code == 200
            ), f"Add to basic group failed: {response.text}"

        return {
            "admin": {
                "username": admin_fake.username,
                "password": admin_fake.password,
                "id": admin_user_id,
            },
            "exchange": {
                "username": exchange_fake.username,
                "password": exchange_fake.password,
                "id": exchange_user_id,
            },
            "basic": {
                "username": basic_fake.username,
                "password": basic_fake.password,
                "id": basic_user_id,
            },
        }

    async def _login_user(self, client, username, password):
        """Login and return the token."""
        response = await client.post(
            "/user/login",
            json={
                "username": username,
                "password": password,
            },
        )
        if response.status_code == 200:
            return response.json()["token"]
        return None

    async def test_exchange_stats_unauthorized(self):
        """Test exchange stats without authentication returns 401."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                response = await ac.get("/stats/exchange")
                # Without Bearer token, expect 401 or 403
                self.assertIn(response.status_code, [401, 403])

    async def test_exchange_stats_authorized(self):
        """Test exchange stats with valid token and permissions."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            users = await self._setup_users_and_permissions(manager)

            async with get_client(manager.app) as ac:
                token = await self._login_user(
                    ac, users["admin"]["username"], users["admin"]["password"]
                )
                self.assertIsNotNone(token, "Login should succeed")

                # Make authorized request
                headers = {"Authorization": f"Bearer {token}"}
                response = await ac.get("/stats/exchange", headers=headers)
                self.assertEqual(response.status_code, 200)

                data = response.json()
                self.assertIn("total_trades", data)
                self.assertIn("total_volume", data)

    async def test_exchange_stats_partial_permission(self):
        """Test user with exchange permission can access exchange stats."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            users = await self._setup_users_and_permissions(manager)

            async with get_client(manager.app) as ac:
                token = await self._login_user(
                    ac, users["exchange"]["username"], users["exchange"]["password"]
                )
                self.assertIsNotNone(token, "Login should succeed")

                headers = {"Authorization": f"Bearer {token}"}

                # Exchange stats should work
                response = await ac.get("/stats/exchange", headers=headers)
                self.assertEqual(response.status_code, 200)

                # Transfer stats should fail (no permission)
                response = await ac.get("/stats/transfer", headers=headers)
                self.assertIn(response.status_code, [401, 403])

    async def test_transfer_stats_authorized(self):
        """Test transfer stats with valid token and permissions."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            users = await self._setup_users_and_permissions(manager)

            async with get_client(manager.app) as ac:
                token = await self._login_user(
                    ac, users["admin"]["username"], users["admin"]["password"]
                )
                self.assertIsNotNone(token, "Login should succeed")

                headers = {"Authorization": f"Bearer {token}"}
                response = await ac.get("/stats/transfer", headers=headers)
                self.assertEqual(response.status_code, 200)

                data = response.json()
                self.assertIn("total_transfers", data)
                self.assertIn("total_volume", data)

    async def test_api_stats_authorized(self):
        """Test API stats with valid token and permissions."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            users = await self._setup_users_and_permissions(manager)

            async with get_client(manager.app) as ac:
                token = await self._login_user(
                    ac, users["admin"]["username"], users["admin"]["password"]
                )
                self.assertIsNotNone(token, "Login should succeed")

                headers = {"Authorization": f"Bearer {token}"}
                response = await ac.get("/stats/api", headers=headers)
                self.assertEqual(response.status_code, 200)

                data = response.json()
                self.assertIn("total_requests", data)
                self.assertIn("avg_response_time_ms", data)

    async def test_user_stats_authorized(self):
        """Test user stats with valid token and permissions."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            users = await self._setup_users_and_permissions(manager)

            async with get_client(manager.app) as ac:
                token = await self._login_user(
                    ac, users["admin"]["username"], users["admin"]["password"]
                )
                self.assertIsNotNone(token, "Login should succeed")

                headers = {"Authorization": f"Bearer {token}"}
                response = await ac.get("/stats/user", headers=headers)
                self.assertEqual(response.status_code, 200)

                data = response.json()
                self.assertIn("total_users", data)

    async def test_user_detail_stats_authorized(self):
        """Test user detail stats with valid token and permissions."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            users = await self._setup_users_and_permissions(manager)

            async with get_client(manager.app) as ac:
                token = await self._login_user(
                    ac, users["admin"]["username"], users["admin"]["password"]
                )
                self.assertIsNotNone(token, "Login should succeed")

                headers = {"Authorization": f"Bearer {token}"}
                user_id = users["admin"]["id"]
                response = await ac.get(f"/stats/user/{user_id}", headers=headers)
                self.assertEqual(response.status_code, 200)

                data = response.json()
                self.assertIn("user_id", data)

    async def test_stats_no_permission(self):
        """Test user without stats permissions cannot access any stats."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            users = await self._setup_users_and_permissions(manager)

            async with get_client(manager.app) as ac:
                token = await self._login_user(
                    ac, users["basic"]["username"], users["basic"]["password"]
                )
                self.assertIsNotNone(token, "Login should succeed")

                headers = {"Authorization": f"Bearer {token}"}

                # All stats endpoints should fail
                for endpoint in [
                    "/stats/exchange",
                    "/stats/transfer",
                    "/stats/api",
                    "/stats/user",
                ]:
                    response = await ac.get(endpoint, headers=headers)
                    self.assertIn(
                        response.status_code,
                        [401, 403],
                        f"Endpoint {endpoint} should deny access without permission",
                    )

    async def test_stats_with_hours_parameter(self):
        """Test stats endpoints accept hours parameter."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            users = await self._setup_users_and_permissions(manager)

            async with get_client(manager.app) as ac:
                token = await self._login_user(
                    ac, users["admin"]["username"], users["admin"]["password"]
                )
                self.assertIsNotNone(token, "Login should succeed")

                headers = {"Authorization": f"Bearer {token}"}
                response = await ac.get("/stats/exchange?hours=168", headers=headers)
                self.assertEqual(response.status_code, 200)

                data = response.json()
                self.assertEqual(data["period_hours"], 168)


class TestRequestLogging(unittest.IsolatedAsyncioTestCase):
    """Test that API requests are logged."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def test_request_logged(self):
        """Test that API requests are logged to RequestLog table."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            engine = self._app._engine

            # Make a request
            async with get_client(manager.app) as ac:
                response = await ac.get("/user/info")
                # This should return 403 (no auth), but still get logged

            # Rows are written in batches (txwtf.core.request_log); write them
            # before reading.
            await self._app._request_log_writer.flush()

            # Check that request was logged
            async with get_session(engine) as session:
                from sqlmodel import select

                result = await session.execute(
                    select(RequestLog).where(RequestLog.endpoint == "/user/info")
                )
                logs = result.scalars().all()
                self.assertGreater(len(logs), 0)

                log = logs[0]
                self.assertEqual(log.method, "GET")
                self.assertEqual(log.endpoint, "/user/info")


if __name__ == "__main__":
    unittest.main()
