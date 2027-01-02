"""
Tests for URL shortening and link preview functionality.

Tests cover:
- Short code generation
- URL detection in text
- Shortened URL creation
- Click tracking
- OpenGraph metadata fetching
- Post link processing
"""

import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from contextlib import asynccontextmanager

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core.db import get_session
from txwtf.core import gen_user, register_user
from txwtf.core.model import LinkClick
from txwtf.core.links import (
    generate_short_code,
    extract_domain,
    find_urls_in_text,
    is_internal_short_link,
)
from txwtf.client import TxwtfClient


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestLinkUtilities(unittest.TestCase):
    """Tests for link utility functions."""

    def test_generate_short_code(self):
        """Test short code generation."""
        code = generate_short_code()
        self.assertEqual(len(code), 8)
        # Should be alphanumeric
        self.assertTrue(code.isalnum())

        # Test custom length
        code_12 = generate_short_code(12)
        self.assertEqual(len(code_12), 12)

    def test_generate_short_code_uniqueness(self):
        """Test that generated codes are unique."""
        codes = [generate_short_code() for _ in range(100)]
        # All codes should be unique
        self.assertEqual(len(codes), len(set(codes)))

    def test_extract_domain(self):
        """Test domain extraction from URLs."""
        test_cases = [
            ("https://example.com/path", "example.com"),
            ("http://www.google.com/search?q=test", "www.google.com"),
            ("https://sub.domain.org:8080/page", "sub.domain.org:8080"),
            ("https://192.168.1.1/admin", "192.168.1.1"),
            ("https://localhost:3000/", "localhost:3000"),
        ]
        for url, expected in test_cases:
            with self.subTest(url=url):
                self.assertEqual(extract_domain(url), expected)

    def test_extract_domain_invalid(self):
        """Test domain extraction with invalid input."""
        result = extract_domain("not-a-url")
        self.assertEqual(result, "")

    def test_find_urls_in_text(self):
        """Test URL detection in text."""
        text = "Check out https://example.com and http://test.org"
        urls = find_urls_in_text(text)

        self.assertEqual(len(urls), 2)
        self.assertEqual(urls[0][0], "https://example.com")
        self.assertEqual(urls[1][0], "http://test.org")

    def test_find_urls_with_ports(self):
        """Test URL detection with port numbers."""
        text = "Server at http://localhost:8080/api and https://dev.server.com:3000"
        urls = find_urls_in_text(text)

        self.assertEqual(len(urls), 2)
        self.assertEqual(urls[0][0], "http://localhost:8080/api")
        self.assertEqual(urls[1][0], "https://dev.server.com:3000")

    def test_find_urls_with_query_params(self):
        """Test URL detection with paths and query parameters."""
        text = "Search: https://google.com/search?q=test&lang=en"
        urls = find_urls_in_text(text)

        self.assertEqual(len(urls), 1)
        self.assertEqual(urls[0][0], "https://google.com/search?q=test&lang=en")

    def test_find_urls_no_urls(self):
        """Test URL detection with no URLs in text."""
        text = "This is just plain text without any links"
        urls = find_urls_in_text(text)

        self.assertEqual(len(urls), 0)

    def test_find_multiple_same_domain(self):
        """Test finding multiple URLs from the same domain."""
        text = "Visit https://example.com/page1 and https://example.com/page2"
        urls = find_urls_in_text(text)

        self.assertEqual(len(urls), 2)
        self.assertEqual(urls[0][0], "https://example.com/page1")
        self.assertEqual(urls[1][0], "https://example.com/page2")

    def test_is_internal_short_link(self):
        """Test detection of internal short links."""
        # Test various internal link formats
        internal_links = [
            "https://tx.wtf/l/abc123",
            "http://tx.wtf/l/xyz789",
            "https://www.tx.wtf/l/code12",
            "/l/shortcode",
            "https://localhost/l/test12",
            "https://localhost:8000/l/test12",
            "https://127.0.0.1/l/test12",
        ]
        for url in internal_links:
            with self.subTest(url=url):
                self.assertTrue(
                    is_internal_short_link(url), f"{url} should be detected as internal"
                )

        # Test non-internal links
        external_links = [
            "https://example.com/page",
            "https://google.com/search",
            "https://tx.wtf/posts/123",  # Not a /l/ path
            "https://notlocalhost/l/test",  # Not a known domain
            "https://192.168.1.1/l/test12",  # Private IP not in default domains
        ]
        for url in external_links:
            with self.subTest(url=url):
                self.assertFalse(
                    is_internal_short_link(url), f"{url} should NOT be internal"
                )


class TestLinkAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for link shortening API endpoints."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager):
        """Helper to register a user and get auth token."""
        fakeuser = gen_user()

        async with get_client(manager.app) as ac:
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
            self.assertEqual(response.status_code, 200)
            user = response.json()

            # Login
            login_data = {
                "username": fakeuser.username,
                "password": fakeuser.password,
            }
            response = await ac.post("/user/login", json=login_data)
            self.assertEqual(response.status_code, 200)
            token = response.json()["token"]

            return user, token, fakeuser.password

    async def test_create_link(self):
        """Test creating a shortened link."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.post(
                    "/social/links", json={"url": "https://example.com/test"}
                )

                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertIn("short_code", data)
                self.assertEqual(data["original_url"], "https://example.com/test")

    async def test_get_user_links(self):
        """Test getting user's shortened links."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Create a link first
                await ac.post(
                    "/social/links", json={"url": "https://example.com/test1"}
                )
                await ac.post(
                    "/social/links", json={"url": "https://example.com/test2"}
                )

                # Get all links
                response = await ac.get("/social/links")

                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertIn("links", data)
                self.assertEqual(len(data["links"]), 2)

    async def test_get_link_by_id(self):
        """Test getting a specific link by ID."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Create a link
                create_response = await ac.post(
                    "/social/links", json={"url": "https://example.com/test"}
                )
                link_id = create_response.json()["id"]

                # Get the link
                response = await ac.get(f"/social/links/{link_id}")

                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["link"]["id"], link_id)

    async def test_click_records_client_address(self):
        """A short-link click records the client's address: X-Forwarded-For
        when the peer is a trusted proxy, the socket peer otherwise."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                response = await ac.post(
                    "/social/links", json={"url": "https://example.com/clicked"}
                )
                self.assertEqual(response.status_code, 200, response.text)
                link_id = response.json()["id"]
                short_code = response.json()["short_code"]

            async def click(peer):
                async with AsyncClient(
                    transport=ASGITransport(app=manager.app, client=(peer, 40000)),
                    base_url="http://localhost",
                    headers={"X-Forwarded-For": "203.0.113.7"},
                ) as ac:
                    response = await ac.get(f"/l/{short_code}", follow_redirects=False)
                    self.assertEqual(response.status_code, 302, response.text)

            with patch.dict(os.environ, {"TXWTF_TRUSTED_PROXIES": "127.0.0.0/8"}):
                await click("127.0.0.1")  # behind the local reverse proxy
                await click("198.51.100.20")  # direct: the header is ignored

            async with get_session(self._app._engine) as session:
                addrs = (
                    await session.exec(
                        select(LinkClick.remote_addr)
                        .where(LinkClick.shortened_url_id == link_id)
                        .order_by(LinkClick.id)
                    )
                ).all()
            self.assertEqual(list(addrs), ["203.0.113.7", "198.51.100.20"])

    async def test_delete_link(self):
        """Test deleting a shortened link."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Create a link
                create_response = await ac.post(
                    "/social/links", json={"url": "https://example.com/test"}
                )
                self.assertEqual(create_response.status_code, 200)
                link_id = create_response.json()["id"]
                short_code = create_response.json()["short_code"]

                # Verify link is accessible
                redirect_response = await ac.get(
                    f"/l/{short_code}", follow_redirects=False
                )
                self.assertEqual(redirect_response.status_code, 302)

                # Delete the link
                delete_response = await ac.delete(f"/social/links/{link_id}")
                self.assertEqual(delete_response.status_code, 200)
                self.assertTrue(delete_response.json()["success"])

                # Verify link is no longer accessible (returns 410 Gone)
                gone_response = await ac.get(f"/l/{short_code}", follow_redirects=False)
                self.assertEqual(gone_response.status_code, 410)

    async def test_delete_link_not_owner(self):
        """Test that a user cannot delete another user's link."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            # Create first user and link
            user1, token1, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token1}"}
            ) as ac:
                create_response = await ac.post(
                    "/social/links", json={"url": "https://example.com/test"}
                )
                link_id = create_response.json()["id"]

            # Create second user
            user2, token2, _ = await self._register_and_login(manager)

            # Try to delete first user's link as second user
            async with get_client(
                manager.app, {"Authorization": f"Bearer {token2}"}
            ) as ac:
                delete_response = await ac.delete(f"/social/links/{link_id}")
                self.assertEqual(delete_response.status_code, 404)

    async def test_preview_link(self):
        """Test previewing link metadata endpoint returns proper response."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Test with a URL that doesn't exist - should handle gracefully
                # We're testing that the endpoint exists and returns properly
                # even if the target URL can't be fetched
                response = await ac.get(
                    "/social/links/preview", params={"url": "https://example.com/test"}
                )

                # Should either succeed (200) or fail gracefully with an error response (not 422)
                self.assertIn(response.status_code, [200, 400, 502])
                # If successful, check response format
                if response.status_code == 200:
                    data = response.json()
                    self.assertIn("url", data)

    async def test_post_with_links(self):
        """Test creating a post with links extracts them."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Create a post with a link
                response = await ac.post(
                    "/social/posts",
                    json={"content": "Check out https://example.com for more info!"},
                )

                self.assertEqual(response.status_code, 200)
                data = response.json()

                # Link previews should be included
                if data.get("link_previews"):
                    self.assertTrue(len(data["link_previews"]) >= 1)

    async def test_post_with_internal_short_link_no_redundant(self):
        """Test that internal short links in posts don't create redundant links."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # First, create a short link
                create_response = await ac.post(
                    "/social/links", json={"url": "https://example.com/original"}
                )
                self.assertEqual(create_response.status_code, 200)
                short_code = create_response.json()["short_code"]

                # Count current links
                links_before = await ac.get("/social/links")
                initial_count = links_before.json()["total"]

                # Create a post with the internal short link
                short_url = f"/l/{short_code}"
                response = await ac.post(
                    "/social/posts",
                    json={"content": f"Check out {short_url} for more info!"},
                )

                self.assertEqual(response.status_code, 200)

                # Count links after - should not have created a new link
                links_after = await ac.get("/social/links")
                final_count = links_after.json()["total"]

                # Link count should not have increased (internal link not re-shortened)
                self.assertEqual(initial_count, final_count)

    async def test_search_links(self):
        """Test searching links by query string."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Create some links
                await ac.post("/social/links", json={"url": "https://apple.com/iphone"})
                await ac.post(
                    "/social/links", json={"url": "https://google.com/search"}
                )
                await ac.post(
                    "/social/links", json={"url": "https://example.com/apple-pie"}
                )

                # Search for "apple" - should find 2 links
                response = await ac.get("/social/links", params={"search": "apple"})
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertIn("links", data)

                # Should find links with "apple" in domain or URL
                self.assertGreaterEqual(len(data["links"]), 1)

                # Check that results contain "apple" somewhere
                for link in data["links"]:
                    found = (
                        "apple" in (link.get("original_url") or "").lower()
                        or "apple" in (link.get("domain") or "").lower()
                        or "apple" in (link.get("og_title") or "").lower()
                        or "apple" in (link.get("og_description") or "").lower()
                    )
                    self.assertTrue(found, f"Link {link} should contain 'apple'")

    async def test_search_links_no_results(self):
        """Test searching links with no matching results."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Create a link
                await ac.post("/social/links", json={"url": "https://example.com/test"})

                # Search for something that doesn't exist
                response = await ac.get("/social/links", params={"search": "zzzyyyxxx"})
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertIn("links", data)
                self.assertEqual(len(data["links"]), 0)

    async def test_search_links_empty_query(self):
        """Test that empty search query returns all links."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            user, token, _ = await self._register_and_login(manager)

            async with get_client(
                manager.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                # Create some links
                await ac.post("/social/links", json={"url": "https://example.com/a"})
                await ac.post("/social/links", json={"url": "https://test.org/b"})

                # Search with empty query (same as no search)
                response = await ac.get("/social/links", params={"search": ""})
                self.assertEqual(response.status_code, 200)
                data = response.json()

                # Should return all links
                self.assertEqual(len(data["links"]), 2)


class TestLinkClient(unittest.IsolatedAsyncioTestCase):
    """Tests for the links client API."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def test_client_create_link(self):
        """Test creating a link via the client."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            fakeuser = gen_user()

            async with get_client(manager.app) as ac:
                # Register and login
                data = {
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                    "add_user_to_default_group": True,
                }
                await ac.post("/user/register", json=data)

            # Use the client
            client = TxwtfClient("http://localhost")
            client.client = AsyncClient(
                transport=ASGITransport(app=manager.app), base_url="http://localhost"
            )

            await client.login(fakeuser.username, fakeuser.password)

            # Create a link
            result = await client.social.create_link("https://example.com/test")
            self.assertIn("short_code", result)

            # Get links
            links_result = await client.social.get_links()
            self.assertIn("links", links_result)


if __name__ == "__main__":
    unittest.main()
