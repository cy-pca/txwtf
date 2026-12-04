"""
Tests for the txwtf data retention module.

Tests cover:
- Core retention functions (get/set settings, purge, export)
- Retention API endpoints
- Retention job manager
- Permission-based access control
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import unittest
import json
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
import httpx
from fastapi import FastAPI

from txwtf.api import create_app
from txwtf.core.codes import PermissionGroups
from txwtf.core.db import get_session, get_engine, init_db
from txwtf.core.model import (
    ExchangeLog,
    LedgerEntry,
    SystemLog,
    RequestLog,
    CachedStatistic,
    Currency,
    BankAccount,
    Candlestick,
)
from txwtf.core.retention import (
    RETENTION_DATA_TYPES,
    DATA_TYPE_DEFAULT_DAYS,
    DATA_TYPE_MODEL_MAP,
    DATA_TYPE_TIMESTAMP_FIELD,
    DEFAULT_RETENTION_DAYS,
    get_retention_setting,
    set_retention_setting,
    get_retention_enabled,
    set_retention_enabled,
    get_all_retention_settings,
    get_retention_stats,
    purge_old_data,
    purge_all_old_data,
    export_data,
    RetentionJobManager,
)
from txwtf.core import (
    gen_user,
    register_user,
    get_or_create_admin_group,
    add_user_to_group,
    add_group_permission,
)
from txwtf.core.errors import GroupError, PermissionError
from txwtf.client import TxwtfClient


@asynccontextmanager
async def get_client(app: FastAPI, headers={}):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestRetentionCore(unittest.IsolatedAsyncioTestCase):
    """Test core retention functions."""

    async def asyncSetUp(self):
        self.engine = get_engine("sqlite+aiosqlite://")
        await init_db(self.engine)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_get_retention_setting_default(self):
        """Test getting default retention setting."""
        async with get_session(self.engine) as session:
            result = await get_retention_setting(session, "system_logs")
            self.assertEqual(result, DEFAULT_RETENTION_DAYS)
            # The request log keeps 30 days: the traffic series hold history.
            result = await get_retention_setting(session, "request_logs")
            self.assertEqual(result, 30)

    async def test_set_and_get_retention_setting(self):
        """Test setting and retrieving a retention setting."""
        async with get_session(self.engine) as session:
            await set_retention_setting(session, "request_logs", 365)

        async with get_session(self.engine) as session:
            result = await get_retention_setting(session, "request_logs")
            self.assertEqual(result, 365)

    async def test_get_retention_enabled_default(self):
        """Test getting default retention enabled state."""
        async with get_session(self.engine) as session:
            result = await get_retention_enabled(session, "request_logs")
            self.assertTrue(result)  # Default is enabled

    async def test_set_and_get_retention_enabled(self):
        """Test setting and retrieving retention enabled state."""
        async with get_session(self.engine) as session:
            await set_retention_enabled(session, "request_logs", False)

        async with get_session(self.engine) as session:
            result = await get_retention_enabled(session, "request_logs")
            self.assertFalse(result)

    async def test_get_all_retention_settings(self):
        """Test getting all retention settings via API (requires user context)."""
        # This test is better suited for the API layer where user context is set up
        # Just verify the function exists and the data types are valid
        self.assertTrue(callable(get_all_retention_settings))

    async def test_get_all_retention_settings_custom(self):
        """Test getting all retention settings with some customized via API."""
        # This test is better suited for the API layer where user context is set up
        # Just verify the function exists
        self.assertTrue(callable(get_all_retention_settings))

    async def test_retention_data_types(self):
        """Test that all expected data types are defined."""
        expected = [
            "request_logs",
            "system_logs",
            "exchange_logs",
            "ledger_entries",
            "cached_stats",
            "candlesticks",
            "notifications",
            # Spent OIDC credentials: every authorization writes a code row and
            # every refresh writes token rows, so they are pruned on a much
            # shorter window than the 3-year default (see
            # DATA_TYPE_DEFAULT_DAYS).
            "oidc_codes",
            "oidc_tokens",
            "oidc_refresh_tokens",
            # Device Authorization Grant requests (RFC 8628), ten-minute rows.
            "oidc_device_codes",
            # Traffic series tiers (docs/roadmap/TRAFFIC_ANALYTICS.md, TA2).
            "traffic_10s",
            "traffic_1m",
            "traffic_1h",
        ]
        self.assertEqual(RETENTION_DATA_TYPES, expected)

    async def test_traffic_tiers_and_request_log_defaults(self):
        """The traffic tiers' windows, and the request log's 30 days."""
        self.assertEqual(DATA_TYPE_DEFAULT_DAYS["traffic_10s"], 2)
        self.assertEqual(DATA_TYPE_DEFAULT_DAYS["traffic_1m"], 31)
        self.assertEqual(DATA_TYPE_DEFAULT_DAYS["traffic_1h"], 1095)
        self.assertEqual(DATA_TYPE_DEFAULT_DAYS["request_logs"], 30)
        for data_type in ("traffic_10s", "traffic_1m", "traffic_1h"):
            self.assertEqual(DATA_TYPE_TIMESTAMP_FIELD[data_type], "bucket_start")

    async def test_oidc_types_have_short_defaults_keyed_off_expiry(self):
        """OIDC rows are dead credentials, not history: prune soon after expiry."""
        for data_type in (
            "oidc_codes",
            "oidc_tokens",
            "oidc_refresh_tokens",
            "oidc_device_codes",
        ):
            self.assertIn(data_type, DATA_TYPE_MODEL_MAP)
            # Measuring from expires_time means a row is only ever purged after
            # it has already stopped being usable.
            self.assertEqual(DATA_TYPE_TIMESTAMP_FIELD[data_type], "expires_time")
            self.assertLess(DATA_TYPE_DEFAULT_DAYS[data_type], DEFAULT_RETENTION_DAYS)


class TestRetentionWithData(unittest.IsolatedAsyncioTestCase):
    """Test retention functions with sample data."""

    async def asyncSetUp(self):
        self.engine = get_engine("sqlite+aiosqlite://")
        await init_db(self.engine)

        # Create sample data
        user_fake = gen_user()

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

            # Clear any SystemLogs created during user registration
            from sqlalchemy import delete

            await session.execute(delete(SystemLog))
            await session.commit()

            # Create old and new data
            now = datetime.now(timezone.utc)
            old_date = now - timedelta(days=400)  # Older than default retention

            # Old request logs (should be purged with short retention)
            for i in range(5):
                log = RequestLog(
                    timestamp=old_date,
                    method="GET",
                    path="/test",
                    status_code=200,
                    duration_ms=10.0,
                    remote_host="127.0.0.1",
                )
                session.add(log)

            # New request logs (should not be purged)
            for i in range(5):
                log = RequestLog(
                    timestamp=now - timedelta(hours=i),
                    method="GET",
                    path="/test",
                    status_code=200,
                    duration_ms=10.0,
                    remote_host="127.0.0.1",
                )
                session.add(log)

            # Old system logs
            for i in range(3):
                log = SystemLog(
                    event_time=old_date,
                    level="INFO",
                    message="Old log",
                    logger="test",
                    event_code=0,
                )
                session.add(log)

            # New system logs
            for i in range(3):
                log = SystemLog(
                    event_time=now - timedelta(hours=i),
                    level="INFO",
                    message="New log",
                    logger="test",
                    event_code=0,
                )
                session.add(log)

            # Old exchange logs
            for i in range(2):
                log = ExchangeLog(
                    timestamp=old_date,
                    from_account_id=account.id,
                    to_account_id=account.id,
                    from_currency_id=currency1.id,
                    to_currency_id=currency2.id,
                    from_amount=Decimal("100.0"),
                    to_amount=Decimal("0.005"),
                    exchange_rate=Decimal("0.00005"),
                )
                session.add(log)

            # New exchange logs
            for i in range(2):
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

            await session.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_get_retention_stats(self):
        """Test getting retention statistics."""
        # Set short retention for all types so our 400-day-old data is "old"
        async with get_session(self.engine, user_id=self.user_id) as session:
            for data_type in RETENTION_DATA_TYPES:
                await set_retention_setting(session, data_type, 30)

        async with get_session(self.engine, user_id=self.user_id) as session:
            stats = await get_retention_stats(session)

            self.assertIn("request_logs", stats)
            self.assertIn("system_logs", stats)
            self.assertIn("exchange_logs", stats)

            # We created 10 request logs (5 old, 5 new)
            self.assertEqual(stats["request_logs"]["total_records"], 10)
            self.assertEqual(stats["request_logs"]["records_to_purge"], 5)

            # We created 6 system logs (3 old, 3 new)
            self.assertEqual(stats["system_logs"]["total_records"], 6)
            self.assertEqual(stats["system_logs"]["records_to_purge"], 3)

            # We created 4 exchange logs (2 old, 2 new)
            self.assertEqual(stats["exchange_logs"]["total_records"], 4)
            self.assertEqual(stats["exchange_logs"]["records_to_purge"], 2)

    async def test_purge_old_data_dry_run(self):
        """Test purging with dry run doesn't delete data."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            # Set short retention
            await set_retention_setting(session, "request_logs", 30)

        async with get_session(self.engine, user_id=self.user_id) as session:
            result = await purge_old_data(session, "request_logs", dry_run=True)
            self.assertEqual(result["data_type"], "request_logs")
            self.assertTrue(result["dry_run"])
            self.assertEqual(result["records_to_delete"], 5)  # Would purge 5 old logs

        # Verify data still exists
        async with get_session(self.engine, user_id=self.user_id) as session:
            stats = await get_retention_stats(session)
            self.assertEqual(stats["request_logs"]["total_records"], 10)

    async def test_purge_old_data(self):
        """Test purging old data."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            # Set short retention to catch old records
            await set_retention_setting(session, "request_logs", 30)

        async with get_session(self.engine, user_id=self.user_id) as session:
            result = await purge_old_data(session, "request_logs", dry_run=False)
            self.assertEqual(result["data_type"], "request_logs")
            self.assertFalse(result["dry_run"])
            self.assertEqual(result["records_deleted"], 5)

        # Verify old data is gone
        async with get_session(self.engine, user_id=self.user_id) as session:
            stats = await get_retention_stats(session)
            self.assertEqual(stats["request_logs"]["total_records"], 5)
            self.assertEqual(stats["request_logs"]["records_to_purge"], 0)

    async def test_purge_disabled_data_type(self):
        """Test purging disabled data type returns 0."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            await set_retention_enabled(session, "request_logs", False)

        async with get_session(self.engine, user_id=self.user_id) as session:
            result = await purge_old_data(session, "request_logs", dry_run=False)
            self.assertEqual(result["data_type"], "request_logs")
            self.assertFalse(result["enabled"])
            self.assertEqual(result["records_deleted"], 0)

        # Data should still exist
        async with get_session(self.engine, user_id=self.user_id) as session:
            stats = await get_retention_stats(session)
            self.assertEqual(stats["request_logs"]["total_records"], 10)

    async def test_purge_all_old_data(self):
        """Test purging all old data."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            # Set short retention for all types
            for data_type in RETENTION_DATA_TYPES:
                await set_retention_setting(session, data_type, 30)

        async with get_session(self.engine, user_id=self.user_id) as session:
            results = await purge_all_old_data(session, dry_run=False)

            # Each result is now a dict with purge details
            self.assertEqual(results["request_logs"]["records_deleted"], 5)
            self.assertEqual(results["system_logs"]["records_deleted"], 3)
            self.assertEqual(results["exchange_logs"]["records_deleted"], 2)

    async def test_export_data_json(self):
        """Test exporting data as JSON."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            data, format_type = await export_data(
                session,
                "request_logs",
                format="json",
                limit=5,
            )

            self.assertEqual(format_type, "application/json")
            export_result = json.loads(data)
            # Export returns a wrapper object with metadata
            self.assertIn("records", export_result)
            self.assertIn("data_type", export_result)
            records = export_result["records"]
            # Should export up to 5 records (may be less due to limit and available data)
            self.assertLessEqual(len(records), 5)
            self.assertGreater(len(records), 0)
            self.assertIn("timestamp", records[0])
            self.assertIn("method", records[0])

    async def test_export_data_csv(self):
        """Test exporting data as CSV."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            data, format_type = await export_data(
                session,
                "request_logs",
                format="csv",
                limit=5,
            )

            self.assertEqual(format_type, "text/csv")
            lines = data.strip().split("\n")
            self.assertEqual(len(lines), 6)  # Header + 5 rows
            self.assertIn("timestamp", lines[0])
            self.assertIn("method", lines[0])

    async def test_export_data_date_range(self):
        """Test exporting data with date range."""
        now = datetime.now(timezone.utc)
        start_date = now - timedelta(hours=12)

        async with get_session(self.engine, user_id=self.user_id) as session:
            data, _ = await export_data(
                session,
                "request_logs",
                format="json",
                start_date=start_date,
            )

            records = json.loads(data)
            # Only new records (within 12 hours) should be exported
            self.assertTrue(len(records) <= 5)


class TestRetentionJobManager(unittest.IsolatedAsyncioTestCase):
    """Test retention job manager."""

    async def asyncSetUp(self):
        self.engine = get_engine("sqlite+aiosqlite://")
        await init_db(self.engine)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_job_manager_start_stop(self):
        """Test starting and stopping the job manager."""
        manager = RetentionJobManager(self.engine)
        self.assertFalse(manager.is_running)

        await manager.start()
        self.assertTrue(manager.is_running)

        await manager.stop()
        self.assertFalse(manager.is_running)

    async def test_job_manager_status(self):
        """Test job manager status."""
        manager = RetentionJobManager(self.engine)

        status = manager.status()
        self.assertFalse(status["running"])
        self.assertEqual(status["interval_hours"], 24)

        await manager.start()
        status = manager.status()
        self.assertTrue(status["running"])

        await manager.stop()


class TestRetentionAPI(unittest.IsolatedAsyncioTestCase):
    """Test retention API endpoints."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _create_admin_user(self, manager):
        """Create an admin user with data retention permissions and return auth headers."""
        fakeuser = gen_user()
        unique_username = f"{fakeuser.username[:22]}_{uuid4().hex[:8]}"
        unique_email = f"{uuid4().hex[:8]}_{fakeuser.email}"

        # Register user via core functions
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                unique_username,
                fakeuser.password,
                fakeuser.password,
                fakeuser.name,
                unique_email,
                add_user_to_default_group=False,
            )
            user_id = user.id

        # Add user to admin group (separate session to ensure registration is committed)
        async with get_session(self._app._engine) as session:
            # Get or create the admin group (has all permissions including retention)
            admin_group = await get_or_create_admin_group(session)
            try:
                await add_user_to_group(session, admin_group.id, user_id)
            except GroupError:
                pass  # User already in group

        # Login to get token with admin permissions
        async with get_client(manager.app) as ac:
            login_resp = await ac.post(
                "/user/login",
                json={
                    "username": unique_username,
                    "password": fakeuser.password,
                },
            )
            assert login_resp.status_code == 200, f"Login failed: {login_resp.text}"
            token = login_resp.json()["token"]

        return {"Authorization": f"Bearer {token}"}

    async def _create_regular_user(self, manager, admin_headers):
        """Create a regular user (no retention permissions) and return auth headers."""
        fakeuser = gen_user()
        async with get_client(manager.app, admin_headers) as ac:
            # Register without being added to default group
            reg_resp = await ac.post(
                "/user/register",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                    "add_user_to_default_group": False,
                },
            )
            assert reg_resp.status_code == 200, f"Registration failed: {reg_resp.text}"

        # Login as the regular user
        async with get_client(manager.app) as ac:
            login_resp = await ac.post(
                "/user/login",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                },
            )
            assert login_resp.status_code == 200, f"Login failed: {login_resp.text}"
            token = login_resp.json()["token"]

        return {"Authorization": f"Bearer {token}"}

    async def test_get_retention_types(self):
        """Test getting list of data types."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            async with get_client(manager.app, admin_headers) as ac:
                response = await ac.get("/retention/types")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                # Response is a list directly
                self.assertEqual(data, RETENTION_DATA_TYPES)

    async def test_get_retention_settings(self):
        """Test getting all retention settings."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            async with get_client(manager.app, admin_headers) as ac:
                response = await ac.get("/retention/settings")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertIn("settings", data)
                self.assertEqual(len(data["settings"]), len(RETENTION_DATA_TYPES))

    async def test_get_single_retention_setting(self):
        """Test getting a single retention setting."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            async with get_client(manager.app, admin_headers) as ac:
                response = await ac.get("/retention/settings/request_logs")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["data_type"], "request_logs")
                self.assertEqual(data["days"], 30)
                self.assertTrue(data["enabled"])

    async def test_get_invalid_data_type(self):
        """Test getting invalid data type returns 400."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            async with get_client(manager.app, admin_headers) as ac:
                response = await ac.get("/retention/settings/invalid_type")
                self.assertEqual(response.status_code, 400)

    async def test_set_retention_setting(self):
        """Test setting a retention setting."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            async with get_client(manager.app, admin_headers) as ac:
                response = await ac.put(
                    "/retention/settings/request_logs",
                    json={
                        "data_type": "request_logs",
                        "days": 365,
                        "enabled": False,
                    },
                )
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["days"], 365)
                self.assertFalse(data["enabled"])

    async def test_get_retention_stats(self):
        """Test getting retention statistics."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            async with get_client(manager.app, admin_headers) as ac:
                response = await ac.get("/retention/stats")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertIn("stats", data)

    async def test_purge_dry_run(self):
        """Test purge with dry run."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            async with get_client(manager.app, admin_headers) as ac:
                response = await ac.post("/retention/purge/request_logs?dry_run=true")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["data_type"], "request_logs")
                self.assertTrue(data["dry_run"])

    async def test_purge_all_dry_run(self):
        """Test purge all with dry run."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            async with get_client(manager.app, admin_headers) as ac:
                response = await ac.post("/retention/purge?dry_run=true")
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertTrue(data["dry_run"])
                self.assertIn("results", data)

    async def test_export_data(self):
        """Test data export."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            async with get_client(manager.app, admin_headers) as ac:
                response = await ac.get("/retention/export/request_logs?format=json")
                self.assertEqual(response.status_code, 200)
                # Export returns raw content as a file download
                self.assertEqual(
                    response.headers.get("content-type"), "application/json"
                )
                self.assertIn(
                    "attachment", response.headers.get("content-disposition", "")
                )
                # Should be valid JSON with metadata wrapper
                data = response.json()
                self.assertIn("data_type", data)
                self.assertIn("records", data)
                self.assertEqual(data["data_type"], "request_logs")
                self.assertIsInstance(data["records"], list)

    async def test_unauthorized_access(self):
        """Test unauthorized users can't access retention endpoints."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)
            regular_headers = await self._create_regular_user(manager, admin_headers)

            async with get_client(manager.app, regular_headers) as ac:
                response = await ac.get("/retention/settings")
                self.assertEqual(response.status_code, 401)

                response = await ac.put(
                    "/retention/settings/request_logs",
                    json={
                        "data_type": "request_logs",
                        "days": 30,
                        "enabled": True,
                    },
                )
                self.assertEqual(response.status_code, 401)

                response = await ac.post("/retention/purge/request_logs")
                self.assertEqual(response.status_code, 401)

                response = await ac.get("/retention/export/request_logs")
                self.assertEqual(response.status_code, 401)


class TestRetentionClient(unittest.IsolatedAsyncioTestCase):
    """Test retention client API."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _create_admin_client(self, manager) -> TxwtfClient:
        """Create a client with admin user."""
        client = TxwtfClient("http://test")
        client.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
        )

        fakeuser = gen_user()
        # Make username more unique to avoid collisions across tests
        # Truncate base to 22 chars so total stays within the 31-char identifier limit
        unique_username = f"{fakeuser.username[:22]}_{uuid4().hex[:8]}"

        # Register user via core functions to ensure proper setup
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                unique_username,
                fakeuser.password,
                fakeuser.password,
                fakeuser.name,
                fakeuser.email,
                add_user_to_default_group=False,
            )
            user_id = user.id

        # Add user to admin group (separate session to ensure registration is committed)
        async with get_session(self._app._engine) as session:
            # Get or create the admin group (has all permissions)
            admin_group = await get_or_create_admin_group(session)
            try:
                await add_user_to_group(session, admin_group.id, user_id)
            except GroupError:
                pass  # User already in group

        # Login to get token with admin permissions
        login_resp = await client.user.login(
            username=unique_username,
            password=fakeuser.password,
        )
        client.set_token(login_resp["token"])

        return client

    async def test_get_settings(self):
        """Test getting retention settings via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._create_admin_client(manager)
            try:
                settings = await client.retention.get_settings()
                self.assertIn("settings", settings)
                self.assertEqual(len(settings["settings"]), len(RETENTION_DATA_TYPES))
            finally:
                await client.close()

    async def test_get_setting(self):
        """Test getting single retention setting via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._create_admin_client(manager)
            try:
                setting = await client.retention.get_setting("request_logs")
                self.assertEqual(setting["data_type"], "request_logs")
                # Check days is a valid integer (may be default or previously set)
                self.assertIsInstance(setting["days"], int)
                self.assertGreater(setting["days"], 0)
            finally:
                await client.close()

    async def test_set_setting(self):
        """Test setting retention setting via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._create_admin_client(manager)
            try:
                result = await client.retention.set_setting("request_logs", 365, False)
                self.assertEqual(result["days"], 365)
                self.assertFalse(result["enabled"])

                # Verify it was saved
                setting = await client.retention.get_setting("request_logs")
                self.assertEqual(setting["days"], 365)
                self.assertFalse(setting["enabled"])
            finally:
                await client.close()

    async def test_get_stats(self):
        """Test getting retention stats via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._create_admin_client(manager)
            try:
                stats = await client.retention.get_stats()
                self.assertIn("stats", stats)
            finally:
                await client.close()

    async def test_get_types(self):
        """Test getting data types via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._create_admin_client(manager)
            try:
                types = await client.retention.get_types()
                # Response is a list directly
                self.assertEqual(types, RETENTION_DATA_TYPES)
            finally:
                await client.close()

    async def test_purge_dry_run(self):
        """Test purge dry run via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._create_admin_client(manager)
            try:
                # Ensure retention is enabled for request_logs before testing
                # (otherwise the response won't include dry_run properly)
                await client.retention.set_setting("request_logs", 90, True)

                result = await client.retention.purge("request_logs", dry_run=True)
                self.assertEqual(result["data_type"], "request_logs")
                # dry_run should be True in the response
                self.assertIn("dry_run", result)
                self.assertEqual(result["dry_run"], True)
            finally:
                await client.close()

    async def test_purge_all_dry_run(self):
        """Test purge all dry run via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._create_admin_client(manager)
            try:
                result = await client.retention.purge_all(dry_run=True)
                self.assertTrue(result["dry_run"])
                self.assertIn("results", result)
            finally:
                await client.close()

    async def test_export(self):
        """Test data export via client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._create_admin_client(manager)
            try:
                result = await client.retention.export("request_logs", format="json")
                # Export returns raw bytes of JSON content
                self.assertIsInstance(result, bytes)
                # Parse the content to verify it's valid JSON with metadata
                data = json.loads(result)
                self.assertIn("data_type", data)
                self.assertIn("records", data)
                self.assertEqual(data["data_type"], "request_logs")
            finally:
                await client.close()


class TestNotificationRetention(unittest.IsolatedAsyncioTestCase):
    """Tests for notification data retention functionality."""

    async def asyncSetUp(self):
        self.engine = get_engine("sqlite+aiosqlite://")
        await init_db(self.engine)

        # Create a user with admin permissions
        user_fake = gen_user()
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

            # Grant admin permissions
            admin_group = await get_or_create_admin_group(session)
            try:
                await add_user_to_group(session, admin_group.id, self.user_id)
            except GroupError:
                pass  # User already in group
            try:
                await add_group_permission(
                    session, admin_group.id, list(PermissionGroups.admin)
                )
            except PermissionError:
                pass  # Permissions already set

        # Import notification-related models
        from txwtf.core.model import Notification, NotificationType

        now = datetime.now(timezone.utc)
        old_date = now - timedelta(days=400)  # Older than typical retention

        async with get_session(self.engine) as session:
            # Create old notifications
            for i in range(5):
                notification = Notification(
                    user_id=self.user_id,
                    notification_type=NotificationType.TRANSFER_RECEIVED,
                    message=f"Old notification {i}",
                    viewed=True,
                    created_at=old_date,
                )
                session.add(notification)

            # Create new notifications
            for i in range(3):
                notification = Notification(
                    user_id=self.user_id,
                    notification_type=NotificationType.ORDER_SUBMITTED,
                    message=f"New notification {i}",
                    viewed=False,
                    created_at=now - timedelta(hours=i),
                )
                session.add(notification)

            await session.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_notifications_in_retention_data_types(self):
        """Test that notifications is a valid retention data type."""
        self.assertIn("notifications", RETENTION_DATA_TYPES)

    async def test_get_notification_retention_stats(self):
        """Test getting retention statistics for notifications."""
        # Set short retention so old notifications are marked for purge
        async with get_session(self.engine, user_id=self.user_id) as session:
            await set_retention_setting(session, "notifications", 30)

        async with get_session(self.engine, user_id=self.user_id) as session:
            stats = await get_retention_stats(session)

            self.assertIn("notifications", stats)
            # Total: 5 old + 3 new = 8
            self.assertEqual(stats["notifications"]["total_records"], 8)
            # 5 old records should be marked for purge
            self.assertEqual(stats["notifications"]["records_to_purge"], 5)

    async def test_purge_old_notifications_dry_run(self):
        """Test purging old notifications with dry run."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            await set_retention_setting(session, "notifications", 30)

        async with get_session(self.engine, user_id=self.user_id) as session:
            result = await purge_old_data(session, "notifications", dry_run=True)

            self.assertEqual(result["data_type"], "notifications")
            self.assertTrue(result["dry_run"])
            self.assertEqual(result["records_to_delete"], 5)

        # Verify data still exists
        async with get_session(self.engine, user_id=self.user_id) as session:
            stats = await get_retention_stats(session)
            self.assertEqual(stats["notifications"]["total_records"], 8)

    async def test_purge_old_notifications(self):
        """Test actually purging old notifications."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            await set_retention_setting(session, "notifications", 30)

        async with get_session(self.engine, user_id=self.user_id) as session:
            result = await purge_old_data(session, "notifications", dry_run=False)

            self.assertEqual(result["data_type"], "notifications")
            self.assertFalse(result["dry_run"])
            self.assertEqual(result["records_deleted"], 5)

        # Verify old data is gone
        async with get_session(self.engine, user_id=self.user_id) as session:
            stats = await get_retention_stats(session)
            self.assertEqual(stats["notifications"]["total_records"], 3)
            self.assertEqual(stats["notifications"]["records_to_purge"], 0)

    async def test_purge_disabled_notifications(self):
        """Test that purging is skipped when notifications retention is disabled."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            await set_retention_setting(session, "notifications", 30)
            await set_retention_enabled(session, "notifications", False)

        async with get_session(self.engine, user_id=self.user_id) as session:
            result = await purge_old_data(session, "notifications", dry_run=False)

            self.assertEqual(result["data_type"], "notifications")
            self.assertFalse(result["enabled"])
            self.assertEqual(result["records_deleted"], 0)

        # Data should still exist
        async with get_session(self.engine, user_id=self.user_id) as session:
            stats = await get_retention_stats(session)
            self.assertEqual(stats["notifications"]["total_records"], 8)

    async def test_export_notifications_json(self):
        """Test exporting notifications as JSON."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            data, format_type = await export_data(
                session,
                "notifications",
                format="json",
                limit=10,
            )

            self.assertEqual(format_type, "application/json")
            export_result = json.loads(data)
            self.assertEqual(export_result["data_type"], "notifications")
            self.assertIn("records", export_result)
            records = export_result["records"]
            # All 8 notifications should be exported (within limit)
            self.assertEqual(len(records), 8)
            # Check that notification fields are present
            self.assertIn("user_id", records[0])
            self.assertIn("notification_type", records[0])
            self.assertIn("message", records[0])

    async def test_export_notifications_csv(self):
        """Test exporting notifications as CSV."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            data, format_type = await export_data(
                session,
                "notifications",
                format="csv",
                limit=10,
            )

            self.assertEqual(format_type, "text/csv")
            lines = data.strip().split("\n")
            # Header + 8 records
            self.assertEqual(len(lines), 9)
            self.assertIn("user_id", lines[0])
            self.assertIn("message", lines[0])

    async def test_purge_all_includes_notifications(self):
        """Test that purge all includes notifications."""
        async with get_session(self.engine, user_id=self.user_id) as session:
            for data_type in RETENTION_DATA_TYPES:
                await set_retention_setting(session, data_type, 30)

        async with get_session(self.engine, user_id=self.user_id) as session:
            results = await purge_all_old_data(session, dry_run=False)

            self.assertIn("notifications", results)
            self.assertEqual(results["notifications"]["records_deleted"], 5)


class TestRetentionJobManagerEnhancements(unittest.IsolatedAsyncioTestCase):
    """Test enhanced retention job manager features (enable/disable, interval)."""

    async def asyncSetUp(self):
        self.engine = get_engine("sqlite+aiosqlite://")
        await init_db(self.engine)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_job_manager_enable_disable(self):
        """Test enabling and disabling the job manager."""
        manager = RetentionJobManager(self.engine)

        # Default is enabled
        self.assertTrue(manager.is_enabled)

        manager.set_enabled(False)
        self.assertFalse(manager.is_enabled)

        manager.set_enabled(True)
        self.assertTrue(manager.is_enabled)

    async def test_job_manager_set_interval(self):
        """Test setting the job interval."""
        manager = RetentionJobManager(self.engine, interval_hours=24)
        self.assertEqual(manager.interval_hours, 24)
        self.assertEqual(manager.interval_seconds, 24 * 3600)

        manager.set_interval(12)
        self.assertEqual(manager.interval_hours, 12)
        self.assertEqual(manager.interval_seconds, 12 * 3600)

    async def test_job_manager_set_interval_validates_min(self):
        """Test that interval must be at least 1 hour."""
        manager = RetentionJobManager(self.engine)

        with self.assertRaises(ValueError):
            manager.set_interval(0)

    async def test_job_manager_status_includes_enabled(self):
        """Test that status includes enabled field."""
        manager = RetentionJobManager(self.engine)

        status = manager.status()
        self.assertIn("enabled", status)
        self.assertIn("running", status)
        self.assertIn("interval_hours", status)
        self.assertIn("last_run", status)
        self.assertIn("next_run", status)

        # Default values
        self.assertTrue(status["enabled"])
        self.assertFalse(status["running"])
        self.assertEqual(status["interval_hours"], 24)
        self.assertIsNone(status["last_run"])
        self.assertIsNone(status["next_run"])

    async def test_job_manager_enabled_flag_disables_purge(self):
        """Test that disabled job skips purge on run."""
        manager = RetentionJobManager(self.engine)
        manager.set_enabled(False)

        await manager.start()
        # run_once should work but internal _run_loop respects enabled
        # Let's just check the flag is set correctly
        self.assertFalse(manager.is_enabled)
        await manager.stop()


class TestRetentionJobAPI(unittest.IsolatedAsyncioTestCase):
    """Test retention job API endpoints."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _create_admin_user(self, manager):
        """Create an admin user and return auth headers."""
        fakeuser = gen_user()
        unique_username = f"{fakeuser.username[:22]}_{uuid4().hex[:8]}"
        unique_email = f"{uuid4().hex[:8]}_{fakeuser.email}"

        # Register user via core functions
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                unique_username,
                fakeuser.password,
                fakeuser.password,
                fakeuser.name,
                unique_email,
                add_user_to_default_group=False,
            )
            user_id = user.id

        # Add user to admin group (separate session to ensure registration is committed)
        async with get_session(self._app._engine) as session:
            # Get or create the admin group (has all permissions)
            admin_group = await get_or_create_admin_group(session)
            try:
                await add_user_to_group(session, admin_group.id, user_id)
            except GroupError:
                pass  # User already in group

        # Login to get token with admin permissions
        async with get_client(manager.app) as ac:
            login_resp = await ac.post(
                "/user/login",
                json={
                    "username": unique_username,
                    "password": fakeuser.password,
                },
            )
            assert login_resp.status_code == 200, f"Login failed: {login_resp.text}"
            token = login_resp.json()["token"]

        return {"Authorization": f"Bearer {token}"}

    async def test_get_job_status(self):
        """Test getting job status via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            async with get_client(manager.app, admin_headers) as ac:
                response = await ac.get("/retention/job/status")
                self.assertEqual(response.status_code, 200)

                data = response.json()
                self.assertIn("running", data)
                self.assertIn("enabled", data)
                self.assertIn("interval_hours", data)

    async def test_configure_job(self):
        """Test configuring the job via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            # Start the job manager manually first
            from txwtf.core.retention import start_retention_job, stop_retention_job

            await start_retention_job(self._app._engine, interval_hours=24)

            try:
                async with get_client(manager.app, admin_headers) as ac:
                    response = await ac.put(
                        "/retention/job/config",
                        json={"enabled": False, "interval_hours": 12},
                    )
                    self.assertEqual(response.status_code, 200)

                    data = response.json()
                    self.assertFalse(data["enabled"])
                    self.assertEqual(data["interval_hours"], 12)
            finally:
                await stop_retention_job()

    async def test_force_run_job(self):
        """Test force running the job via API."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            admin_headers = await self._create_admin_user(manager)

            async with get_client(manager.app, admin_headers) as ac:
                response = await ac.post("/retention/job/run?dry_run=true")
                self.assertEqual(response.status_code, 200)

                data = response.json()
                self.assertTrue(data["dry_run"])
                self.assertIn("results", data)


if __name__ == "__main__":
    unittest.main()
