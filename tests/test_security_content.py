"""
Anti-regression security tests for txwtf social content handling.

Each test exercises an ATTACKER PATH and asserts it is blocked, and (where
useful) that the corresponding LEGITIMATE path still works. Reverting the
matching hardening fix should make the relevant test FAIL — that is the point
of these tests as an audit proof.

Harness mirrors tests/test_social.py exactly (unittest.IsolatedAsyncioTestCase,
reset_test_database(), create_app(), LifespanManager, ASGITransport AsyncClient,
register+login for a bearer, default-group users A/B).

SECURITY FINDINGS PROVEN
------------------------
1. FILE IDOR (GET /social/files/{file_id}, api/social.get_file_info):
   - A non-owner requesting another user's PRIVATE file id gets 404 and no
     metadata/URL is leaked in the body.
   - The owner gets 200 with the file URL.
   - A file attached to a post the caller CAN view is reachable per its
     sharing rules (proves the fix is not over-broad).
   Reverting the ownership/authorization block in get_file_info (returning the
   FileUploadResponse for any file id) makes test_file_idor_* fail.

2. STORED/REFLECTED XSS ESCAPING:
   - A post whose content contains ``<script>alert(1)</script>`` / ``"onload=``
     comes back HTML-ESCAPED on the permalink page (/social/p/{id}) and the
     embed widget (/social/p/{id}/embed): the raw payload is absent and the
     escaped form (&lt;script&gt;...) is present.
   - The oEmbed endpoint (/social/oembed) rejects any ``url`` that is not a
     well-formed internal post permalink (400) instead of reflecting it, and
     for a valid permalink returns an iframe built from a re-escaped canonical
     URL (no raw payload).
   Reverting content escaping (render_content_html / html.escape) or the
   oEmbed url validation makes test_xss_* fail.

3. UPLOAD CONTENT SNIFFING (api/social._finalize_stored_upload,
   core/storage.content_looks_like_markup / _sanitize_filename):
   - Bytes that look like HTML/SVG under a non-text declared type (image/png)
     are rejected with 415.
   - A normal synthetic image upload and a plain-text upload still succeed
     (200) — proves the loosened-but-still-protective behavior.
   - A file uploaded with a dangerous ``.html`` filename is stored under a
     neutralized key (served URL does not end in .html).
   Reverting the markup sniff or the filename neutralization makes
   test_upload_* fail.

4. DM UNLOCK STATUS PARTICIPANT CHECK (api/social.dm_unlock_status):
   - A non-participant querying a message's unlock status is denied (403),
     preventing IDOR metadata leaks by message id. Participants still get 200.
   Reverting the _verify_dm_participant call makes test_dm_unlock_* fail.

5. (optional) HASHTAG FEED does not leak restricted posts: a private post
   sharing a hashtag with a public post is excluded from the unauthenticated
   hashtag feed.

6. STORED XSS VIA RICH-TEXT DESCRIPTIONS (core.update_user,
   core.social.update_tag / admin_update_tag, plus the UserProfileResponse /
   TagResponse read-time validators; the stream equivalents in
   core.streams.create_stream / update_stream are covered by
   tests/test_streams.py and, over HTTP, by tests/test_streams_api.py):
   - A profile or hashtag description containing ``<img onerror=...>`` /
     ``<script>`` comes back with the payload stripped from every API read
     (the SPA injects these fields with innerHTML).
   - A description written straight into the database (a row from before the
     fix) is still sanitized when read back.
   - Quill's ``<ol><li data-list="bullet">`` bullet markup comes back as a
     semantic ``<ul>`` (the sanitizer normalizes lists), so the fix also
     repairs bullet lists in profile descriptions.
   Reverting the sanitize_html calls makes test_*_description_* fail.

7. REPLY / REPOST TARGET VISIBILITY (core.social.create_post):
   - A user who cannot see a PRIVATE post (a stranger, or a one-way follower)
     gets 404 when they try to reply to it or repost it by id — the same
     status and error code as an id that does not exist — and the target's
     reply_count / repost_count stay unchanged and its author receives no
     "replied" notification. Before the fix the target was resolved with
     get_post_internal (no visibility check), so a guessed integer id was an
     existence oracle, a counter-inflation vector and a notification spam
     vector.
   - A mutual follower (friend) can still reply to and repost the private
     post, the counters advance, and the author is notified.
   - The USER_MENTIONED real-time event (which carries the full post body) is
     only published to mentioned users who can see the post.
   Reverting the _get_post_visible_to resolution in create_post, or the
   _can_view_post filter in _emit_post_created_event, makes
   test_*_private_post* / test_mention_event_* fail.
"""

from contextlib import asynccontextmanager
import unittest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.core.db import get_session
from txwtf.core.model import User
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class _SecurityContentBase(unittest.IsolatedAsyncioTestCase):
    """Shared harness identical to tests/test_social.py."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager, name=None):
        """Register a user (default group) and return (user, token)."""
        fakeuser = gen_user()
        async with get_client(manager.app) as ac:
            data = {
                "username": fakeuser.username,
                "password": fakeuser.password,
                "verify_password": fakeuser.password,
                "name": name if name is not None else fakeuser.name,
                "email": fakeuser.email,
                "add_user_to_default_group": True,
            }
            response = await ac.post("/user/register", json=data)
            self.assertEqual(response.status_code, 200, response.text)
            user = response.json()

            login_data = {
                "username": fakeuser.username,
                "password": fakeuser.password,
            }
            response = await ac.post("/user/login", json=login_data)
            self.assertEqual(response.status_code, 200, response.text)
            token = response.json()["token"]
            return user, token

    @staticmethod
    def _auth(token):
        return {"Authorization": f"Bearer {token}"}

    async def _upload(self, manager, token, filename, content, content_type):
        """Raw multipart upload helper (mirrors test_social attachment tests)."""
        async with get_client(manager.app, self._auth(token)) as ac:
            files = {"file": (filename, content, content_type)}
            return await ac.post("/social/files", files=files)


class TestFileIDOR(_SecurityContentBase):
    """Finding 1: GET /social/files/{file_id} must not leak another user's
    private file by id."""

    async def test_file_idor_private_file_not_leaked_to_other_user(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _user_a, token_a = await self._register_and_login(manager)
            _user_b, token_b = await self._register_and_login(manager)

            # A uploads a PRIVATE file (default is_global=False, no sharing).
            resp = await self._upload(
                manager, token_a, "a-secret.pdf", b"%PDF-1.4 secret", "application/pdf"
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            file_obj = resp.json()
            file_id = file_obj["id"]

            # Owner A can read it (200, URL present).
            async with get_client(manager.app, self._auth(token_a)) as ac:
                owner_resp = await ac.get(f"/social/files/{file_id}")
                self.assertEqual(owner_resp.status_code, 200, owner_resp.text)
                self.assertIn("url", owner_resp.json())

            # ATTACKER PATH: B requests A's private file id -> 404, no leak.
            async with get_client(manager.app, self._auth(token_b)) as ac:
                idor_resp = await ac.get(f"/social/files/{file_id}")
                self.assertEqual(idor_resp.status_code, 404, idor_resp.text)
                body = idor_resp.text
                # The metadata / storage URL must not be leaked in the 404 body.
                self.assertNotIn("a-secret.pdf", body)
                self.assertNotIn("storage_key", body)
                # Body should be a plain "not found" detail, not the file record.
                data = idor_resp.json()
                self.assertNotIn("url", data)

    async def test_file_attached_to_viewable_post_is_reachable(self):
        """Legitimate path: a file attached to a PUBLIC post is reachable by
        another user per its sharing rules (proves the fix isn't over-broad)."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _user_a, token_a = await self._register_and_login(manager)
            _user_b, token_b = await self._register_and_login(manager)

            resp = await self._upload(
                manager, token_a, "shared.png", b"not-markup-bytes", "image/png"
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            file_id = resp.json()["id"]

            # A attaches it to a PUBLIC post.
            async with get_client(manager.app, self._auth(token_a)) as ac:
                post_resp = await ac.post(
                    "/social/posts",
                    json={
                        "content": "public with attachment",
                        "visibility": "public",
                        "attachment_ids": [file_id],
                    },
                )
                self.assertEqual(post_resp.status_code, 200, post_resp.text)

            # B can view the public post, so B can resolve the attached file.
            async with get_client(manager.app, self._auth(token_b)) as ac:
                b_resp = await ac.get(f"/social/files/{file_id}")
                self.assertEqual(b_resp.status_code, 200, b_resp.text)
                self.assertEqual(b_resp.json()["id"], file_id)


class TestContentXSS(_SecurityContentBase):
    """Finding 2: user-controlled values must never inject markup into the
    server-rendered permalink / embed pages.

    Two distinct mechanisms protect these pages, and this class asserts both:

    * Post *body* text is sanitized upstream by ``nh3.clean``
      (``render_content_html``), which **strips** active markup such as
      ``<script>`` rather than escaping it — so the raw payload must simply
      never appear.
    * The hardening fix additionally **HTML-escapes** every user-derived value
      that lands in an HTML *attribute* (meta/OG description, permalink/app
      URLs, avatar/media URLs, link-preview fields). Without it, a quote in
      user text closes the attribute and injects an event handler. The
      permalink test proves this via the ``&quot;`` escape; reverting the fix
      leaves a raw ``"`` and fails it.
    """

    RAW_PAYLOAD = "<script>alert(1)</script>"
    # Quote-based attribute break-out: unescaped, `content="... "onload=x"`
    # closes the attribute and turns `onload=` into a live event handler.
    ATTR_BREAKOUT = '"onload=x'
    ESCAPED_BREAKOUT = "&quot;onload=x"

    async def _make_public_post(self, manager, token, content):
        async with get_client(manager.app, self._auth(token)) as ac:
            resp = await ac.post(
                "/social/posts",
                json={"content": content, "visibility": "public"},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            return resp.json()["id"]

    async def test_xss_permalink_page_escapes_script(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _user, token = await self._register_and_login(manager)
            content = f"XSS {self.RAW_PAYLOAD} {self.ATTR_BREAKOUT}"
            post_id = await self._make_public_post(manager, token, content)

            # Permalink page is public (no auth required).
            async with get_client(manager.app) as ac:
                resp = await ac.get(f"/social/p/{post_id}")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.text
                # 1) The executable payload never survives (nh3 strips it).
                self.assertNotIn(self.RAW_PAYLOAD, body)
                # 2) The attribute break-out is escaped by the hardening fix.
                #    The post text is reflected into the meta/OG `content="..."`
                #    attributes; reverting the escape leaves a raw `"` there,
                #    closing the attribute and injecting `onload=`.
                self.assertIn(self.ESCAPED_BREAKOUT, body)
                self.assertNotIn(f'content="XSS alert(1) {self.ATTR_BREAKOUT}', body)

    async def test_xss_embed_widget_escapes_script(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _user, token = await self._register_and_login(manager)
            content = f"embed {self.RAW_PAYLOAD}"
            post_id = await self._make_public_post(manager, token, content)

            async with get_client(manager.app) as ac:
                resp = await ac.get(f"/social/p/{post_id}/embed")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.text
                # The executable payload never survives into the embed widget
                # (the body text is nh3-sanitized, which strips the tag).
                self.assertNotIn(self.RAW_PAYLOAD, body)
                self.assertNotIn("alert(1)", body)
                # The benign remainder still renders — proves the page built
                # and the payload was neutralised, not that rendering failed.
                self.assertIn("embed", body)

    async def test_xss_oembed_rejects_non_permalink_and_escapes(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _user, token = await self._register_and_login(manager)
            post_id = await self._make_public_post(manager, token, "oembed target")

            async with get_client(manager.app) as ac:
                # ATTACKER PATH 1: url is not an internal post permalink.
                r1 = await ac.get(
                    "/social/oembed",
                    params={"url": "http://localhost/social/timeline/public"},
                )
                self.assertEqual(r1.status_code, 400, r1.text)

                # ATTACKER PATH 2: reflected-XSS payload smuggled in the netloc.
                r2 = await ac.get(
                    "/social/oembed",
                    params={
                        "url": (
                            'http://x"><script>alert(1)</script>' f"/social/p/{post_id}"
                        )
                    },
                )
                self.assertEqual(r2.status_code, 400, r2.text)

                # ATTACKER PATH 3: non-http scheme.
                r3 = await ac.get(
                    "/social/oembed",
                    params={"url": "javascript:alert(1)"},
                )
                self.assertEqual(r3.status_code, 400, r3.text)

                # LEGITIMATE PATH: a valid permalink yields a clean iframe built
                # from the re-escaped canonical URL. A payload in the query
                # string is dropped (canonical is rebuilt from validated parts).
                r4 = await ac.get(
                    "/social/oembed",
                    params={
                        "url": (
                            f"http://localhost/social/p/{post_id}"
                            '?x="><script>alert(1)</script>'
                        )
                    },
                )
                self.assertEqual(r4.status_code, 200, r4.text)
                data = r4.json()
                self.assertIn("html", data)
                self.assertNotIn(self.RAW_PAYLOAD, data["html"])
                self.assertIn(f"/social/p/{post_id}/embed", data["html"])


class TestUploadSniffing(_SecurityContentBase):
    """Finding 3: upload content sniffing + filename neutralization."""

    async def test_upload_svg_markup_under_image_type_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _user, token = await self._register_and_login(manager)
            resp = await self._upload(
                manager,
                token,
                "evil.png",
                b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"></svg>',
                "image/png",
            )
            self.assertEqual(resp.status_code, 415, resp.text)

    async def test_upload_html_markup_under_image_type_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _user, token = await self._register_and_login(manager)
            resp = await self._upload(
                manager,
                token,
                "page.png",
                b"<html><body><script>alert(1)</script></body></html>",
                "image/png",
            )
            self.assertEqual(resp.status_code, 415, resp.text)

    async def test_upload_normal_image_and_text_accepted(self):
        """Loosened-but-still-protective: synthetic non-markup media and plain
        text still upload successfully."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _user, token = await self._register_and_login(manager)

            img = await self._upload(
                manager, token, "photo.png", b"just-some-binary-bytes", "image/png"
            )
            self.assertEqual(img.status_code, 200, img.text)

            txt = await self._upload(
                manager, token, "notes.txt", b"plain text notes", "text/plain"
            )
            self.assertEqual(txt.status_code, 200, txt.text)

    async def test_upload_html_filename_is_neutralized(self):
        """A dangerous .html filename is stored under a neutralized key so the
        served URL never ends in .html (stored-XSS defense)."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _user, token = await self._register_and_login(manager)
            resp = await self._upload(
                manager, token, "x.html", b"not-markup-bytes", "image/png"
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            url = resp.json()["url"]
            self.assertTrue(url)
            self.assertFalse(
                url.lower().endswith(".html"),
                f"served URL must not end in .html: {url}",
            )
            self.assertFalse(url.lower().endswith(".htm"), url)


class TestDMUnlockStatusAuthz(_SecurityContentBase):
    """Finding 4: dm_unlock_status requires the caller be a participant."""

    async def test_dm_unlock_status_requires_participant(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user_a, token_a = await self._register_and_login(manager)
            user_b, token_b = await self._register_and_login(manager)
            _user_c, token_c = await self._register_and_login(manager)

            # A and B share a 1:1 conversation with one message.
            async with get_client(manager.app, self._auth(token_a)) as ac:
                conv_resp = await ac.post(
                    "/social/dm/conversations",
                    params={"other_user_id": user_b["id"]},
                )
                self.assertEqual(conv_resp.status_code, 200, conv_resp.text)
                conv_id = conv_resp.json()["id"]

                msg_resp = await ac.post(
                    f"/social/dm/conversations/{conv_id}/messages",
                    json={"content": "hello b"},
                )
                self.assertEqual(msg_resp.status_code, 200, msg_resp.text)
                message_id = msg_resp.json()["id"]

            # LEGITIMATE PATH: participant B can read unlock status.
            async with get_client(manager.app, self._auth(token_b)) as ac:
                ok = await ac.get(f"/social/dm/messages/{message_id}/unlock/status")
                self.assertEqual(ok.status_code, 200, ok.text)
                self.assertEqual(ok.json()["message_id"], message_id)

            # ATTACKER PATH: non-participant C is denied (no metadata leak).
            async with get_client(manager.app, self._auth(token_c)) as ac:
                denied = await ac.get(f"/social/dm/messages/{message_id}/unlock/status")
                self.assertEqual(denied.status_code, 403, denied.text)


class TestHashtagFeedNoLeak(_SecurityContentBase):
    """Finding 5 (optional): hashtag feed must not leak restricted posts."""

    async def test_hashtag_feed_excludes_private_post(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _user, token = await self._register_and_login(manager)

            async with get_client(manager.app, self._auth(token)) as ac:
                pub = await ac.post(
                    "/social/posts",
                    json={"content": "public #leaktag", "visibility": "public"},
                )
                self.assertEqual(pub.status_code, 200, pub.text)
                public_id = pub.json()["id"]

                priv = await ac.post(
                    "/social/posts",
                    json={"content": "private #leaktag", "visibility": "private"},
                )
                self.assertEqual(priv.status_code, 200, priv.text)
                private_id = priv.json()["id"]

            # Unauthenticated hashtag feed must only surface the public post.
            async with get_client(manager.app) as ac:
                feed = await ac.get("/social/hashtags/leaktag/feed?limit=50")
                self.assertEqual(feed.status_code, 200, feed.text)
                ids = [p["id"] for p in feed.json().get("posts", [])]
                self.assertIn(public_id, ids)
                self.assertNotIn(private_id, ids)


if __name__ == "__main__":
    unittest.main()


# ---------------------------------------------------------------------------
# 6. Stored XSS via rich-text descriptions (profile / hashtag / stream)
# ---------------------------------------------------------------------------


class TestDescriptionXSS(_SecurityContentBase):
    """Profile, hashtag and stream descriptions are Quill HTML that the SPA
    injects with ``innerHTML``, so they must be sanitized server-side."""

    XSS = (
        '<p>hello <img src="x" onerror="alert(1)">'
        "<script>alert(1)</script> world</p>"
    )

    QUILL_BULLETS = (
        "<ol>"
        '<li data-list="bullet"><span class="ql-ui" contenteditable="false"></span>one</li>'
        '<li data-list="bullet"><span class="ql-ui" contenteditable="false"></span>two</li>'
        "</ol>"
    )

    def _assert_payload_stripped(self, html):
        self.assertIsNotNone(html)
        self.assertNotIn("<script", html)
        self.assertNotIn("onerror", html)
        self.assertNotIn("alert(1)", html)
        # Legitimate content survives.
        self.assertIn("hello", html)
        self.assertIn("world", html)

    def _assert_bullets_normalized(self, html):
        self.assertIn("<ul>", html)
        self.assertNotIn("<ol>", html)
        self.assertNotIn("data-list", html)
        self.assertNotIn("ql-ui", html)
        self.assertIn("one", html)
        self.assertIn("two", html)

    async def _update_description(self, ac, user_id, description):
        resp = await ac.put(
            "/user/update",
            json={"user_id": user_id, "description": description},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def _get_profile(self, ac, user_id):
        resp = await ac.get(f"/user/profile/{user_id}")
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def test_profile_description_xss_stripped_on_update(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, token = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                updated = await self._update_description(ac, user["id"], self.XSS)
                # The PUT response is already clean...
                self._assert_payload_stripped(updated["description"])
                # ...and so is what every later reader gets.
                profile = await self._get_profile(ac, user["id"])
                self._assert_payload_stripped(profile["description"])

    async def test_profile_description_quill_bullets_become_ul(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, token = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                updated = await self._update_description(
                    ac, user["id"], self.QUILL_BULLETS
                )
                self._assert_bullets_normalized(updated["description"])
                profile = await self._get_profile(ac, user["id"])
                self._assert_bullets_normalized(profile["description"])

    async def test_profile_description_legacy_row_sanitized_on_read(self):
        """A description stored before the fix (raw HTML in the DB) must still
        come back sanitized: the response model cleans it on the way out."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, token = await self._register_and_login(manager)

            # Bypass the API and plant the payload directly in the row.
            async with get_session(self._app._engine) as session:
                result = await session.exec(select(User).where(User.id == user["id"]))
                db_user = result.one()
                db_user.description = self.XSS
                session.add(db_user)
                await session.commit()

            async with get_client(manager.app, self._auth(token)) as ac:
                profile = await self._get_profile(ac, user["id"])
                self._assert_payload_stripped(profile["description"])

    async def test_hashtag_description_xss_stripped(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, token = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                # Posting with a new hashtag makes the poster its owner.
                resp = await ac.post(
                    "/social/posts", json={"content": "First post with #xsstag"}
                )
                self.assertEqual(resp.status_code, 200, resp.text)

                resp = await ac.get("/social/timeline/tag/xsstag")
                self.assertEqual(resp.status_code, 200, resp.text)
                tag_id = resp.json()["tag"]["id"]

                resp = await ac.put(
                    f"/social/tags/{tag_id}", json={"description": self.XSS}
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self._assert_payload_stripped(resp.json()["description"])

                resp = await ac.get("/social/timeline/tag/xsstag")
                self.assertEqual(resp.status_code, 200, resp.text)
                self._assert_payload_stripped(resp.json()["tag"]["description"])


# ---------------------------------------------------------------------------
# 7. Reply / repost target visibility (core.social.create_post)
# ---------------------------------------------------------------------------


class TestPostTargetVisibility(_SecurityContentBase):
    """Finding 7: create_post must resolve its reply/repost target with the
    caller's visibility. A guessed private post id must not be probeable,
    counter-inflatable, or usable to push a notification to its author."""

    MISSING_POST_ID = 987654321

    async def _follow(self, manager, token, user_id):
        async with get_client(manager.app, self._auth(token)) as ac:
            resp = await ac.post("/social/follow", json={"user_id": user_id})
            self.assertEqual(resp.status_code, 200, resp.text)

    async def _create_post(self, manager, token, **body):
        async with get_client(manager.app, self._auth(token)) as ac:
            return await ac.post("/social/posts", json=body)

    async def _private_post(self, manager, token, content="secret"):
        resp = await self._create_post(
            manager, token, content=content, visibility="private"
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["id"]

    async def _get_post(self, manager, token, post_id):
        async with get_client(manager.app, self._auth(token)) as ac:
            resp = await ac.get(f"/social/posts/{post_id}")
            self.assertEqual(resp.status_code, 200, resp.text)
            return resp.json()

    async def _notification_types(self, manager, token):
        async with get_client(manager.app, self._auth(token)) as ac:
            resp = await ac.get("/notifications/")
            self.assertEqual(resp.status_code, 200, resp.text)
            return [
                n["notification_type"] for n in resp.json().get("notifications", [])
            ]

    def _assert_looks_missing(self, resp, missing_resp):
        """The denied response must be indistinguishable (status + error code)
        from targeting an id that does not exist at all."""
        self.assertEqual(missing_resp.status_code, 404, missing_resp.text)
        self.assertIn("PostNotFound", missing_resp.text)
        self.assertEqual(resp.status_code, 404, resp.text)
        self.assertIn("PostNotFound", resp.text)
        self.assertNotIn("secret", resp.text)

    async def _assert_target_untouched(self, manager, author_token, post_id):
        post = await self._get_post(manager, author_token, post_id)
        self.assertEqual(post["reply_count"], 0)
        self.assertEqual(post["repost_count"], 0)
        self.assertNotIn(
            "post_replied", await self._notification_types(manager, author_token)
        )

    async def test_non_friend_cannot_reply_to_private_post(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _author, author_token = await self._register_and_login(manager)
            _attacker, attacker_token = await self._register_and_login(manager)
            private_id = await self._private_post(manager, author_token)

            # ATTACKER PATH: a stranger replies to the private post by id.
            denied = await self._create_post(
                manager, attacker_token, content="reply", reply_to_id=private_id
            )
            missing = await self._create_post(
                manager,
                attacker_token,
                content="reply",
                reply_to_id=self.MISSING_POST_ID,
            )
            self._assert_looks_missing(denied, missing)
            await self._assert_target_untouched(manager, author_token, private_id)

    async def test_non_friend_cannot_repost_private_post(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _author, author_token = await self._register_and_login(manager)
            _attacker, attacker_token = await self._register_and_login(manager)
            private_id = await self._private_post(manager, author_token)

            # ATTACKER PATH: a stranger reposts the private post by id.
            denied = await self._create_post(
                manager, attacker_token, content="", repost_id=private_id
            )
            missing = await self._create_post(
                manager, attacker_token, content="", repost_id=self.MISSING_POST_ID
            )
            self._assert_looks_missing(denied, missing)
            await self._assert_target_untouched(manager, author_token, private_id)

    async def test_one_way_follower_cannot_reply_or_repost_private_post(self):
        """PRIVATE means mutual follow; following the author is not enough."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            author, author_token = await self._register_and_login(manager)
            _follower, follower_token = await self._register_and_login(manager)
            await self._follow(manager, follower_token, author["id"])
            private_id = await self._private_post(manager, author_token)

            reply = await self._create_post(
                manager, follower_token, content="reply", reply_to_id=private_id
            )
            self.assertEqual(reply.status_code, 404, reply.text)
            repost = await self._create_post(
                manager, follower_token, content="", repost_id=private_id
            )
            self.assertEqual(repost.status_code, 404, repost.text)
            await self._assert_target_untouched(manager, author_token, private_id)

    async def test_friend_can_reply_to_and_repost_private_post(self):
        """LEGITIMATE PATH: the fix must not block a mutual follower."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            author, author_token = await self._register_and_login(manager)
            friend, friend_token = await self._register_and_login(manager)
            await self._follow(manager, friend_token, author["id"])
            await self._follow(manager, author_token, friend["id"])
            private_id = await self._private_post(manager, author_token)

            reply = await self._create_post(
                manager, friend_token, content="reply", reply_to_id=private_id
            )
            self.assertEqual(reply.status_code, 200, reply.text)
            self.assertEqual(reply.json()["reply_to_id"], private_id)

            repost = await self._create_post(
                manager, friend_token, content="", repost_id=private_id
            )
            self.assertEqual(repost.status_code, 200, repost.text)
            self.assertEqual(repost.json()["repost_id"], private_id)

            post = await self._get_post(manager, author_token, private_id)
            self.assertEqual(post["reply_count"], 1)
            self.assertEqual(post["repost_count"], 1)
            self.assertIn(
                "post_replied", await self._notification_types(manager, author_token)
            )

    async def test_mention_event_only_reaches_users_who_can_see_the_post(self):
        """The USER_MENTIONED event carries the full post body, so it must only
        be published to mentioned users inside the post's audience."""
        from unittest.mock import AsyncMock, patch

        from txwtf.core.events import EventType

        async with LifespanManager(self._app, startup_timeout=30) as manager:
            author, author_token = await self._register_and_login(manager)
            stranger, _stranger_token = await self._register_and_login(manager)
            friend, friend_token = await self._register_and_login(manager)
            await self._follow(manager, friend_token, author["id"])
            await self._follow(manager, author_token, friend["id"])

            bus = AsyncMock()
            with patch("txwtf.core.social.get_event_bus", return_value=bus):
                resp = await self._create_post(
                    manager,
                    author_token,
                    content=(f"@{stranger['username']} @{friend['username']} secret"),
                    visibility="private",
                )
            self.assertEqual(resp.status_code, 200, resp.text)

            events = [call.args[0] for call in bus.publish.await_args_list]
            mention_events = [
                e for e in events if e.event_type == EventType.USER_MENTIONED
            ]
            mention_targets = {
                uid for e in mention_events for uid in (e.target_user_ids or [])
            }
            self.assertEqual(mention_targets, {friend["id"]})

            # The POST_CREATED fan-out must not target the stranger either.
            for event in events:
                self.assertNotIn(stranger["id"], event.target_user_ids or [])
