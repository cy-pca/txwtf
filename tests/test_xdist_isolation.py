"""The per-worker isolation tests/conftest.py applies under pytest-xdist.

Each worker gets its own database and Redis database number, so the
integration lanes can run in parallel against one PostgreSQL, MySQL or Redis
server without workers resetting or flushing each other's data.
"""

import pytest

from tests.conftest import _worker_database_url, _worker_index, _worker_redis_url


def test_worker_index():
    assert _worker_index("gw0") == 0
    assert _worker_index("gw12") == 12


def test_postgres_url_gets_a_database_per_worker():
    url = "postgresql+asyncpg://txwtf_test:txwtf_test_password@postgres:5432/txwtf_test"
    assert _worker_database_url(url, "gw3") == (
        "postgresql+asyncpg://txwtf_test:txwtf_test_password@postgres:5432/txwtf_test_gw3"
    )


def test_mysql_url_keeps_its_password_and_query():
    url = "mysql+aiomysql://u:p%40ss@localhost:3307/txwtf_test?charset=utf8mb4"
    assert _worker_database_url(url, "gw1") == (
        "mysql+aiomysql://u:p%40ss@localhost:3307/txwtf_test_gw1?charset=utf8mb4"
    )


def test_redis_url_gets_a_database_number_per_worker():
    # Workers count up from the configured number and wrap at 16.
    assert _worker_redis_url("redis://redis:6379/15", "gw0") == "redis://redis:6379/15"
    assert _worker_redis_url("redis://redis:6379/15", "gw2") == "redis://redis:6379/1"
    assert (
        _worker_redis_url("redis://localhost:6391", "gw1") == "redis://localhost:6391/1"
    )


def test_redis_url_without_a_database_number_is_left_alone():
    url = "unix:///run/valkey.sock"
    assert _worker_redis_url(url, "gw1") == url


def test_more_workers_than_redis_databases_is_an_error():
    with pytest.raises(RuntimeError):
        _worker_redis_url("redis://redis:6379/0", "gw16")
