"""
Pytest configuration and shared fixtures for txwtf tests.

This module provides:
- Docker-based Redis fixture for integration tests
- Database fixtures for API tests
- Common test utilities
"""

import asyncio
import os
import subprocess
import sys
import time
import unittest
import warnings
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Generator, Optional

import pytest
import pytest_asyncio

from tests import stack_dump

# =============================================================================
# Disable background jobs for unit tests
# =============================================================================
# Background jobs (stats, user_status, notification_email, wallet) open their
# own database sessions that compete with test sessions for SQLite file locks,
# causing "Could not refresh instance" and "StaleDataError" failures.
os.environ.setdefault("TXWTF_DISABLE_BG_JOBS", "1")


# =============================================================================
# A stub web directory in place of the SPA
# =============================================================================
# The backend serves the SPA from TXWTF_WEB_DIR. Its tests use a minimal stand-in
# (tests/fixtures/web: index.html with the branding IDs, one JS and one CSS
# file), so they don't depend on the SPA's files (docs/roadmap/SPA_SPLIT.md).
os.environ.setdefault(
    "TXWTF_WEB_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "web"),
)


# =============================================================================
# Per-worker isolation for parallel runs (pytest-xdist)
# =============================================================================
# The suite shares one database, and reset_test_database() truncates it between
# tests. Run that in parallel unchanged and workers wipe each other's rows
# mid-test, so give every worker its own database, Redis database and upload
# directory.
#
# This has to happen at conftest import, before anything calls get_engine():
# the URL is read from the environment when the engine is built, so an override
# installed in a fixture or in pytest_sessionstart can land too late.
#
# File-backed SQLite gets a file per worker; an in-memory URL is already
# per-process and therefore per-worker. PostgreSQL and MySQL get a database per
# worker on the same server (txwtf_test -> txwtf_test_gw0), which
# pytest_sessionstart creates when it is missing.
_DB_URL_VARS = ("TXWTF_API_DB_URL", "TXWTF_API_DATABASE_URL", "TXWTF_TEST_DB_URL")

# Worker database URL -> the configured URL it was derived from, which names a
# database that exists and so can be connected to to create the worker's.
_WORKER_DB_BASES = {}


def _worker_index(worker: str) -> int:
    digits = "".join(ch for ch in worker if ch.isdigit())
    return int(digits) if digits else 0


def _worker_database_url(url: str, worker: str) -> str:
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    worker_url = parsed.set(database=f"{parsed.database}_{worker}")
    return worker_url.render_as_string(hide_password=False)


def _worker_redis_url(url: str, worker: str) -> str:
    """Point a ``redis://host:port/N`` URL at a database number of the worker's own.

    Registry tests flush their Redis database (clear_registry), so workers
    sharing one would wipe each other's keys mid-test. Workers count up from the
    configured database, wrapping at the default 16.
    """
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit(url)
    number = parts.path.lstrip("/")
    if parts.scheme not in ("redis", "rediss") or not (number or "0").isdigit():
        return url
    index = _worker_index(worker)
    if index >= 16:
        raise RuntimeError(f"{worker}: more xdist workers than Redis databases (16)")
    return urlunsplit(parts._replace(path=f"/{(int(number or 0) + index) % 16}"))


def _isolate_worker_environment() -> None:
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if not worker:
        return

    for var in _DB_URL_VARS:
        url = os.environ.get(var, "")
        if url.startswith(("postgresql", "mysql", "mariadb")):
            worker_url = _worker_database_url(url, worker)
            _WORKER_DB_BASES[worker_url] = url
            os.environ[var] = worker_url
            continue
        if not url or "sqlite" not in url or "memory" in url or ":///" not in url:
            continue
        prefix, _, path = url.partition(":///")
        stem, dot, ext = path.rpartition(".")
        # rpartition returns ('', '', path) when there is no dot at all.
        path = f"{stem}-{worker}{dot}{ext}" if stem else f"{path}-{worker}"
        os.environ[var] = f"{prefix}:///{path}"

    redis_url = os.environ.get("TXWTF_REDIS_URL")
    if redis_url:
        os.environ["TXWTF_REDIS_URL"] = _worker_redis_url(redis_url, worker)

    storage = os.environ.get("TXWTF_STORAGE_PATH")
    if storage:
        os.environ["TXWTF_STORAGE_PATH"] = os.path.join(storage, worker)


_isolate_worker_environment()


def _create_worker_database(worker_url: str, base_url: str) -> None:
    """Create a worker's PostgreSQL/MySQL database beside the configured one.

    Connects to the configured database, which exists, in autocommit mode:
    PostgreSQL cannot run CREATE DATABASE inside a transaction. The database
    user needs the right to create it; see the MySQL lane in ci.yaml.
    """
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine

    name = make_url(worker_url).database

    async def _create():
        engine = create_async_engine(base_url, isolation_level="AUTOCOMMIT")
        try:
            async with engine.connect() as conn:
                if engine.dialect.name == "postgresql":
                    exists = await conn.scalar(
                        text("SELECT 1 FROM pg_database WHERE datname = :name"),
                        {"name": name},
                    )
                    if not exists:
                        await conn.execute(text(f'CREATE DATABASE "{name}"'))
                else:
                    await conn.execute(text(f"CREATE DATABASE IF NOT EXISTS `{name}`"))
        finally:
            await engine.dispose()

    asyncio.run(_create())


# =============================================================================
# Database Reset for PostgreSQL and SQLite Tests
# =============================================================================


def pytest_sessionstart(session):
    """Reset database at the start of test session.

    This runs once before any tests, ensuring a clean database state.
    Tests should use gen_user() to create unique usernames to avoid conflicts.
    """
    import asyncio
    from pathlib import Path

    # Under xdist the controller runs no tests; each worker resets its own
    # database. Resetting the configured one here as well would, on
    # PostgreSQL, terminate the connections workers make to it to create
    # theirs (reset_db ends every other backend on its database).
    config = session.config
    if not hasattr(config, "workerinput") and config.getoption(
        "numprocesses", default=None
    ):
        return

    # Check both possible environment variable names
    db_url = os.environ.get("TXWTF_API_DATABASE_URL", "") or os.environ.get(
        "TXWTF_API_DB_URL", ""
    )

    if not db_url:
        return

    if db_url in _WORKER_DB_BASES:
        _create_worker_database(db_url, _WORKER_DB_BASES[db_url])

    # The URL's scheme names the backend, as txwtf.core.db.db_backend reads
    # it. Read it with SQLAlchemy directly rather than through that helper:
    # this hook runs before pytest-cov's own pytest_sessionstart, which is
    # where it starts measuring in an xdist worker, so importing any txwtf
    # module here hides the whole package's import-time lines from coverage
    # (model.py measured 1% and the unit lane missed its fail_under).
    from sqlalchemy.engine import make_url

    backend = make_url(db_url).get_backend_name()
    if backend == "postgresql":
        from txwtf.core.db import get_engine, reset_db, ensure_system_user, init_db

        async def _reset():
            engine = get_engine(db_url, use_null_pool=True)
            await reset_db(engine)
            await init_db(engine)
            await ensure_system_user(engine)
            await engine.dispose()

        # Run the async function synchronously
        asyncio.run(_reset())

    elif backend == "sqlite" and "memory" not in db_url:
        # For file-based SQLite, remove old database files to start fresh
        # Extract the file path from the URL (e.g., sqlite+aiosqlite:///./test.db)
        if ":///" in db_url:
            db_path = db_url.split(":///")[-1]
            if db_path.startswith("./"):
                db_path = db_path[2:]

            # Remove database and WAL files
            for suffix in ["", "-shm", "-wal"]:
                path = Path(db_path + suffix)
                if path.exists():
                    path.unlink()
                    print(f"Removed old database file: {path}")


# =============================================================================
# Global Singleton Cleanup Between Tests
# =============================================================================
# The LifespanManager has a 5-second shutdown timeout. If the lifespan's
# sequential shutdown of background jobs exceeds this, global singletons
# (event bus, job managers) aren't cleaned up. Their asyncio.Event/Lock
# objects stay bound to the old test's event loop, causing
# "RuntimeError: ... is bound to a different event loop" in subsequent tests.


@pytest.fixture(autouse=True)
def _isolate_resumable_uploads(tmp_path):
    """Redirect resumable-upload staging to a per-test temp directory.

    The default path (``/tmp/txwtf-resumable``) is shared across CI runs and
    can accumulate files owned by different UIDs, causing PermissionError.
    """
    os.environ["TXWTF_RESUMABLE_TMP"] = str(tmp_path / "txwtf-resumable")
    yield
    os.environ.pop("TXWTF_RESUMABLE_TMP", None)


@pytest.fixture(autouse=True)
def _isolate_decimal_context():
    """Restore the global ``decimal`` context after each test.

    Some test modules (e.g. test_bank, test_mkt) intentionally lower the
    global context precision (``getcontext().prec = 6``) for tolerance-free
    assertions. Because the ``decimal`` context is thread-global, that change
    leaks into later tests and can make ordinary ``quantize`` calls raise
    ``decimal.InvalidOperation`` (observed breaking the federation-value
    suite). Snapshot and restore the context around every test so precision
    changes stay local to the test that made them.

    The test also gets its own copy to change. ``contextvars.copy_context()``
    is shallow, so a context captured earlier (an ``IsolatedAsyncioTestCase``
    takes one when it is collected) holds the same ``decimal.Context`` object,
    and changing that object in place would reach it too.
    """
    import decimal

    saved = decimal.getcontext().copy()
    decimal.setcontext(saved.copy())
    yield
    decimal.setcontext(saved)


@pytest.fixture(autouse=True)
def _reset_global_singletons():
    """Reset all global asyncio singletons after each test.

    This prevents stale asyncio.Event/Lock objects from one test's event loop
    from leaking into the next test's event loop.
    """
    yield
    # After each test, forcefully reset all globals.
    # We can't use await here (sync fixture), so we directly set to None.
    # The proper async stop functions should have been called during lifespan
    # shutdown, but if that timed out, we need this safety net.
    import txwtf.core.events
    import txwtf.core.jobs
    import txwtf.core.notification_email
    import txwtf.api.websocket

    txwtf.core.events._event_bus = None
    txwtf.core.jobs._job_manager = None
    txwtf.core.jobs._status_job_manager = None
    txwtf.core.jobs._wallet_job_manager = None
    txwtf.core.notification_email._notification_email_job_manager = None

    # Reset the ConnectionManager (its asyncio.Lock is bound to the old loop)
    txwtf.api.websocket.manager = txwtf.api.websocket.ConnectionManager()

    # Optional: reset retention and registry if imported
    try:
        import txwtf.core.retention

        txwtf.core.retention._retention_job_manager = None
    except (ImportError, AttributeError):
        pass
    try:
        import txwtf.core.registry.client

        txwtf.core.registry.client._default_client = None
    except (ImportError, AttributeError):
        pass


# Check if docker is available
def _docker_available() -> bool:
    """Check if docker is available and running."""
    try:
        result = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            timeout=5,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


# Valkey replaces Redis (RSALv2/SSPL since 7.4); same image as the compose files.
VALKEY_TEST_IMAGE = "valkey/valkey:9.1.2-alpine"


def _start_redis_container(
    container_name: str = "txwtf-test-redis",
    port: int = 6399,  # Use non-standard port to avoid conflicts
    db: int = 15,
) -> Optional[str]:
    """
    Start a Valkey (Redis-compatible) container for testing.

    Returns the container ID if successful, None otherwise.
    """
    # Check if container already exists
    result = subprocess.run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"name={container_name}",
            "--format",
            "{{.ID}}",
        ],
        capture_output=True,
        text=True,
    )

    existing_id = result.stdout.strip()
    if existing_id:
        # Stop and remove existing container
        subprocess.run(["docker", "rm", "-f", container_name], capture_output=True)

    # Start new container
    result = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            container_name,
            "-p",
            f"{port}:6379",
            VALKEY_TEST_IMAGE,
            "valkey-server",
            "--appendonly",
            "no",
            "--save",
            "",
        ],
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        print(f"Failed to start Redis container: {result.stderr}")
        return None

    container_id = result.stdout.strip()

    # Wait for Redis to be ready
    for _ in range(30):  # 30 second timeout
        check = subprocess.run(
            ["docker", "exec", container_name, "valkey-cli", "ping"],
            capture_output=True,
            text=True,
        )
        if check.returncode == 0 and "PONG" in check.stdout:
            return container_id
        time.sleep(1)

    # Timeout - cleanup
    subprocess.run(["docker", "rm", "-f", container_name], capture_output=True)
    return None


def _stop_redis_container(container_name: str = "txwtf-test-redis") -> None:
    """Stop and remove the Redis test container."""
    subprocess.run(
        ["docker", "rm", "-f", container_name],
        capture_output=True,
    )


# Redis port for tests
REDIS_TEST_PORT = 6399
REDIS_TEST_DB = 15
REDIS_CONTAINER_NAME = "txwtf-test-redis"


# Session-scoped fixture to manage Redis Docker container
@pytest.fixture(scope="session")
def redis_docker() -> Generator[Optional[str], None, None]:
    """
    Session-scoped fixture that provides a Redis connection URL.

    If TXWTF_REDIS_URL is set (e.g., by Docker test runner), use that.
    Otherwise, start a Redis Docker container for local testing.

    Yields:
        Redis URL if available, None otherwise.
    """
    # Check if Redis URL is already provided by environment (Docker test runner)
    env_redis_url = os.environ.get("TXWTF_REDIS_URL")
    if env_redis_url:
        print(f"\nUsing Redis from environment: {env_redis_url}")
        yield env_redis_url
        return

    # Fall back to starting our own Redis container
    if not _docker_available():
        pytest.skip("Docker not available")
        yield None
        return

    container_id = _start_redis_container(
        container_name=REDIS_CONTAINER_NAME,
        port=REDIS_TEST_PORT,
        db=REDIS_TEST_DB,
    )

    if container_id is None:
        pytest.skip("Failed to start Redis container")
        yield None
        return

    redis_url = f"redis://localhost:{REDIS_TEST_PORT}/{REDIS_TEST_DB}"
    print(f"\nStarted Redis container: {container_id[:12]} at {redis_url}")

    yield redis_url

    print(f"\nStopping Redis container: {container_id[:12]}")
    _stop_redis_container(REDIS_CONTAINER_NAME)


@pytest_asyncio.fixture
async def redis_client(redis_docker: Optional[str]):
    """
    Async fixture that provides a connected RegistryClient.

    Flushes the database before and after each test for isolation.
    """
    if redis_docker is None:
        pytest.skip("Redis not available")
        return

    from txwtf.core.registry import RegistryClient

    client = await RegistryClient.create(redis_docker)
    await client.flushdb()

    yield client

    await client.flushdb()
    await client.close()


@pytest_asyncio.fixture
async def registry_initialized(redis_docker: Optional[str]):
    """
    Async fixture that initializes the default registry client.

    Use this when testing the high-level registry API.
    """
    if redis_docker is None:
        pytest.skip("Redis not available")
        return

    from txwtf.core.registry import init_registry, close_registry, clear_registry

    # Ensure any previous client is closed first
    try:
        await close_registry()
    except Exception:
        pass

    await init_registry(redis_docker)
    await clear_registry()

    yield redis_docker

    await clear_registry()
    await close_registry()


def _disable_forced_asyncio_debug_mode():
    """Stop unittest from forcing asyncio debug mode -- on Windows only.

    CPython's unittest.IsolatedAsyncioTestCase hardcodes
    ``asyncio.Runner(debug=True)`` (Lib/unittest/async_case.py). Debug mode makes
    the loop capture a full traceback for every callback and coroutine
    (traceback.extract_stack -> linecache.checkcache). 60 of our test modules
    subclass IsolatedAsyncioTestCase.

    On **Windows** that instrumentation dominates runtime: the Proactor loop
    registers an IOCP callback per I/O operation and each one pays for a stack
    capture. Measured on the sandipaws-txwtf runner, interleaved A/B on the same
    test (3 pairs back-to-back so machine load hits both arms equally), passing
    both ways:

        debug OFF   5.7s  5.7s  5.6s   (median  5.7s)
        debug ON   38.7s 39.1s 39.2s   (median 39.1s)   -> ~6.9x

    On **Linux** there is no comparable win -- the epoll selector loop does far
    less per-callback work, and the cost lives elsewhere (full-app-per-test,
    password hashing, DB churn). Turning debug off globally was tried on CI and
    measured on the Unit Tests lane:

        debug on (baseline)   2h14m50s  /  3h29m26s
        debug off (global)    3h20m46s  -> no gain; landed at the slow end of
                                          the existing spread

    So we leave Linux alone and keep its debug diagnostics ("coroutine was never
    awaited", slow-callback warnings) -- they cost us nothing there, and
    disabling them would trade away real signal to buy a speedup that does not
    exist on that platform.

    Escape hatches:
        TXWTF_ASYNCIO_DEBUG=1   force debug mode ON  (even on Windows)
        TXWTF_ASYNCIO_DEBUG=0   force debug mode OFF (e.g. to profile Linux)
    """
    forced = os.environ.get("TXWTF_ASYNCIO_DEBUG")
    if forced == "1":
        return
    if forced != "0" and sys.platform != "win32":
        return

    def _setupAsyncioRunner(self):
        assert self._asyncioRunner is None, "asyncio runner is already initialized"
        self._asyncioRunner = asyncio.Runner(debug=False)

    unittest.IsolatedAsyncioTestCase._setupAsyncioRunner = _setupAsyncioRunner


def _install_lifespan_timeout_floor() -> None:
    """Floor every test's LifespanManager startup_timeout on a shared CI runner.

    Hundreds of tests build a full app under
    ``LifespanManager(app, startup_timeout=30)``. Lifespan startup is
    CPU/DB-bound and does no network I/O in this suite, but on the self-hosted
    Linux runners it has a fat I/O-latency tail: measured across ~24,100 CI
    startup samples, median is 3.5-4.9s, p99.9 ~15s, and the max-ever
    *successful* startup was 22.6s. A 30s ceiling therefore carries only ~1.3x
    margin over the observed worst case, so a single test occasionally trips it
    and fails the whole 3.5h lane -- which is now a required check. Teams have
    been bumping the timeout one test at a time (30 -> 60 -> 90); this floors it
    in one place so new tests written with 30 are covered too.

    90s restores ~4x margin over p99.9 while still catching a genuine hang: real
    startup would have to regress ~20x to reach it. This is NOT a SQLite
    lock-wait budget -- do not "derive" it from PRAGMA busy_timeout; the flaking
    tests use private per-test DB files and the lane runs serially, so there is
    no lock to wait on.

    An engagement log records any startup that would have died at the old 30s
    ceiling, so the tail-latency theory stays falsifiable: if these approach the
    floor, the theory is wrong and there is a real hang to find. Tune with
    TXWTF_LIFESPAN_STARTUP_TIMEOUT.

    NEW MEASUREMENT, and it is why the unit lane now sets that variable to 180.
    The numbers above were taken WITHOUT a coverage tracer. The unit lane now
    runs under ``--cov=txwtf`` with greenlet-aware tracing, measured at 2.4-3.2x
    on this suite, which moves the whole distribution -- not just the tail. In
    CI run 34372313532 four tests died at exactly the floor (90.0s, 90.4s,
    91.1s) while four tests in the same module PASSED at 107-112s. Dying
    *sooner* than your neighbours pass is the signature of a ceiling, not a
    hang, so the floor was the wrong number for the new regime rather than the
    theory being wrong.

    So: do not raise this further on a hunch, but do not treat 90 as sacred
    either -- it was derived for an untraced lane. Any future move needs fresh
    samples taken under the tracer that lane actually runs.

    Shutdown is floored too, at TXWTF_LIFESPAN_SHUTDOWN_TIMEOUT (default 60s,
    what the tests that set it already pass). On the raising path (a test body
    raising) asgi_lifespan never calls shutdown() at all, and where it does,
    shutdown usually measures ~0.02s. But on a loaded runner it once took over
    asgi_lifespan's 5s default: cy-pca/txwtf#11's Unit Tests (run 45137947698,
    3h24m instead of ~2.5h) failed
    test_admin_oidc_api::test_deleting_an_unknown_client_reports_not_deleted
    with a TimeoutError raised from LifespanManager.shutdown().
    """
    import inspect
    import logging
    import time

    import asgi_lifespan._manager as _m

    orig_init = _m.LifespanManager.__init__
    if getattr(orig_init, "_txwtf_floored", False):
        return

    # Fail loudly if the private signature moves rather than silently no-op the
    # floor and let the flake regress. asgi-lifespan is pinned unbounded
    # (>=2.1.0), so a future release could change this.
    params = list(inspect.signature(orig_init).parameters)
    assert params == ["self", "app", "startup_timeout", "shutdown_timeout"], (
        f"asgi_lifespan.LifespanManager.__init__ signature changed to {params}; "
        "update _install_lifespan_timeout_floor()"
    )

    _log = logging.getLogger("txwtf.tests.lifespan_floor")

    def __init__(self, app, startup_timeout=5, shutdown_timeout=5):
        floor = float(os.environ.get("TXWTF_LIFESPAN_STARTUP_TIMEOUT", "90"))
        shutdown_floor = float(os.environ.get("TXWTF_LIFESPAN_SHUTDOWN_TIMEOUT", "60"))
        # None means "no timeout"; leave it. Otherwise raise sub-floor values.
        if startup_timeout is not None:
            startup_timeout = max(startup_timeout, floor)
        if shutdown_timeout is not None:
            shutdown_timeout = max(shutdown_timeout, shutdown_floor)
        orig_init(
            self,
            app,
            startup_timeout=startup_timeout,
            shutdown_timeout=shutdown_timeout,
        )

    __init__._txwtf_floored = True
    _m.LifespanManager.__init__ = __init__

    # Mutate the class object in place (do NOT rebind asgi_lifespan.LifespanManager)
    # so every call site is covered regardless of import style.
    orig_startup = _m.LifespanManager.startup

    async def startup(self):
        t0 = time.monotonic()
        try:
            return await orig_startup(self)
        finally:
            dt = time.monotonic() - t0
            if dt > 30.0:
                _log.warning(
                    "LIFESPAN_FLOOR_ENGAGED startup=%.1fs (old ceiling was 30s)", dt
                )

    _m.LifespanManager.startup = startup


def pytest_addoption(parser):
    stack_dump.addini(parser)


# Marker for tests that require Redis
def pytest_configure(config):
    """Register custom markers."""
    config.addinivalue_line(
        "markers", "redis: mark test as requiring Redis (will start Docker container)"
    )
    _install_lifespan_timeout_floor()
    _disable_forced_asyncio_debug_mode()
    stack_dump.configure(config)


def pytest_unconfigure(config):
    stack_dump.unconfigure(config)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item):
    """Dump every thread's stack once a test outlives ``stack_dump_timeout``,
    the GIL-safe stand-in for faulthandler_timeout (see tests/stack_dump.py)."""
    done = stack_dump.arm(item)
    try:
        return (yield)
    finally:
        if done is not None:
            done.set()


# Skip Redis tests if SKIP_REDIS_TESTS env var is set
def pytest_collection_modifyitems(config, items):
    """Modify test collection to handle Redis test skipping."""
    if os.environ.get("SKIP_REDIS_TESTS"):
        skip_redis = pytest.mark.skip(reason="SKIP_REDIS_TESTS is set")
        for item in items:
            if "redis" in item.keywords:
                item.add_marker(skip_redis)


# =============================================================================
# API Testing Fixtures
# =============================================================================


@asynccontextmanager
async def get_test_client(app, headers=None):
    """Create an async test client for the app."""
    from httpx import ASGITransport, AsyncClient

    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


@pytest_asyncio.fixture
async def registry_api_app(redis_docker: Optional[str]):
    """
    Async fixture that provides a full FastAPI app with registry router and auth.

    Uses the Docker Redis instance and sets up a complete app with database.
    """
    if redis_docker is None:
        pytest.skip("Redis not available")
        return

    from asgi_lifespan import LifespanManager
    from txwtf.api import create_app
    from txwtf.core.registry import init_registry, close_registry, clear_registry

    # Set TXWTF_REDIS_URL environment for the app
    old_redis_url = os.environ.get("TXWTF_REDIS_URL")
    os.environ["TXWTF_REDIS_URL"] = redis_docker

    # Ensure any previous client is closed first
    try:
        await close_registry()
    except Exception:
        pass

    # Initialize registry with test Redis
    await init_registry(redis_docker)
    await clear_registry()

    try:
        # Create full app with database and auth
        app = create_app()

        # Yield the FastAPI app itself, not ``manager.app``: that is
        # asgi-lifespan's state-passing closure around it, which has no
        # ``_engine`` for _promote_to_super_admin to use. txwtf's lifespan
        # yields no state, so requests sent straight to ``app`` see the same.
        async with LifespanManager(app, shutdown_timeout=60):
            yield app
    finally:
        await clear_registry()
        await close_registry()

        # Restore old TXWTF_REDIS_URL
        if old_redis_url is not None:
            os.environ["TXWTF_REDIS_URL"] = old_redis_url
        elif "TXWTF_REDIS_URL" in os.environ:
            del os.environ["TXWTF_REDIS_URL"]


async def _promote_to_super_admin(app, username: str) -> None:
    """Set the ``User.is_admin`` column on ``username``.

    Note this is *not* the same as :func:`make_user_admin`, which adds the
    user to the admin *group*. ``txwtf.api.registry._registry_is_admin``
    deliberately consults only the ``User.is_admin`` column and never group
    permissions, so group membership does not authorize registry writes.

    Registration sets that column for exactly one account: the genuine first
    user, ``id == 1``. That makes any fixture relying on it order-dependent --
    a module run on its own registers id 1 and is a super-admin, while the
    same module in a full-suite run gets a later id, is confined to its own
    ``users/<id>/`` subtree, and 403s on every shared path. Promoting
    explicitly removes the dependency on registration order.

    Uses the app's own engine rather than building a new one: under in-memory
    SQLite a second engine is a different database entirely.
    """
    from sqlalchemy import select as sa_select

    from txwtf.core.db import get_session
    from txwtf.core.model import User

    async with get_session(app._engine) as session:
        result = await session.execute(sa_select(User).where(User.username == username))
        user = result.scalars().first()
        if user is None:
            raise RuntimeError(f"Cannot promote unknown user: {username}")
        user.is_admin = True
        session.add(user)
        await session.commit()


async def _register_and_get_token(app, super_admin: bool = False) -> str:
    """Helper to register a test user and get auth token.

    Set ``super_admin`` for tests that address shared or root registry paths;
    without it the caller may only touch its own ``users/<id>/`` namespace.
    """
    from txwtf.core import gen_user

    fakeuser = gen_user()

    async with get_test_client(app) as ac:
        # Register
        data = {
            "username": fakeuser.username,
            "password": fakeuser.password,
            "verify_password": fakeuser.password,
            "name": fakeuser.name,
            "email": fakeuser.email,
            "add_user_to_default_group": True,
        }
        response = await ac.post("/user/register", json=data)
        if response.status_code != 200:
            raise RuntimeError(f"Failed to register user: {response.text}")

        if super_admin:
            await _promote_to_super_admin(app, fakeuser.username)

        # Login
        login_data = {
            "username": fakeuser.username,
            "password": fakeuser.password,
        }
        response = await ac.post("/user/login", json=login_data)
        if response.status_code != 200:
            raise RuntimeError(f"Failed to login: {response.text}")

        return response.json()["token"]


@pytest_asyncio.fixture
async def registry_api_client(registry_api_app):
    """
    Async fixture that provides an authenticated httpx AsyncClient for registry API testing.
    """
    # These tests address shared/root paths (app/config, parent/, stats/,
    # and the root _children listing), all of which require an admin.
    token = await _register_and_get_token(registry_api_app, super_admin=True)
    headers = {"Authorization": f"Bearer {token}"}
    async with get_test_client(registry_api_app, headers=headers) as client:
        yield client


@pytest_asyncio.fixture
async def registry_txwtf_client(redis_docker: Optional[str]):
    """
    Async fixture that provides a TxwtfClient with registry support.

    Uses ASGITransport to connect to a test app with full txwtf API.
    """
    if redis_docker is None:
        pytest.skip("Redis not available")
        return

    import httpx
    from asgi_lifespan import LifespanManager
    from txwtf.api import create_app
    from txwtf.client import TxwtfClient
    from txwtf.core.registry import init_registry, close_registry, clear_registry

    # Set TXWTF_REDIS_URL environment for the app
    old_redis_url = os.environ.get("TXWTF_REDIS_URL")
    os.environ["TXWTF_REDIS_URL"] = redis_docker

    # Ensure any previous client is closed first
    try:
        await close_registry()
    except Exception:
        pass

    # Initialize registry
    await init_registry(redis_docker)
    await clear_registry()

    try:
        # Create the full app
        app = create_app()

        async with LifespanManager(app, shutdown_timeout=60) as manager:
            # Create client with ASGI transport
            client = TxwtfClient("http://localhost")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://localhost",
            )

            # Register and login a test user
            from txwtf.core import gen_user

            fakeuser = gen_user()

            await client.user.register(
                username=fakeuser.username,
                password=fakeuser.password,
                verify_password=fakeuser.password,
                name=fakeuser.name,
                email=fakeuser.email,
                add_user_to_default_group=True,
            )
            # The SDK tests address shared paths (app/config, counter,
            # parent/, ...), which only an admin may write; see
            # _promote_to_super_admin.
            await _promote_to_super_admin(app, fakeuser.username)

            login_result = await client.user.login(
                username=fakeuser.username,
                password=fakeuser.password,
            )
            client.set_token(login_result["token"])

            yield client

            await client.close()
    finally:
        await clear_registry()
        await close_registry()

        # Restore old TXWTF_REDIS_URL
        if old_redis_url is not None:
            os.environ["TXWTF_REDIS_URL"] = old_redis_url
        elif "TXWTF_REDIS_URL" in os.environ:
            del os.environ["TXWTF_REDIS_URL"]


# =============================================================================
# Shared Test Helpers
# =============================================================================


async def make_user_admin(session, user_id):
    """Helper function to make a user an admin by adding them to the admin group.

    If the user is already in the admin group, this is a no-op.

    This function is safe to call multiple times and works correctly regardless
    of whether the admin group already exists.
    """
    from txwtf.core import get_or_create_admin_group, add_user_to_group
    from txwtf.core.errors import GroupError

    admin_group = await get_or_create_admin_group(session)
    try:
        await add_user_to_group(session, admin_group.id, user_id, do_commit=False)
        await session.commit()
    except GroupError:
        # User is already in the admin group
        pass
