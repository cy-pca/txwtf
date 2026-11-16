import os

from txwtf.core.db import ensure_system_user, get_engine, init_db, reset_db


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
