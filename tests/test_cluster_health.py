"""Tests for cluster HA plumbing: liveness/readiness probes and drain.

These boot the full ASGI app and hit the top-level ``/healthz`` and ``/readyz``
endpoints added for Part I clustering (load-balancer health checks).
"""

import pytest
import pytest_asyncio
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from tests.utils import reset_test_database


@pytest_asyncio.fixture(autouse=True)
async def _reset_db() -> None:
    await reset_test_database()


@pytest.mark.asyncio
async def test_healthz_liveness():
    app = create_app()
    async with LifespanManager(app, startup_timeout=90, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get("/healthz")
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "alive"
            assert body["node"]  # non-empty node id


@pytest.mark.asyncio
async def test_readyz_ready_when_db_reachable():
    app = create_app()
    async with LifespanManager(app, startup_timeout=90, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get("/readyz")
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "ready"
            assert body["checks"]["database"] is True
            assert body["checks"]["draining"] is False


@pytest.mark.asyncio
async def test_readyz_reports_not_ready_when_draining():
    app = create_app()
    async with LifespanManager(app, startup_timeout=90, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            # Simulate the drain flag the lifespan sets on shutdown.
            app._draining = True
            resp = await client.get("/readyz")
            assert resp.status_code == 503
            body = resp.json()
            assert body["status"] == "not_ready"
            assert body["checks"]["draining"] is True


@pytest.mark.asyncio
async def test_health_legacy_still_present():
    app = create_app()
    async with LifespanManager(app, startup_timeout=90, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get("/health")
            assert resp.status_code == 200
            assert resp.json()["status"] == "healthy"


@pytest.mark.asyncio
async def test_cluster_nodes_requires_auth():
    app = create_app()
    async with LifespanManager(app, startup_timeout=90, shutdown_timeout=60):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            resp = await client.get("/admin/cluster/nodes")
            # No token supplied -> unauthorized.
            assert resp.status_code == 401
