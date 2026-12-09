"""
Base job manager infrastructure for background tasks.

This module provides a robust, production-ready base class for background
job managers. It is designed for financial systems handling significant
monetary values, with strong guarantees around:

- Proper lifecycle management (start, stop, graceful shutdown)
- Safe cancellation handling
- Engine validity checking before database operations
- Comprehensive audit logging
- Proper synchronization with locks and events
- Timeout-based graceful shutdown

Usage:
    class MyJobManager(BaseJobManager):
        def __init__(self, engine, interval_seconds=60):
            super().__init__(
                engine=engine,
                job_name="my_job",
                interval_seconds=interval_seconds,
            )

        async def _execute_job(self) -> Dict[str, Any]:
            # Your job logic here
            return {"result": "success"}

CRITICAL: This code handles financial operations. Any changes must be
thoroughly reviewed and tested for race conditions and data integrity.
"""

import asyncio
import logging
import traceback
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Dict, Optional, List

from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.codes import SystemLogEventCode
from txwtf.core.model import SystemLog
from txwtf.core.events import emit_event, TxEvent, EventType, EventCategory

logger = logging.getLogger(__name__)


class JobState(Enum):
    """States a job manager can be in."""

    STOPPED = "stopped"  # Not running
    STARTING = "starting"  # In the process of starting
    RUNNING = "running"  # Running normally
    EXECUTING = "executing"  # Currently executing a job
    STOPPING = "stopping"  # In the process of stopping
    ERROR = "error"  # In error state


class JobExecutionResult:
    """Result of a job execution."""

    def __init__(
        self,
        success: bool,
        start_time: datetime,
        end_time: datetime,
        data: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
        execution_id: Optional[str] = None,
    ):
        self.success = success
        self.start_time = start_time
        self.end_time = end_time
        self.duration_seconds = (end_time - start_time).total_seconds()
        self.data = data or {}
        self.error = error
        self.execution_id = execution_id or str(uuid.uuid4())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "success": self.success,
            "execution_id": self.execution_id,
            "start_time": self.start_time.isoformat(),
            "end_time": self.end_time.isoformat(),
            "duration_seconds": self.duration_seconds,
            "data": self.data,
            "error": self.error,
        }


class BaseJobManager(ABC):
    """
    Base class for background job managers.

    Provides robust lifecycle management, proper shutdown handling,
    and comprehensive audit logging for financial system jobs.

    Thread-safety: This class uses asyncio locks to ensure thread-safe
    operations. All public methods are safe to call concurrently.

    Shutdown behavior: When stop() is called:
    1. The _stopping flag is set immediately
    2. The main loop will check this flag and exit cleanly
    3. If a job is currently executing, it will be allowed to complete
       (up to the shutdown_timeout_seconds)
    4. After the timeout, any remaining task will be cancelled
    5. The engine reference is NOT disposed by this class - that's the
       caller's responsibility
    """

    # Default shutdown timeout in seconds
    DEFAULT_SHUTDOWN_TIMEOUT = 30.0

    # Minimum interval to prevent runaway jobs
    MINIMUM_INTERVAL_SECONDS = 5

    def __init__(
        self,
        engine: AsyncEngine,
        job_name: str,
        interval_seconds: int = 60,
        initial_delay_seconds: int = 5,
        shutdown_timeout_seconds: float = None,
        enabled: bool = True,
        job_started_event_code: SystemLogEventCode = None,
        job_completed_event_code: SystemLogEventCode = None,
        job_failed_event_code: SystemLogEventCode = None,
        leader_lease=None,
        quiet: bool = False,
    ):
        """
        Initialize the job manager.

        Args:
            engine: AsyncEngine for database connections
            job_name: Human-readable name for this job (used in logs)
            interval_seconds: How often to run the job
            initial_delay_seconds: Delay before first execution
            shutdown_timeout_seconds: How long to wait for graceful shutdown
            enabled: Whether the job should execute (can be toggled at runtime)
            job_started_event_code: Custom event code for job start (default: JobStarted)
            job_completed_event_code: Custom event code for job complete (default: JobCompleted)
            job_failed_event_code: Custom event code for job failure (default: JobFailed)
            quiet: Record only failures. A job that runs every few seconds (the
                call sweep) would otherwise write two system log rows and two
                events per run; its successes are logged at debug level.
        """
        if interval_seconds < self.MINIMUM_INTERVAL_SECONDS:
            raise ValueError(
                f"Interval must be at least {self.MINIMUM_INTERVAL_SECONDS} seconds"
            )

        self._engine = engine
        self._job_name = job_name
        self._interval_seconds = interval_seconds
        self._initial_delay_seconds = initial_delay_seconds
        self._shutdown_timeout = (
            shutdown_timeout_seconds or self.DEFAULT_SHUTDOWN_TIMEOUT
        )
        self._enabled = enabled
        self._quiet = quiet

        # Cluster leader gate: when set, the job body only executes on the node
        # that currently holds leadership (single-node leases report True).
        self._leader_lease = leader_lease

        # State management
        self._state = JobState.STOPPED
        self._state_lock = asyncio.Lock()

        # Task management
        self._task: Optional[asyncio.Task] = None
        self._current_execution_id: Optional[str] = None

        # Shutdown synchronization
        self._stop_event = asyncio.Event()
        self._execution_complete_event = asyncio.Event()
        self._execution_complete_event.set()  # Initially no execution in progress

        # Metrics and status
        self._last_run: Optional[datetime] = None
        self._next_run: Optional[datetime] = None
        self._last_duration: Optional[float] = None
        self._last_error: Optional[str] = None
        self._last_result: Optional[JobExecutionResult] = None
        self._total_executions = 0
        self._total_failures = 0
        self._consecutive_failures = 0

        # Instance ID for audit trail
        self._instance_id = str(uuid.uuid4())[:8]

        # Custom event codes (with defaults)
        self._job_started_event_code = (
            job_started_event_code or SystemLogEventCode.JobStarted
        )
        self._job_completed_event_code = (
            job_completed_event_code or SystemLogEventCode.JobCompleted
        )
        self._job_failed_event_code = (
            job_failed_event_code or SystemLogEventCode.JobFailed
        )

        logger.info(
            f"[{self._job_name}:{self._instance_id}] Job manager initialized "
            f"(interval={interval_seconds}s, initial_delay={initial_delay_seconds}s)"
        )

    @property
    def job_name(self) -> str:
        """Get the job name."""
        return self._job_name

    @property
    def state(self) -> JobState:
        """Get the current job state."""
        return self._state

    @property
    def is_running(self) -> bool:
        """Check if the job manager is running."""
        return self._state in (JobState.RUNNING, JobState.EXECUTING, JobState.STARTING)

    @property
    def is_executing(self) -> bool:
        """Check if a job is currently executing."""
        return self._state == JobState.EXECUTING

    @property
    def interval_seconds(self) -> int:
        """Get the interval in seconds between job executions."""
        return self._interval_seconds

    @property
    def is_stopping(self) -> bool:
        """Check if the job manager is stopping."""
        return self._state == JobState.STOPPING

    @property
    def is_enabled(self) -> bool:
        """Check if the job is enabled."""
        return self._enabled

    @property
    def engine(self) -> AsyncEngine:
        """Get the database engine."""
        return self._engine

    def status(self) -> Dict[str, Any]:
        """Get comprehensive status information for monitoring and auditing."""
        return {
            "job_name": self._job_name,
            "instance_id": self._instance_id,
            "state": self._state.value,
            "enabled": self._enabled,
            "interval_seconds": self._interval_seconds,
            "initial_delay_seconds": self._initial_delay_seconds,
            "shutdown_timeout_seconds": self._shutdown_timeout,
            "last_run": self._last_run.isoformat() if self._last_run else None,
            "next_run": self._next_run.isoformat() if self._next_run else None,
            "last_duration_seconds": self._last_duration,
            "last_error": self._last_error,
            "current_execution_id": self._current_execution_id,
            "total_executions": self._total_executions,
            "total_failures": self._total_failures,
            "consecutive_failures": self._consecutive_failures,
            "last_result": self._last_result.to_dict() if self._last_result else None,
        }

    def set_enabled(self, enabled: bool) -> None:
        """Enable or disable the job (does not stop the loop, just skips execution)."""
        self._enabled = enabled
        logger.info(
            f"[{self._job_name}:{self._instance_id}] Job {'enabled' if enabled else 'disabled'}"
        )

    def set_interval(self, interval_seconds: int) -> None:
        """Set the interval for the job."""
        if interval_seconds < self.MINIMUM_INTERVAL_SECONDS:
            raise ValueError(
                f"Interval must be at least {self.MINIMUM_INTERVAL_SECONDS} seconds"
            )
        old_interval = self._interval_seconds
        self._interval_seconds = interval_seconds
        # Recalculate next run time if we have a last run
        if self._last_run:
            self._next_run = self._last_run + timedelta(seconds=self._interval_seconds)
        logger.info(
            f"[{self._job_name}:{self._instance_id}] Interval changed from "
            f"{old_interval}s to {interval_seconds}s"
        )

    async def start(self) -> None:
        """
        Start the background job.

        This method is idempotent - calling it multiple times is safe.
        """
        async with self._state_lock:
            if self._state != JobState.STOPPED:
                logger.warning(
                    f"[{self._job_name}:{self._instance_id}] Cannot start: "
                    f"current state is {self._state.value}"
                )
                return

            self._state = JobState.STARTING
            self._stop_event.clear()

        try:
            self._task = asyncio.create_task(
                self._run_loop(), name=f"{self._job_name}_{self._instance_id}"
            )

            async with self._state_lock:
                self._state = JobState.RUNNING

            logger.info(
                f"[{self._job_name}:{self._instance_id}] Started "
                f"(interval={self._interval_seconds}s)"
            )
        except Exception as e:
            async with self._state_lock:
                self._state = JobState.ERROR
            logger.error(f"[{self._job_name}:{self._instance_id}] Failed to start: {e}")
            raise

    async def stop(self) -> None:
        """
        Stop the background job gracefully.

        This method:
        1. Signals the job to stop
        2. Waits for any in-progress execution to complete (up to timeout)
        3. Cancels the task if still running after timeout
        4. Ensures clean state transition

        This method is idempotent - calling it multiple times is safe.
        """
        async with self._state_lock:
            if self._state == JobState.STOPPED:
                logger.debug(f"[{self._job_name}:{self._instance_id}] Already stopped")
                return

            if self._state == JobState.STOPPING:
                logger.debug(f"[{self._job_name}:{self._instance_id}] Already stopping")
                # Wait for stop to complete
                pass
            else:
                self._state = JobState.STOPPING

        logger.info(
            f"[{self._job_name}:{self._instance_id}] Stopping "
            f"(timeout={self._shutdown_timeout}s)..."
        )

        # Signal the loop to stop
        self._stop_event.set()

        if self._task is not None:
            # Wait for any in-progress execution to complete
            try:
                await asyncio.wait_for(
                    self._execution_complete_event.wait(),
                    timeout=self._shutdown_timeout,
                )
                logger.debug(
                    f"[{self._job_name}:{self._instance_id}] "
                    "In-progress execution completed"
                )
            except asyncio.TimeoutError:
                logger.warning(
                    f"[{self._job_name}:{self._instance_id}] "
                    f"Timed out waiting for execution to complete after "
                    f"{self._shutdown_timeout}s"
                )

            # Cancel the task
            self._task.cancel()

            try:
                await self._task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.error(
                    f"[{self._job_name}:{self._instance_id}] "
                    f"Error during task cleanup: {e}"
                )

            self._task = None

        async with self._state_lock:
            self._state = JobState.STOPPED

        logger.info(f"[{self._job_name}:{self._instance_id}] Stopped")

    async def run_once(self) -> JobExecutionResult:
        """
        Run the job immediately (manual trigger).

        This bypasses the loop and executes the job directly.
        Can be called even if the job manager is not started.

        Returns:
            JobExecutionResult with execution details
        """
        logger.info(f"[{self._job_name}:{self._instance_id}] Manual trigger")
        return await self._execute_with_logging()

    def _check_engine_valid(self) -> bool:
        """
        Check if the database engine is still valid.

        Returns True if the engine appears usable, False otherwise.
        """
        if self._engine is None:
            return False

        # Check if the engine's pool is disposed
        try:
            # This is a lightweight check that doesn't actually connect
            pool = self._engine.pool
            if pool is None:
                return False
            # Check if pool is invalidated (specific to some pool types)
            if hasattr(pool, "_invalidated") and pool._invalidated:
                return False
            return True
        except Exception:
            return False

    async def _run_loop(self) -> None:
        """Main loop for running the job periodically."""
        # Initial delay before first run
        try:
            await asyncio.wait_for(
                self._stop_event.wait(), timeout=self._initial_delay_seconds
            )
            # If we get here, stop was requested during initial delay
            logger.debug(
                f"[{self._job_name}:{self._instance_id}] "
                "Stop requested during initial delay"
            )
            return
        except asyncio.TimeoutError:
            # Normal case - initial delay completed
            pass

        while not self._stop_event.is_set():
            # Calculate next run time
            self._next_run = datetime.now(timezone.utc) + timedelta(
                seconds=self._interval_seconds
            )

            # Check if enabled before execution
            if self._enabled:
                # Check engine validity before executing
                if not self._check_engine_valid():
                    logger.error(
                        f"[{self._job_name}:{self._instance_id}] "
                        "Engine is no longer valid, stopping job"
                    )
                    break

                # Cluster singleton gate: skip this tick unless we are the
                # elected leader. Single-node leases always report leader.
                if self._leader_lease is not None and not self._leader_lease.is_leader:
                    logger.debug(
                        f"[{self._job_name}:{self._instance_id}] "
                        "Not cluster leader, skipping execution"
                    )
                else:
                    try:
                        await self._execute_with_logging()
                    except asyncio.CancelledError:
                        logger.debug(
                            f"[{self._job_name}:{self._instance_id}] "
                            "Cancelled during execution"
                        )
                        raise
                    except Exception as e:
                        # Log but don't crash the loop
                        logger.error(
                            f"[{self._job_name}:{self._instance_id}] "
                            f"Unhandled error in execution: {e}\n"
                            f"{traceback.format_exc()}"
                        )
            else:
                logger.debug(
                    f"[{self._job_name}:{self._instance_id}] "
                    "Disabled, skipping execution"
                )

            # Wait for next interval or stop signal
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._interval_seconds
                )
                # Stop was requested
                logger.debug(
                    f"[{self._job_name}:{self._instance_id}] "
                    "Stop requested during interval wait"
                )
                break
            except asyncio.TimeoutError:
                # Normal case - interval completed
                continue

    async def _execute_with_logging(self) -> JobExecutionResult:
        """
        Execute the job with comprehensive logging and error handling.

        This method:
        1. Sets up execution tracking
        2. Logs start to database
        3. Calls the subclass implementation
        4. Logs completion/failure to database
        5. Emits events
        6. Updates metrics
        """
        execution_id = str(uuid.uuid4())
        start_time = datetime.now(timezone.utc)

        # Track execution state
        async with self._state_lock:
            old_state = self._state
            self._state = JobState.EXECUTING

        self._current_execution_id = execution_id
        self._execution_complete_event.clear()
        self._last_run = start_time

        logger.debug(
            f"[{self._job_name}:{self._instance_id}] "
            f"Starting execution {execution_id}"
        )

        result_data: Dict[str, Any] = {}
        error_msg: Optional[str] = None

        try:
            if not self._quiet:
                # Log job start
                await self._log_to_db(
                    self._job_started_event_code,
                    f"{self._job_name.capitalize()} job started (execution_id={execution_id})",
                )

                # Emit start event
                await self._emit_event(
                    EventType.JOB_STARTED,
                    execution_id,
                    start_time,
                    None,  # No end_time for start events
                    {},
                )

            # Execute the actual job (subclass implementation)
            result_data = await self._execute_job()

            # Success
            end_time = datetime.now(timezone.utc)
            self._last_duration = (end_time - start_time).total_seconds()
            self._last_error = None
            self._total_executions += 1
            self._consecutive_failures = 0

            if not self._quiet:
                # Log completion
                await self._log_to_db(
                    self._job_completed_event_code,
                    f"{self._job_name.capitalize()} job completed in {self._last_duration:.2f}s "
                    f"(execution_id={execution_id})",
                )

                # Emit success event
                await self._emit_event(
                    EventType.JOB_COMPLETED,
                    execution_id,
                    start_time,
                    end_time,
                    result_data,
                )

            result = JobExecutionResult(
                success=True,
                start_time=start_time,
                end_time=end_time,
                data=result_data,
                execution_id=execution_id,
            )

            (logger.debug if self._quiet else logger.info)(
                f"[{self._job_name}:{self._instance_id}] "
                f"Execution {execution_id} completed in {self._last_duration:.2f}s"
            )

        except asyncio.CancelledError:
            # Special handling for cancellation - don't treat as failure
            end_time = datetime.now(timezone.utc)
            self._last_duration = (end_time - start_time).total_seconds()
            error_msg = "Cancelled"

            logger.warning(
                f"[{self._job_name}:{self._instance_id}] "
                f"Execution {execution_id} cancelled after {self._last_duration:.2f}s"
            )

            result = JobExecutionResult(
                success=False,
                start_time=start_time,
                end_time=end_time,
                error=error_msg,
                execution_id=execution_id,
            )

            # Re-raise to properly propagate cancellation
            raise

        except Exception as e:
            # Failure
            end_time = datetime.now(timezone.utc)
            self._last_duration = (end_time - start_time).total_seconds()
            error_msg = str(e)
            self._last_error = error_msg
            self._total_executions += 1
            self._total_failures += 1
            self._consecutive_failures += 1

            logger.error(
                f"[{self._job_name}:{self._instance_id}] "
                f"Execution {execution_id} failed after {self._last_duration:.2f}s: {e}\n"
                f"{traceback.format_exc()}"
            )

            # Log failure (with extra error handling)
            try:
                await self._log_to_db(
                    self._job_failed_event_code,
                    f"{self._job_name.capitalize()} job failed: {error_msg} "
                    f"(execution_id={execution_id})",
                )
            except Exception as log_error:
                logger.error(
                    f"[{self._job_name}:{self._instance_id}] "
                    f"Failed to log job failure: {log_error}"
                )

            # Emit failure event (with extra error handling)
            try:
                await self._emit_event(
                    EventType.JOB_FAILED,
                    execution_id,
                    start_time,
                    end_time,
                    {"error": error_msg},
                )
            except Exception as event_error:
                logger.error(
                    f"[{self._job_name}:{self._instance_id}] "
                    f"Failed to emit job failed event: {event_error}"
                )

            result = JobExecutionResult(
                success=False,
                start_time=start_time,
                end_time=end_time,
                error=error_msg,
                execution_id=execution_id,
            )

        finally:
            # Always restore state and signal completion
            self._current_execution_id = None
            self._last_result = result
            self._execution_complete_event.set()

            async with self._state_lock:
                # Only transition back if we're still in EXECUTING state
                # (could be STOPPING if stop was called during execution)
                if self._state == JobState.EXECUTING:
                    self._state = (
                        old_state
                        if old_state != JobState.STARTING
                        else JobState.RUNNING
                    )

        return result

    async def _log_to_db(self, event_code: SystemLogEventCode, message: str) -> None:
        """Log an event to the database system log."""
        if not self._check_engine_valid():
            logger.warning(
                f"[{self._job_name}:{self._instance_id}] "
                f"Cannot log to DB - engine invalid: {message}"
            )
            return

        try:
            async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
                log_entry = SystemLog(
                    event_time=datetime.now(timezone.utc),
                    event_code=int(event_code) if event_code is not None else None,
                    event_desc=message,
                )
                session.add(log_entry)
                await session.commit()
        except Exception as e:
            logger.error(
                f"[{self._job_name}:{self._instance_id}] "
                f"Failed to write to system log: {e}"
            )

    async def _emit_event(
        self,
        event_type: EventType,
        execution_id: str,
        start_time: datetime,
        end_time: Optional[datetime],
        data: Dict[str, Any],
    ) -> None:
        """Emit a job event."""
        try:
            event_data: Dict[str, Any] = {
                "job_name": self._job_name,
                "instance_id": self._instance_id,
                "execution_id": execution_id,
                "start_time": start_time.isoformat(),
                **data,
            }
            # Only include end_time and duration if provided (not for JOB_STARTED)
            if end_time is not None:
                event_data["end_time"] = end_time.isoformat()
                event_data["duration_seconds"] = (end_time - start_time).total_seconds()

            event = TxEvent(
                event_type=event_type,
                category=EventCategory.SYSTEM,
                channel="events.system.jobs",
                data=event_data,
            )
            await emit_event(event)
        except Exception as e:
            logger.error(
                f"[{self._job_name}:{self._instance_id}] " f"Failed to emit event: {e}"
            )

    @abstractmethod
    async def _execute_job(self) -> Dict[str, Any]:
        """
        Execute the actual job logic.

        Subclasses must implement this method with their specific job logic.

        Returns:
            A dictionary with job results/metrics for logging and events

        Raises:
            Any exception if the job fails
        """
        pass
