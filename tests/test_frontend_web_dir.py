"""
The backend's half of the contract with the SPA (docs/FRONTEND.md, "Contract
with the backend"; docs/roadmap/SPA_SPLIT.md phase 1):

- the SPA is served from TXWTF_WEB_DIR, and /app answers 404 without one;
- the backend pages' assets (txwtf/assets) are served at their /static URLs
  and win over the SPA's copies;
- /static/config.json is {} when the SPA has none;
- every branding ID the backend fills in is filled in;
- every /app URL the backend builds is in the documented route list.
"""

import os
import re
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest import mock

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.api import web
from txwtf.api.web import ASSETS_DIR, BRANDING_IDS, resolve_web_dir
from txwtf.core import set_setting
from txwtf.core.db import get_session
from tests.utils import reset_test_database

REPO = Path(__file__).resolve().parent.parent
STUB_WEB_DIR = Path(__file__).resolve().parent / "fixtures" / "web"
FRONTEND_MD = REPO / "docs" / "FRONTEND.md"

# Files that build /app URLs (docs/FRONTEND.md#app-routes).
APP_URL_EMITTERS = (
    "txwtf/core/search.py",
    "txwtf/core/federation.py",
    "txwtf/api/social.py",
)


@asynccontextmanager
async def get_client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost"
    ) as ac:
        yield ac


def documented_app_routes():
    """The route column of the app-routes table in docs/FRONTEND.md."""
    text = FRONTEND_MD.read_text(encoding="utf-8")
    block = re.search(
        r"<!-- app-routes:begin -->(.*?)<!-- app-routes:end -->", text, re.S
    )
    assert block, "app-routes table not found in docs/FRONTEND.md"
    return re.findall(r"^\| `(/app/[^`]+)` \|", block.group(1), re.M)


class TestResolveWebDir(unittest.TestCase):
    def test_argument_wins(self):
        with mock.patch.dict(os.environ, {"TXWTF_WEB_DIR": "/from/env"}):
            self.assertEqual(resolve_web_dir("/from/arg"), Path("/from/arg"))

    def test_environment(self):
        with mock.patch.dict(os.environ, {"TXWTF_WEB_DIR": "/from/env"}):
            self.assertEqual(resolve_web_dir(), Path("/from/env"))

    def _default_with(self, installed, source):
        with (
            mock.patch.dict(os.environ, {"TXWTF_WEB_DIR": ""}),
            mock.patch.object(web, "INSTALLED_WEB_DIR", installed),
            mock.patch.object(web, "SOURCE_WEB_DIR", source),
        ):
            return resolve_web_dir()

    def test_default_prefers_txwtf_spa_in_the_prefix(self):
        with tempfile.TemporaryDirectory() as tmp:
            installed, source = Path(tmp, "installed"), Path(tmp, "source")
            for d in (installed, source):
                d.mkdir()
                (d / "index.html").write_text("<html></html>")
            self.assertEqual(self._default_with(installed, source), installed)

    def test_default_falls_back_to_a_source_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            installed, source = Path(tmp, "installed"), Path(tmp, "source")
            source.mkdir()
            (source / "index.html").write_text("<html></html>")
            self.assertEqual(self._default_with(installed, source), source)

    def test_default_without_any_web_app_names_the_installed_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            installed, source = Path(tmp, "installed"), Path(tmp, "source")
            self.assertEqual(self._default_with(installed, source), installed)

    def test_installed_path_is_in_this_prefix(self):
        self.assertEqual(
            web.INSTALLED_WEB_DIR,
            Path(sys.prefix) / "share" / "txwtf-spa" / "web",
        )


class _AppCase(unittest.IsolatedAsyncioTestCase):
    web_dir = None

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app(
            web_dir=str(self.web_dir) if self.web_dir is not None else None
        )

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()


class TestWithSpa(_AppCase):
    """The stub web directory from tests/conftest.py stands in for the SPA."""

    async def test_serves_the_spa_from_the_web_dir(self):
        self.assertEqual(Path(os.environ["TXWTF_WEB_DIR"]), STUB_WEB_DIR)
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                for path in ("/app", "/app/post/1", "/app/settings/wallet"):
                    r = await ac.get(path)
                    self.assertEqual(r.status_code, 200, path)
                    self.assertIn("text/html", r.headers["content-type"])
                    self.assertIn('id="navbar-site-title"', r.text)
                r = await ac.get("/static/js/app.js")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(
                    r.content, (STUB_WEB_DIR / "js" / "app.js").read_bytes()
                )
        self.assertEqual(self._app.state.web_dir, STUB_WEB_DIR)

    async def test_config_json_defaults_to_empty(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                r = await ac.get("/static/config.json")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {})
        self.assertIn("no-cache", r.headers.get("cache-control", ""))

    async def test_every_branding_id_is_filled_in(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_session(self._app._engine, user_id=0) as session:
                await set_setting(session, "site_title", "Brand Test", do_commit=True)
                await set_setting(
                    session, "site_logo", "https://example.test/big.png", do_commit=True
                )
                await set_setting(
                    session,
                    "site_logo_small",
                    "https://example.test/small.png",
                    do_commit=True,
                )
            async with get_client(manager.app) as ac:
                html = (await ac.get("/app")).text
        self.assertIn("<title>Brand Test</title>", html)
        filled = {
            "navbar-site-title": "Brand Test",
            "login-site-title": "Brand Test",
            "navbar-logo": "https://example.test/small.png",
            "login-logo": "https://example.test/big.png",
        }
        self.assertEqual(set(filled), set(BRANDING_IDS))
        for element_id, value in filled.items():
            tag = re.search(rf'<[^>]*\bid="{element_id}"[^>]*>[^<]*', html)
            self.assertIsNotNone(tag, element_id)
            self.assertIn(value, tag.group(0), element_id)


class TestWithoutSpa(_AppCase):
    """A backend with no SPA installed: an empty web directory."""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.web_dir = Path(self._tmp.name)
        await super().asyncSetUp()

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self._tmp.cleanup()

    async def test_app_answers_404_with_a_note(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                for path in ("/app", "/app/post/1"):
                    r = await ac.get(path, headers={"User-Agent": "Mozilla/5.0"})
                    self.assertEqual(r.status_code, 404, path)
                    self.assertIn("No web app installed", r.text)
                    self.assertIn("TXWTF_WEB_DIR", r.text)

    async def test_backend_pages_assets_and_api_still_work(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                self.assertEqual((await ac.get("/")).status_code, 200)
                for path in (
                    "/static/js/embed.js",
                    "/static/js/backgrounds/earth.js",
                    "/static/textures/earthmap1k.jpg",
                    "/static/img/atxcf_logo_small.jpg",
                    "/static/img/cropped-atxcf_logo_small-32x32.jpg",
                    "/static/img/20200126_atxcf_bg_sq-1.png",
                    "/favicon.ico",
                    "/apple-touch-icon.png",
                ):
                    r = await ac.get(path)
                    self.assertEqual(r.status_code, 200, path)
                self.assertEqual((await ac.get("/static/js/app.js")).status_code, 404)
                self.assertEqual((await ac.get("/static/config.json")).json(), {})


class TestAssetsWin(_AppCase):
    """The backend's assets are served even when the SPA has its own copies."""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.web_dir = Path(self._tmp.name)
        (self.web_dir / "js").mkdir()
        (self.web_dir / "js" / "embed.js").write_text("// the SPA's copy\n")
        (self.web_dir / "js" / "only-in-spa.js").write_text("// spa\n")
        (self.web_dir / "config.json").write_text('{"public_base": "https://x.test"}')
        await super().asyncSetUp()

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self._tmp.cleanup()

    async def test_assets_first_then_the_spa(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                r = await ac.get("/static/js/embed.js")
                self.assertEqual(
                    r.content, (ASSETS_DIR / "js" / "embed.js").read_bytes()
                )
                r = await ac.get("/static/js/only-in-spa.js")
                self.assertEqual(r.text, "// spa\n")
                r = await ac.get("/static/config.json")
                self.assertEqual(r.json(), {"public_base": "https://x.test"})


class TestAppRouteContract(unittest.TestCase):
    def test_backend_app_urls_are_documented(self):
        documented = {
            re.match(r"/app/([a-z][a-z-]*)", route).group(1)
            for route in documented_app_routes()
        }
        self.assertTrue(documented)
        for rel in APP_URL_EMITTERS:
            source = (REPO / rel).read_text(encoding="utf-8")
            for segment in re.findall(r"/app/([a-z][a-z-]*)", source):
                with self.subTest(file=rel, segment=segment):
                    self.assertIn(
                        segment,
                        documented,
                        f"{rel} builds /app/{segment}/... which is not in "
                        "docs/FRONTEND.md#app-routes",
                    )

    def test_assets_named_in_defaults_exist(self):
        from txwtf.core import defaults

        for name in dir(defaults):
            value = getattr(defaults, name)
            if isinstance(value, str) and value.startswith("/static/"):
                with self.subTest(name=name):
                    self.assertTrue(
                        (ASSETS_DIR / value[len("/static/") :]).is_file(), value
                    )
