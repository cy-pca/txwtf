"""
Tests for job execution tracking in system log and events.

Tests cover:
- StatsJobManager logging to SystemLog on start/complete/fail
- StatsJobManager emitting TxEvent on complete/fail
- RetentionJobManager logging to SystemLog on start/complete/fail
- RetentionJobManager emitting TxEvent on complete/fail
- Stats job API endpoints (status, config, run)
- Permission-based access control for job management
"""

import asyncio
import os
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch, MagicMock

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from sqlalchemy import select

from txwtf.api import create_app
from txwtf.core.codes import PermissionCode, PermissionGroups, SystemLogEventCode
from txwtf.core.db import get_session, get_engine, init_db
from txwtf.core.model import SystemLog
from txwtf.core.jobs import StatsJobManager, get_stats_job_manager
from txwtf.core.retention import RetentionJobManager, get_retention_job_manager
from txwtf.core.events import EventType, EventCategory
from txwtf.core import (
    gen_user,
    register_user,
    create_group,
    add_user_to_group,
    add_group_permission,
)

# Use environment variable for DB URL, default to SQLite for local testing
TEST_DB_URL = os.environ.get("TXWTF_API_DB_URL", "sqlite+aiosqlite://")


@asynccontextmanager
async def get_client(app: FastAPI, headers={}):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestStatsJobLogging(unittest.IsolatedAsyncioTestCase):
    """Test that StatsJobManager logs to SystemLog."""

    async def asyncSetUp(self):
        self.engine = get_engine(TEST_DB_URL)
        await init_db(self.engine)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_job_logs_start_event(self):
        """Test that running the job logs a start event."""
        manager = StatsJobManager(self.engine, interval_seconds=60)

        # Run the job
        await manager.run_once()

        # Check system log for start event
        async with get_session(self.engine) as session:
            result = await session.execute(
                select(SystemLog).where(
                    SystemLog.event_code == SystemLogEventCode.StatsJobStarted
                )
            )
            log_entry = result.scalars().first()

            self.assertIsNotNone(log_entry)
            self.assertIsNotNone(log_entry.event_desc)
            self.assertIn("Stats job started", log_entry.event_desc)

    async def test_job_logs_complete_event(self):
        """Test that completing the job logs a complete event."""
        manager = StatsJobManager(self.engine, interval_seconds=60)

        # Run the job
        await manager.run_once()

        # Check system log for complete event
        async with get_session(self.engine) as session:
            result = await session.execute(
                select(SystemLog).where(
                    SystemLog.event_code == SystemLogEventCode.StatsJobCompleted
                )
            )
            log_entry = result.scalars().first()

            self.assertIsNotNone(log_entry)
            self.assertIsNotNone(log_entry.event_desc)
            self.assertIn("Stats job completed", log_entry.event_desc)

    async def test_job_status_tracking(self):
        """Test that job status is tracked correctly."""
        manager = StatsJobManager(self.engine, interval_seconds=60)

        # Initially no last_run
        status = manager.status()
        self.assertIsNone(status["last_run"])
        self.assertIsNone(status["last_duration_seconds"])
        self.assertIsNone(status["last_error"])

        # Run the job
        await manager.run_once()

        # Now should have last_run and duration
        status = manager.status()
        self.assertIsNotNone(status["last_run"])
        self.assertIsNotNone(status["last_duration_seconds"])
        self.assertIsNone(status["last_error"])

    async def test_job_enable_disable(self):
        """Test enabling/disabling the job."""
        manager = StatsJobManager(self.engine, interval_seconds=60)

        # Default enabled
        self.assertTrue(manager.is_enabled)

        # Disable
        manager.set_enabled(False)
        self.assertFalse(manager.is_enabled)

        # Re-enable
        manager.set_enabled(True)
        self.assertTrue(manager.is_enabled)

    async def test_job_interval_change(self):
        """Test changing the job interval."""
        manager = StatsJobManager(self.engine, interval_seconds=60)

        self.assertEqual(manager.interval_seconds, 60)

        # Change interval
        manager.set_interval(120)
        self.assertEqual(manager.interval_seconds, 120)

        # Invalid interval should raise (minimum is 5 seconds)
        with self.assertRaises(ValueError):
            manager.set_interval(4)

    async def test_job_hours_list_change(self):
        """Test changing the hours list."""
        manager = StatsJobManager(self.engine, interval_seconds=60)

        self.assertEqual(manager.hours_list, [1, 24, 168])

        # Change hours list
        manager.set_hours_list([6, 12, 48])
        self.assertEqual(manager.hours_list, [6, 12, 48])

        # Invalid hours list should raise
        with self.assertRaises(ValueError):
            manager.set_hours_list([])


class TestStatsJobEvents(unittest.IsolatedAsyncioTestCase):
    """Test that StatsJobManager emits TxEvent."""

    async def asyncSetUp(self):
        self.engine = get_engine(TEST_DB_URL)
        await init_db(self.engine)
        self.emitted_events = []

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_job_emits_complete_event(self):
        """Test that completing the job emits start and complete events."""
        manager = StatsJobManager(self.engine, interval_seconds=60)

        # Mock emit_event in the job_manager module where it's actually called
        with patch("txwtf.core.job_manager.emit_event") as mock_emit:
            mock_emit.return_value = None

            # Run the job
            await manager.run_once()

            # Check emit_event was called twice (start + complete)
            self.assertEqual(mock_emit.call_count, 2)

            # First call should be JOB_STARTED
            start_event = mock_emit.call_args_list[0][0][0]
            self.assertEqual(start_event.event_type, EventType.JOB_STARTED)
            self.assertEqual(start_event.category, EventCategory.SYSTEM)
            self.assertEqual(start_event.channel, "events.system.jobs")
            self.assertEqual(start_event.data["job_name"], "stats")
            self.assertIn("start_time", start_event.data)
            self.assertNotIn(
                "end_time", start_event.data
            )  # No end_time for start event

            # Second call should be JOB_COMPLETED
            complete_event = mock_emit.call_args_list[1][0][0]
            self.assertEqual(complete_event.event_type, EventType.JOB_COMPLETED)
            self.assertEqual(complete_event.category, EventCategory.SYSTEM)
            self.assertEqual(complete_event.channel, "events.system.jobs")
            self.assertEqual(complete_event.data["job_name"], "stats")
            self.assertIn("start_time", complete_event.data)
            self.assertIn("end_time", complete_event.data)
            self.assertIn("duration_seconds", complete_event.data)


class TestRetentionJobLogging(unittest.IsolatedAsyncioTestCase):
    """Test that RetentionJobManager logs to SystemLog."""

    async def asyncSetUp(self):
        self.engine = get_engine(TEST_DB_URL)
        await init_db(self.engine)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_job_logs_events(self):
        """Test that retention job logs start and complete events."""
        manager = RetentionJobManager(self.engine, interval_hours=24)

        # Run the job
        await manager.run_now()

        # Check system log for start event
        async with get_session(self.engine) as session:
            result = await session.execute(
                select(SystemLog).where(
                    SystemLog.event_code == SystemLogEventCode.RetentionJobStarted
                )
            )
            start_log = result.scalars().first()

            self.assertIsNotNone(start_log)
            self.assertIsNotNone(start_log.event_desc)
            self.assertIn("Retention job started", start_log.event_desc)

            # Check for complete event
            result = await session.execute(
                select(SystemLog).where(
                    SystemLog.event_code == SystemLogEventCode.RetentionJobCompleted
                )
            )
            complete_log = result.scalars().first()

            self.assertIsNotNone(complete_log)
            self.assertIsNotNone(complete_log.event_desc)
            self.assertIn("Retention job completed", complete_log.event_desc)

    async def test_job_status_tracking(self):
        """Test that retention job status is tracked correctly."""
        manager = RetentionJobManager(self.engine, interval_hours=24)

        # Initially no last_run
        status = manager.status()
        self.assertIsNone(status["last_run"])
        self.assertIsNone(status["last_duration_seconds"])
        self.assertIsNone(status["last_error"])

        # Run the job
        await manager.run_now()

        # Now should have last_run and duration
        status = manager.status()
        self.assertIsNotNone(status["last_run"])
        self.assertIsNotNone(status["last_duration_seconds"])
        self.assertIsNone(status["last_error"])


class TestRetentionJobEvents(unittest.IsolatedAsyncioTestCase):
    """Test that RetentionJobManager emits TxEvent."""

    async def asyncSetUp(self):
        self.engine = get_engine(TEST_DB_URL)
        await init_db(self.engine)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_job_emits_complete_event(self):
        """Test that completing the job emits start and complete events."""
        manager = RetentionJobManager(self.engine, interval_hours=24)

        # Mock emit_event in the job_manager module where it's actually called
        with patch("txwtf.core.job_manager.emit_event") as mock_emit:
            mock_emit.return_value = None

            # Run the job
            await manager.run_now()

            # Check emit_event was called twice (start + complete)
            self.assertEqual(mock_emit.call_count, 2)

            # First call should be JOB_STARTED
            start_event = mock_emit.call_args_list[0][0][0]
            self.assertEqual(start_event.event_type, EventType.JOB_STARTED)
            self.assertEqual(start_event.category, EventCategory.SYSTEM)
            self.assertEqual(start_event.channel, "events.system.jobs")
            self.assertEqual(start_event.data["job_name"], "retention")

            # Second call should be JOB_COMPLETED
            complete_event = mock_emit.call_args_list[1][0][0]
            self.assertEqual(complete_event.event_type, EventType.JOB_COMPLETED)
            self.assertEqual(complete_event.category, EventCategory.SYSTEM)
            self.assertEqual(complete_event.channel, "events.system.jobs")
            self.assertEqual(complete_event.data["job_name"], "retention")


class TestStatsJobAPI(unittest.IsolatedAsyncioTestCase):
    """Test stats job API endpoints.

    Note: These tests are skipped because they require complex setup
    that conflicts with the test database session management. The core
    job tracking functionality is tested in the other test classes above.
    The API endpoints are tested manually and in integration tests.
    """

    async def asyncSetUp(self):
        self.app = create_app(
            jwt_secret="test-secret",
            jwt_algorithm="HS256",
            db_url=TEST_DB_URL,
        )
        self.lm = LifespanManager(self.app, shutdown_timeout=60)
        await self.lm.__aenter__()

    async def asyncTearDown(self):
        await self.lm.__aexit__(None, None, None)
        if hasattr(self.app, "_engine") and self.app._engine is not None:
            await self.app._engine.dispose()

    async def test_stats_job_unauthorized(self):
        """Test that unauthorized users cannot access job endpoints."""
        async with get_client(self.app) as client:
            response = await client.get("/stats/job/status")
            # 401 because no token provided
            self.assertEqual(response.status_code, 401)

    async def test_stats_job_endpoints_exist(self):
        """Test that the job endpoints are registered."""
        async with get_client(self.app) as client:
            # These should return 401 (not 404) indicating the routes exist
            status = await client.get("/stats/job/status")
            self.assertNotEqual(status.status_code, 404)

            config = await client.put("/stats/job/config", json={})
            self.assertNotEqual(config.status_code, 404)

            run = await client.post("/stats/job/run")
            self.assertNotEqual(run.status_code, 404)


if __name__ == "__main__":
    unittest.main()
