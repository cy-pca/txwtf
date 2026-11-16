"""
A deployment can set its own default theme preset via the ``site_default_theme``
setting, surfaced on the public /social/site-info endpoint. The frontend applies
THEME_PRESETS[default_theme] for visitors with no saved theme in localStorage.
"""

from contextlib import asynccontextmanager
import unittest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import get_site_default_theme, set_setting
from txwtf.core.db import get_session
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost"
    ) as ac:
        yield ac


class TestSiteDefaultTheme(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()

    async def test_site_info_exposes_default_theme(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            # Defaults to empty (frontend built-in default).
            async with get_client(manager.app) as ac:
                r = await ac.get("/social/site-info")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json().get("default_theme"), "")

            # A deployment supplies its OWN default — either a built-in preset
            # key or a JSON blob of custom colors. txwtf stores it verbatim and
            # exposes it on the public endpoint (the frontend interprets it).
            client_theme = (
                '{"custom": true, "customColors": '
                '{"primary": "#00e0e0", "bgPrimary": "#0a0a12", '
                '"bgSecondary": "#0a0a12"}}'
            )
            async with get_session(self._app._engine, user_id=0) as session:
                await set_setting(
                    session, "site_default_theme", client_theme, do_commit=True
                )
                self.assertEqual(await get_site_default_theme(session), client_theme)

            async with get_client(manager.app) as ac:
                r = await ac.get("/social/site-info")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json().get("default_theme"), client_theme)


if __name__ == "__main__":
    unittest.main()
