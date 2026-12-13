from contextlib import asynccontextmanager
from typing import Optional, List

from decouple import config

from sqlalchemy import event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine, AsyncEngine

from sqlmodel import create_engine, SQLModel, Session
from sqlmodel.ext.asyncio.session import AsyncSession

# The reserved system/root principal (the ``__system__`` user, see
# ensure_system_user). Code that means to run as root passes
# ``get_session(engine, user_id=SYSTEM_USER_ID)``; nothing in the package
# relies on get_session's default (tests/test_session_principal.py).
SYSTEM_USER_ID = 0


def db_backend(db) -> str:
    """The backend a database URL or engine names: ``"sqlite"``,
    ``"postgresql"``, ``"mysql"``, ``"mariadb"``...

    Read from the URL's scheme, never by searching the whole URL: a SQLite
    file path or a database name can contain "mysql" or "postgresql". CI's
    per-job scratch directory for the MySQL lane does, and searching the URL
    once sent ``SET FOREIGN_KEY_CHECKS`` to SQLite.
    """
    return make_url(getattr(db, "url", db)).get_backend_name()


def is_missing_schema(exc: BaseException) -> bool:
    """True when ``exc`` is the database reporting an absent table.

    Each backend phrases it differently: SQLite "no such table: x", MySQL
    "Table 'db.x' doesn't exist", PostgreSQL 'relation "x" does not exist'.
    Restricted to SQLAlchemy errors so an unrelated message that happens to
    contain "does not exist" is not swallowed.
    """
    from sqlalchemy.exc import SQLAlchemyError

    if not isinstance(exc, SQLAlchemyError):
        return False
    text_ = str(exc).lower()
    return (
        "no such table" in text_
        or "doesn't exist" in text_
        or "does not exist" in text_
    )


def _set_sqlite_pragma(dbapi_conn, connection_record):
    """Set SQLite pragmas for better concurrency."""
    cursor = dbapi_conn.cursor()
    # WAL mode allows concurrent reads during writes
    cursor.execute("PRAGMA journal_mode=WAL")
    # Busy timeout in milliseconds - wait up to 30s for locks
    cursor.execute("PRAGMA busy_timeout=30000")
    # Synchronous NORMAL is faster and still safe with WAL
    cursor.execute("PRAGMA synchronous=NORMAL")
    # Increase cache size for better performance (negative = KB)
    cursor.execute("PRAGMA cache_size=-64000")
    cursor.close()


def get_engine(
    db_url: str = None, echo: bool = False, use_null_pool: bool = False
) -> AsyncEngine:
    import logging

    logger = logging.getLogger(__name__)

    if db_url is None:
        db_url = config("TXWTF_API_DATABASE_URL", default="sqlite+aiosqlite://")

    # For SQLite, use NullPool to avoid connection issues with in-memory databases
    # and StaticPool for shared memory databases
    backend = db_backend(db_url)
    pool_kwargs = {}
    if backend == "sqlite":
        if ":memory:" in db_url or "mode=memory" in db_url or "file::memory:" in db_url:
            # For in-memory databases, use StaticPool to keep a single connection alive
            from sqlalchemy.pool import StaticPool

            pool_kwargs = {
                "poolclass": StaticPool,
                "connect_args": {"check_same_thread": False},
            }
    elif use_null_pool:
        # Use NullPool for testing to avoid connection caching issues
        from sqlalchemy.pool import NullPool

        pool_kwargs = {"poolclass": NullPool}
        logger.info(f"get_engine: Using NullPool for testing")

    try:
        engine = create_async_engine(
            db_url, echo=echo, pool_pre_ping=True, **pool_kwargs
        )
    except ModuleNotFoundError as exc:
        # SQLAlchemy imports the driver named in the URL; asyncpg is optional.
        if exc.name == "asyncpg":
            raise ModuleNotFoundError(
                "PostgreSQL URLs need the asyncpg driver. Install it with: "
                "pip install 'txwtf[postgres]'",
                name=exc.name,
            ) from exc
        raise
    logger.info(
        f"get_engine: Created engine with pool_class={engine.pool.__class__.__name__}"
    )

    # Add SQLite optimizations if using SQLite
    if backend == "sqlite":
        event.listen(engine.sync_engine, "connect", _set_sqlite_pragma)

    return engine


async def init_db(engine: AsyncEngine) -> None:
    from txwtf.core import settings

    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
        # Settings (LC2): fill an empty state_node from the old tables, which a
        # backend that starts before `alembic upgrade` would otherwise read as no
        # settings at all, and give state_acl its first rows.
        await conn.run_sync(settings.prepare)


async def reset_db(engine: AsyncEngine) -> None:
    """Drop all tables. Use for testing only.

    Note: This only drops tables/schema, it does not recreate them.
    Call init_db() after this to recreate tables.
    """
    from txwtf.core import settings

    try:
        await _drop_all(engine)
    finally:
        # Settings held in memory for this database are gone with its tables.
        # Forgotten once they're gone, not before: a reconcile or a bus reload
        # that read them while they were being dropped would bring their rows
        # back, at revs the new tables' writes don't reach. In a finally, as
        # MySQL drops (and commits) one table at a time.
        settings.forget(engine)


async def _drop_all(engine: AsyncEngine) -> None:
    backend = db_backend(engine)
    async with engine.begin() as conn:
        if backend == "postgresql":
            # Terminate other connections to avoid deadlocks
            await conn.execute(text("""
                SELECT pg_terminate_backend(pid)
                FROM pg_stat_activity
                WHERE datname = current_database()
                AND pid <> pg_backend_pid()
            """))
            # For PostgreSQL, use CASCADE to handle foreign key constraints
            await conn.execute(text("DROP SCHEMA public CASCADE"))
            await conn.execute(text("CREATE SCHEMA public"))
            await conn.execute(text("GRANT ALL ON SCHEMA public TO public"))
        elif backend in ("mysql", "mariadb"):
            # MySQL enforces FK constraints and cannot sort tables for DROP
            # when an unresolvable FK cycle exists (e.g. user <-> objectmetadata).
            # SQLModel.metadata.drop_all() raises CircularDependencyError before
            # emitting any DDL, so drop each table directly with FK checks off.
            await conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
            result = await conn.execute(text("SHOW TABLES"))
            tables = [row[0] for row in result.fetchall()]
            for table_name in tables:
                await conn.execute(text(f"DROP TABLE IF EXISTS `{table_name}`"))
            await conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
        else:
            # For SQLite and others, use the standard drop_all
            await conn.run_sync(SQLModel.metadata.drop_all)


async def ensure_system_user(engine: AsyncEngine) -> None:
    """Ensure the system user (id=0) exists in the database.

    This is required for PostgreSQL which enforces foreign key constraints.
    The system user is referenced by GlobalSettings and other tables when
    operations are performed with session user_id=0 (root/system).
    """
    import logging

    logger = logging.getLogger(__name__)

    db_url = str(engine.url)
    backend = db_backend(engine)
    logger.info(f"ensure_system_user: Creating system user for {db_url[:50]}...")

    # Use a single connection for both check and insert to avoid transaction issues
    async with engine.begin() as conn:
        if backend == "sqlite":
            # For SQLite, use INSERT OR IGNORE
            result = await conn.execute(text("""
                    INSERT OR IGNORE INTO "user" (id, username, email, password, name, enabled, is_admin, email_verified, is_monetized, read_level)
                    VALUES (0, '__system__', 'system@localhost', '', 'System', 1, 1, 1, 0, -3)
                """))
            logger.info(f"ensure_system_user: SQLite INSERT result: {result.rowcount}")
        elif backend in ("mysql", "mariadb"):
            # MySQL/MariaDB quote identifiers with backticks (no ON CONFLICT;
            # use INSERT IGNORE for idempotency on duplicate-key).
            #
            # By default MySQL replaces an explicit id=0 on an AUTO_INCREMENT
            # column with the next auto-generated value, so the system user
            # would land at id=1 (or whatever) instead of id=0 and the verify
            # SELECT below would fail. Enable NO_AUTO_VALUE_ON_ZERO for this
            # connection so the literal 0 is preserved.
            await conn.execute(
                text(
                    "SET @@session.sql_mode = "
                    "CONCAT(@@session.sql_mode, ',NO_AUTO_VALUE_ON_ZERO')"
                )
            )
            result = await conn.execute(text("""
                    INSERT IGNORE INTO `user` (id, username, email, password, name, enabled, is_admin, email_verified, is_monetized, read_level)
                    VALUES (0, '__system__', 'system@localhost', '', 'System', 1, 1, 1, 0, -3)
                """))
            logger.info(f"ensure_system_user: MySQL INSERT result: {result.rowcount}")
        else:
            # PostgreSQL and other databases - use UPSERT
            result = await conn.execute(text("""
                    INSERT INTO "user" (id, username, email, password, name, enabled, is_admin, email_verified, is_monetized, read_level)
                    VALUES (0, '__system__', 'system@localhost', '', 'System', true, true, true, false, -3)
                    ON CONFLICT (id) DO NOTHING
                """))
            logger.info(
                f"ensure_system_user: PostgreSQL INSERT result: {result.rowcount}"
            )

        # Verify the user was created
        is_mysql = backend in ("mysql", "mariadb")
        user_tbl = "`user`" if is_mysql else '"user"'
        verify_result = await conn.execute(
            text(f"SELECT id, username FROM {user_tbl} WHERE id = 0")
        )
        user_row = verify_result.fetchone()
        if user_row:
            logger.info(f"ensure_system_user: Verified system user exists: {user_row}")
        else:
            logger.error("ensure_system_user: FAILED - system user was NOT created!")


@asynccontextmanager
async def get_session(
    engine: AsyncEngine,
    user_id: Optional[int] = SYSTEM_USER_ID,
    required_perms: Optional[List[int]] = None,
):
    """Get an async session with optional permission checking.

    Args:
        engine: The async database engine
        user_id: The user ID to associate with the session.
                 ``SYSTEM_USER_ID`` (0) is the reserved system/root principal
                 (the ``__system__`` user, see :func:`ensure_system_user`) used
                 for trusted internal operations. Every call in the txwtf
                 package passes ``user_id`` explicitly -- the authenticated
                 user's id in request handlers, ``SYSTEM_USER_ID`` where root
                 is intended -- and tests/test_session_principal.py fails on a
                 call that leaves it out. The default stays root only for the
                 test suite and existing external callers.
        required_perms: Optional list of permission codes to check.
                       If provided and user doesn't have these permissions,
                       a PermissionError will be raised.

    Note:
        Authorization is enforced fail-closed by
        ``txwtf.core.authorize_database_session``: a session with no bound user
        is denied, only id ``0`` is root, and non-system users are checked
        against their group permissions / ``is_admin`` flag.
    """
    async with AsyncSession(engine, expire_on_commit=False) as session:

        # Associate a user_id with the session for access control in core
        # methods. 0 is the reserved system/root principal; every other id is
        # authorized against its permissions by authorize_database_session.
        session.__user_id = user_id

        # Check required permissions if specified
        if required_perms and user_id != 0:
            from txwtf.core import _get_users_permissions
            from txwtf.core.errors import PermissionError
            from txwtf.core.codes import ErrorCode

            user_perms = await _get_users_permissions(session, user_id)
            for perm_code in required_perms:
                if perm_code not in user_perms:
                    raise PermissionError(
                        ErrorCode.AccessDenied,
                        f"User {user_id} does not have required permission {perm_code}",
                    )

        yield session

        del session.__user_id


# =============================================================================
# Read-replica routing (Part I — clustering, read/write split)
# =============================================================================
#
# Writes always go to the primary. Read-heavy paths may opt into a replica via
# ``get_read_session``. This defaults to the primary for safety: if no replica
# URL is configured (``TXWTF_API_READ_DATABASE_URL``), or a per-user
# read-your-writes window is active in Redis, reads are served by the primary.

# Redis key namespace for the read-your-writes "stick to primary" window.
RYOW_KEY_PREFIX = "txwtf:ryow:"

# Cache of replica engines keyed by URL so we reuse a single pool per replica.
_read_engine_cache: dict = {}


def get_read_engine(
    primary_engine: AsyncEngine,
    read_url: str = None,
    echo: bool = False,
) -> AsyncEngine:
    """Return an engine for read-only queries.

    Reads the replica URL from ``TXWTF_API_READ_DATABASE_URL``. When it is
    unset or identical to the primary's URL, the primary engine is returned
    unchanged so callers can always use :func:`get_read_session` safely
    (defaulting to the primary). Replica engines are created lazily and cached.
    """
    if read_url is None:
        read_url = config("TXWTF_API_READ_DATABASE_URL", default="")
    if not read_url:
        return primary_engine
    primary_url = str(primary_engine.url) if primary_engine is not None else ""
    if read_url == primary_url:
        return primary_engine
    engine = _read_engine_cache.get(read_url)
    if engine is None:
        engine = get_engine(read_url, echo=echo)
        _read_engine_cache[read_url] = engine
    return engine


async def dispose_read_engines() -> None:
    """Dispose and clear all cached replica engines (call on shutdown)."""
    for engine in list(_read_engine_cache.values()):
        try:
            await engine.dispose()
        except Exception:  # pragma: no cover - defensive
            pass
    _read_engine_cache.clear()


async def mark_recent_write(
    redis_client, user_id: Optional[int], ttl_seconds: int = 5
) -> None:
    """Open a read-your-writes window so this user's reads hit the primary.

    Call after a write the user must immediately see (post, DM). No-op without
    Redis or a real user id.
    """
    if redis_client is None or not user_id:
        return
    try:
        await redis_client.set(
            f"{RYOW_KEY_PREFIX}{user_id}", "1", ex=max(1, ttl_seconds)
        )
    except Exception:  # pragma: no cover - defensive
        pass


async def has_recent_write(redis_client, user_id: Optional[int]) -> bool:
    """Return True if the user is inside a read-your-writes window."""
    if redis_client is None or not user_id:
        return False
    try:
        return bool(await redis_client.exists(f"{RYOW_KEY_PREFIX}{user_id}"))
    except Exception:  # pragma: no cover - defensive
        return False


@asynccontextmanager
async def get_read_session(
    primary_engine: AsyncEngine,
    user_id: Optional[int] = SYSTEM_USER_ID,
    required_perms: Optional[List[int]] = None,
    *,
    read_url: str = None,
    stick_to_primary: bool = False,
    redis_client=None,
):
    """Get an async session for read-only queries, routed to a replica.

    Routes to the read replica unless (a) no replica is configured, (b)
    ``stick_to_primary`` is set, or (c) the user is inside a read-your-writes
    window in Redis — in any of which case the primary is used. Permission
    checking mirrors :func:`get_session`, including the ``user_id=0`` system
    principal contract (see :func:`get_session` for the fail-closed authz
    note); user-facing callers must pass the authenticated user's id.
    """
    engine = primary_engine
    if not stick_to_primary and not await has_recent_write(redis_client, user_id):
        engine = get_read_engine(primary_engine, read_url=read_url)

    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.__user_id = user_id

        if required_perms and user_id != 0:
            from txwtf.core import _get_users_permissions
            from txwtf.core.errors import PermissionError
            from txwtf.core.codes import ErrorCode

            user_perms = await _get_users_permissions(session, user_id)
            for perm_code in required_perms:
                if perm_code not in user_perms:
                    raise PermissionError(
                        ErrorCode.AccessDenied,
                        f"User {user_id} does not have required permission {perm_code}",
                    )

        yield session

        del session.__user_id
