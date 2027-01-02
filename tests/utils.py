import os

from sqlalchemy import text

from txwtf.core.db import (
    db_backend,
    ensure_system_user,
    get_engine,
    get_session,
    init_db,
    reset_db,
)


async def reset_test_database() -> None:
    """Drop and recreate the primary database to ensure clean test state."""
    db_url = (
        os.environ.get("TXWTF_API_DB_URL")
        or os.environ.get("TXWTF_API_DATABASE_URL")
        or "sqlite+aiosqlite://"
    )
    use_null_pool = os.environ.get("TXWTF_TEST_MODE", "0") == "1"
    engine = get_engine(db_url, use_null_pool=use_null_pool)
    try:
        await reset_db(engine)
        await init_db(engine)
        await ensure_system_user(engine)
    finally:
        await engine.dispose()


async def ensure_users(engine, *user_ids: int) -> None:
    """Create bare ``User`` rows with these ids.

    For core-level tests that write rows pointing at a user (OIDC tokens,
    sessions) without registering one. SQLite doesn't enforce those foreign
    keys here, so a made-up id passes the unit lane; PostgreSQL and MySQL do,
    and refuse the insert.
    """
    from txwtf.core.model import User

    async with get_session(engine) as session:
        for user_id in user_ids:
            session.add(
                User(
                    id=user_id,
                    username=f"user{user_id}",
                    email=f"user{user_id}@example.invalid",
                    password="x",
                    name=f"User {user_id}",
                )
            )
        await session.commit()
        if db_backend(engine) == "postgresql":
            # Explicit ids don't advance the serial sequence; move it past
            # them so a later registration can't collide.
            await session.execute(
                text(
                    "SELECT setval(pg_get_serial_sequence('\"user\"', 'id'), "
                    'GREATEST((SELECT MAX(id) FROM "user"), 1))'
                )
            )
            await session.commit()
