"""
The SPA shell (index.html) ships hardcoded "TX.WTF" text and default logos, and
the frontend later overwrites them from /social/site-info -- which flashes the
default branding on first paint. The /app and /app/{path} routes now inject the
configured site title + logos server-side so the first byte of HTML already
carries the right branding. These tests pin that.
"""

from contextlib import asynccontextmanager
import unittest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import set_setting
from txwtf.core.db import get_session
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost"
    ) as ac:
        yield ac


class TestFrontendBrandingInject(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()

    async def _set_branding(self, manager):
        async with get_session(self._app._engine, user_id=0) as session:
            await set_setting(session, "site_title", "CVCPKG Portal", do_commit=True)
            await set_setting(
                session, "site_logo", "https://example.test/logo.png", do_commit=True
            )
            await set_setting(
                session,
                "site_logo_small",
                "https://example.test/logo-small.png",
                do_commit=True,
            )

    async def test_app_html_carries_configured_branding(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._set_branding(manager)
            async with get_client(manager.app) as ac:
                r = await ac.get("/app")
            self.assertEqual(r.status_code, 200)
            html = r.text
            # Real title in the first byte; default TX.WTF gone.
            self.assertIn("<title>CVCPKG Portal</title>", html)
            self.assertNotIn("<title>TX.WTF</title>", html)
            # Navbar + login titles carry the configured value.
            self.assertIn(">CVCPKG Portal<", html)
            # Logos point at the configured URLs.
            self.assertIn("https://example.test/logo.png", html)
            self.assertIn("https://example.test/logo-small.png", html)

    async def test_spa_deeplink_carries_configured_branding(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._set_branding(manager)
            async with get_client(manager.app) as ac:
                r = await ac.get("/app/profile/settings")
            self.assertEqual(r.status_code, 200)
            self.assertIn("<title>CVCPKG Portal</title>", r.text)

    async def test_default_title_still_replaces_hardcoded_tx_wtf(self):
        # Even with no custom title, the served HTML must not show the raw
        # hardcoded "TX.WTF" (it becomes the default site_title "tx.wtf").
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                r = await ac.get("/app")
            self.assertEqual(r.status_code, 200)
            self.assertNotIn("<title>TX.WTF</title>", r.text)


if __name__ == "__main__":
    unittest.main()
