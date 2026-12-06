"""Federated feed: subscriptions, pull sync, edits/deletes and the timeline.

The mesh tests boot two complete tx.wtf apps in-process (the harness in
tests/test_federation_multidomain.py) but, unlike that harness, do NOT
pre-create feed subscriptions: peers are registered the way an admin does it,
and the subscriptions come from :mod:`txwtf.core.fed_feed` over signed HTTP,
as in production. A public post made through A's API must then show in B's
federated timeline, edits must replace it and deletes must remove it.

Run CI-style:

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/fedfeed.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/fedfeed.db" \\
    pytest -p no:cacheprovider -q tests/test_federation_feed.py
"""

import json
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlparse

from sqlmodel import select

from txwtf.core import federation as fed
from txwtf.core import fed_feed
from txwtf.core import fed_outbound
from txwtf.core import propagation as prop
from txwtf.core.db import get_session
from txwtf.core.model import (
    FederatedPeer,
    FederatedPeerStatus,
    FederatedSubscription,
    FederationPeeringPolicy,
    Post,
    User,
)

from tests.conftest import make_user_admin
from tests.test_federation_multidomain import _MultiDomainTest

A = "alpha.example"
B = "beta.example"


# ===========================================================================
# Unit tests (no app)
# ===========================================================================


def _peer(**kw) -> FederatedPeer:
    base = dict(
        domain="peer.example",
        status=FederatedPeerStatus.ACTIVE,
        peering_policy=FederationPeeringPolicy.PUSH_PULL,
        federation_base_url="https://peer.example/federation",
        public_key="PEM",
        base_trust=Decimal("0.8"),
        effective_trust=Decimal("0.8"),
    )
    base.update(kw)
    return FederatedPeer(**base)


class TestFeedHelpers(unittest.TestCase):
    def test_descriptor_url_is_at_the_site_root(self):
        self.assertEqual(
            fed_feed.descriptor_url(_peer()),
            "https://peer.example/.well-known/txwtf",
        )
        self.assertEqual(
            fed_feed.descriptor_url(
                _peer(federation_base_url="https://peer.example/federation/")
            ),
            "https://peer.example/.well-known/txwtf",
        )
        self.assertEqual(
            fed_feed.descriptor_url(
                _peer(federation_base_url="https://peer.example/tx/federation")
            ),
            "https://peer.example/tx/.well-known/txwtf",
        )
        self.assertEqual(
            fed_feed.descriptor_url(_peer(federation_base_url=None)),
            "https://peer.example/.well-known/txwtf",
        )

    def test_post_object_uuid_is_stable_and_reset_safe(self):
        t0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)
        post = SimpleNamespace(id=7, created_at=t0)
        self.assertEqual(
            fed_feed.post_object_uuid(post), fed_feed.post_object_uuid(post)
        )
        # A naive timestamp (SQLite) names the same object as the aware one.
        naive = SimpleNamespace(id=7, created_at=t0.replace(tzinfo=None))
        self.assertEqual(
            fed_feed.post_object_uuid(post), fed_feed.post_object_uuid(naive)
        )
        # The same id reused after a database reset is a different object.
        reused = SimpleNamespace(id=7, created_at=t0 + timedelta(days=1))
        self.assertNotEqual(
            fed_feed.post_object_uuid(post), fed_feed.post_object_uuid(reused)
        )

    def test_object_type_and_watermark_order(self):
        self.assertEqual(fed_feed._object_type("a.example/post/x"), "post")
        self.assertEqual(fed_feed._object_type("a.example/dm/x"), "dm")
        self.assertIsNone(fed_feed._object_type("garbage"))
        self.assertTrue(fed_feed._later("2026-12-05T12:00:01", "2026-12-05T12:00:00"))
        self.assertFalse(fed_feed._later("2026-12-05T12:00:00", "2026-12-05T12:00:00"))
        self.assertTrue(fed_feed._later("2026-12-05T12:00:00", None))
        self.assertFalse(fed_feed._later("not a date", None))

    def test_which_peers_we_subscribe_to_and_pull_from(self):
        self.assertTrue(fed_feed.wants_push(_peer()))
        self.assertTrue(fed_feed.can_pull(_peer()))
        pull_only = _peer(peering_policy=FederationPeeringPolicy.PULL_ONLY)
        self.assertFalse(fed_feed.wants_push(pull_only))
        self.assertTrue(fed_feed.can_pull(pull_only))
        for bad in (
            _peer(status=FederatedPeerStatus.PENDING),
            _peer(status=FederatedPeerStatus.SUSPENDED),
            _peer(status=FederatedPeerStatus.BLOCKED),
            _peer(peering_policy=FederationPeeringPolicy.SUSPENDED),
            _peer(public_key=None),
            _peer(federation_base_url=None),
            _peer(effective_trust=Decimal("0")),
        ):
            self.assertFalse(fed_feed.can_pull(bad))
            self.assertFalse(fed_feed.wants_push(bad))

    def test_subscription_due(self):
        now = datetime(2026, 12, 5, tzinfo=timezone.utc)
        self.assertTrue(fed_feed.subscription_due(_peer(), now))
        fresh = _peer(subscribed_at=now - timedelta(hours=1))
        self.assertFalse(fed_feed.subscription_due(fresh, now))
        stale = _peer(subscribed_at=now - timedelta(hours=25))
        self.assertTrue(fed_feed.subscription_due(stale, now))
        pull_only = _peer(peering_policy=FederationPeeringPolicy.PULL_ONLY)
        self.assertFalse(fed_feed.subscription_due(pull_only, now))

    def test_remote_view_renders_content_and_points_mentions_home(self):
        from txwtf.core.model import FederatedObject

        obj = FederatedObject(
            object_id=f"{A}/post/x",
            origin_domain=A,
            obj_type="post",
            activity="Create",
            actor=f"alice@{A}",
            payload=json.dumps(
                {
                    "post_id": 3,
                    "content": "hi @bob <script>x()</script>",
                    "content_html": "<script>steal()</script>",
                }
            ),
            origin_created_at=datetime(2026, 12, 5, tzinfo=timezone.utc),
        )
        view = fed_feed.federated_post_view(obj)
        self.assertEqual(view["author_username"], "alice")
        self.assertEqual(view["url"], f"https://{A}/app/post/3")
        self.assertNotIn("<script", view["content_html"])
        self.assertNotIn("steal", view["content_html"])
        self.assertIn(f'href="https://{A}/user/bob"', view["content_html"])


class TestProbeUrl(unittest.IsolatedAsyncioTestCase):
    async def test_probe_fetches_the_descriptor_at_the_site_root(self):
        from txwtf.api import admin_federation

        seen = []

        class _Client:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            async def get(self, url):
                seen.append(url)
                return mock.Mock(raise_for_status=lambda: None)

        peer = _peer()
        with mock.patch.object(admin_federation.httpx, "AsyncClient", _Client):
            with mock.patch.object(
                admin_federation.trustmod,
                "record_probe",
                mock.AsyncMock(return_value=Decimal("0.8")),
            ) as record:
                out = await admin_federation._probe_peer(None, peer)
        self.assertEqual(seen, ["https://peer.example/.well-known/txwtf"])
        self.assertTrue(out.ok)
        self.assertTrue(record.await_args.kwargs["ok"])


# ===========================================================================
# Two-instance mesh
# ===========================================================================


class _FeedMeshTest(_MultiDomainTest):
    """Two domains registered as active peers of each other with NO feed
    subscriptions; sync traffic travels over the in-process mesh."""

    POLICY = "allowlist"
    PEER_POLICY = FederationPeeringPolicy.PUSH_PULL
    REGISTER = (A, B)  # domains that register the other one at setup

    async def asyncSetUp(self):
        await super().asyncSetUp()
        fed_feed.set_sync_transport(self._sync_send)
        for d in self.domains.values():
            async with get_session(d.engine) as s:
                await fed.set_peering_policy(s, self.POLICY)

    async def asyncTearDown(self):
        fed_feed.set_sync_transport(None)
        await super().asyncTearDown()

    async def _mesh(self):
        for name in self.REGISTER:
            other = B if name == A else A
            await self._register(name, other)

    async def _register(self, name, other, policy=None):
        """``name`` registers ``other`` as an active peer, as an admin does:
        its published key and federation URL, and no subscription."""
        async with get_session(self.domains[other].engine) as s:
            _, pub = await fed.get_or_create_signing_key(s)
        async with get_session(self.domains[name].engine) as s:
            await fed.add_peer(
                s,
                other,
                base_trust=self.MESH_TRUST,
                status=FederatedPeerStatus.ACTIVE,
                peering_policy=policy or self.PEER_POLICY,
                federation_base_url="http://" + other + "/federation",
                public_key=pub,
                public_key_id=fed.build_key_id(other, pub),
            )

    async def _sync_send(self, method, url, headers, body):
        parsed = urlparse(url)
        client = self.domains[parsed.hostname].client
        target = parsed.path + (("?" + parsed.query) if parsed.query else "")
        resp = await client.request(method, target, headers=headers, content=body)
        try:
            data = resp.json()
        except ValueError:
            data = None
        return resp.status_code, data

    async def _inbox_deliver(self, url, envelope, peer):
        client, path = self._route(url)
        resp = await client.post(path, json=envelope)
        return {"ok": resp.is_success, "status_code": resp.status_code}

    async def _sync(self, name):
        async with get_session(self.domains[name].engine) as s:
            return await fed_feed.sync_all_peers(s)

    async def _drain(self, name):
        async with get_session(self.domains[name].engine) as s:
            return await fed_outbound.drain_outbox(s, deliver=self._inbox_deliver)

    async def _peer_row(self, name, other):
        async with get_session(self.domains[name].engine) as s:
            return await fed.get_peer(s, other)

    async def _subscription(self, name, other):
        async with get_session(self.domains[name].engine) as s:
            return (
                await s.exec(
                    select(FederatedSubscription).where(
                        FederatedSubscription.peer_domain == other
                    )
                )
            ).first()

    async def _login(self, name, admin=False):
        from txwtf.core import gen_user

        u = gen_user()
        client = self.domains[name].client
        reg = await client.post(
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
        self.assertEqual(reg.status_code, 200, reg.text)
        if admin:
            async with get_session(self.domains[name].engine) as s:
                row = (
                    await s.exec(select(User).where(User.username == u.username))
                ).first()
                await make_user_admin(s, row.id)
        login = await client.post(
            "/user/login", json={"username": u.username, "password": u.password}
        )
        self.assertEqual(login.status_code, 200, login.text)
        return u.username, {"Authorization": f"Bearer {login.json()['token']}"}

    async def _post(self, name, headers, content, visibility="public"):
        resp = await self.domains[name].client.post(
            "/social/posts",
            json={"content": content, "visibility": visibility},
            headers=headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def _feed(self, name, **params):
        resp = await self.domains[name].client.get(
            "/social/timeline/federated/feed", params=params
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()


class TestFeedOverPush(_FeedMeshTest):
    async def test_peers_subscribe_to_each_other(self):
        self.assertIsNone(await self._subscription(A, B))
        await self._sync(A)
        await self._sync(B)
        for name, other in ((A, B), (B, A)):
            sub = await self._subscription(name, other)
            self.assertIsNotNone(sub, f"{other} never subscribed at {name}")
            self.assertTrue(sub.active)
            row = await self._peer_row(name, other)
            self.assertIsNotNone(row.subscribed_at)
            self.assertIsNone(row.last_sync_error)
        # Subscribed recently: the next tick does not resend.
        out = await self._sync(A)
        self.assertNotIn("subscribe", out["results"][0])

    async def test_public_post_reaches_peer_and_edit_and_delete_follow(self):
        await self._sync(A)
        await self._sync(B)
        username, headers = await self._login(A)
        post = await self._post(A, headers, "hello from alpha #fed")
        self.assertEqual((await self._drain(A))["delivered"], 1)

        feed = await self._feed(B)
        self.assertEqual(len(feed["posts"]), 1, feed)
        item = feed["posts"][0]
        self.assertEqual(item["origin_domain"], A)
        self.assertEqual(item["author_username"], username)
        self.assertEqual(item["actor"], f"{username}@{A}")
        self.assertEqual(item["content"], "hello from alpha #fed")
        self.assertEqual(item["remote_post_id"], post["id"])
        self.assertEqual(item["url"], f"https://{A}/app/post/{post['id']}")
        self.assertIsNone(item["edited_at"])
        # The origin's own timeline does not list its posts as federated.
        self.assertEqual((await self._feed(A))["posts"], [])

        # Edit: B shows the new body.
        resp = await self.domains[A].client.put(
            f"/social/posts/{post['id']}",
            json={"content": "hello again"},
            headers=headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual((await self._drain(A))["delivered"], 1)
        item = (await self._feed(B))["posts"][0]
        self.assertEqual(item["content"], "hello again")
        self.assertIsNotNone(item["edited_at"])
        self.assertEqual(item["object_id"], feed["posts"][0]["object_id"])

        # Delete: gone from B, and A no longer serves the body to peers.
        resp = await self.domains[A].client.delete(
            f"/social/posts/{post['id']}", headers=headers
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual((await self._drain(A))["delivered"], 1)
        self.assertEqual((await self._feed(B))["posts"], [])
        async with get_session(self.domains[B].engine) as s:
            env = await fed_feed._fetch_object(
                s, await fed.get_peer(s, A), item["object_id"]
            )
        self.assertIsNone(env)

    async def test_non_public_posts_stay_home(self):
        await self._sync(A)
        await self._sync(B)
        _, headers = await self._login(A)
        await self._post(A, headers, "followers only", visibility="followers")
        self.assertEqual((await self._drain(A))["processed"], 0)
        self.assertEqual((await self._feed(B))["posts"], [])

        # A Create addressed to someone is not public, even if pushed.
        env = await self._make_local(
            A, audience=[f"@carol@{B}"], payload={"post_id": 99, "content": "psst"}
        )
        resp = await self._push(A, B, env)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual((await self._feed(B))["posts"], [])

    async def test_blocked_or_suspended_peer_is_hidden(self):
        await self._sync(A)
        await self._sync(B)
        _, headers = await self._login(A)
        await self._post(A, headers, "visible while peered")
        await self._drain(A)
        self.assertEqual(len((await self._feed(B))["posts"]), 1)
        for status in (FederatedPeerStatus.SUSPENDED, FederatedPeerStatus.BLOCKED):
            async with get_session(self.domains[B].engine) as s:
                await fed.set_peer_status(s, A, status)
            self.assertEqual((await self._feed(B))["posts"], [], status)
        async with get_session(self.domains[B].engine) as s:
            await fed.set_peer_status(s, A, FederatedPeerStatus.ACTIVE)
        self.assertEqual(len((await self._feed(B))["posts"]), 1)

    async def test_timeline_pages_newest_first_and_needs_auth(self):
        await self._sync(A)
        await self._sync(B)
        _, headers = await self._login(A)
        for i in range(3):
            await self._post(A, headers, f"post {i}")
        await self._drain(A)
        page1 = await self._feed(B, limit=2)
        self.assertEqual([p["content"] for p in page1["posts"]], ["post 2", "post 1"])
        self.assertTrue(page1["has_more"])
        page2 = await self._feed(B, limit=2, cursor=page1["next_cursor"])
        self.assertEqual([p["content"] for p in page2["posts"]], ["post 0"])
        self.assertFalse(page2["has_more"])

        client = self.domains[B].client
        self.assertIn(
            (await client.get("/social/timeline/federated")).status_code, (401, 403)
        )
        _, b_headers = await self._login(B)
        resp = await client.get("/social/timeline/federated", headers=b_headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(len(resp.json()["posts"]), 3)


class TestFeedUnderOpenPolicy(TestFeedOverPush):
    """The instance peering policy does not change feed exchange between
    registered peers."""

    POLICY = "open"


class TestFeedOverPull(_FeedMeshTest):
    """Pull-only peering: nothing is pushed, the sync job pulls everything."""

    PEER_POLICY = FederationPeeringPolicy.PULL_ONLY

    async def test_pull_backfills_posts_edits_and_deletes(self):
        _, headers = await self._login(A)
        old = await self._post(A, headers, "made before peering synced")
        keep = await self._post(A, headers, "kept")
        # No subscriptions: A has nobody to push to.
        self.assertEqual((await self._drain(A))["processed"], 0)
        self.assertIsNone(await self._subscription(A, B))

        out = await self._sync(B)
        pull = out["results"][0]["pull"]
        self.assertEqual(pull["accepted"], 2, pull)
        self.assertNotIn("subscribe", out["results"][0])
        self.assertEqual(
            sorted(p["content"] for p in (await self._feed(B))["posts"]),
            ["kept", "made before peering synced"],
        )
        row = await self._peer_row(B, A)
        self.assertIsNotNone(row.pull_watermark)
        self.assertIsNone(row.last_sync_error)

        # Nothing new: the overlap re-lists, nothing is fetched again.
        pull = (await self._sync(B))["results"][0]["pull"]
        self.assertEqual(pull["fetched"], 0, pull)

        await self.domains[A].client.put(
            f"/social/posts/{keep['id']}",
            json={"content": "kept, edited"},
            headers=headers,
        )
        await self.domains[A].client.delete(
            f"/social/posts/{old['id']}", headers=headers
        )
        pull = (await self._sync(B))["results"][0]["pull"]
        self.assertEqual(pull["accepted"], 2, pull)  # the Update and the Delete
        self.assertEqual(
            [p["content"] for p in (await self._feed(B))["posts"]], ["kept, edited"]
        )

    async def test_delete_pulled_before_its_create_still_hides_it(self):
        _, headers = await self._login(A)
        post = await self._post(A, headers, "short-lived")
        async with get_session(self.domains[A].engine) as s:
            created = await fed_feed.find_post_object(s, await s.get(Post, post["id"]))
            self.assertIsNotNone(created)
            self.assertTrue(
                created.object_id.endswith(
                    fed_feed.post_object_uuid(await s.get(Post, post["id"]))
                )
            )
            create_env = json.loads(created.envelope)
        await self.domains[A].client.delete(
            f"/social/posts/{post['id']}", headers=headers
        )
        async with get_session(self.domains[A].engine) as s:
            delete = (
                await s.exec(
                    select(prop.FederatedObject).where(
                        prop.FederatedObject.activity == "Delete"
                    )
                )
            ).first()
            delete_env = json.loads(delete.envelope)
        # B receives the Delete first, then the Create (e.g. from a pull of a
        # third copy): the post must not appear.
        self.assertEqual((await self._push(A, B, delete_env)).status_code, 200)
        self.assertEqual((await self._push(A, B, create_env)).status_code, 200)
        self.assertEqual((await self._feed(B))["posts"], [])


class TestSubscriptionHandshake(_FeedMeshTest):
    REGISTER = (A,)  # only A has registered B so far

    async def test_refused_until_the_peer_registers_us_then_retried(self):
        out = await self._sync(A)
        sub = out["results"][0]["subscribe"]
        self.assertFalse(sub["ok"])
        self.assertEqual(sub["status_code"], 404, sub)
        row = await self._peer_row(A, B)
        self.assertIsNone(row.subscribed_at)
        self.assertTrue(row.last_sync_error.startswith("subscribe:"))

        await self._register(B, A)
        out = await self._sync(A)
        self.assertTrue(out["results"][0]["subscribe"]["ok"])
        self.assertIsNotNone(await self._subscription(B, A))
        row = await self._peer_row(A, B)
        self.assertIsNotNone(row.subscribed_at)
        self.assertIsNone(row.last_sync_error)


class TestAdminPeerSetup(_FeedMeshTest):
    REGISTER = (B,)  # B knows A; A's admin adds B through the API

    async def test_add_peer_fills_in_descriptor_and_subscribes(self):
        _, headers = await self._login(A, admin=True)
        client = self.domains[A].client
        resp = await client.post(
            "/admin/federation/peers",
            json={"domain": B, "status": "active", "base_trust": "0.85"},
            headers=headers,
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertEqual(body["federation_base_url"], f"https://{B}/federation")
        async with get_session(self.domains[B].engine) as s:
            _, b_pub = await fed.get_or_create_signing_key(s)
        self.assertEqual(body["public_key_id"], fed.build_key_id(B, b_pub))
        self.assertIsNotNone(body["subscribed_at"], body)
        self.assertIsNone(body["last_sync_error"])
        self.assertIsNotNone(await self._subscription(B, A))

        # Manual subscribe and sync endpoints.
        resp = await client.post(
            f"/admin/federation/peers/{B}/subscribe", headers=headers
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["ok"])
        resp = await client.post(f"/admin/federation/peers/{B}/sync", headers=headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertTrue(resp.json()["subscribe"]["ok"])
        self.assertIn("pull", resp.json())

        # Suspending withdraws the subscription on the peer.
        resp = await client.patch(
            f"/admin/federation/peers/{B}",
            json={"status": "suspended"},
            headers=headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertFalse((await self._subscription(B, A)).active)
        self.assertIsNone(resp.json()["subscribed_at"])

    async def test_descriptor_for_another_domain_is_refused(self):
        async def lying(url):
            return {
                "domain": "evil.example",
                "federation_api_base": "https://evil.example/federation",
                "key_id": "evil.example/keys/0123456789abcdef",
            }

        fed.set_key_fetch_transport(lying)
        async with get_session(self.domains[A].engine) as s:
            with self.assertRaises(fed.FederationError):
                await fed_feed.discover_peer(s, B)


class TestPullEndpointsServeOnlyPublicObjects(_FeedMeshTest):
    """A peer reads B's ``/federation/anti-entropy``, ``/object`` and
    ``/thread``: only public posts, replies and reactions come back. B's
    stored copies of DMs and targeted objects stay with their addressees."""

    async def _get_as(self, name, other, path, params=None):
        """GET ``other``'s federation ``path`` signed as ``name``."""
        async with get_session(self.domains[name].engine) as s:
            headers = await fed_feed._signed_headers(s, "GET", path)
        return await self.domains[other].client.get(
            path, headers=headers, params=params
        )

    async def _listed(self, name, other, **params):
        resp = await self._get_as(name, other, "/federation/anti-entropy", params)
        self.assertEqual(resp.status_code, 200, resp.text)
        return set(resp.json()["object_ids"])

    async def _store_on(self, name, envelope):
        async with get_session(self.domains[name].engine) as s:
            await prop.store_object(s, envelope, is_local=False)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        pushed = {}
        # Public objects A sent B.
        pushed["post"] = await self._sign_envelope_as(A, obj_type="post")
        pushed["public_post"] = await self._sign_envelope_as(
            A, obj_type="post", audience=["public"]
        )
        pushed["reply"] = await self._sign_envelope_as(
            A, obj_type="reply", ref=pushed["post"]["object_id"]
        )
        pushed["reaction"] = await self._sign_envelope_as(
            A,
            obj_type="reaction",
            ref=pushed["post"]["object_id"],
            payload={"emoji": "fire"},
        )
        # Objects addressed to someone: a targeted reply in the public
        # thread, a targeted post, and a plaintext dm with no audience.
        pushed["targeted_reply"] = await self._sign_envelope_as(
            A,
            obj_type="reply",
            ref=pushed["post"]["object_id"],
            audience=["@carol@" + B],
        )
        pushed["targeted_post"] = await self._sign_envelope_as(
            A, obj_type="post", audience=["@carol@" + B]
        )
        pushed["dm"] = await self._sign_envelope_as(
            A, obj_type="dm", payload={"to": "carol@" + B, "content": "psst"}
        )
        for key, env in pushed.items():
            resp = await self._push(A, B, env)
            self.assertEqual(resp.status_code, 200, f"{key}: {resp.text}")
        # An E2EE DM from A to a user on a third domain that B relayed: B
        # keeps the opaque envelope in its object store as the seen-set entry
        # (txwtf/core/e2ee_federation.py, transit relay).
        pushed["e2ee_dm"] = await self._sign_envelope_as(
            A,
            obj_type="encrypted-dm",
            activity="Create",
            payload={"recipient": "dave@gamma.example", "ciphertext": "AAAA"},
            audience=["dave@gamma.example"],
        )
        await self._store_on(B, pushed["e2ee_dm"])
        self.ids = {k: v["object_id"] for k, v in pushed.items()}

    async def test_public_posts_replies_and_reactions_are_listed(self):
        listed = await self._listed(A, B)
        for key in ("post", "public_post", "reply", "reaction"):
            self.assertIn(self.ids[key], listed, key)
        listed = await self._listed(A, B, types="post,reply")
        self.assertEqual(
            listed,
            {self.ids["post"], self.ids["public_post"], self.ids["reply"]},
        )

    async def test_dms_and_targeted_objects_are_not_listed(self):
        listed = await self._listed(A, B)
        for key in ("targeted_reply", "targeted_post", "dm", "e2ee_dm"):
            self.assertNotIn(self.ids[key], listed, key)
        # Asking for the types by name does not widen the listing.
        self.assertEqual(await self._listed(A, B, types="encrypted-dm,dm"), set())

    async def test_public_objects_are_fetchable(self):
        for key in ("post", "public_post", "reply", "reaction"):
            path = f"/federation/object/{self.ids[key]}"
            resp = await self._get_as(A, B, path)
            self.assertEqual(resp.status_code, 200, f"{key}: {resp.text}")
            self.assertEqual(resp.json()["object_id"], self.ids[key])

    async def test_dms_and_targeted_objects_are_not_fetchable(self):
        for key in ("targeted_reply", "targeted_post", "dm", "e2ee_dm"):
            for kind in ("object", "thread"):
                path = f"/federation/{kind}/{self.ids[key]}"
                resp = await self._get_as(A, B, path)
                self.assertEqual(resp.status_code, 404, f"{kind} {key}")
                self.assertNotIn(self.ids[key], resp.text)

    async def test_thread_leaves_out_targeted_replies(self):
        path = f"/federation/thread/{self.ids['post']}"
        resp = await self._get_as(A, B, path)
        self.assertEqual(resp.status_code, 200, resp.text)
        data = resp.json()
        self.assertEqual(data["root"]["object_id"], self.ids["post"])
        self.assertEqual(
            {r["object_id"] for r in data["replies"]},
            {self.ids["reply"], self.ids["reaction"]},
        )

    async def test_deleted_objects_stay_404_and_unlisted(self):
        async with get_session(self.domains[B].engine) as s:
            obj = await prop.get_object(s, self.ids["public_post"])
            obj.is_deleted = True
            obj.payload = None
            s.add(obj)
            await s.commit()
        for kind in ("object", "thread"):
            path = f"/federation/{kind}/{self.ids['public_post']}"
            resp = await self._get_as(A, B, path)
            self.assertEqual(resp.status_code, 404, kind)
        self.assertNotIn(self.ids["public_post"], await self._listed(A, B))
