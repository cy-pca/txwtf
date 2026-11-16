"""
Tests for emoji shortcode boundaries (support thread post 2010, item 3).

A ``:name:`` shortcode must only be recognised when it stands on its own: the
opening colon may not be preceded by a word character and the closing colon
may not be followed by one. Before that rule existed the ``:50:`` inside a
timestamp such as ``Fri Sep  4 14:50:47 2026`` was rendered as the custom
emoji named ``50`` (a Slack import creates digit-only names), mangling the
time into ``14<img class="custom-emoji" ...>47`` -- see https://tx.wtf/app/post/2015.

Covers:
- ``EMOJI_PATTERN`` and ``parse_emoji_names`` on every boundary case (pure
  unit, no DB).
- ``render_content_html`` with an explicit emoji mapping, for both the plain
  text path and the rich-HTML (Quill) path (pure unit, no DB).
- The API/DB path: with an emoji named ``50`` in the database, a post and a
  direct message containing a timestamp keep it intact, while a standalone
  ``:50:`` still renders the emoji, including when the post also contains a
  URL (the short-link re-render in the create endpoint used to drop emojis).
"""

from contextlib import asynccontextmanager
import html
import unittest
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI

from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.core.social import (
    EMOJI_PATTERN,
    parse_emoji_names,
    render_content_html,
    render_emoji_html,
)
from tests.utils import reset_test_database

# Pre-rendered snippets, exactly what build_emoji_mapping() hands to the
# renderer. "50" mirrors the Slack-imported prod emoji behind post 2015; "9"
# and "def" exist so the "16:9:" / "abc:def:ghi" render cases would visibly
# break under a boundary-less pattern instead of silently passing because the
# name is unknown.
EMOJI_50_HTML = render_emoji_html(
    "50", "https://emoji.slack-edge.com/T0/50/abc.png", None, emoji_id=2288
)
EMOJI_MAPPING = {
    "50": EMOJI_50_HTML,
    "9": render_emoji_html("9", "https://cdn.example.com/9.png", None, emoji_id=9),
    "def": render_emoji_html(
        "def", "https://cdn.example.com/def.png", None, emoji_id=10
    ),
    "smile": render_emoji_html(
        "smile", "https://cdn.example.com/smile.png", None, emoji_id=7
    ),
    "a": render_emoji_html("a", "https://cdn.example.com/a.png", None, emoji_id=11),
    "b": render_emoji_html("b", "https://cdn.example.com/b.png", None, emoji_id=12),
    # A standard (unicode) emoji renders as a <span class="emoji"> glyph.
    "100": render_emoji_html("100", None, "\U0001f4af"),
}

# (text, names that must be extracted, in order)
MATCHES = [
    (":smile:", ["smile"]),
    ("hi :smile:", ["smile"]),
    (":smile: hi", ["smile"]),
    ("(:smile:)", ["smile"]),
    ('":smile:"', ["smile"]),
    # After an HTML-escaped quote the preceding character is ";" and the
    # following one is "&" -- neither is a word character.
    ("&quot;:smile:&quot;", ["smile"]),
    ("line\n:smile:", ["smile"]),
    # Adjacent shortcodes: the shared colon neighbourhood is ":" not "\\w".
    (":a::b:", ["a", "b"]),
    ("I give it :100:", ["100"]),
    (":50:", ["50"]),
    ("score :50: !", ["50"]),
]

# Text in which nothing may be treated as a shortcode.
NO_MATCHES = [
    "14:50:47",
    "Fri Sep  4 14:50:47 2026",
    "16:9:",
    "abc:def:ghi",
    "x:50:",
    ":50:x",
]

TIMESTAMP = "Fri Sep  4 14:50:47 2026"


def _emoji_count(rendered: str) -> int:
    """Number of rendered emoji (image or glyph) in an HTML fragment."""
    return rendered.count('class="custom-emoji"') + rendered.count('class="emoji"')


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


# =============================================================================
# Pure unit tests (no DB)
# =============================================================================


class TestEmojiPattern(unittest.TestCase):
    """EMOJI_PATTERN only matches standalone ``:name:`` shortcodes."""

    def test_standalone_shortcodes_match(self):
        for text, expected in MATCHES:
            with self.subTest(text=text):
                self.assertEqual(EMOJI_PATTERN.findall(text), expected)

    def test_shortcodes_glued_to_word_characters_do_not_match(self):
        for text in NO_MATCHES:
            with self.subTest(text=text):
                self.assertEqual(EMOJI_PATTERN.findall(text), [])

    def test_single_capture_group_and_full_match(self):
        # parse_emoji_names relies on findall() yielding the bare name and
        # _apply_emojis on group(1)/group(0); keep that contract.
        self.assertEqual(EMOJI_PATTERN.groups, 1)
        match = EMOJI_PATTERN.search("say :smile: now")
        self.assertIsNotNone(match)
        self.assertEqual(match.group(0), ":smile:")
        self.assertEqual(match.group(1), "smile")

    def test_character_class_and_length_unchanged(self):
        self.assertEqual(EMOJI_PATTERN.findall(":" + "a" * 64 + ":"), ["a" * 64])
        self.assertEqual(EMOJI_PATTERN.findall(":" + "a" * 65 + ":"), [])
        self.assertEqual(EMOJI_PATTERN.findall(":+1:"), ["+1"])
        self.assertEqual(EMOJI_PATTERN.findall(":party-parrot_2:"), ["party-parrot_2"])
        self.assertEqual(EMOJI_PATTERN.findall(":bad name:"), [])
        self.assertEqual(EMOJI_PATTERN.findall("::"), [])

    def test_unicode_word_characters_are_boundaries_too(self):
        # ``\\w`` in a str pattern is Unicode-aware, so non-ASCII letters and
        # digits glue to the colon exactly like ASCII ones.
        self.assertEqual(EMOJI_PATTERN.findall("é:smile:"), [])
        self.assertEqual(EMOJI_PATTERN.findall(":smile:ß"), [])
        self.assertEqual(EMOJI_PATTERN.findall("٣:50:"), [])  # Arabic-Indic 3
        self.assertEqual(EMOJI_PATTERN.findall("_:50:"), [])
        # Punctuation and whitespace are not word characters.
        self.assertEqual(EMOJI_PATTERN.findall("-:50:-"), ["50"])
        self.assertEqual(EMOJI_PATTERN.findall("\t:50:\n"), ["50"])


class TestParseEmojiNames(unittest.TestCase):
    """parse_emoji_names applies the boundary rule to plain and rich text."""

    def test_plain_text_matches(self):
        for text, expected in MATCHES:
            with self.subTest(text=text):
                self.assertEqual(parse_emoji_names(text), expected)

    def test_plain_text_no_matches(self):
        for text in NO_MATCHES:
            with self.subTest(text=text):
                self.assertEqual(parse_emoji_names(text), [])

    def test_rich_html(self):
        self.assertEqual(parse_emoji_names(f"<p>{TIMESTAMP}</p>"), [])
        self.assertEqual(parse_emoji_names("<p>:50:</p>"), ["50"])
        self.assertEqual(
            parse_emoji_names("<p>score <strong>:50:</strong> !</p>"), ["50"]
        )
        self.assertEqual(parse_emoji_names("<p>:a::b:</p><p>14:50:47</p>"), ["a", "b"])
        for text in NO_MATCHES:
            with self.subTest(text=text):
                self.assertEqual(parse_emoji_names(f"<p>{text}</p>"), [])

    def test_deduplicates_preserving_order(self):
        self.assertEqual(parse_emoji_names(":smile: :50: :smile:"), ["smile", "50"])

    def test_shortcode_glued_to_mention_hashtag_or_url_is_not_standalone(self):
        # The boundary rule is evaluated on the raw text, before mentions,
        # hashtags and URLs are turned into links, so a shortcode glued to
        # one of them is not extracted (and therefore not rendered) unless it
        # also appears standalone somewhere in the same text. This pins the
        # documented "standalone in the raw text" rule.
        self.assertEqual(parse_emoji_names("@bob:smile:"), [])
        self.assertEqual(parse_emoji_names("#tag:smile:"), [])
        self.assertEqual(parse_emoji_names(":smile:https://x.test/a"), [])
        self.assertEqual(parse_emoji_names("@bob :smile:"), ["smile"])
        self.assertEqual(parse_emoji_names("#tag :smile:"), ["smile"])


class TestRenderContentHtmlEmojiBoundaries(unittest.TestCase):
    """render_content_html honours the boundary rule on both render paths."""

    # --- plain text path -------------------------------------------------

    def test_plain_timestamp_is_left_intact(self):
        rendered = render_content_html(TIMESTAMP, emoji_mapping=EMOJI_MAPPING)
        self.assertEqual(rendered, TIMESTAMP)

    def test_plain_no_match_cases_are_untouched(self):
        for text in NO_MATCHES:
            with self.subTest(text=text):
                rendered = render_content_html(text, emoji_mapping=EMOJI_MAPPING)
                self.assertEqual(rendered, html.escape(text))
                self.assertEqual(_emoji_count(rendered), 0)

    def test_plain_standalone_shortcode_renders(self):
        self.assertEqual(
            render_content_html(":50:", emoji_mapping=EMOJI_MAPPING), EMOJI_50_HTML
        )
        rendered = render_content_html("score :50: !", emoji_mapping=EMOJI_MAPPING)
        self.assertEqual(rendered, f"score {EMOJI_50_HTML} !")
        self.assertIn("/social/emojis/2288/image", rendered)

    def test_plain_match_cases_render_every_shortcode(self):
        for text, names in MATCHES:
            with self.subTest(text=text):
                rendered = render_content_html(text, emoji_mapping=EMOJI_MAPPING)
                # The plain path escapes, turns newlines into <br>, then
                # substitutes shortcodes.
                expected = html.escape(text).replace("\n", "<br>")
                for name in names:
                    expected = expected.replace(f":{name}:", EMOJI_MAPPING[name])
                self.assertEqual(rendered, expected)
                self.assertEqual(_emoji_count(rendered), len(names))

    def test_plain_without_mapping_leaves_shortcodes_alone(self):
        self.assertEqual(render_content_html(":50:", emoji_mapping={}), ":50:")
        self.assertEqual(render_content_html(":50:", emoji_mapping=None), ":50:")
        self.assertEqual(render_content_html(TIMESTAMP), TIMESTAMP)

    # --- rich HTML (Quill) path ------------------------------------------

    def test_rich_timestamp_is_left_intact(self):
        rendered = render_content_html(
            f"<p>{TIMESTAMP}</p>", emoji_mapping=EMOJI_MAPPING
        )
        self.assertEqual(rendered, f"<p>{TIMESTAMP}</p>")
        self.assertIn("14:50:47", rendered)
        self.assertNotIn("custom-emoji", rendered)

    def test_rich_no_match_cases_are_untouched(self):
        for text in NO_MATCHES:
            with self.subTest(text=text):
                rendered = render_content_html(
                    f"<p>{text}</p>", emoji_mapping=EMOJI_MAPPING
                )
                self.assertEqual(rendered, f"<p>{text}</p>")
                self.assertEqual(_emoji_count(rendered), 0)

    def test_rich_standalone_shortcode_renders(self):
        # The rich path round-trips through BeautifulSoup, which re-serialises
        # the <img> (sorted attributes, self-closing), so match structurally.
        rendered = render_content_html("<p>:50:</p>", emoji_mapping=EMOJI_MAPPING)
        self.assertRegex(rendered, r'^<p><img [^>]*class="custom-emoji"[^>]*/?></p>$')
        self.assertIn('src="/social/emojis/2288/image"', rendered)
        self.assertIn('alt=":50:"', rendered)

        rendered = render_content_html(
            "<p>score <strong>:50:</strong> !</p>", emoji_mapping=EMOJI_MAPPING
        )
        self.assertRegex(
            rendered,
            r'^<p>score <strong><img [^>]*class="custom-emoji"[^>]*/?></strong> !</p>$',
        )
        self.assertIn('src="/social/emojis/2288/image"', rendered)

    def test_rich_match_cases_render_every_shortcode(self):
        for text, names in MATCHES:
            with self.subTest(text=text):
                rendered = render_content_html(
                    f"<p>{text}</p>", emoji_mapping=EMOJI_MAPPING
                )
                self.assertEqual(_emoji_count(rendered), len(names))
                for name in names:
                    self.assertIn(f'title=":{name}:"', rendered)

    def test_rich_mixed_paragraphs(self):
        # One paragraph with a timestamp, one with a real shortcode: only the
        # latter is rendered, the former is byte-for-byte preserved.
        rendered = render_content_html(
            f"<p>{TIMESTAMP}</p><p>:50:</p>", emoji_mapping=EMOJI_MAPPING
        )
        self.assertRegex(
            rendered,
            rf'^<p>{TIMESTAMP}</p><p><img [^>]*class="custom-emoji"[^>]*/?></p>$',
        )
        self.assertEqual(_emoji_count(rendered), 1)
        self.assertIn('src="/social/emojis/2288/image"', rendered)


# =============================================================================
# API / DB tests
# =============================================================================


class TestEmojiShortcodeBoundariesAPI(unittest.IsolatedAsyncioTestCase):
    """End-to-end: an emoji named ``50`` must not eat timestamps."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager):
        """Register a user and log in. Returns (user, auth headers)."""
        fakeuser = gen_user()
        username = f"{fakeuser.username[:20]}_{uuid4().hex[:8]}"
        email = f"{uuid4().hex[:8]}_{fakeuser.email}"
        async with get_client(manager.app) as ac:
            response = await ac.post(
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
            self.assertEqual(response.status_code, 200, response.text)
            user = response.json()

            response = await ac.post(
                "/user/login",
                json={"username": username, "password": fakeuser.password},
            )
            self.assertEqual(response.status_code, 200, response.text)
            token = response.json()["token"]
        return user, {"Authorization": f"Bearer {token}"}

    async def _create_emoji_50(self, manager, headers) -> int:
        """Create the digit-only emoji through the public API.

        ``create_custom_emoji`` validates names against ``[a-zA-Z0-9_+-]{1,64}``,
        which is exactly what the Slack import accepts, so a bare ``50`` is a
        legitimate name and no direct row insertion is needed.
        """
        async with get_client(manager.app, headers) as ac:
            response = await ac.post(
                "/social/emojis",
                json={
                    "name": "50",
                    "image_url": "https://emoji.slack-edge.com/T0/50/abc.png",
                    "description": "Imported from Slack",
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            emoji = response.json()
            self.assertEqual(emoji["name"], "50")
            return emoji["id"]

    async def _create_post(self, manager, headers, content: str) -> dict:
        async with get_client(manager.app, headers) as ac:
            response = await ac.post("/social/posts", json={"content": content})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

    async def test_timestamp_post_is_not_mangled_by_digit_named_emoji(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, headers = await self._register_and_login(manager)
            emoji_id = await self._create_emoji_50(manager, headers)

            # Timestamp: the ":50:" run must survive untouched.
            post = await self._create_post(manager, headers, TIMESTAMP)
            self.assertEqual(post["content"], TIMESTAMP)
            self.assertIn("14:50:47", post["content_html"])
            self.assertNotIn("custom-emoji", post["content_html"])
            self.assertNotIn("/social/emojis/", post["content_html"])

            # The stored row (what the feed serves) agrees with the response.
            async with get_client(manager.app, headers) as ac:
                response = await ac.get(f"/social/posts/{post['id']}")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertIn("14:50:47", response.json()["content_html"])
                self.assertNotIn("custom-emoji", response.json()["content_html"])

            # A standalone :50: still renders the emoji.
            post = await self._create_post(manager, headers, "score :50: !")
            content_html = post["content_html"]
            self.assertIn("custom-emoji", content_html)
            self.assertIn(f"/social/emojis/{emoji_id}/image", content_html)
            self.assertIn('alt=":50:"', content_html)
            self.assertTrue(content_html.startswith("score "), content_html)
            self.assertTrue(content_html.endswith(" !"), content_html)

    async def test_post_with_url_keeps_custom_emoji_and_timestamp(self):
        """POST /social/posts renders a second time to inject short links.

        That second render used to drop the emoji mapping, so a post that
        contained a URL stored literal ``:shortcodes:``. It must keep the
        emoji, the short link and the intact timestamp.
        """
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, headers = await self._register_and_login(manager)
            emoji_id = await self._create_emoji_50(manager, headers)

            post = await self._create_post(
                manager, headers, "see https://example.com/page :50: at 14:50:47"
            )
            content_html = post["content_html"]
            self.assertIn('href="/l/', content_html)
            self.assertIn(f"/social/emojis/{emoji_id}/image", content_html)
            self.assertEqual(content_html.count("custom-emoji"), 1)
            self.assertIn("14:50:47", content_html)

            async with get_client(manager.app, headers) as ac:
                response = await ac.get(f"/social/posts/{post['id']}")
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["content_html"], content_html)

    async def test_rich_html_timestamp_post_is_not_mangled(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, headers = await self._register_and_login(manager)
            emoji_id = await self._create_emoji_50(manager, headers)

            post = await self._create_post(manager, headers, f"<p>{TIMESTAMP}</p>")
            self.assertIn("14:50:47", post["content_html"])
            self.assertNotIn("custom-emoji", post["content_html"])

            post = await self._create_post(manager, headers, "<p>:50:</p>")
            self.assertIn("custom-emoji", post["content_html"])
            self.assertIn(f"/social/emojis/{emoji_id}/image", post["content_html"])

    async def test_timestamp_direct_message_is_not_mangled(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, sender_headers = await self._register_and_login(manager)
            recipient, _ = await self._register_and_login(manager)
            emoji_id = await self._create_emoji_50(manager, sender_headers)

            async with get_client(manager.app, sender_headers) as ac:
                response = await ac.post(
                    "/social/dm/conversations",
                    params={"other_user_id": recipient["id"]},
                )
                self.assertEqual(response.status_code, 200, response.text)
                conversation_id = response.json()["id"]

                response = await ac.post(
                    f"/social/dm/conversations/{conversation_id}/messages",
                    json={"content": TIMESTAMP},
                )
                self.assertEqual(response.status_code, 200, response.text)
                content_html = response.json()["content_html"]
                self.assertIn("14:50:47", content_html)
                self.assertNotIn("custom-emoji", content_html)

                response = await ac.post(
                    f"/social/dm/conversations/{conversation_id}/messages",
                    json={"content": "score :50: !"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                content_html = response.json()["content_html"]
                self.assertIn("custom-emoji", content_html)
                self.assertIn(f"/social/emojis/{emoji_id}/image", content_html)
