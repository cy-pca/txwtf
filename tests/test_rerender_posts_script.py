"""
Tests for ``scripts/rerender_posts.py``.

``content_html`` is rendered once, at create/update time, so a renderer fix
(such as the emoji shortcode boundary rule that keeps ``14:50:47`` intact)
leaves already-stored rows broken until they are re-rendered. The script is
the repair tool for that. These tests drive its ``run_rerender`` entry point
against the test database after writing the OLD renderer's output into rows
that the fixed renderer produced correctly.

Covers:
- The ``--only-broken-emoji`` heuristic (pure unit).
- Dry-run reports but writes nothing; a real run repairs exactly the broken
  rows, leaves correct rows and deleted rows alone, never touches ``content``,
  and is idempotent.
- ``--post-ids`` / ``--username`` selection, and the ``--post-ids`` /
  ``--include-dms`` argument guard.
- ``--include-dms`` repairs plaintext DMs and skips E2EE conversations.
- Existing short links survive a re-render.
- A row that fails rolls back its batch, is counted, and is repaired by the
  next run.
"""

from contextlib import asynccontextmanager
import importlib.util
import os
import unittest
from unittest.mock import patch
from uuid import uuid4

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.core.db import get_session
from txwtf.core.model import Conversation, DirectMessage, Post
from tests.utils import reset_test_database

_SCRIPT_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "scripts",
    "rerender_posts.py",
)


def _load_script():
    spec = importlib.util.spec_from_file_location(
        "txwtf_scripts_rerender_posts", _SCRIPT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


rerender_posts = _load_script()

TIMESTAMP = "Fri Sep  4 14:50:47 2026"


def broken_html(emoji_id: int, content: str = TIMESTAMP) -> str:
    """What the pre-fix renderer stored for ``content`` (cf. tx.wtf post 2015)."""
    return content.replace(
        ":50:",
        f'<img class="custom-emoji" src="/social/emojis/{emoji_id}/image" '
        'alt=":50:" title=":50:" draggable="false">',
    )


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestBrokenEmojiHeuristic(unittest.TestCase):
    """The ``--only-broken-emoji`` filter targets the digit/shortcode bug."""

    def test_has_digit_adjacent_shortcode(self):
        has = rerender_posts.has_digit_adjacent_shortcode
        self.assertTrue(has(TIMESTAMP))
        self.assertTrue(has("16:9:"))
        self.assertTrue(has(":50:1"))
        self.assertTrue(has(f"<p>{TIMESTAMP}</p>"))
        # Standalone shortcodes are what the renderer is supposed to render.
        self.assertFalse(has("score :50: !"))
        self.assertFalse(has(":a::b:"))
        # Letter-glued runs were also mis-rendered, but the flag is scoped to
        # digits (timestamps/ratios); a run without the flag covers the rest.
        self.assertFalse(has("x:50:"))
        self.assertFalse(has(""))
        self.assertFalse(has(None))

    def test_looks_emoji_broken(self):
        broken = rerender_posts.looks_emoji_broken
        self.assertTrue(broken(TIMESTAMP, broken_html(1)))
        self.assertTrue(broken(f"<p>{TIMESTAMP}</p>", f"<p>{broken_html(1)}</p>"))
        # A standard glyph counts as a rendered emoji too.
        self.assertTrue(
            broken("3:100:", '3<span class="emoji" title=":100:">\U0001f4af</span>')
        )
        # Already-correct HTML, or a legitimately rendered emoji, is not broken.
        self.assertFalse(broken(TIMESTAMP, TIMESTAMP))
        self.assertFalse(broken("score :50: !", broken_html(1, "score :50: !")))
        self.assertFalse(broken(TIMESTAMP, None))
        self.assertFalse(broken(TIMESTAMP, ""))


class TestParseArgs(unittest.TestCase):
    """Argument validation."""

    def test_post_ids_cannot_be_combined_with_include_dms(self):
        # --post-ids only filters posts; with --include-dms every plaintext
        # DM in the database would be re-rendered, so the pair is rejected.
        with self.assertRaises(SystemExit):
            rerender_posts.parse_args(["--post-ids", "1", "--include-dms"])
        args = rerender_posts.parse_args(["--post-ids", "1,2"])
        self.assertEqual(args.post_id_list, [1, 2])
        self.assertFalse(args.include_dms)

    def test_since_is_timezone_aware(self):
        args = rerender_posts.parse_args(["--since", "2026-08-01"])
        self.assertIsNotNone(args.since_dt.tzinfo)
        with self.assertRaises(SystemExit):
            rerender_posts.parse_args(["--since", "yesterday"])


class TestRerenderPostsScript(unittest.IsolatedAsyncioTestCase):
    """Drive ``run_rerender`` against the test database."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager):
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
        async with get_client(manager.app, headers) as ac:
            response = await ac.post(
                "/social/emojis",
                json={
                    "name": "50",
                    "image_url": "https://emoji.slack-edge.com/T0/50/abc.png",
                },
            )
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()["id"]

    async def _create_post(self, manager, headers, content: str) -> dict:
        async with get_client(manager.app, headers) as ac:
            response = await ac.post("/social/posts", json={"content": content})
            self.assertEqual(response.status_code, 200, response.text)
            return response.json()

    async def _set_post_html(self, post_id: int, content_html: str, deleted=False):
        async with get_session(self._app._engine) as session:
            post = (await session.exec(select(Post).where(Post.id == post_id))).one()
            post.content_html = content_html
            if deleted:
                post.deleted = True
            session.add(post)
            await session.commit()

    async def _get_post(self, post_id: int) -> Post:
        async with get_session(self._app._engine) as session:
            return (await session.exec(select(Post).where(Post.id == post_id))).one()

    async def test_repairs_rows_rendered_by_the_old_pattern(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, headers = await self._register_and_login(manager)
            emoji_id = await self._create_emoji_50(manager, headers)

            ts_post = await self._create_post(manager, headers, TIMESTAMP)
            ok_post = await self._create_post(manager, headers, "score :50: !")
            plain_post = await self._create_post(manager, headers, "plain text")
            rich_post = await self._create_post(manager, headers, f"<p>{TIMESTAMP}</p>")
            gone_post = await self._create_post(manager, headers, "at 14:50:47")

            # The fixed renderer already got these right; keep its output.
            self.assertIn("14:50:47", ts_post["content_html"])
            self.assertNotIn("custom-emoji", ts_post["content_html"])
            self.assertIn("custom-emoji", ok_post["content_html"])

            # Now write what the OLD renderer had stored.
            await self._set_post_html(ts_post["id"], broken_html(emoji_id))
            await self._set_post_html(
                rich_post["id"], f"<p>{broken_html(emoji_id)}</p>"
            )
            gone_broken = broken_html(emoji_id, "at 14:50:47")
            await self._set_post_html(gone_post["id"], gone_broken, deleted=True)

            engine = self._app._engine

            # Dry run: the SQL prefilter selects every live post with a
            # rendered emoji (the two broken ones plus the legit "score :50: !"),
            # the digit-adjacency check then skips the legit one, and the two
            # broken posts are reported. Nothing is written.
            stats = await rerender_posts.run_rerender(
                engine, dry_run=True, only_broken_emoji=True
            )
            self.assertEqual(stats["errors"], 0)
            self.assertEqual(stats["posts_selected"], 3)
            self.assertEqual(stats["posts_skipped"], 1)
            self.assertEqual(stats["posts_updated"], 2)
            row = await self._get_post(ts_post["id"])
            self.assertEqual(row.content_html, broken_html(emoji_id))

            # Real run: repaired, and only those two.
            stats = await rerender_posts.run_rerender(engine, only_broken_emoji=True)
            self.assertEqual(stats["errors"], 0)
            self.assertEqual(stats["posts_skipped"], 1)
            self.assertEqual(stats["posts_updated"], 2)

            row = await self._get_post(ts_post["id"])
            self.assertEqual(row.content, TIMESTAMP)
            self.assertEqual(row.content_html, ts_post["content_html"])
            self.assertEqual(row.content_html, TIMESTAMP)

            row = await self._get_post(rich_post["id"])
            self.assertEqual(row.content, f"<p>{TIMESTAMP}</p>")
            self.assertEqual(row.content_html, rich_post["content_html"])
            self.assertNotIn("custom-emoji", row.content_html)

            row = await self._get_post(ok_post["id"])
            self.assertEqual(row.content_html, ok_post["content_html"])
            self.assertIn("custom-emoji", row.content_html)

            row = await self._get_post(plain_post["id"])
            self.assertEqual(row.content_html, plain_post["content_html"])

            # Deleted rows are never touched.
            row = await self._get_post(gone_post["id"])
            self.assertTrue(row.deleted)
            self.assertEqual(row.content_html, gone_broken)

            # Idempotent: a second pass (filtered or full) changes nothing.
            stats = await rerender_posts.run_rerender(engine, only_broken_emoji=True)
            self.assertEqual(stats["posts_updated"], 0)
            stats = await rerender_posts.run_rerender(engine)
            self.assertEqual(stats["posts_updated"], 0)
            self.assertEqual(stats["posts_unchanged"], 4)
            self.assertEqual(stats["posts_selected"], 4)

    async def test_full_run_rerenders_rows_the_filter_leaves_alone(self):
        """Without --only-broken-emoji every differing row is re-rendered."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, headers = await self._register_and_login(manager)
            await self._create_emoji_50(manager, headers)
            # Rendered "before the emoji existed": a literal shortcode.
            post = await self._create_post(manager, headers, "score :50: !")
            await self._set_post_html(post["id"], "score :50: !")

            engine = self._app._engine
            stats = await rerender_posts.run_rerender(engine, only_broken_emoji=True)
            self.assertEqual(stats["posts_updated"], 0)
            row = await self._get_post(post["id"])
            self.assertEqual(row.content_html, "score :50: !")

            stats = await rerender_posts.run_rerender(engine)
            self.assertEqual(stats["posts_updated"], 1)
            row = await self._get_post(post["id"])
            self.assertEqual(row.content_html, post["content_html"])
            self.assertIn("custom-emoji", row.content_html)

    async def test_post_ids_and_username_selection(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user_a, headers_a = await self._register_and_login(manager)
            user_b, headers_b = await self._register_and_login(manager)
            post_a1 = await self._create_post(manager, headers_a, "one")
            await self._create_post(manager, headers_a, "two")
            await self._create_post(manager, headers_b, "three")

            engine = self._app._engine
            stats = await rerender_posts.run_rerender(
                engine, dry_run=True, post_ids=[post_a1["id"]]
            )
            self.assertEqual(stats["posts_selected"], 1)

            stats = await rerender_posts.run_rerender(
                engine, dry_run=True, username=user_a["username"]
            )
            self.assertEqual(stats["posts_selected"], 2)

            stats = await rerender_posts.run_rerender(
                engine, dry_run=True, username=user_b["username"]
            )
            self.assertEqual(stats["posts_selected"], 1)

            with self.assertRaises(RuntimeError):
                await rerender_posts.run_rerender(
                    engine, dry_run=True, username="no-such-user"
                )

    async def test_include_dms_repairs_plaintext_and_skips_encrypted(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, sender_headers = await self._register_and_login(manager)
            recipient_1, _ = await self._register_and_login(manager)
            recipient_2, _ = await self._register_and_login(manager)
            emoji_id = await self._create_emoji_50(manager, sender_headers)

            message_ids = []
            conversation_ids = []
            async with get_client(manager.app, sender_headers) as ac:
                for recipient in (recipient_1, recipient_2):
                    response = await ac.post(
                        "/social/dm/conversations",
                        params={"other_user_id": recipient["id"]},
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    conversation_ids.append(response.json()["id"])
                    response = await ac.post(
                        f"/social/dm/conversations/{conversation_ids[-1]}/messages",
                        json={"content": TIMESTAMP},
                    )
                    self.assertEqual(response.status_code, 200, response.text)
                    good_html = response.json()["content_html"]
                    self.assertNotIn("custom-emoji", good_html)
                    message_ids.append(response.json()["id"])

            engine = self._app._engine
            # Corrupt both messages; flip the second conversation to E2EE
            # without soft-deleting its history, to exercise the script's own
            # is_encrypted guard rather than the deleted filter.
            async with get_session(engine) as session:
                for message_id in message_ids:
                    message = (
                        await session.exec(
                            select(DirectMessage).where(DirectMessage.id == message_id)
                        )
                    ).one()
                    message.content_html = broken_html(emoji_id)
                    session.add(message)
                conversation = (
                    await session.exec(
                        select(Conversation).where(
                            Conversation.id == conversation_ids[1]
                        )
                    )
                ).one()
                conversation.is_encrypted = True
                session.add(conversation)
                await session.commit()

            # Posts only: DMs are not even selected.
            stats = await rerender_posts.run_rerender(engine, only_broken_emoji=True)
            self.assertEqual(stats["dms_selected"], 0)
            self.assertEqual(stats["dms_updated"], 0)

            stats = await rerender_posts.run_rerender(
                engine, only_broken_emoji=True, include_dms=True
            )
            self.assertEqual(stats["errors"], 0)
            self.assertEqual(stats["dms_selected"], 1)
            self.assertEqual(stats["dms_updated"], 1)
            self.assertEqual(stats["dms_skipped_encrypted"], 1)

            async with get_session(engine) as session:
                plain = (
                    await session.exec(
                        select(DirectMessage).where(DirectMessage.id == message_ids[0])
                    )
                ).one()
                self.assertEqual(plain.content, TIMESTAMP)
                self.assertEqual(plain.content_html, good_html)
                self.assertEqual(plain.content_html, TIMESTAMP)

                encrypted = (
                    await session.exec(
                        select(DirectMessage).where(DirectMessage.id == message_ids[1])
                    )
                ).one()
                self.assertEqual(encrypted.content_html, broken_html(emoji_id))

    async def test_rerender_preserves_existing_shortlinks(self):
        """A post with a URL is re-rendered with its existing /l/<code> link."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, headers = await self._register_and_login(manager)
            emoji_id = await self._create_emoji_50(manager, headers)
            content = "see https://example.com/page :50: at 14:50:47"
            post = await self._create_post(manager, headers, content)
            original_html = post["content_html"]

            # The create path already produced the short link, the emoji and
            # an intact timestamp; that is what the script must reproduce.
            self.assertIn('href="/l/', original_html)
            self.assertIn(f"/social/emojis/{emoji_id}/image", original_html)
            self.assertEqual(original_html.count("custom-emoji"), 1)
            self.assertIn("14:50:47", original_html)

            # Stale rendering: raw URL text, every :50: rendered.
            await self._set_post_html(post["id"], broken_html(emoji_id, content))

            engine = self._app._engine
            stats = await rerender_posts.run_rerender(engine, post_ids=[post["id"]])
            self.assertEqual(stats["errors"], 0)
            self.assertEqual(stats["posts_updated"], 1)

            row = await self._get_post(post["id"])
            self.assertEqual(row.content, content)
            self.assertEqual(row.content_html, original_html)
            self.assertIn('href="/l/', row.content_html)

    async def test_failed_row_rolls_back_its_batch_and_is_counted(self):
        """One failing row aborts and rolls back its batch; a re-run repairs it."""
        from txwtf.core import social as social_module

        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, headers = await self._register_and_login(manager)
            emoji_id = await self._create_emoji_50(manager, headers)
            first = await self._create_post(manager, headers, TIMESTAMP)
            second = await self._create_post(manager, headers, f"<p>{TIMESTAMP}</p>")
            await self._set_post_html(first["id"], broken_html(emoji_id))
            await self._set_post_html(second["id"], f"<p>{broken_html(emoji_id)}</p>")

            real_render = social_module.render_content_html

            def flaky_render(content, *args, **kwargs):
                if content.startswith("<p>"):
                    raise RuntimeError("simulated renderer failure")
                return real_render(content, *args, **kwargs)

            engine = self._app._engine
            with patch.object(
                social_module, "render_content_html", side_effect=flaky_render
            ):
                stats = await rerender_posts.run_rerender(
                    engine, only_broken_emoji=True
                )

            # The second row failed, so the batch (both rows) was rolled back:
            # the first row is still broken and nothing was counted as updated.
            self.assertEqual(stats["errors"], 1)
            self.assertEqual(stats["posts_updated"], 0)
            row = await self._get_post(first["id"])
            self.assertEqual(row.content_html, broken_html(emoji_id))
            row = await self._get_post(second["id"])
            self.assertEqual(row.content_html, f"<p>{broken_html(emoji_id)}</p>")

            # Without the fault the same run repairs both rows.
            stats = await rerender_posts.run_rerender(engine, only_broken_emoji=True)
            self.assertEqual(stats["errors"], 0)
            self.assertEqual(stats["posts_updated"], 2)
            self.assertEqual(
                (await self._get_post(first["id"])).content_html, TIMESTAMP
            )
            self.assertEqual(
                (await self._get_post(second["id"])).content_html,
                f"<p>{TIMESTAMP}</p>",
            )

    async def test_empty_content_rows_are_skipped(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, headers = await self._register_and_login(manager)
            post = await self._create_post(manager, headers, "will be emptied")
            async with get_session(self._app._engine) as session:
                row = (
                    await session.exec(select(Post).where(Post.id == post["id"]))
                ).one()
                row.content = ""
                session.add(row)
                await session.commit()

            stats = await rerender_posts.run_rerender(self._app._engine)
            self.assertEqual(stats["posts_selected"], 1)
            self.assertEqual(stats["posts_skipped"], 1)
            self.assertEqual(stats["posts_updated"], 0)
            self.assertEqual(stats["posts_unchanged"], 0)
