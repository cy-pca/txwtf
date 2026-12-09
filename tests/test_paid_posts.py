"""
Tests for paid/locked posts (POST_TYPES feature 2).

Covers:
- Creating a paid post requires a positive price.
- A locked post hides content/HTML from non-owners until unlocked.
- The author always sees their own paid-post content.
- Unlocking transfers scrip (author net up, buyer down) and routes the
  platform fee to ``__treasury__``.
- A ``PostUnlock`` record is created; Post.unlock_count / revenue_scrip update.
- After unlocking, the content is revealed to the buyer.
- Self-unlock, duplicate unlock, insufficient balance, and unlocking a
  non-paid post are rejected.
- The unlock-status endpoint reflects access.
- Link previews follow the lock: hidden from non-buyers, shown to the
  author and to buyers.
"""

from contextlib import asynccontextmanager
from decimal import Decimal
import unittest
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core.db import get_session
from txwtf.core import gen_user
from txwtf.core.model import (
    Post,
    PostUnlock,
    StorageBackendType,
    User,
    UserFile,
)
from txwtf.core.scrip import (
    mint_scrip,
    get_scrip_balance,
    get_treasury_balance,
    update_monetization_settings,
)
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestPaidPostsAPI(unittest.IsolatedAsyncioTestCase):
    """Tests for the paid/locked post endpoints and core logic."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_user(self, manager):
        """Register + log in a user. Returns (headers, user_id, username)."""
        fakeuser = gen_user()
        username = f"{fakeuser.username[:20]}_{uuid4().hex[:8]}"
        email = f"{uuid4().hex[:8]}_{fakeuser.email}"
        async with get_client(manager.app) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": email,
                    "add_user_to_default_group": True,
                },
            )
            assert reg.status_code == 200, reg.text
            login = await ac.post(
                "/user/login",
                json={"username": username, "password": fakeuser.password},
            )
            assert login.status_code == 200, login.text
            token = login.json()["token"]

        async with get_session(self._app._engine) as session:
            res = await session.exec(select(User).where(User.username == username))
            uid = res.first().id

        return {"Authorization": f"Bearer {token}"}, uid, username

    async def _create_paid_post(self, manager, headers, price="100", content="secret"):
        async with get_client(manager.app, headers) as ac:
            resp = await ac.post(
                "/social/posts",
                json={
                    "content": content,
                    "visibility": "public",
                    "is_paid_content": True,
                    "price_scrip": str(price),
                },
            )
            assert resp.status_code == 200, resp.text
            return resp.json()

    async def _fund(self, user_id, amount):
        async with get_session(self._app._engine) as session:
            await mint_scrip(session, user_id, Decimal(amount), "test_funding")
            await session.commit()

    async def _setup_author_and_buyer(self, manager, fund="1000"):
        """Throwaway admin (id==1), then author + funded buyer."""
        await self._register_user(manager)
        author_headers, author_id, _ = await self._register_user(manager)
        buyer_headers, buyer_id, _ = await self._register_user(manager)
        if fund is not None:
            await self._fund(buyer_id, fund)
        return author_headers, author_id, buyer_headers, buyer_id

    async def test_create_paid_post_requires_price(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, _, _ = await self._register_user(manager)
            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.post(
                    "/social/posts",
                    json={
                        "content": "secret",
                        "visibility": "public",
                        "is_paid_content": True,
                        "price_scrip": "0",
                    },
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertIn("PostUnlockInvalidPrice", resp.text)

    async def test_locked_for_non_owner_visible_to_owner(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                buyer_headers,
                buyer_id,
            ) = await self._setup_author_and_buyer(manager)
            created = await self._create_paid_post(
                manager, author_headers, price="100", content="my secret content"
            )
            post_id = created["id"]

            # Author sees their own content + is not locked.
            self.assertFalse(created["is_locked"])
            self.assertEqual(created["content"], "my secret content")
            self.assertTrue(created["is_paid_content"])

            # A different viewer sees a locked placeholder, no HTML.
            async with get_client(manager.app, buyer_headers) as ac:
                resp = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertTrue(body["is_locked"])
                self.assertNotIn("my secret content", body["content"])
                self.assertIsNone(body["content_html"])
                self.assertEqual(Decimal(body["price_scrip"]), Decimal("100"))

    async def _attach_link(self, post_id, author_id, url):
        """Put ``url`` in the post text with a stored link row carrying OG
        metadata, as link processing would, without fetching anything."""
        from txwtf.core.model import PostLink, ShortenedUrl

        async with get_session(self._app._engine) as session:
            post = (await session.exec(select(Post).where(Post.id == post_id))).first()
            post.content = f"{post.content} {url}"
            session.add(post)
            link = ShortenedUrl(
                short_code=uuid4().hex[:8],
                original_url=url,
                domain="example.com",
                user_id=author_id,
                post_id=post_id,
                og_title="Paid article",
                og_description="What the post links to.",
                og_image_url="https://example.com/cover.png",
                og_site_name="Example",
                metadata_fetched=True,
                enabled=True,
            )
            session.add(link)
            await session.commit()
            await session.refresh(link)
            session.add(PostLink(post_id=post_id, shortened_url_id=link.id))
            await session.commit()

    async def test_link_previews_follow_lock(self):
        url = "https://example.com/paid-article"
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                buyer_headers,
                buyer_id,
            ) = await self._setup_author_and_buyer(manager)
            other_headers, _, _ = await self._register_user(manager)
            created = await self._create_paid_post(
                manager, author_headers, price="100", content="read this"
            )
            post_id = created["id"]
            await self._attach_link(post_id, author_id, url)

            def find(posts):
                return next(p for p in posts if p["id"] == post_id)

            async def fetch_all(ac):
                """The post as the single-post route, the author's timeline
                and the thread return it."""
                single = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(single.status_code, 200, single.text)
                timeline = await ac.get(f"/social/timeline/user/{author_id}")
                self.assertEqual(timeline.status_code, 200, timeline.text)
                thread = await ac.get(f"/social/posts/{post_id}/thread")
                self.assertEqual(thread.status_code, 200, thread.text)
                return {
                    "single": single.json(),
                    "timeline": find(timeline.json()["posts"]),
                    "thread": find(thread.json()),
                }

            def assert_previews(views, expect_locked):
                for name, view in views.items():
                    with self.subTest(route=name, locked=expect_locked):
                        self.assertEqual(view["is_locked"], expect_locked)
                        if expect_locked:
                            self.assertIsNone(view["link_previews"])
                            self.assertNotIn(url, view["content"])
                        else:
                            previews = view["link_previews"]
                            self.assertEqual(len(previews), 1)
                            self.assertEqual(previews[0]["url"], url)
                            self.assertEqual(previews[0]["title"], "Paid article")

            # The author always sees the previews.
            async with get_client(manager.app, author_headers) as ac:
                assert_previews(await fetch_all(ac), expect_locked=False)

            # A viewer who has not paid gets none.
            async with get_client(manager.app, buyer_headers) as ac:
                assert_previews(await fetch_all(ac), expect_locked=True)

            # Anonymous routes lock it too.
            async with get_client(manager.app) as ac:
                public = await ac.get(f"/social/posts/{post_id}/public")
                self.assertEqual(public.status_code, 200, public.text)
                feed = await ac.get("/social/timeline/public/feed?mode=latest")
                self.assertEqual(feed.status_code, 200, feed.text)
                assert_previews(
                    {"public": public.json(), "feed": find(feed.json()["posts"])},
                    expect_locked=True,
                )

            # After paying, the buyer sees them; another viewer still does not.
            async with get_client(manager.app, buyer_headers) as ac:
                unlock = await ac.post(f"/social/posts/{post_id}/unlock")
                self.assertEqual(unlock.status_code, 200, unlock.text)
                assert_previews(await fetch_all(ac), expect_locked=False)
            async with get_client(manager.app, other_headers) as ac:
                assert_previews(await fetch_all(ac), expect_locked=True)

    async def test_unlock_transfers_scrip_and_reveals(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                buyer_headers,
                buyer_id,
            ) = await self._setup_author_and_buyer(manager)
            created = await self._create_paid_post(
                manager, author_headers, price="100", content="treasure"
            )
            post_id = created["id"]

            async with get_client(manager.app, buyer_headers) as ac:
                resp = await ac.post(f"/social/posts/{post_id}/unlock")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(Decimal(body["amount"]), Decimal("100"))
                self.assertEqual(Decimal(body["fee_amount"]), Decimal("0"))
                self.assertEqual(Decimal(body["net_amount"]), Decimal("100"))

                # Content is now revealed to the buyer.
                detail = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                dbody = detail.json()
                self.assertFalse(dbody["is_locked"])
                self.assertEqual(dbody["content"], "treasure")

            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, author_id), Decimal("100")
                )
                self.assertEqual(
                    await get_scrip_balance(session, buyer_id), Decimal("900")
                )
                self.assertEqual(await get_treasury_balance(session), Decimal("0"))

                post = (
                    await session.exec(select(Post).where(Post.id == post_id))
                ).first()
                self.assertEqual(post.unlock_count, 1)
                self.assertEqual(post.revenue_scrip, Decimal("100"))

                unlock = (
                    await session.exec(
                        select(PostUnlock).where(PostUnlock.post_id == post_id)
                    )
                ).first()
                self.assertIsNotNone(unlock)
                self.assertEqual(unlock.user_id, buyer_id)
                self.assertEqual(unlock.amount_paid, Decimal("100"))

    async def test_unlock_with_platform_fee(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                buyer_headers,
                buyer_id,
            ) = await self._setup_author_and_buyer(manager)

            async with get_session(self._app._engine) as session:
                await update_monetization_settings(
                    session, {"platform_unlock_fee_percent": "0.2"}
                )
                await session.commit()

            created = await self._create_paid_post(manager, author_headers, price="100")
            post_id = created["id"]

            async with get_client(manager.app, buyer_headers) as ac:
                resp = await ac.post(f"/social/posts/{post_id}/unlock")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(Decimal(body["fee_amount"]), Decimal("20"))
                self.assertEqual(Decimal(body["net_amount"]), Decimal("80"))

            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, author_id), Decimal("80")
                )
                self.assertEqual(await get_treasury_balance(session), Decimal("20"))
                post = (
                    await session.exec(select(Post).where(Post.id == post_id))
                ).first()
                self.assertEqual(post.revenue_scrip, Decimal("80"))

    async def test_cannot_unlock_own_post(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin
            author_headers, author_id, _ = await self._register_user(manager)
            await self._fund(author_id, "500")
            created = await self._create_paid_post(manager, author_headers, price="50")
            post_id = created["id"]

            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.post(f"/social/posts/{post_id}/unlock")
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertIn("PostUnlockSelfUnlock", resp.text)

    async def test_unlock_insufficient_balance(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                buyer_headers,
                buyer_id,
            ) = await self._setup_author_and_buyer(manager, fund=None)
            created = await self._create_paid_post(manager, author_headers, price="100")
            post_id = created["id"]

            async with get_client(manager.app, buyer_headers) as ac:
                resp = await ac.post(f"/social/posts/{post_id}/unlock")
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertIn("PostUnlockInsufficientBalance", resp.text)

            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, author_id), Decimal("0")
                )

    async def test_duplicate_unlock_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                buyer_headers,
                buyer_id,
            ) = await self._setup_author_and_buyer(manager)
            created = await self._create_paid_post(manager, author_headers, price="100")
            post_id = created["id"]

            async with get_client(manager.app, buyer_headers) as ac:
                first = await ac.post(f"/social/posts/{post_id}/unlock")
                self.assertEqual(first.status_code, 200, first.text)
                second = await ac.post(f"/social/posts/{post_id}/unlock")
                self.assertEqual(second.status_code, 400, second.text)
                self.assertIn("PostUnlockAlreadyUnlocked", second.text)

            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, buyer_id), Decimal("900")
                )

    async def test_cannot_unlock_free_post(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                buyer_headers,
                buyer_id,
            ) = await self._setup_author_and_buyer(manager)
            async with get_client(manager.app, author_headers) as ac:
                created = await ac.post(
                    "/social/posts",
                    json={"content": "free", "visibility": "public"},
                )
                self.assertEqual(created.status_code, 200, created.text)
                post_id = created.json()["id"]

            async with get_client(manager.app, buyer_headers) as ac:
                resp = await ac.post(f"/social/posts/{post_id}/unlock")
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertIn("PostUnlockNotPaid", resp.text)

    async def test_unlock_status_endpoint(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                buyer_headers,
                buyer_id,
            ) = await self._setup_author_and_buyer(manager)
            created = await self._create_paid_post(manager, author_headers, price="100")
            post_id = created["id"]

            async with get_client(manager.app, buyer_headers) as ac:
                before = await ac.get(f"/social/posts/{post_id}/unlock/status")
                self.assertEqual(before.status_code, 200, before.text)
                self.assertTrue(before.json()["is_paid_content"])
                self.assertFalse(before.json()["unlocked"])

                await ac.post(f"/social/posts/{post_id}/unlock")

                after = await ac.get(f"/social/posts/{post_id}/unlock/status")
                self.assertEqual(after.status_code, 200, after.text)
                self.assertTrue(after.json()["unlocked"])

    async def _add_image_and_link(self, post_id, author_id, url):
        """Give ``post_id`` an image attachment and a stored link row with OG
        metadata, as upload and link processing would, without fetching
        anything. Returns ``(image_storage_key, short_code)``."""
        from txwtf.core.model import (
            PostAttachment,
            PostLink,
            ShortenedUrl,
            StorageBackendType,
            UserFile,
        )

        image_key = f"2026/12/09/{author_id}/{uuid4().hex[:8]}_cover.png"
        short_code = uuid4().hex[:8]
        async with get_session(self._app._engine) as session:
            post = (await session.exec(select(Post).where(Post.id == post_id))).first()
            post.content = f"{post.content} {url}"
            session.add(post)
            image = UserFile(
                user_id=author_id,
                original_name="cover.png",
                mime_type="image/png",
                file_size=5,
                storage_backend=StorageBackendType.FILESYSTEM,
                storage_key=image_key,
                checksum_sha256="0" * 64,
            )
            link = ShortenedUrl(
                short_code=short_code,
                original_url=url,
                domain="example.com",
                user_id=author_id,
                post_id=post_id,
                og_title="Linked article",
                og_description="What the post links to.",
                og_image_url="https://example.com/linked-cover.png",
                og_site_name="Example",
                metadata_fetched=True,
                enabled=True,
            )
            session.add(image)
            session.add(link)
            await session.flush()
            session.add(PostAttachment(post_id=post_id, user_file_id=image.id))
            session.add(PostLink(post_id=post_id, shortened_url_id=link.id))
            await session.commit()
        return image_key, short_code

    async def test_permalink_and_embed_follow_lock(self):
        """The public permalink and embed pages and the oEmbed thumbnail show a
        paid post locked (placeholder, no media, no link previews) and a free
        post in full."""
        url = "https://example.com/linked-article"
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, author_id, _ = await self._register_user(manager)
            paid = await self._create_paid_post(
                manager, author_headers, price="100", content="paid permalink body"
            )
            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.post(
                    "/social/posts",
                    json={"content": "free permalink body", "visibility": "public"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                free = resp.json()
            cases = [
                (paid["id"], "paid permalink body", True),
                (free["id"], "free permalink body", False),
            ]

            async with get_client(manager.app) as ac:
                for post_id, body, locked in cases:
                    image_key, short_code = await self._add_image_and_link(
                        post_id, author_id, url
                    )
                    shown = [body, image_key, f"/l/{short_code}", "Linked article"]
                    for path in (f"/social/p/{post_id}", f"/social/p/{post_id}/embed"):
                        with self.subTest(path=path, locked=locked):
                            resp = await ac.get(path)
                            self.assertEqual(resp.status_code, 200, resp.text)
                            page = resp.text
                            if locked:
                                self.assertIn("This post is locked", page)
                                for text in shown + [url, "linked-cover.png"]:
                                    self.assertNotIn(text, page)
                            else:
                                self.assertNotIn("This post is locked", page)
                                for text in shown:
                                    self.assertIn(text, page)

                    with self.subTest(path="/social/oembed", locked=locked):
                        resp = await ac.get(
                            "/social/oembed",
                            params={"url": f"http://localhost/social/p/{post_id}"},
                        )
                        self.assertEqual(resp.status_code, 200, resp.text)
                        thumbnail = resp.json().get("thumbnail_url")
                        if locked:
                            self.assertIsNone(thumbnail)
                        else:
                            self.assertIn(image_key, thumbnail)

    async def test_paid_reply_locked_in_replies_list(self):
        """A paid-content reply must be locked for non-owners when fetched via
        the replies endpoints, and unlock once paid (POST_TYPES gap G3)."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                buyer_headers,
                buyer_id,
            ) = await self._setup_author_and_buyer(manager)

            # Parent post by the author.
            async with get_client(manager.app, author_headers) as ac:
                parent = await ac.post(
                    "/social/posts",
                    json={"content": "parent", "visibility": "public"},
                )
                self.assertEqual(parent.status_code, 200, parent.text)
                parent_id = parent.json()["id"]

                # Author posts a PAID reply to the parent.
                reply = await ac.post(
                    "/social/posts",
                    json={
                        "content": "secret reply body",
                        "visibility": "public",
                        "reply_to_id": parent_id,
                        "is_paid_content": True,
                        "price_scrip": "100",
                    },
                )
                self.assertEqual(reply.status_code, 200, reply.text)
                reply_id = reply.json()["id"]

            # Non-owner fetches the authenticated replies list → reply locked.
            async with get_client(manager.app, buyer_headers) as ac:
                resp = await ac.get(f"/social/posts/{parent_id}/replies")
                self.assertEqual(resp.status_code, 200, resp.text)
                replies = resp.json()["replies"]
                target = next(r for r in replies if r["id"] == reply_id)
                self.assertTrue(target["is_paid_content"])
                self.assertTrue(target["is_locked"])
                self.assertNotIn("secret reply body", target["content"])
                self.assertIsNone(target["content_html"])

                # After unlocking, the reply content is revealed.
                await ac.post(f"/social/posts/{reply_id}/unlock")
                resp2 = await ac.get(f"/social/posts/{parent_id}/replies")
                target2 = next(
                    r for r in resp2.json()["replies"] if r["id"] == reply_id
                )
                self.assertFalse(target2["is_locked"])
                self.assertEqual(target2["content"], "secret reply body")

            # The public (unauthenticated) replies list also locks it.
            async with get_client(manager.app) as ac:
                pub = await ac.get(f"/social/posts/{parent_id}/replies/public")
                self.assertEqual(pub.status_code, 200, pub.text)
                ptarget = next(r for r in pub.json()["replies"] if r["id"] == reply_id)
                self.assertTrue(ptarget["is_locked"])
                self.assertNotIn("secret reply body", ptarget["content"])

    async def test_update_post_toggles_tip_and_revenue_visibility(self):
        """An author can toggle tip/revenue total visibility via a content-less
        update, and the gating is reflected for other viewers (gap G1)."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                viewer_headers,
                viewer_id,
            ) = await self._setup_author_and_buyer(manager)

            async with get_client(manager.app, author_headers) as ac:
                created = await ac.post(
                    "/social/posts",
                    json={"content": "visible body", "visibility": "public"},
                )
                self.assertEqual(created.status_code, 200, created.text)
                post = created.json()
                post_id = post["id"]
                # Default: tip total shown, revenue total hidden.
                self.assertTrue(post["show_tip_total"])

                # Toggle WITHOUT supplying content (toggle-only edit).
                upd = await ac.put(
                    f"/social/posts/{post_id}",
                    json={"show_tip_total": False, "show_revenue_total": True},
                )
                self.assertEqual(upd.status_code, 200, upd.text)
                body = upd.json()
                self.assertFalse(body["show_tip_total"])
                # Content is unchanged by a toggle-only edit.
                self.assertEqual(body["content"], "visible body")

            # A non-owner viewer no longer sees the tip total, but does see
            # the (now opted-in) revenue total.
            async with get_client(manager.app, viewer_headers) as ac:
                detail = await ac.get(f"/social/posts/{post_id}")
                self.assertEqual(detail.status_code, 200, detail.text)
                d = detail.json()
                self.assertIsNone(d["tip_total_scrip"])
                self.assertIsNotNone(d["revenue_scrip"])

    async def test_paid_repost_locked_in_embedded_original(self):
        """A repost of a paid post must mask the embedded original for a viewer
        who has not unlocked it, and reveal it after unlocking (feature 2)."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # throwaway admin (id==1)
            author_headers, author_id, _ = await self._register_user(manager)
            reposter_headers, _, _ = await self._register_user(manager)
            viewer_headers, viewer_id, _ = await self._register_user(manager)
            await self._fund(viewer_id, "1000")

            # Author publishes a paid post.
            created = await self._create_paid_post(
                manager, author_headers, price="100", content="secret repost body"
            )
            paid_id = created["id"]

            # A different user reposts it.
            async with get_client(manager.app, reposter_headers) as ac:
                rt = await ac.post(
                    "/social/posts",
                    json={
                        "content": "check this out",
                        "visibility": "public",
                        "repost_id": paid_id,
                    },
                )
                self.assertEqual(rt.status_code, 200, rt.text)
                repost_id = rt.json()["id"]

            async with get_client(manager.app, viewer_headers) as ac:
                # Viewer who has not unlocked sees the embedded original masked.
                resp = await ac.get(f"/social/posts/{repost_id}")
                self.assertEqual(resp.status_code, 200, resp.text)
                embedded = resp.json()["reposted_post"]
                self.assertIsNotNone(embedded)
                self.assertTrue(embedded["is_paid_content"])
                self.assertTrue(embedded["is_locked"])
                self.assertNotIn("secret repost body", embedded["content"])
                self.assertIsNone(embedded["content_html"])

                # After unlocking the original, the embedded content reveals.
                unlock = await ac.post(f"/social/posts/{paid_id}/unlock")
                self.assertEqual(unlock.status_code, 200, unlock.text)
                resp2 = await ac.get(f"/social/posts/{repost_id}")
                embedded2 = resp2.json()["reposted_post"]
                self.assertFalse(embedded2["is_locked"])
                self.assertEqual(embedded2["content"], "secret repost body")

    async def test_paid_pinned_post_locked_in_tag_timeline(self):
        """The pinned post in the signed-in tag timeline applies the paid-content
        lock: locked for a non-buyer, open to the author and to a buyer."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            (
                author_headers,
                author_id,
                buyer_headers,
                buyer_id,
            ) = await self._setup_author_and_buyer(manager)
            viewer_headers, _, _ = await self._register_user(manager)

            async with get_session(self._app._engine) as session:
                attachment = UserFile(
                    user_id=author_id,
                    original_name="f.png",
                    mime_type="image/png",
                    file_size=5,
                    storage_backend=StorageBackendType.FILESYSTEM,
                    storage_key=f"2026/12/09/{author_id}/{uuid4().hex[:8]}_f.png",
                    checksum_sha256="0" * 64,
                )
                session.add(attachment)
                await session.commit()
                await session.refresh(attachment)
                attachment_id = attachment.id

            # The author's paid post claims #paidpin, so the author owns the
            # tag and can pin the post to it.
            async with get_client(manager.app, author_headers) as ac:
                resp = await ac.post(
                    "/social/posts",
                    json={
                        "content": "pinned secret #paidpin",
                        "visibility": "public",
                        "is_paid_content": True,
                        "price_scrip": "100",
                        "attachment_ids": [attachment_id],
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                post_id = resp.json()["id"]
                resp = await ac.get("/social/timeline/tag/paidpin")
                tag_id = resp.json()["tag"]["id"]
                resp = await ac.put(
                    f"/social/tags/{tag_id}", json={"pinned_post_id": post_id}
                )
                self.assertEqual(resp.status_code, 200, resp.text)

            async with get_client(manager.app, buyer_headers) as ac:
                resp = await ac.post(f"/social/posts/{post_id}/unlock")
                self.assertEqual(resp.status_code, 200, resp.text)

            async def pinned_for(headers):
                async with get_client(manager.app, headers) as ac:
                    resp = await ac.get("/social/timeline/tag/paidpin")
                    self.assertEqual(resp.status_code, 200, resp.text)
                    pinned = resp.json()["pinned_post"]
                    self.assertEqual(pinned["id"], post_id)
                    self.assertTrue(pinned["is_paid_content"])
                    self.assertEqual(Decimal(pinned["price_scrip"]), Decimal("100"))
                    return pinned

            # A signed-in viewer who has not paid sees the placeholder only.
            locked = await pinned_for(viewer_headers)
            self.assertTrue(locked["is_locked"])
            self.assertNotIn("pinned secret", locked["content"])
            self.assertIsNone(locked["content_html"])
            self.assertIsNone(locked["attachments"])

            # The author and the buyer see the post itself.
            for headers in (author_headers, buyer_headers):
                pinned = await pinned_for(headers)
                self.assertFalse(pinned["is_locked"])
                self.assertIn("pinned secret", pinned["content"])
                self.assertIsNotNone(pinned["content_html"])
                self.assertEqual(
                    [a["id"] for a in pinned["attachments"]], [attachment_id]
                )
