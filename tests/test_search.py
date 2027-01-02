"""Tests for the unified user-facing search endpoint (``GET /search``).

Covers the four design constraints from ``docs/roadmap/GLOBAL_SEARCH.md``:

  * **Access control** — anonymous callers only ever see public content;
    private posts / DMs are query-level filtered to the authorized caller;
    ``scope``/``owner_*`` narrow and never broaden access.
  * **Composition** — the federated fan-out is surfaced in its own
    ``federated`` envelope, never merged into a local access-controlled
    category, and only when explicitly requested.
  * **Portability** — the whole suite runs on the file-backed SQLite CI path.
  * **Encrypted content** — encrypted DM conversations are excluded.

Run CI-style with file-backed SQLite:

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/search.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/search.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_search.py
"""

import os
import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal

from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from txwtf.core import federation as fed
from txwtf.core import fed_search
from txwtf.core import gen_user
from txwtf.core import propagation as prop
from txwtf.core.db import get_engine, get_session
from txwtf.core.model import (
    Conversation,
    ConversationParticipant,
    Currency,
    DirectMessage,
    DMUnlock,
    Emoji,
    Follow,
    Group,
    GroupAssociation,
    Post,
    PostLink,
    PostUnlock,
    PostVisibility,
    ShortenedUrl,
    Tag,
    User,
    UserFile,
)
from tests.utils import reset_test_database


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers=headers,
    ) as ac:
        yield ac


class _SearchDBTest(unittest.IsolatedAsyncioTestCase):
    LOCAL_DOMAIN = "test.example"

    def _engine(self):
        db_url = (
            os.environ.get("TXWTF_API_DB_URL")
            or os.environ.get("TXWTF_API_DATABASE_URL")
            or "sqlite+aiosqlite://"
        )
        use_null_pool = os.environ.get("TXWTF_TEST_MODE", "0") == "1"
        return get_engine(db_url, use_null_pool=use_null_pool)

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app_under_lifespan()
        self._db_engine = self._engine()

    async def asyncTearDown(self):
        if getattr(self, "_db_engine", None) is not None:
            await self._db_engine.dispose()

    async def _register(self):
        """Register + log in a fresh user. Returns (user_id, token)."""
        u = gen_user()
        async with get_client(self._app) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": u.username,
                    "password": u.password,
                    "verify_password": u.password,
                    "name": u.name,
                    "email": u.email,
                    "add_user_to_default_group": True,
                },
            )
            assert reg.status_code == 200, reg.text
            user_id = reg.json()["id"]
            login = await ac.post(
                "/user/login",
                json={"username": u.username, "password": u.password},
            )
            assert login.status_code == 200, login.text
            return user_id, login.json()["token"]

    async def _search(self, token=None, **params):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        async with get_client(self._app, headers=headers) as ac:
            resp = await ac.get("/search/search", params=params)
            assert resp.status_code == 200, resp.text
            return resp.json()


# create_app is imported lazily so a failing import surfaces as a test error
# rather than a collection error.
def create_app_under_lifespan():
    from txwtf.api import create_app

    return create_app()


class _SeededSearchTest(_SearchDBTest):
    """Shared seed + helpers. Holds no test methods so subclasses don't
    re-run each other's (expensive, full-app-per-test) cases."""

    async def _seed(self):
        """Create users A, B, C and a spread of public/private content."""
        self.a_id, self.a_token = await self._register()
        self.b_id, self.b_token = await self._register()
        self.c_id, self.c_token = await self._register()

        async with get_session(self._db_engine) as session:
            # Public post by A
            session.add(
                Post(
                    user_id=self.a_id,
                    content="just bought some bitcoin today",
                    visibility=PostVisibility.PUBLIC,
                )
            )
            # Private post by A (author-only)
            session.add(
                Post(
                    user_id=self.a_id,
                    content="my secret bitcoin stash location",
                    visibility=PostVisibility.PRIVATE,
                )
            )
            # A hashtag + a currency (public categories)
            session.add(
                Tag(
                    name="bitcoin",
                    slug="bitcoin",
                    description="all about bitcoin",
                    created_by_user_id=self.a_id,
                    owner_user_id=self.a_id,
                )
            )
            session.add(Currency(symbol="BTC", description="Bitcoin", user_id=0))

            # A group A+B belong to, with a group-only post
            group = Group(
                name="bitcoin-builders", desc="bitcoin devs", creator_user_id=self.a_id
            )
            session.add(group)
            await session.commit()
            await session.refresh(group)
            self.group_id = group.id
            session.add(GroupAssociation(group_id=group.id, user_id=self.a_id))
            session.add(GroupAssociation(group_id=group.id, user_id=self.b_id))
            session.add(
                Post(
                    user_id=self.a_id,
                    content="group only bitcoin plans",
                    visibility=PostVisibility.GROUP,
                    visible_to_group_id=group.id,
                )
            )

            # A 1:1 conversation A<->B with a plaintext DM
            convo = Conversation(
                participant_1_id=self.a_id,
                participant_2_id=self.b_id,
                creator_id=self.a_id,
                is_group=False,
                is_encrypted=False,
            )
            session.add(convo)
            await session.commit()
            await session.refresh(convo)
            self.convo_id = convo.id
            session.add(
                ConversationParticipant(conversation_id=convo.id, user_id=self.a_id)
            )
            session.add(
                ConversationParticipant(conversation_id=convo.id, user_id=self.b_id)
            )
            session.add(
                DirectMessage(
                    conversation_id=convo.id,
                    sender_id=self.a_id,
                    content="did you send the bitcoin yet",
                )
            )

            # An encrypted conversation A<->C — its DM must NOT be searchable
            enc = Conversation(
                participant_1_id=self.a_id,
                participant_2_id=self.c_id,
                creator_id=self.a_id,
                is_group=False,
                is_encrypted=True,
            )
            session.add(enc)
            await session.commit()
            await session.refresh(enc)
            self.enc_convo_id = enc.id
            session.add(
                ConversationParticipant(conversation_id=enc.id, user_id=self.a_id)
            )
            session.add(
                ConversationParticipant(conversation_id=enc.id, user_id=self.c_id)
            )
            session.add(
                DirectMessage(
                    conversation_id=enc.id,
                    sender_id=self.a_id,
                    content="encrypted bitcoin secret",
                )
            )

            # ---- Follower-only post: C follows A, B does not ----
            session.add(Follow(follower_id=self.c_id, following_id=self.a_id))
            session.add(
                Post(
                    user_id=self.a_id,
                    content="followers only bitcoin alpha",
                    visibility=PostVisibility.FOLLOWERS,
                )
            )

            # ---- Files: exercise every branch of _file_access ----
            def _file(name, **kw):
                return UserFile(
                    user_id=self.a_id,
                    original_name=name,
                    mime_type="application/pdf",
                    storage_key=f"k/{name}",
                    checksum_sha256="0" * 64,
                    **kw,
                )

            # owner-only private file
            session.add(_file("alice private bitcoin taxes.pdf", is_private=True))
            # global, non-private -> every authenticated user
            session.add(
                _file("public bitcoin logo.png", is_global=True, is_private=False)
            )
            # group-shared -> A (owner) + B (member), not C
            session.add(_file("group bitcoin deck.pdf", shared_with_group_id=group.id))
            # plain personal file -> owner only
            session.add(_file("alice bitcoin notes.txt"))

            # ---- Public categories: user bio, emoji, link ----
            user_a = await session.get(User, self.a_id)
            assert user_a is not None
            user_a.description = "bitcoin enthusiast and long-term hodler"
            session.add(user_a)
            session.add(
                Emoji(
                    name="bitcoin",
                    shortcode="bitcoin",
                    description="the bitcoin emoji",
                    custom=True,
                    added_by_user_id=self.a_id,
                )
            )
            session.add(
                ShortenedUrl(
                    short_code="btc1",
                    original_url="https://bitcoin.org/en/",
                    domain="bitcoin.org",
                    og_title="Bitcoin - Open source P2P money",
                    og_description="Bitcoin is an innovative payment network.",
                    user_id=self.a_id,
                    enabled=True,
                )
            )
            await session.commit()

    @staticmethod
    def _unmark(snippet):
        return (snippet or "").replace("<mark>", "").replace("</mark>", "")

    def _post_contents(self, resp):
        return {
            self._unmark(item["snippet"])
            for item in resp["results"].get("posts", {}).get("items", [])
        }

    def _post_ids(self, resp):
        return {i["id"] for i in resp["results"].get("posts", {}).get("items", [])}

    @staticmethod
    def _titles(resp, category):
        return {
            i.get("title") for i in resp["results"].get(category, {}).get("items", [])
        }


class TestSearchAccessControl(_SeededSearchTest):
    async def test_anonymous_sees_public_only(self):
        await self._seed()
        resp = await self._search(q="bitcoin")
        # Public categories present
        self.assertIn("posts", resp["results"])
        self.assertIn("hashtags", resp["results"])
        self.assertIn("currencies", resp["results"])
        # Protected categories omitted entirely for anonymous callers
        self.assertNotIn("dms", resp["results"])
        self.assertNotIn("files", resp["results"])
        # Only the public post — never the private or group-only post
        snippets = " ".join(self._post_contents(resp)).lower()
        self.assertIn("just bought some", snippets)
        self.assertNotIn("secret bitcoin stash", snippets)
        self.assertNotIn("group only bitcoin", snippets)

    async def test_private_post_visible_only_to_author(self):
        await self._seed()
        # Author A sees their private post
        resp_a = await self._search(token=self.a_token, q="bitcoin", categories="posts")
        self.assertTrue(
            any(
                "secret bitcoin stash" in (s or "") for s in self._post_contents(resp_a)
            )
        )
        # User B does not
        resp_b = await self._search(token=self.b_token, q="bitcoin", categories="posts")
        self.assertFalse(
            any(
                "secret bitcoin stash" in (s or "") for s in self._post_contents(resp_b)
            )
        )

    async def test_group_post_requires_membership(self):
        await self._seed()
        # B is a member -> sees the group post
        resp_b = await self._search(token=self.b_token, q="bitcoin", categories="posts")
        self.assertTrue(
            any("group only bitcoin" in (s or "") for s in self._post_contents(resp_b))
        )
        # C is not a member -> does not
        resp_c = await self._search(token=self.c_token, q="bitcoin", categories="posts")
        self.assertFalse(
            any("group only bitcoin" in (s or "") for s in self._post_contents(resp_c))
        )

    async def test_dm_visible_only_to_participants(self):
        await self._seed()
        # A (participant) sees the DM
        resp_a = await self._search(token=self.a_token, q="bitcoin", categories="dms")
        dm_snips_a = [
            self._unmark(i["snippet"]) for i in resp_a["results"]["dms"]["items"]
        ]
        self.assertTrue(any("send the bitcoin" in s for s in dm_snips_a))
        # C is not a participant of the plaintext convo -> no DM hit
        resp_c = await self._search(token=self.c_token, q="bitcoin", categories="dms")
        dm_snips_c = [
            self._unmark(i["snippet"])
            for i in resp_c["results"].get("dms", {}).get("items", [])
        ]
        self.assertFalse(any("send the bitcoin" in s for s in dm_snips_c))

    async def test_encrypted_conversation_excluded(self):
        await self._seed()
        # A participates in the encrypted convo but its plaintext must never surface
        resp_a = await self._search(token=self.a_token, q="bitcoin", categories="dms")
        dm_snips = [
            self._unmark(i["snippet"]) for i in resp_a["results"]["dms"]["items"]
        ]
        self.assertFalse(any("encrypted bitcoin secret" in s for s in dm_snips))

    async def test_scope_mine_returns_only_own(self):
        await self._seed()
        resp = await self._search(
            token=self.a_token, q="bitcoin", categories="posts", scope="mine"
        )
        for item in resp["results"]["posts"]["items"]:
            self.assertEqual(item["author"]["id"], self.a_id)

    async def test_owner_user_id_does_not_broaden(self):
        await self._seed()
        # B restricts to A's records: only A's PUBLIC/GROUP(shared) posts, never A's private
        resp = await self._search(
            token=self.b_token,
            q="bitcoin",
            categories="posts",
            owner_user_id=self.a_id,
        )
        snippets = self._post_contents(resp)
        self.assertFalse(any("secret bitcoin stash" in (s or "") for s in snippets))

    async def test_min_query_length(self):
        await self._seed()
        resp = await self._search(q="b")
        self.assertEqual(resp["results"], {})

    async def test_snippet_is_html_escaped(self):
        # A post containing HTML should be escaped in the snippet
        self.a_id, self.a_token = await self._register()
        async with get_session(self._db_engine) as session:
            session.add(
                Post(
                    user_id=self.a_id,
                    content="<script>alert('bitcoin')</script> hodl",
                    visibility=PostVisibility.PUBLIC,
                )
            )
            await session.commit()
        resp = await self._search(q="bitcoin", categories="posts")
        snips = " ".join(i["snippet"] or "" for i in resp["results"]["posts"]["items"])
        self.assertIn("&lt;script&gt;", snips)
        self.assertNotIn("<script>", snips)
        # The matched term is still wrapped for the UI
        self.assertIn("<mark>", snips)


class TestSearchCategories(_SeededSearchTest):
    """Positive-match coverage for the public category search functions."""

    async def test_public_categories_return_matches(self):
        await self._seed()
        # Anonymous caller: every PUBLIC category resolves and returns the
        # seeded "bitcoin" record — exercises users/groups/emoji, which the
        # access-control suite never matched positively. ``links`` is now a
        # PROTECTED (auth-required) category and must be dropped for an
        # anonymous caller even though it is requested.
        resp = await self._search(
            q="bitcoin",
            categories="users,groups,emoji,links,hashtags,currencies",
        )
        self.assertIn(self.a_id, {i["id"] for i in resp["results"]["users"]["items"]})
        self.assertIn("bitcoin-builders", self._titles(resp, "groups"))
        self.assertIn("bitcoin", self._titles(resp, "emoji"))
        self.assertIn("#bitcoin", self._titles(resp, "hashtags"))
        self.assertIn("BTC", self._titles(resp, "currencies"))
        # ``links`` exposes a shortened URL's (possibly private) destination, so
        # it is never surfaced to an anonymous caller: the category is dropped.
        self.assertNotIn("links", resp["results"])

    async def test_links_require_auth_and_are_owner_scoped(self):
        await self._seed()
        # The seeded link (btc1) is a standalone ShortenedUrl owned by A that is
        # NOT attached to any post.
        #
        # Anonymous: ``links`` is protected -> the category never runs.
        resp_anon = await self._search(q="bitcoin", categories="links")
        self.assertNotIn("links", resp_anon["results"])
        # The creator (A) sees their own link.
        resp_a = await self._search(token=self.a_token, q="bitcoin", categories="links")
        self.assertIn("Bitcoin - Open source P2P money", self._titles(resp_a, "links"))
        # A non-owner (B) does NOT see A's standalone link: it is not attached
        # to any post B can view, so its destination stays hidden. The category
        # runs (B is authenticated) but returns no items.
        resp_b = await self._search(token=self.b_token, q="bitcoin", categories="links")
        self.assertIn("links", resp_b["results"])
        self.assertEqual(resp_b["results"]["links"]["items"], [])

    async def test_link_attached_to_visible_post_is_shared(self):
        await self._seed()
        # A link attached (via PostLink) to a post the caller may view is
        # visible to that caller even though they did not create it — this is
        # the viewer-scoped (not owner-only) half of the new contract.
        async with get_session(self._db_engine) as session:
            post = Post(
                user_id=self.a_id,
                content="check this bitcoin link",
                visibility=PostVisibility.PUBLIC,
            )
            session.add(post)
            await session.commit()
            await session.refresh(post)

            link = ShortenedUrl(
                short_code="btc2",
                original_url="https://bitcoin.org/en/faq",
                domain="bitcoin.org",
                og_title="Bitcoin FAQ",
                og_description="Frequently asked bitcoin questions.",
                user_id=self.a_id,
                enabled=True,
            )
            session.add(link)
            await session.commit()
            await session.refresh(link)

            session.add(PostLink(post_id=post.id, shortened_url_id=link.id))
            await session.commit()

        # B did not create the link, but can see A's public post it is attached
        # to, so the link surfaces for B.
        resp_b = await self._search(token=self.b_token, q="bitcoin", categories="links")
        self.assertIn("Bitcoin FAQ", self._titles(resp_b, "links"))

    async def test_link_attached_only_to_private_post_hidden_from_others(self):
        await self._seed()
        # A link attached ONLY to a PRIVATE post must NOT leak to another
        # authenticated caller who cannot view that post and did not create the
        # link — the viewer-scoping must not be bypassable via a private
        # attachment. The owner still sees their own link.
        async with get_session(self._db_engine) as session:
            post = Post(
                user_id=self.a_id,
                content="private bitcoin link",
                visibility=PostVisibility.PRIVATE,
            )
            session.add(post)
            await session.commit()
            await session.refresh(post)

            link = ShortenedUrl(
                short_code="btc3",
                original_url="https://bitcoin.org/en/private",
                domain="bitcoin.org",
                og_title="Bitcoin Private Notes",
                og_description="Private bitcoin notes.",
                user_id=self.a_id,
                enabled=True,
            )
            session.add(link)
            await session.commit()
            await session.refresh(link)

            session.add(PostLink(post_id=post.id, shortened_url_id=link.id))
            await session.commit()

        # B cannot view A's private post, so the link attached only to it stays hidden.
        resp_b = await self._search(token=self.b_token, q="bitcoin", categories="links")
        self.assertNotIn("Bitcoin Private Notes", self._titles(resp_b, "links"))
        # The owner (A) still sees their own link regardless of attachment.
        resp_a = await self._search(token=self.a_token, q="bitcoin", categories="links")
        self.assertIn("Bitcoin Private Notes", self._titles(resp_a, "links"))

    async def test_unknown_category_is_dropped(self):
        await self._seed()
        resp = await self._search(
            token=self.a_token, q="bitcoin", categories="posts,bogus,nope"
        )
        self.assertIn("posts", resp["results"])
        self.assertNotIn("bogus", resp["results"])
        self.assertNotIn("nope", resp["results"])


class TestSearchFileAccess(_SeededSearchTest):
    """`files` is a protected category — verify the full access matrix."""

    async def test_owner_sees_all_own_files(self):
        await self._seed()
        resp = await self._search(token=self.a_token, q="bitcoin", categories="files")
        titles = self._titles(resp, "files")
        self.assertIn("alice private bitcoin taxes.pdf", titles)
        self.assertIn("public bitcoin logo.png", titles)
        self.assertIn("group bitcoin deck.pdf", titles)
        self.assertIn("alice bitcoin notes.txt", titles)

    async def test_group_member_sees_global_and_group_only(self):
        await self._seed()
        resp = await self._search(token=self.b_token, q="bitcoin", categories="files")
        titles = self._titles(resp, "files")
        self.assertIn("public bitcoin logo.png", titles)  # global
        self.assertIn("group bitcoin deck.pdf", titles)  # shared with B's group
        self.assertNotIn("alice private bitcoin taxes.pdf", titles)
        self.assertNotIn("alice bitcoin notes.txt", titles)

    async def test_non_member_sees_global_only(self):
        await self._seed()
        resp = await self._search(token=self.c_token, q="bitcoin", categories="files")
        titles = self._titles(resp, "files")
        self.assertIn("public bitcoin logo.png", titles)
        self.assertNotIn("group bitcoin deck.pdf", titles)
        self.assertNotIn("alice private bitcoin taxes.pdf", titles)
        self.assertNotIn("alice bitcoin notes.txt", titles)


class TestSearchFollowersAndScope(_SeededSearchTest):
    async def test_followers_only_post_visible_to_follower(self):
        await self._seed()
        # C follows A -> sees A's followers-only post
        resp_c = await self._search(token=self.c_token, q="bitcoin", categories="posts")
        self.assertTrue(
            any("followers only bitcoin" in s for s in self._post_contents(resp_c))
        )
        # B does not follow A -> does not
        resp_b = await self._search(token=self.b_token, q="bitcoin", categories="posts")
        self.assertFalse(
            any("followers only bitcoin" in s for s in self._post_contents(resp_b))
        )
        # Author always sees their own post
        resp_a = await self._search(token=self.a_token, q="bitcoin", categories="posts")
        self.assertTrue(
            any("followers only bitcoin" in s for s in self._post_contents(resp_a))
        )

    async def test_owner_group_id_narrows_to_group_content(self):
        await self._seed()
        resp = await self._search(
            token=self.a_token,
            q="bitcoin",
            categories="posts",
            owner_group_id=self.group_id,
        )
        contents = self._post_contents(resp)
        self.assertTrue(any("group only bitcoin" in s for s in contents))
        # The public post has no group -> excluded by the narrowing filter
        self.assertFalse(any("just bought some" in s for s in contents))

    async def test_federated_envelope_empty_when_disabled(self):
        # federated=True while federation is disabled -> the envelope is present
        # (so clients get a stable shape) but degrades to empty, never erroring.
        _, token = await self._register()
        resp = await self._search(token=token, q="bitcoin", federated=True)
        self.assertIn("federated", resp)
        self.assertEqual(resp["federated"]["items"], [])
        self.assertEqual(resp["federated"]["total"], 0)


class TestSearchPagination(_SearchDBTest):
    async def test_limit_and_total(self):
        a_id, a_token = await self._register()
        async with get_session(self._db_engine) as session:
            for i in range(3):
                session.add(
                    Post(
                        user_id=a_id,
                        content=f"bitcoin note number {i}",
                        visibility=PostVisibility.PUBLIC,
                    )
                )
            await session.commit()
        resp = await self._search(
            token=a_token, q="bitcoin", categories="posts", limit=2
        )
        self.assertEqual(len(resp["results"]["posts"]["items"]), 2)
        self.assertEqual(resp["results"]["posts"]["total"], 3)

    async def test_limit_above_cap_is_rejected(self):
        _, a_token = await self._register()
        headers = {"Authorization": f"Bearer {a_token}"}
        async with get_client(self._app, headers=headers) as ac:
            resp = await ac.get("/search/search", params={"q": "bitcoin", "limit": 999})
            self.assertEqual(resp.status_code, 422)


class TestSearchDateFilters(_SearchDBTest):
    """`date_from` / `date_to` narrow post results by creation time."""

    async def _seed_dated(self):
        a_id, a_token = await self._register()
        async with get_session(self._db_engine) as session:
            for year, marker in ((2020, "old"), (2023, "mid"), (2026, "new")):
                session.add(
                    Post(
                        user_id=a_id,
                        content=f"bitcoin {marker} note",
                        visibility=PostVisibility.PUBLIC,
                        created_at=datetime(year, 6, 1, tzinfo=timezone.utc),
                    )
                )
            await session.commit()
        return a_token

    def _markers(self, resp):
        out = set()
        for item in resp["results"].get("posts", {}).get("items", []):
            snip = (item["snippet"] or "").replace("<mark>", "").replace("</mark>", "")
            for m in ("old", "mid", "new"):
                if f"bitcoin {m}" in snip:
                    out.add(m)
        return out

    async def test_date_from_excludes_older(self):
        token = await self._seed_dated()
        resp = await self._search(
            token=token,
            q="bitcoin",
            categories="posts",
            date_from="2022-01-01T00:00:00+00:00",
        )
        self.assertEqual(self._markers(resp), {"mid", "new"})

    async def test_date_to_excludes_newer(self):
        token = await self._seed_dated()
        resp = await self._search(
            token=token,
            q="bitcoin",
            categories="posts",
            date_to="2024-01-01T00:00:00+00:00",
        )
        self.assertEqual(self._markers(resp), {"old", "mid"})

    async def test_date_window_intersects(self):
        token = await self._seed_dated()
        resp = await self._search(
            token=token,
            q="bitcoin",
            categories="posts",
            date_from="2022-01-01T00:00:00+00:00",
            date_to="2024-01-01T00:00:00+00:00",
        )
        self.assertEqual(self._markers(resp), {"mid"})


class TestSearchDmDateFilter(_SearchDBTest):
    """`date_from` / `date_to` also narrow the DM index."""

    async def test_dm_date_filter(self):
        a_id, a_token = await self._register()
        b_id, _ = await self._register()
        async with get_session(self._db_engine) as session:
            convo = Conversation(
                participant_1_id=a_id,
                participant_2_id=b_id,
                creator_id=a_id,
                is_group=False,
                is_encrypted=False,
            )
            session.add(convo)
            await session.commit()
            await session.refresh(convo)
            session.add(ConversationParticipant(conversation_id=convo.id, user_id=a_id))
            session.add(ConversationParticipant(conversation_id=convo.id, user_id=b_id))
            session.add(
                DirectMessage(
                    conversation_id=convo.id,
                    sender_id=a_id,
                    content="old bitcoin message",
                    created_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
                )
            )
            session.add(
                DirectMessage(
                    conversation_id=convo.id,
                    sender_id=a_id,
                    content="new bitcoin message",
                    created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                )
            )
            await session.commit()
        resp = await self._search(
            token=a_token,
            q="bitcoin",
            categories="dms",
            date_from="2023-01-01T00:00:00+00:00",
        )
        snips = " ".join(
            (i["snippet"] or "").replace("<mark>", "").replace("</mark>", "")
            for i in resp["results"]["dms"]["items"]
        )
        self.assertIn("new bitcoin message", snips)
        self.assertNotIn("old bitcoin message", snips)


class TestSearchSort(_SearchDBTest):
    """`sort=popular` orders posts by like_count; the default by recency."""

    async def _seed_sortable(self):
        a_id, a_token = await self._register()
        async with get_session(self._db_engine) as session:
            # 'hot' is old but heavily liked; 'fresh' is new with no likes.
            session.add(
                Post(
                    user_id=a_id,
                    content="bitcoin hot post",
                    visibility=PostVisibility.PUBLIC,
                    like_count=100,
                    created_at=datetime(2020, 1, 1, tzinfo=timezone.utc),
                )
            )
            session.add(
                Post(
                    user_id=a_id,
                    content="bitcoin fresh post",
                    visibility=PostVisibility.PUBLIC,
                    like_count=0,
                    created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                )
            )
            await session.commit()
        return a_token

    def _first_marker(self, resp):
        item = resp["results"]["posts"]["items"][0]
        snip = (item["snippet"] or "").replace("<mark>", "").replace("</mark>", "")
        return "hot" if "hot" in snip else "fresh"

    async def test_sort_popular_orders_by_likes(self):
        token = await self._seed_sortable()
        resp = await self._search(
            token=token, q="bitcoin", categories="posts", sort="popular"
        )
        self.assertEqual(self._first_marker(resp), "hot")

    async def test_sort_default_orders_by_recency(self):
        token = await self._seed_sortable()
        resp = await self._search(
            token=token, q="bitcoin", categories="posts", sort="recent"
        )
        self.assertEqual(self._first_marker(resp), "fresh")


class TestSearchAutocomplete(_SearchDBTest):
    """`autocomplete=true` caps per-category results at the typeahead limit."""

    async def _seed_many(self, n=12):
        a_id, a_token = await self._register()
        async with get_session(self._db_engine) as session:
            for i in range(n):
                session.add(
                    Post(
                        user_id=a_id,
                        content=f"bitcoin item {i:02d}",
                        visibility=PostVisibility.PUBLIC,
                    )
                )
            await session.commit()
        return a_token

    async def test_autocomplete_caps_at_ten(self):
        token = await self._seed_many(12)
        resp = await self._search(
            token=token,
            q="bitcoin",
            categories="posts",
            limit=20,
            autocomplete="true",
        )
        # Capped to 10 even though limit=20 and 12 rows match.
        self.assertEqual(len(resp["results"]["posts"]["items"]), 10)
        self.assertEqual(resp["results"]["posts"]["total"], 12)

    async def test_without_autocomplete_uses_limit(self):
        token = await self._seed_many(12)
        resp = await self._search(
            token=token, q="bitcoin", categories="posts", limit=20
        )
        self.assertEqual(len(resp["results"]["posts"]["items"]), 12)


class TestSearchVisibilityParam(_SeededSearchTest):
    """`visibility` restricts posts to a single visibility level."""

    async def test_visibility_public_only(self):
        await self._seed()
        resp = await self._search(
            token=self.a_token,
            q="bitcoin",
            categories="posts",
            visibility="PUBLIC",
        )
        contents = self._post_contents(resp)
        self.assertTrue(any("just bought some" in s for s in contents))
        self.assertFalse(any("secret bitcoin stash" in s for s in contents))
        self.assertFalse(any("group only bitcoin" in s for s in contents))

    async def test_visibility_private_as_author(self):
        await self._seed()
        resp = await self._search(
            token=self.a_token,
            q="bitcoin",
            categories="posts",
            visibility="PRIVATE",
        )
        contents = self._post_contents(resp)
        self.assertTrue(any("secret bitcoin stash" in s for s in contents))
        self.assertFalse(any("just bought some" in s for s in contents))

    async def test_visibility_group_level(self):
        await self._seed()
        resp = await self._search(
            token=self.a_token,
            q="bitcoin",
            categories="posts",
            visibility="GROUP",
        )
        contents = self._post_contents(resp)
        self.assertTrue(any("group only bitcoin" in s for s in contents))
        self.assertFalse(any("just bought some" in s for s in contents))

    async def test_invalid_visibility_is_ignored(self):
        await self._seed()
        # A bogus visibility must not error and must not filter anything out.
        resp = await self._search(
            token=self.a_token,
            q="bitcoin",
            categories="posts",
            visibility="NONSENSE",
        )
        contents = self._post_contents(resp)
        self.assertTrue(any("just bought some" in s for s in contents))
        self.assertTrue(any("secret bitcoin stash" in s for s in contents))


class TestSearchScopeParsing(_SeededSearchTest):
    """`scope=user:<id>` / `group:<id>` map to owner filters; explicit
    ``owner_*`` params win; malformed scope degrades to ``all``."""

    async def test_scope_user_matches_owner_user_id(self):
        await self._seed()
        # B narrows to A via scope string -> only A's public content, no private.
        resp = await self._search(
            token=self.b_token,
            q="bitcoin",
            categories="posts",
            scope=f"user:{self.a_id}",
        )
        contents = self._post_contents(resp)
        self.assertTrue(any("just bought some" in s for s in contents))
        self.assertFalse(any("secret bitcoin stash" in s for s in contents))

    async def test_scope_group_matches_owner_group_id(self):
        await self._seed()
        resp = await self._search(
            token=self.a_token,
            q="bitcoin",
            categories="posts",
            scope=f"group:{self.group_id}",
        )
        contents = self._post_contents(resp)
        self.assertTrue(any("group only bitcoin" in s for s in contents))
        self.assertFalse(any("just bought some" in s for s in contents))

    async def test_explicit_owner_user_id_beats_scope(self):
        await self._seed()
        # scope points at B, but the explicit owner_user_id=A must take
        # precedence -> A (the requester) still sees their own private post.
        resp = await self._search(
            token=self.a_token,
            q="bitcoin",
            categories="posts",
            scope=f"user:{self.b_id}",
            owner_user_id=self.a_id,
        )
        contents = self._post_contents(resp)
        self.assertTrue(any("secret bitcoin stash" in s for s in contents))

    async def test_malformed_scope_degrades_to_all(self):
        await self._seed()
        resp = await self._search(
            token=self.a_token,
            q="bitcoin",
            categories="posts",
            scope="user:notanint",
        )
        # No crash; behaves like scope=all for the author.
        contents = self._post_contents(resp)
        self.assertTrue(any("just bought some" in s for s in contents))
        self.assertTrue(any("secret bitcoin stash" in s for s in contents))


class TestSearchPaidContentLock(_SeededSearchTest):
    """Search follows the paid-content lock: a paid post's text, the links
    attached to it and a paid DM's text match only for the author or sender
    and for viewers who have unlocked them."""

    async def _seed_paid(self):
        await self._seed()
        async with get_session(self._db_engine) as session:
            free = Post(
                user_id=self.a_id,
                content="free satoshi notes",
                visibility=PostVisibility.PUBLIC,
            )
            paid = Post(
                user_id=self.a_id,
                content="paid satoshi recipe",
                visibility=PostVisibility.PUBLIC,
                is_paid_content=True,
                price_scrip=Decimal("100"),
            )
            link = ShortenedUrl(
                short_code="sat1",
                original_url="https://example.com/satoshi",
                domain="example.com",
                og_title="Satoshi whitepaper",
                og_description="The satoshi paper.",
                user_id=self.a_id,
                enabled=True,
            )
            dm = DirectMessage(
                conversation_id=self.convo_id,
                sender_id=self.a_id,
                content="paid satoshi dm",
                is_paid_content=True,
                price_scrip=Decimal("5"),
            )
            for row in (free, paid, link, dm):
                session.add(row)
            await session.commit()
            for row in (free, paid, link, dm):
                await session.refresh(row)
            session.add(PostLink(post_id=paid.id, shortened_url_id=link.id))
            await session.commit()
            self.free_id, self.paid_id, self.dm_id = free.id, paid.id, dm.id

    async def _unlock(self, user_id):
        """Record that ``user_id`` paid for the post and the DM."""
        async with get_session(self._db_engine) as session:
            session.add(PostUnlock(user_id=user_id, post_id=self.paid_id))
            session.add(DMUnlock(user_id=user_id, direct_message_id=self.dm_id))
            await session.commit()

    def _assert_posts(self, resp, paid_visible):
        posts = resp["results"]["posts"]
        ids = {i["id"] for i in posts["items"]}
        self.assertIn(self.free_id, ids)
        self.assertEqual(self.paid_id in ids, paid_visible)
        self.assertEqual(posts["total"], 2 if paid_visible else 1)
        if not paid_visible:
            self.assertNotIn("paid satoshi recipe", self._post_contents(resp))

    async def test_paid_post_matches_only_for_author_and_buyers(self):
        await self._seed_paid()
        # c_id (C) follows A but has not paid; b_id (B) pays below.
        self._assert_posts(
            await self._search(q="satoshi", categories="posts"), paid_visible=False
        )
        for token in (self.b_token, self.c_token):
            self._assert_posts(
                await self._search(token=token, q="satoshi", categories="posts"),
                paid_visible=False,
            )
        self._assert_posts(
            await self._search(token=self.a_token, q="satoshi", categories="posts"),
            paid_visible=True,
        )

        await self._unlock(self.b_id)
        self._assert_posts(
            await self._search(token=self.b_token, q="satoshi", categories="posts"),
            paid_visible=True,
        )
        self._assert_posts(
            await self._search(token=self.c_token, q="satoshi", categories="posts"),
            paid_visible=False,
        )

    async def test_links_on_a_paid_post_follow_the_lock(self):
        await self._seed_paid()
        q = {"q": "satoshi", "categories": "links"}
        for token in (self.b_token, self.c_token):
            resp = await self._search(token=token, **q)
            self.assertNotIn("Satoshi whitepaper", self._titles(resp, "links"))
        # The author created the link and sees it either way.
        resp = await self._search(token=self.a_token, **q)
        self.assertIn("Satoshi whitepaper", self._titles(resp, "links"))

        await self._unlock(self.b_id)
        resp = await self._search(token=self.b_token, **q)
        self.assertIn("Satoshi whitepaper", self._titles(resp, "links"))
        resp = await self._search(token=self.c_token, **q)
        self.assertNotIn("Satoshi whitepaper", self._titles(resp, "links"))

    async def test_paid_dm_matches_only_for_sender_and_buyers(self):
        await self._seed_paid()

        def dm_ids(resp):
            return {i["id"] for i in resp["results"]["dms"]["items"]}

        q = {"q": "satoshi", "categories": "dms"}
        self.assertNotIn(
            self.dm_id, dm_ids(await self._search(token=self.b_token, **q))
        )
        self.assertIn(self.dm_id, dm_ids(await self._search(token=self.a_token, **q)))

        await self._unlock(self.b_id)
        self.assertIn(self.dm_id, dm_ids(await self._search(token=self.b_token, **q)))


class TestSearchFederation(_SearchDBTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        async with get_session(self._db_engine) as session:
            await fed.set_local_domain(session, self.LOCAL_DOMAIN)
            await fed.set_federation_enabled(session, True)

    async def _store_cached(self, *, object_id, audience=None, content="hello bitcoin"):
        async with get_session(self._db_engine) as session:
            env = fed.build_envelope(
                object_id=object_id,
                origin="peer.example",
                activity="Create",
                obj_type="post",
                actor="@bob@peer.example",
                audience=audience,
                payload={"content": content},
            )
            await prop.store_object(session, env, is_local=False, do_commit=True)

    async def test_federated_absent_when_flag_off(self):
        await self._store_cached(object_id="https://peer.example/o/1")
        resp = await self._search(q="bitcoin")
        self.assertNotIn("federated", resp)

    async def test_federated_composition_includes_public_cached(self):
        await self._store_cached(object_id="https://peer.example/o/1")
        resp = await self._search(q="bitcoin", federated=True)
        self.assertIn("federated", resp)
        ids = {i.get("object_id") for i in resp["federated"]["items"]}
        self.assertIn("https://peer.example/o/1", ids)
        # Federated hits are kept in their own envelope, never merged into a
        # local access-controlled category.
        self.assertNotIn("dms", resp["results"])

    async def test_federated_excludes_private_cached(self):
        # A targeted (DM-style) audience is private and must not be returned
        await self._store_cached(
            object_id="https://peer.example/o/private",
            audience=["@alice@test.example"],
            content="private bitcoin dm",
        )
        resp = await self._search(q="bitcoin", federated=True)
        ids = {i.get("object_id") for i in resp["federated"]["items"]}
        self.assertNotIn("https://peer.example/o/private", ids)


if __name__ == "__main__":
    unittest.main()
