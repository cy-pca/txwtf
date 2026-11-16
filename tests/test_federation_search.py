"""
Tests for the federated search hook — Federation Phase 11.

Covers:
  * public/privacy classification of stored audiences,
  * instant search over locally-cached remote content (trust-ranked),
  * the peer-facing local-public search (only public, local, non-deleted),
  * per-peer inbound search rate limiting,
  * the trust-gated, timeout-bounded live peer fan-out (merge + dedup + rank),
  * the S2S ``GET /federation/search`` endpoint (signed + rate-limited),
  * the ``/admin/federation/search/settings`` administration API.

Run CI-style with file-backed SQLite (the harness disposes engines, which
breaks bare in-memory SQLite):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/fedsearch.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/fedsearch.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_federation_search.py
"""

import asyncio
import unittest
from decimal import Decimal

from asgi_lifespan import LifespanManager
from sqlmodel import select

from txwtf.core import federation as fed
from txwtf.core import fed_search
from txwtf.core import propagation as prop
from txwtf.core.codes import ErrorCode
from txwtf.core.db import get_session
from txwtf.core.errors import FederationError
from txwtf.core.model import FederatedObject, FederatedPeerStatus, User

# Reuse the federation DB test harness + signed-peer helper.
from tests.test_federation_propagation import (
    PeerIdentity,
    _FederationDBTest,
    get_client,
)
from tests.conftest import make_user_admin


async def _store(
    session,
    *,
    object_id,
    origin,
    obj_type="post",
    activity="Create",
    actor=None,
    audience=None,
    payload=None,
    is_local=False,
    is_deleted=False,
    is_stale=False,
):
    """Store a FederatedObject directly for search tests."""
    env = fed.build_envelope(
        object_id=object_id,
        origin=origin,
        activity=activity,
        obj_type=obj_type,
        actor=actor or f"@bob@{origin}",
        audience=audience,
        payload=payload if payload is not None else {"content": "hello world"},
    )
    obj = await prop.store_object(session, env, is_local=is_local, do_commit=False)
    obj.is_deleted = is_deleted
    obj.is_stale = is_stale
    session.add(obj)
    await session.commit()
    return obj


# ===========================================================================
# Pure-function tests (no DB)
# ===========================================================================


class TestClassification(unittest.TestCase):
    def test_public_when_no_audience(self):
        self.assertTrue(fed_search.is_public_audience(None))
        self.assertTrue(fed_search.is_public_audience(""))
        self.assertTrue(fed_search.is_public_audience("[]"))

    def test_public_token(self):
        self.assertTrue(fed_search.is_public_audience('["public"]'))
        self.assertTrue(fed_search.is_public_audience('["Public"]'))
        self.assertTrue(
            fed_search.is_public_audience(
                '["https://www.w3.org/ns/activitystreams#Public"]'
            )
        )

    def test_private_when_targeted(self):
        self.assertFalse(fed_search.is_public_audience('["@alice@test.example"]'))
        self.assertFalse(
            fed_search.is_public_audience('["@a@x.example", "@b@y.example"]')
        )

    def test_invalid_json_is_private(self):
        self.assertFalse(fed_search.is_public_audience("{not json"))

    def test_dict_audience_is_private(self):
        # A structured (non-list, non-string) audience is not a public token.
        self.assertFalse(fed_search.is_public_audience('{"to": "public"}'))

    def test_snippet_prefers_content(self):
        self.assertEqual(fed_search._snippet('{"content": "hi there"}'), "hi there")
        self.assertEqual(fed_search._snippet('{"title": "T", "other": 1}'), "T")

    def test_snippet_fallbacks(self):
        # Dict without a known text key falls back to a JSON dump.
        snip = fed_search._snippet('{"other": 1}')
        self.assertIn("other", snip)
        # Bare-string payload is returned (truncated) verbatim.
        self.assertEqual(fed_search._snippet('"just text"'), "just text")
        # Non-JSON payload falls back to the raw (truncated) text.
        self.assertEqual(fed_search._snippet("not json at all"), "not json at all")

    def test_snippet_none(self):
        self.assertIsNone(fed_search._snippet(None))


# ===========================================================================
# Local index search (core, no HTTP)
# ===========================================================================


class TestCachedSearch(_FederationDBTest):
    async def _peer(self, domain, base_trust):
        peer = PeerIdentity(domain)
        await self._register_peer(peer, base_trust=base_trust)
        return peer

    async def test_cached_search_ranks_by_trust(self):
        await self._peer("low.example", Decimal("0.3"))
        await self._peer("high.example", Decimal("0.9"))
        async with get_session(self._db_engine) as session:
            await _store(
                session,
                object_id="low.example/post/1",
                origin="low.example",
                payload={"content": "bitcoin is neat"},
            )
            await _store(
                session,
                object_id="high.example/post/1",
                origin="high.example",
                payload={"content": "bitcoin to the moon"},
            )
            results = await fed_search.search_cached_objects(session, "bitcoin")
            self.assertEqual(len(results), 2)
            # Highest-trust origin ranks first.
            self.assertEqual(results[0]["origin"], "high.example")
            self.assertEqual(results[1]["origin"], "low.example")
            self.assertEqual(results[0]["instance"], "high.example")

    async def test_cached_search_excludes_private_deleted_local(self):
        await self._peer("peer.example", Decimal("0.8"))
        async with get_session(self._db_engine) as session:
            await _store(
                session,
                object_id="peer.example/post/pub",
                origin="peer.example",
                payload={"content": "bitcoin public"},
            )
            await _store(
                session,
                object_id="peer.example/dm/priv",
                origin="peer.example",
                audience=["@alice@test.example"],
                payload={"content": "bitcoin private dm"},
            )
            await _store(
                session,
                object_id="peer.example/post/del",
                origin="peer.example",
                payload={"content": "bitcoin deleted"},
                is_deleted=True,
            )
            await _store(
                session,
                object_id="test.example/post/local",
                origin="test.example",
                payload={"content": "bitcoin local"},
                is_local=True,
            )
            results = await fed_search.search_cached_objects(session, "bitcoin")
            ids = {r["object_id"] for r in results}
            self.assertEqual(ids, {"peer.example/post/pub"})

    async def test_cached_search_type_filter(self):
        await self._peer("peer.example", Decimal("0.8"))
        async with get_session(self._db_engine) as session:
            await _store(
                session,
                object_id="peer.example/post/1",
                origin="peer.example",
                obj_type="post",
                payload={"content": "apple pie"},
            )
            await _store(
                session,
                object_id="peer.example/comment/1",
                origin="peer.example",
                obj_type="comment",
                payload={"content": "apple sauce"},
            )
            results = await fed_search.search_cached_objects(
                session, "apple", obj_types=["comment"]
            )
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["type"], "comment")

    async def test_cached_search_matches_actor(self):
        await self._peer("peer.example", Decimal("0.8"))
        async with get_session(self._db_engine) as session:
            await _store(
                session,
                object_id="peer.example/post/actor",
                origin="peer.example",
                actor="@satoshi@peer.example",
                payload={"content": "unrelated body"},
            )
            # Query matches the actor handle, not the payload.
            results = await fed_search.search_cached_objects(session, "satoshi")
            self.assertEqual(
                {r["object_id"] for r in results}, {"peer.example/post/actor"}
            )

    async def test_cached_search_respects_limit(self):
        await self._peer("peer.example", Decimal("0.8"))
        async with get_session(self._db_engine) as session:
            for i in range(5):
                await _store(
                    session,
                    object_id=f"peer.example/post/{i}",
                    origin="peer.example",
                    payload={"content": f"litecoin number {i}"},
                )
            results = await fed_search.search_cached_objects(
                session, "litecoin", limit=2
            )
            self.assertEqual(len(results), 2)

    async def test_empty_query_returns_empty(self):
        async with get_session(self._db_engine) as session:
            self.assertEqual(await fed_search.search_cached_objects(session, "   "), [])


class TestLocalPublicSearch(_FederationDBTest):
    async def test_local_public_only(self):
        async with get_session(self._db_engine) as session:
            await _store(
                session,
                object_id="test.example/post/1",
                origin="test.example",
                payload={"content": "ethereum local public"},
                is_local=True,
            )
            await _store(
                session,
                object_id="test.example/dm/1",
                origin="test.example",
                audience=["@x@peer.example"],
                payload={"content": "ethereum local private"},
                is_local=True,
            )
            await _store(
                session,
                object_id="peer.example/post/1",
                origin="peer.example",
                payload={"content": "ethereum remote"},
                is_local=False,
            )
            results = await fed_search.search_local_public(
                session, "ethereum", local_domain="test.example"
            )
            ids = {r["object_id"] for r in results}
            self.assertEqual(ids, {"test.example/post/1"})
            self.assertEqual(results[0]["instance"], "test.example")
            self.assertEqual(results[0]["trust"], 1.0)

    async def test_local_public_type_filter(self):
        async with get_session(self._db_engine) as session:
            await _store(
                session,
                object_id="test.example/post/typed",
                origin="test.example",
                obj_type="post",
                payload={"content": "monero typed post"},
                is_local=True,
            )
            await _store(
                session,
                object_id="test.example/comment/typed",
                origin="test.example",
                obj_type="comment",
                payload={"content": "monero typed comment"},
                is_local=True,
            )
            results = await fed_search.search_local_public(
                session,
                "monero",
                obj_types=["comment"],
                local_domain="test.example",
            )
            self.assertEqual(
                {r["object_id"] for r in results},
                {"test.example/comment/typed"},
            )


# ===========================================================================
# Rate limiting
# ===========================================================================


class TestSearchRateLimit(_FederationDBTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        fed_search.reset_state()

    async def test_rate_limit_raises(self):
        async with get_session(self._db_engine) as session:
            await fed_search.set_search_setting(
                session, "search_rate_max_per_window", "3"
            )
            fed_search.reset_state()
            for _ in range(3):
                await fed_search.check_search_rate(session, "peer.example")
            with self.assertRaises(FederationError) as ctx:
                await fed_search.check_search_rate(session, "peer.example")
            self.assertEqual(ctx.exception.args[0], ErrorCode.FederationRateLimited)

    async def test_rate_limit_is_per_peer(self):
        async with get_session(self._db_engine) as session:
            await fed_search.set_search_setting(
                session, "search_rate_max_per_window", "1"
            )
            fed_search.reset_state()
            await fed_search.check_search_rate(session, "a.example")
            # A different peer is unaffected.
            await fed_search.check_search_rate(session, "b.example")
            with self.assertRaises(FederationError):
                await fed_search.check_search_rate(session, "a.example")


# ===========================================================================
# Live peer fan-out (injected transport)
# ===========================================================================


class TestFederatedSearchFanout(_FederationDBTest):
    async def _peer(self, domain, base_trust):
        peer = PeerIdentity(domain)
        await self._register_peer(peer, base_trust=base_trust)
        return peer

    async def test_fanout_merges_and_dedups(self):
        await self._peer("high.example", Decimal("0.9"))
        await self._peer("low.example", Decimal("0.4"))

        async def fake_fetch(url, headers, params):
            if "high.example" in url:
                return {
                    "results": [
                        {"object_id": "high.example/post/1", "type": "post"},
                        {"object_id": "shared/post/1", "type": "post"},
                    ]
                }
            return {
                "results": [
                    {"object_id": "low.example/post/1", "type": "post"},
                    {"object_id": "shared/post/1", "type": "post"},
                ]
            }

        async with get_session(self._db_engine) as session:
            out = await fed_search.federated_search(
                session, "bitcoin", fetch=fake_fetch, timeout=2.0
            )
        self.assertEqual(out["peers_queried"], 2)
        self.assertEqual(out["peers_responded"], 2)
        self.assertEqual(out["timed_out"], 0)
        ids = [r["object_id"] for r in out["remote"]]
        # "shared/post/1" appears once (dedup); high-trust origin ranks first.
        self.assertEqual(ids.count("shared/post/1"), 1)
        self.assertEqual(out["remote"][0]["instance"], "high.example")
        # Peer trust is stamped from our view, not the peer's response.
        self.assertAlmostEqual(out["remote"][0]["trust"], 0.9, places=3)

    async def test_fanout_dedups_against_cache(self):
        peer = await self._peer("peer.example", Decimal("0.8"))
        async with get_session(self._db_engine) as session:
            await _store(
                session,
                object_id="peer.example/post/cached",
                origin="peer.example",
                payload={"content": "cached bitcoin"},
            )

            async def fake_fetch(url, headers, params):
                return {
                    "results": [
                        {"object_id": "peer.example/post/cached", "type": "post"},
                        {"object_id": "peer.example/post/fresh", "type": "post"},
                    ]
                }

            out = await fed_search.federated_search(
                session, "bitcoin", fetch=fake_fetch, timeout=2.0
            )
        cached_ids = {r["object_id"] for r in out["cached"]}
        remote_ids = {r["object_id"] for r in out["remote"]}
        self.assertIn("peer.example/post/cached", cached_ids)
        # The already-cached object is not duplicated into remote.
        self.assertEqual(remote_ids, {"peer.example/post/fresh"})

    async def test_fanout_timeout_drops_slow_peer(self):
        await self._peer("slow.example", Decimal("0.9"))

        async def slow_fetch(url, headers, params):
            await asyncio.sleep(5)
            return {"results": [{"object_id": "slow.example/post/1"}]}

        async with get_session(self._db_engine) as session:
            out = await fed_search.federated_search(
                session, "bitcoin", fetch=slow_fetch, timeout=0.2
            )
        self.assertEqual(out["peers_queried"], 1)
        self.assertEqual(out["timed_out"], 1)
        self.assertEqual(out["remote"], [])

    async def test_fanout_peer_error_counts_as_responded_no_results(self):
        # A peer whose fetch raises entirely (network error) is caught inside
        # the per-peer query: it contributes no results and never crashes the
        # fan-out. The task still completed, so it counts as "responded".
        await self._peer("broken.example", Decimal("0.9"))

        async def boom_fetch(url, headers, params):
            raise RuntimeError("connection refused")

        async with get_session(self._db_engine) as session:
            out = await fed_search.federated_search(
                session, "bitcoin", fetch=boom_fetch, timeout=2.0
            )
        self.assertEqual(out["peers_queried"], 1)
        self.assertEqual(out["peers_responded"], 1)
        self.assertEqual(out["timed_out"], 0)
        self.assertEqual(out["remote"], [])

    async def test_fanout_skips_untrusted_peer(self):
        # Below the search min-trust (default 0.25) → not queried.
        await self._peer("untrusted.example", Decimal("0.1"))

        async def fake_fetch(url, headers, params):
            raise AssertionError("untrusted peer should not be queried")

        async with get_session(self._db_engine) as session:
            out = await fed_search.federated_search(
                session, "bitcoin", fetch=fake_fetch, timeout=1.0
            )
        self.assertEqual(out["peers_queried"], 0)

    async def test_fanout_drops_malformed_peer_items(self):
        # A hostile/buggy peer returns junk alongside a valid hit; only the
        # well-formed object survives the merge.
        await self._peer("peer.example", Decimal("0.8"))

        async def fake_fetch(url, headers, params):
            return {
                "results": [
                    {"type": "post"},  # missing object_id
                    "not a dict",  # wrong type
                    {"object_id": ""},  # empty object_id
                    {"object_id": "peer.example/post/ok", "type": "post"},
                ]
            }

        async with get_session(self._db_engine) as session:
            out = await fed_search.federated_search(
                session, "bitcoin", fetch=fake_fetch, timeout=2.0
            )
        self.assertEqual(
            [r["object_id"] for r in out["remote"]], ["peer.example/post/ok"]
        )

    async def test_fanout_include_cached_false(self):
        peer = await self._peer("peer.example", Decimal("0.8"))
        async with get_session(self._db_engine) as session:
            await _store(
                session,
                object_id="peer.example/post/cached",
                origin="peer.example",
                payload={"content": "cached bitcoin"},
            )

            async def fake_fetch(url, headers, params):
                return {
                    "results": [
                        {"object_id": "peer.example/post/cached", "type": "post"},
                        {"object_id": "peer.example/post/fresh", "type": "post"},
                    ]
                }

            out = await fed_search.federated_search(
                session,
                "bitcoin",
                fetch=fake_fetch,
                timeout=2.0,
                include_cached=False,
            )
        # Cache is skipped entirely; both peer hits pass through (no cache dedup).
        self.assertEqual(out["cached"], [])
        self.assertEqual(
            {r["object_id"] for r in out["remote"]},
            {"peer.example/post/cached", "peer.example/post/fresh"},
        )


# ===========================================================================
# S2S endpoint (HTTP)
# ===========================================================================


class TestS2SSearchEndpoint(_FederationDBTest):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        fed_search.reset_state()

    async def test_signed_search_returns_local_public(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=Decimal("0.9"))
        async with get_session(self._db_engine) as session:
            await _store(
                session,
                object_id="test.example/post/pub",
                origin="test.example",
                payload={"content": "searchable dogecoin post"},
                is_local=True,
            )
            await _store(
                session,
                object_id="test.example/dm/priv",
                origin="test.example",
                audience=["@x@peer.example"],
                payload={"content": "private dogecoin dm"},
                is_local=True,
            )
        path = "/federation/search"
        headers = peer.request_headers("GET", path)
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app, headers=headers) as ac:
                resp = await ac.get(path, params={"q": "dogecoin"})
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                ids = {r["object_id"] for r in body["results"]}
                self.assertEqual(ids, {"test.example/post/pub"})

    async def test_unsigned_search_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.get("/federation/search", params={"q": "dogecoin"})
                self.assertEqual(resp.status_code, 401, resp.text)

    async def test_search_rate_limited(self):
        peer = PeerIdentity("peer.example")
        await self._register_peer(peer, base_trust=Decimal("0.9"))
        async with get_session(self._db_engine) as session:
            await fed_search.set_search_setting(
                session, "search_rate_max_per_window", "2"
            )
        fed_search.reset_state()
        path = "/federation/search"
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                codes = []
                for _ in range(4):
                    headers = peer.request_headers("GET", path)
                    resp = await ac.get(path, params={"q": "x"}, headers=headers)
                    codes.append(resp.status_code)
        self.assertIn(429, codes)
        self.assertEqual(codes[:2], [200, 200])


# ===========================================================================
# Admin API (HTTP)
# ===========================================================================


class TestSearchAdminAPI(_FederationDBTest):
    async def _admin_token(self, manager_app) -> str:
        from txwtf.core import gen_user

        fakeuser = gen_user()
        async with get_client(manager_app) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": fakeuser.email,
                    "add_user_to_default_group": True,
                },
            )
            self.assertEqual(reg.status_code, 200, reg.text)
            login = await ac.post(
                "/user/login",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                },
            )
            self.assertEqual(login.status_code, 200, login.text)
            token = login.json()["token"]
        async with get_session(self._db_engine) as session:
            row = (
                await session.exec(
                    select(User).where(User.username == fakeuser.username)
                )
            ).first()
            await make_user_admin(session, row.id)
        return token

    async def test_search_settings_get_and_update(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            token = await self._admin_token(manager.app)
            headers = {"Authorization": f"Bearer {token}"}
            async with get_client(manager.app, headers=headers) as ac:
                resp = await ac.get("/admin/federation/search/settings")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertIn("fanout_timeout_seconds", resp.json())

                upd = await ac.put(
                    "/admin/federation/search/settings",
                    json={
                        "max_results_per_peer": "5",
                        "min_trust": "0.5",
                    },
                )
                self.assertEqual(upd.status_code, 200, upd.text)
                self.assertEqual(upd.json()["max_results_per_peer"], "5")
                self.assertEqual(upd.json()["min_trust"], "0.5")
