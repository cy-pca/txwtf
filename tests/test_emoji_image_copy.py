"""
Tests for tx.wtf serving its own copies of custom emoji images.

Every custom emoji on tx.wtf came from a Slack export, which stored Slack's
URL (``https://emoji.slack-edge.com/...``), and ``GET
/social/emojis/{id}/image`` answered 302 to it. slack-edge sends no
``Access-Control-Allow-Origin``, so a browser client on another origin that
reads a picture's pixels (nicotina at cyberpcangel.com) could draw none of
them. Now the image is copied once into the instance's storage and served from
there (txwtf/core/emoji_images.py).

Covers:
- ``fetch_emoji_image``: PNG/GIF/JPEG/WebP only, by magic number; a size cap;
  HTTP errors; private addresses refused, including through a redirect (pure
  unit, the transport mocked, no DB).
- The Slack import stores copies as it imports; an image that can't be
  downloaded is reported in ``errors`` and its emoji is not created.
- ``/social/emojis/{id}/image`` serves bytes, never a redirect: Content-Type,
  ETag and cache headers, 304 on ``If-None-Match``, and the same CORS answer
  ``/uploads`` gives. An emoji not copied yet is copied on its first request;
  a failed copy is a 502 that is not retried on every request.
- The backfill (``copy_remote_emoji_images`` and ``txwtf copy-emoji-images``)
  copies every enabled off-site emoji, reports failures, and is idempotent.
- Editing an emoji: sending its current (local) URL back changes nothing; a
  new URL is copied on its next request.

The remote fetch is mocked throughout (``emoji_images.safe_get``).
"""

import asyncio
import base64
import hashlib
import os
import shutil
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

import httpx
from asgi_lifespan import LifespanManager
from click.testing import CliRunner
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.__main__ import root
from txwtf.api import create_app
from txwtf.core import emoji_images, gen_user
from txwtf.core.db import get_engine, get_session
from txwtf.core.model import Emoji
from tests.utils import reset_test_database

# A real 1x1 PNG, and minimal headers for the other allowed types (the type is
# decided by magic number, so the rest of the bytes don't matter).
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
GIF = b"GIF89a\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff\x00\x00\x00!\xf9\x04\x01" + (
    b"\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
)
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
WEBP = b"RIFF\x1a\x00\x00\x00WEBPVP8L\x0d\x00\x00\x00/\x00\x00\x00\x10\x07\x10\x11"
HTML = b"<!doctype html><html><body>not an image</body></html>"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

SLACK = "https://emoji.slack-edge.com/T0367RYHB"
ORIGIN = "https://cyberpcangel.com"

# Literal public addresses: the SSRF guard checks them without DNS.
PUBLIC_A = "http://93.184.215.14"
PUBLIC_B = "http://151.101.1.69"


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class FakeRemote:
    """Stands in for ``safe_get``: answers from a URL -> response table."""

    def __init__(self):
        self.responses = {}
        self.calls = []
        # When set, a download waits for it: lets a test hold downloads open.
        self.gate = None

    def serve(self, url, body=b"", status=200, content_type="image/png"):
        self.responses[url] = (status, body, content_type)

    async def __call__(self, url, **kwargs):
        self.calls.append(url)
        if self.gate is not None:
            await self.gate.wait()
        if url not in self.responses:
            raise httpx.ConnectError("no route to host")
        status, body, content_type = self.responses[url]
        return httpx.Response(
            status,
            content=body,
            headers={"content-type": content_type},
            request=httpx.Request("GET", url),
        )


# =============================================================================
# The download itself (no DB)
# =============================================================================


class TestFetchEmojiImage(unittest.IsolatedAsyncioTestCase):
    """What ``fetch_emoji_image`` accepts and refuses."""

    async def test_accepts_png_gif_jpeg_webp_by_magic_number(self):
        for body, expected in (
            (PNG, "image/png"),
            (GIF, "image/gif"),
            (JPEG, "image/jpeg"),
            (WEBP, "image/webp"),
        ):
            with self.subTest(expected=expected):
                # The remote's Content-Type is ignored: the bytes decide.
                async with _mock_client(
                    lambda request, body=body: httpx.Response(
                        200, content=body, headers={"content-type": "text/html"}
                    )
                ) as client:
                    image = await emoji_images.fetch_emoji_image(
                        f"{PUBLIC_A}/e", client=client
                    )
                self.assertEqual(image.mime_type, expected)
                self.assertEqual(image.data, body)

    async def test_refuses_markup_svg_and_empty_bodies(self):
        for body, content_type in (
            (HTML, "image/png"),
            (SVG, "image/svg+xml"),
            (b"", "image/png"),
        ):
            with self.subTest(content_type=content_type, size=len(body)):
                async with _mock_client(
                    lambda request, body=body, ct=content_type: httpx.Response(
                        200, content=body, headers={"content-type": ct}
                    )
                ) as client:
                    with self.assertRaises(emoji_images.EmojiImageError):
                        await emoji_images.fetch_emoji_image(
                            f"{PUBLIC_A}/e.png", client=client
                        )

    async def test_refuses_an_image_over_the_size_cap(self):
        body = PNG + b"\x00" * emoji_images.MAX_EMOJI_IMAGE_BYTES
        async with _mock_client(
            lambda request: httpx.Response(200, content=body)
        ) as client:
            with self.assertRaisesRegex(emoji_images.EmojiImageError, "larger than"):
                await emoji_images.fetch_emoji_image(f"{PUBLIC_A}/e.png", client=client)

    async def test_http_error_is_reported(self):
        async with _mock_client(lambda request: httpx.Response(404)) as client:
            with self.assertRaisesRegex(emoji_images.EmojiImageError, "HTTP 404"):
                await emoji_images.fetch_emoji_image(f"{PUBLIC_A}/e.png", client=client)

    async def test_refuses_private_addresses_without_connecting(self):
        requests = []

        def handler(request):
            requests.append(request)
            return httpx.Response(200, content=PNG)

        for url in (
            "http://127.0.0.1/e.png",
            "http://169.254.169.254/latest/meta-data",
            "http://10.0.0.5/e.png",
            "http://[::1]/e.png",
            "file:///etc/passwd",
        ):
            with self.subTest(url=url):
                async with _mock_client(handler) as client:
                    with self.assertRaisesRegex(
                        emoji_images.EmojiImageError, "refused"
                    ):
                        await emoji_images.fetch_emoji_image(url, client=client)
        self.assertEqual(requests, [])

    async def test_a_redirect_to_a_private_address_is_refused(self):
        requests = []

        def handler(request):
            requests.append(str(request.url))
            return httpx.Response(
                302, headers={"location": "http://169.254.169.254/latest/meta-data"}
            )

        async with _mock_client(handler) as client:
            with self.assertRaisesRegex(emoji_images.EmojiImageError, "refused"):
                await emoji_images.fetch_emoji_image(f"{PUBLIC_A}/e.png", client=client)
        # The private hop was never requested.
        self.assertEqual(requests, [f"{PUBLIC_A}/e.png"])

    async def test_a_download_that_runs_too_long_is_stopped(self):
        async def dribble(request):
            await asyncio.sleep(5)
            return httpx.Response(200, content=PNG)

        with patch.object(emoji_images, "EMOJI_FETCH_DEADLINE", 0.2):
            async with _mock_client(dribble) as client:
                with self.assertRaisesRegex(emoji_images.EmojiImageError, "timed out"):
                    await emoji_images.fetch_emoji_image(
                        f"{PUBLIC_A}/e.png", client=client
                    )

    async def test_a_redirect_to_a_public_address_is_followed(self):
        def handler(request):
            if request.url.host == "93.184.215.14":
                return httpx.Response(302, headers={"location": f"{PUBLIC_B}/e.png"})
            return httpx.Response(200, content=PNG)

        async with _mock_client(handler) as client:
            image = await emoji_images.fetch_emoji_image(
                f"{PUBLIC_A}/e.png", client=client
            )
        self.assertEqual(image.data, PNG)


# =============================================================================
# Through the API
# =============================================================================


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers=headers or {},
    ) as ac:
        yield ac


class TestEmojiImageCopyAPI(unittest.IsolatedAsyncioTestCase):
    """Copies are made on import, on first request and by the backfill."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._storage = tempfile.mkdtemp(prefix="txwtf-emoji-copies-")
        # These tests read and remove the copies on disk, so they pin the
        # filesystem backend even in the lane that runs the suite on S3.
        self._env = patch.dict(
            os.environ,
            {
                "TXWTF_STORAGE_BACKEND": "filesystem",
                "TXWTF_STORAGE_PATH": self._storage,
            },
        )
        self._env.start()
        self.remote = FakeRemote()
        self._patch = patch.object(emoji_images, "safe_get", self.remote)
        self._patch.start()
        self._app = create_app(origins=[ORIGIN])

    async def asyncTearDown(self):
        self._patch.stop()
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()
        self._env.stop()
        shutil.rmtree(self._storage, ignore_errors=True)

    async def _login(self, manager):
        """Register and log in a user; returns auth headers."""
        fakeuser = gen_user()
        username = f"{fakeuser.username[:20]}_{uuid4().hex[:8]}"
        async with get_client(manager.app) as ac:
            response = await ac.post(
                "/user/register",
                json={
                    "username": username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": f"{uuid4().hex[:8]}_{fakeuser.email}",
                    "add_user_to_default_group": True,
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            response = await ac.post(
                "/user/login",
                json={"username": username, "password": fakeuser.password},
            )
            self.assertEqual(response.status_code, 200, response.text)
        return {"Authorization": f"Bearer {response.json()['token']}"}

    async def _emoji(self, name) -> Emoji:
        async with get_session(self._app._engine) as session:
            return (await session.exec(select(Emoji).where(Emoji.name == name))).first()

    async def _create_emoji(self, manager, headers, name, url) -> int:
        """Create an emoji from a URL the way every pre-copy emoji was made."""
        async with get_client(manager.app, headers) as ac:
            response = await ac.post(
                "/social/emojis", json={"name": name, "image_url": url}
            )
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()["id"]

    async def test_slack_import_stores_copies_and_serves_them_with_cors(self):
        self.remote.serve(f"{SLACK}/party/a1.png", PNG)
        self.remote.serve(f"{SLACK}/dance/b2.gif", GIF, content_type="image/gif")
        self.remote.serve(f"{SLACK}/gone/c3.png", status=404)
        self.remote.serve(f"{SLACK}/fake/d4.png", HTML, content_type="text/html")
        export = {
            "emoji": {
                "t_party": f"{SLACK}/party/a1.png",
                "t_party_alias": "alias:t_party",
                "t_dance": f"{SLACK}/dance/b2.gif",
                "t_gone": f"{SLACK}/gone/c3.png",
                "t_fake": f"{SLACK}/fake/d4.png",
            }
        }
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._login(manager)
            async with get_client(manager.app, headers) as ac:
                response = await ac.post("/social/emojis/import/slack", json=export)
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            self.assertEqual(result["created"], ["t_party", "t_party_alias", "t_dance"])
            self.assertEqual(
                {e["name"] for e in result["errors"]}, {"t_gone", "t_fake"}
            )
            # The alias shares its target's download.
            self.assertEqual(self.remote.calls.count(f"{SLACK}/party/a1.png"), 1)

            # A failed download creates nothing pointing off-site.
            self.assertIsNone(await self._emoji("t_gone"))
            self.assertIsNone(await self._emoji("t_fake"))

            party = await self._emoji("t_party")
            alias = await self._emoji("t_party_alias")
            self.assertEqual(party.url, f"/social/emojis/{party.id}/image")
            self.assertEqual(party.source_url, f"{SLACK}/party/a1.png")
            self.assertEqual(party.image_mime_type, "image/png")
            self.assertEqual(party.image_sha256, hashlib.sha256(PNG).hexdigest())
            self.assertTrue(party.image_storage_key)
            self.assertEqual(alias.image_storage_key, party.image_storage_key)
            self.assertEqual(alias.url, f"/social/emojis/{alias.id}/image")
            stored = os.path.join(self._storage, party.image_storage_key)
            with open(stored, "rb") as fh:
                self.assertEqual(fh.read(), PNG)

            calls_before = len(self.remote.calls)
            async with get_client(manager.app, {"Origin": ORIGIN}) as ac:
                image = await ac.get(f"/social/emojis/{party.id}/image")
                gif = await ac.get(
                    f"/social/emojis/{(await self._emoji('t_dance')).id}/image"
                )
                cached = await ac.get(
                    f"/social/emojis/{party.id}/image",
                    headers={"If-None-Match": image.headers.get("etag", "")},
                )
                upload = await ac.get(f"/uploads/{party.image_storage_key}")
            self.assertEqual(len(self.remote.calls), calls_before)  # no refetch

            self.assertEqual(image.status_code, 200, image.text)
            self.assertNotIn("location", image.headers)
            self.assertEqual(image.content, PNG)
            self.assertEqual(image.headers["content-type"], "image/png")
            self.assertEqual(image.headers["etag"], f'"{party.image_sha256}"')
            self.assertIn("max-age=", image.headers["cache-control"])
            self.assertEqual(image.headers["x-content-type-options"], "nosniff")
            self.assertEqual(gif.status_code, 200, gif.text)
            self.assertEqual(gif.headers["content-type"], "image/gif")
            self.assertEqual(gif.content, GIF)
            self.assertEqual(cached.status_code, 304)
            self.assertEqual(cached.content, b"")

            # The same CORS answer an /uploads asset gets.
            self.assertEqual(upload.status_code, 200, upload.text)
            for response in (image, cached, upload):
                self.assertEqual(
                    response.headers.get("access-control-allow-origin"), ORIGIN
                )
                self.assertIn("origin", response.headers.get("vary", "").lower())

            # Listings name this instance's copy and keep the source.
            async with get_client(manager.app, headers) as ac:
                listed = (await ac.get("/social/emojis?search=t_party")).json()
            by_name = {e["name"]: e for e in listed["emojis"]}
            self.assertEqual(by_name["t_party"]["url"], party.url)
            self.assertEqual(by_name["t_party"]["source_url"], f"{SLACK}/party/a1.png")

    async def test_an_emoji_not_copied_yet_is_copied_on_its_first_request(self):
        source = f"{SLACK}/50/abc.png"
        self.remote.serve(source, PNG)
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._login(manager)
            emoji_id = await self._create_emoji(manager, headers, "t_fifty", source)
            self.assertEqual(self.remote.calls, [])  # creating fetches nothing

            async with get_client(manager.app, {"Origin": ORIGIN}) as ac:
                first = await ac.get(f"/social/emojis/{emoji_id}/image")
                second = await ac.get(f"/social/emojis/{emoji_id}/image")
            self.assertEqual(first.status_code, 200, first.text)
            self.assertNotIn("location", first.headers)
            self.assertEqual(first.content, PNG)
            self.assertEqual(first.headers["access-control-allow-origin"], ORIGIN)
            self.assertEqual(second.content, PNG)
            self.assertEqual(self.remote.calls, [source])  # copied once

            emoji = await self._emoji("t_fifty")
            self.assertEqual(emoji.url, f"/social/emojis/{emoji_id}/image")
            self.assertEqual(emoji.source_url, source)
            self.assertTrue(emoji.image_storage_key)

            # A copy lost from storage is made again on the next request.
            os.remove(os.path.join(self._storage, emoji.image_storage_key))
            async with get_client(manager.app) as ac:
                healed = await ac.get(f"/social/emojis/{emoji_id}/image")
            self.assertEqual(healed.status_code, 200, healed.text)
            self.assertEqual(healed.content, PNG)
            self.assertEqual(self.remote.calls, [source, source])
            again = await self._emoji("t_fifty")
            self.assertNotEqual(again.image_storage_key, emoji.image_storage_key)
            self.assertTrue(
                os.path.exists(os.path.join(self._storage, again.image_storage_key))
            )

    async def test_concurrent_first_requests_share_one_download(self):
        """Right after a deploy a feed asks for one uncopied emoji many times."""
        source = f"{SLACK}/crowd/k1.png"
        self.remote.serve(source, PNG)
        self.remote.gate = asyncio.Event()
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._login(manager)
            emoji_id = await self._create_emoji(manager, headers, "t_crowd", source)

            async with get_client(manager.app, {"Origin": ORIGIN}) as ac:
                requests = [
                    asyncio.ensure_future(ac.get(f"/social/emojis/{emoji_id}/image"))
                    for _ in range(6)
                ]
                # Let every request reach the held download, then release it.
                for _ in range(200):
                    if self.remote.calls:
                        break
                    await asyncio.sleep(0.01)
                await asyncio.sleep(0.2)
                self.remote.gate.set()
                responses = await asyncio.gather(*requests)

            for response in responses:
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.content, PNG)
                self.assertEqual(
                    response.headers["access-control-allow-origin"], ORIGIN
                )
            self.assertEqual(self.remote.calls, [source])  # one download
            stored = []
            for root_dir, _dirs, files in os.walk(self._storage):
                stored += [f for f in files if "t_crowd" in f]
            self.assertEqual(len(stored), 1, stored)  # and one copy

    async def test_a_request_that_hangs_up_does_not_cancel_the_copy(self):
        source = f"{SLACK}/gone_away/l2.png"
        self.remote.serve(source, PNG)
        self.remote.gate = asyncio.Event()
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._login(manager)
            emoji_id = await self._create_emoji(manager, headers, "t_hangup", source)

            copies = emoji_images.EmojiImageCopies(self._app._engine)
            waiter = asyncio.ensure_future(copies.load(emoji_id))
            for _ in range(200):
                if self.remote.calls:
                    break
                await asyncio.sleep(0.01)
            waiter.cancel()  # the client went away mid-download
            with self.assertRaises(asyncio.CancelledError):
                await waiter
            self.remote.gate.set()
            # Wait for the copy's own task, not by reading the row meanwhile:
            # create_app()'s in-memory SQLite gives every session one shared
            # connection, so a poll that closes its session between the
            # copy's UPDATE and its commit rolls the UPDATE back.
            for _ in range(500):
                if emoji_id not in copies._running:
                    break
                await asyncio.sleep(0.01)
            self.assertNotIn(emoji_id, copies._running)

            emoji = await self._emoji("t_hangup")
            self.assertTrue(emoji.image_storage_key)
            self.assertEqual(emoji.url, f"/social/emojis/{emoji_id}/image")
            self.assertEqual(self.remote.calls, [source])

    async def test_a_failed_copy_is_a_502_and_is_not_retried_on_every_request(self):
        source = f"{SLACK}/broken/e5.png"
        self.remote.serve(source, status=404)
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._login(manager)
            emoji_id = await self._create_emoji(manager, headers, "t_broken", source)

            async with get_client(manager.app) as ac:
                first = await ac.get(f"/social/emojis/{emoji_id}/image")
                second = await ac.get(f"/social/emojis/{emoji_id}/image")
            for response in (first, second):
                self.assertEqual(response.status_code, 502, response.text)
                self.assertNotIn("location", response.headers)
                self.assertTrue(response.headers.get("retry-after"))
                self.assertEqual(response.headers.get("cache-control"), "no-store")
            self.assertEqual(self.remote.calls, [source])  # held off the second

            emoji = await self._emoji("t_broken")
            self.assertIn("HTTP 404", emoji.image_fetch_error)
            self.assertIsNone(emoji.image_storage_key)

            # Once the hold-off has passed, the next request tries again.
            async with get_session(self._app._engine) as session:
                row = await session.get(Emoji, emoji_id)
                row.image_fetch_attempted_at = datetime.now(timezone.utc) - (
                    emoji_images.EMOJI_FETCH_RETRY_AFTER + timedelta(seconds=5)
                )
                session.add(row)
                await session.commit()
            self.remote.serve(source, PNG)
            async with get_client(manager.app) as ac:
                third = await ac.get(f"/social/emojis/{emoji_id}/image")
            self.assertEqual(third.status_code, 200, third.text)
            self.assertEqual(third.content, PNG)
            self.assertEqual(self.remote.calls, [source, source])
            self.assertIsNone((await self._emoji("t_broken")).image_fetch_error)

    async def test_backfill_copies_every_enabled_remote_emoji_idempotently(self):
        ok = f"{SLACK}/ok/f6.png"
        bad = f"{SLACK}/bad/g7.png"
        self.remote.serve(ok, PNG)
        self.remote.serve(bad, status=403)
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_session(self._app._engine) as session:
                for name, url, extra in (
                    ("bf_ok", ok, {}),
                    ("bf_ok_alias", ok, {}),
                    ("bf_bad", bad, {}),
                    ("bf_off", ok, {"enabled": False}),
                    ("bf_removed", ok, {"deleted": True, "enabled": False}),
                    ("bf_glyph", None, {"unicode": "\U0001f600"}),
                ):
                    session.add(
                        Emoji(name=name, shortcode=name, url=url, custom=True, **extra)
                    )
                await session.commit()

            async with get_session(self._app._engine) as session:
                preview = await emoji_images.copy_remote_emoji_images(
                    session, dry_run=True
                )
            self.assertEqual(
                [e["name"] for e in preview["copied"]], ["bf_ok", "bf_ok_alias"]
            )
            self.assertEqual([e["name"] for e in preview["failed"]], ["bf_bad"])
            self.assertEqual((await self._emoji("bf_ok")).url, ok)  # nothing written
            self.assertIsNone((await self._emoji("bf_ok")).image_storage_key)
            self.assertIsNone((await self._emoji("bf_bad")).image_fetch_error)

            async with get_session(self._app._engine) as session:
                report = await emoji_images.copy_remote_emoji_images(session)
            self.assertEqual(
                [e["name"] for e in report["copied"]], ["bf_ok", "bf_ok_alias"]
            )
            self.assertEqual(report["copied"][0]["content_type"], "image/png")
            self.assertEqual(report["copied"][0]["bytes"], len(PNG))
            self.assertEqual(report["failed"][0]["name"], "bf_bad")
            self.assertIn("HTTP 403", report["failed"][0]["error"])
            self.assertEqual(report["failed"][0]["source_url"], bad)

            copied = await self._emoji("bf_ok")
            self.assertEqual(copied.url, f"/social/emojis/{copied.id}/image")
            self.assertEqual(copied.source_url, ok)
            self.assertEqual(
                (await self._emoji("bf_ok_alias")).image_storage_key,
                copied.image_storage_key,
            )
            for name in ("bf_off", "bf_removed"):
                self.assertEqual((await self._emoji(name)).url, ok)
                self.assertIsNone((await self._emoji(name)).image_storage_key)
            self.assertIsNone((await self._emoji("bf_glyph")).image_storage_key)
            self.assertIn("HTTP 403", (await self._emoji("bf_bad")).image_fetch_error)

            # Running again only retries the failure.
            self.remote.calls.clear()
            async with get_session(self._app._engine) as session:
                again = await emoji_images.copy_remote_emoji_images(session)
            self.assertEqual(again["copied"], [])
            self.assertEqual([e["name"] for e in again["failed"]], ["bf_bad"])
            self.assertEqual(self.remote.calls, [bad])

            async with get_client(manager.app) as ac:
                served = await ac.get(f"/social/emojis/{copied.id}/image")
            self.assertEqual(served.status_code, 200, served.text)
            self.assertEqual(served.content, PNG)

    async def test_editing_keeps_the_copy_unless_the_image_url_changes(self):
        first = f"{SLACK}/wave/h8.png"
        second = "https://cdn.example.com/wave.gif"
        self.remote.serve(first, PNG)
        self.remote.serve(second, GIF, content_type="image/gif")
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            headers = await self._login(manager)
            async with get_client(manager.app, headers) as ac:
                response = await ac.post(
                    "/social/emojis/import/slack", json={"t_wave": first}
                )
                self.assertEqual(response.json()["created"], ["t_wave"])
                emoji = await self._emoji("t_wave")
                key = emoji.image_storage_key

                # An edit form sends the shown (local) URL back unchanged.
                for path in (
                    f"/social/emojis/{emoji.id}",
                    f"/social/emojis/{emoji.id}/admin",
                ):
                    with self.subTest(path=path):
                        response = await ac.put(
                            path,
                            json={"image_url": emoji.url, "description": "hi"},
                        )
                        self.assertEqual(response.status_code, 200, response.text)
                        unchanged = await self._emoji("t_wave")
                        self.assertEqual(unchanged.image_storage_key, key)
                        self.assertEqual(unchanged.url, emoji.url)
                        self.assertEqual(unchanged.description, "hi")

                # A new URL drops the old copy; the next request copies it.
                response = await ac.put(
                    f"/social/emojis/{emoji.id}", json={"image_url": second}
                )
                self.assertEqual(response.status_code, 200, response.text)
                changed = await self._emoji("t_wave")
                self.assertEqual(changed.source_url, second)
                self.assertIsNone(changed.image_storage_key)

                served = await ac.get(f"/social/emojis/{emoji.id}/image")
            self.assertEqual(served.status_code, 200, served.text)
            self.assertEqual(served.content, GIF)
            self.assertEqual(served.headers["content-type"], "image/gif")
            recopied = await self._emoji("t_wave")
            self.assertEqual(recopied.url, f"/social/emojis/{emoji.id}/image")
            self.assertNotEqual(recopied.image_storage_key, key)

    async def test_the_background_job_copies_what_is_still_off_site(self):
        """The job every start runs, so each deploy backfills on its own."""
        from txwtf.core.jobs import EmojiImageCopyJobManager

        ok = f"{SLACK}/job_ok/m3.png"
        bad = f"{SLACK}/job_bad/n4.png"
        self.remote.serve(ok, PNG)
        self.remote.serve(bad, status=404)
        async with LifespanManager(self._app, startup_timeout=30):
            async with get_session(self._app._engine) as session:
                session.add_all(
                    [
                        Emoji(name="j_ok", shortcode="j_ok", url=ok, custom=True),
                        Emoji(name="j_bad", shortcode="j_bad", url=bad, custom=True),
                    ]
                )
                await session.commit()

            job = EmojiImageCopyJobManager(self._app._engine)
            result = await job.run_once()
            self.assertTrue(result.success, result.error)
            self.assertEqual(result.data["copied"], 1)
            self.assertEqual(result.data["failed"], 1)
            self.assertIn(":j_bad: download failed: HTTP 404", result.data["failures"])
            copied = await self._emoji("j_ok")
            self.assertEqual(copied.url, f"/social/emojis/{copied.id}/image")
            self.assertTrue(copied.image_storage_key)

            # The next run (hourly) only retries the failure.
            self.remote.calls.clear()
            again = await job.run_once()
            self.assertEqual(again.data["copied"], 0)
            self.assertEqual(again.data["failed"], 1)
            self.assertEqual(self.remote.calls, [bad])

    async def test_the_job_skips_a_run_before_storage_is_up(self):
        from txwtf.core.jobs import EmojiImageCopyJobManager

        source = f"{SLACK}/early/o5.png"
        self.remote.serve(source, PNG)
        async with LifespanManager(self._app, startup_timeout=30):
            async with get_session(self._app._engine) as session:
                session.add(
                    Emoji(name="j_early", shortcode="j_early", url=source, custom=True)
                )
                await session.commit()
            job = EmojiImageCopyJobManager(self._app._engine)
            with patch(
                "txwtf.core.storage.get_storage_backend",
                side_effect=RuntimeError("not initialized"),
            ):
                result = await job.run_once()
            self.assertTrue(result.success, result.error)
            self.assertIn("skipped", result.data)
            self.assertEqual(self.remote.calls, [])
            emoji = await self._emoji("j_early")
            self.assertIsNone(emoji.image_fetch_error)  # not held back


# =============================================================================
# txwtf copy-emoji-images
# =============================================================================

_ROOT_PW = "TestPw@NotReal123"


class TestCopyEmojiImagesCLI(unittest.TestCase):
    """The backfill as an operator runs it after a deploy."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.addCleanup(self._dir.cleanup)
        self.db_path = os.path.join(self._dir.name, "emoji.db")
        self.storage = os.path.join(self._dir.name, "uploads")
        # The test reads the copy on disk, so it pins the filesystem backend.
        env = patch.dict(
            os.environ,
            {"TXWTF_STORAGE_BACKEND": "filesystem", "TXWTF_STORAGE_PATH": self.storage},
        )
        env.start()
        self.addCleanup(env.stop)
        self.remote = FakeRemote()
        fetch = patch.object(emoji_images, "safe_get", self.remote)
        fetch.start()
        self.addCleanup(fetch.stop)

        result = CliRunner().invoke(
            root, ["init-db", "--db-file", self.db_path, "--root-password", _ROOT_PW]
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.db_url = f"sqlite+aiosqlite:///{os.path.abspath(self.db_path)}"
        self.ids = asyncio.run(
            self._add_emojis(
                ("cli_cool", f"{SLACK}/cool/i9.png"),
                ("cli_lost", f"{SLACK}/lost/j0.png"),
            )
        )
        self.remote.serve(f"{SLACK}/cool/i9.png", PNG)
        self.remote.serve(f"{SLACK}/lost/j0.png", status=404)

    async def _add_emojis(self, *rows):
        engine = get_engine(self.db_url)
        try:
            async with get_session(engine) as session:
                emojis = [
                    Emoji(name=name, shortcode=name, url=url, custom=True)
                    for name, url in rows
                ]
                session.add_all(emojis)
                await session.commit()
                return {e.name: e.id for e in emojis}
        finally:
            await engine.dispose()

    async def _read(self, name):
        engine = get_engine(self.db_url)
        try:
            async with get_session(engine) as session:
                return (
                    await session.exec(select(Emoji).where(Emoji.name == name))
                ).first()
        finally:
            await engine.dispose()

    def _invoke(self, *args):
        return CliRunner().invoke(
            root, ["copy-emoji-images", "--db-file", self.db_path, *args]
        )

    def test_dry_run_then_copy_then_nothing_left(self):
        preview = self._invoke("--dry-run")
        self.assertEqual(preview.exit_code, 1, preview.output)  # one failure
        self.assertIn("would copy  :cli_cool:", preview.output)
        self.assertIn("FAILED  :cli_lost:", preview.output)
        self.assertIn("HTTP 404", preview.output)
        self.assertIn("dry run", preview.output)
        self.assertIsNone(asyncio.run(self._read("cli_cool")).image_storage_key)

        run = self._invoke()
        self.assertEqual(run.exit_code, 1, run.output)
        self.assertIn("copied  :cli_cool:", run.output)
        self.assertIn("1 copied, 1 failed", run.output)
        cool = asyncio.run(self._read("cli_cool"))
        self.assertEqual(cool.url, f"/social/emojis/{cool.id}/image")
        with open(os.path.join(self.storage, cool.image_storage_key), "rb") as fh:
            self.assertEqual(fh.read(), PNG)

        # The copied emoji is not touched again; only the failure is retried.
        self.remote.calls.clear()
        self.remote.serve(f"{SLACK}/lost/j0.png", GIF, content_type="image/gif")
        rerun = self._invoke()
        self.assertEqual(rerun.exit_code, 0, rerun.output)
        self.assertIn("copied  :cli_lost:", rerun.output)
        self.assertNotIn(":cli_cool:", rerun.output)
        self.assertEqual(self.remote.calls, [f"{SLACK}/lost/j0.png"])

        done = self._invoke("--emoji-id", str(self.ids["cli_cool"]))
        self.assertEqual(done.exit_code, 0, done.output)
        self.assertIn("0 copied, 0 failed", done.output)


if __name__ == "__main__":
    unittest.main()
