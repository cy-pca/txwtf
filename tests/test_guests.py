"""
Guest accounts (C1a of docs/roadmap/CALLS_AND_GUESTS.md).

Covers the challenge store, the salted guest id, sign-in by device key (a
signature over another instance's URL, a reused challenge and a bad signature
are refused; the same key is the same guest), the route allowlist (a guest is
refused on an account's routes), a hub's guests, merging a guest into an
account on sign-in (it needs both sessions, and moves conversations and
blocks), and the idle job (it removes only guests).
"""

import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from tests.test_api import make_user_admin
from tests.utils import reset_test_database
from txwtf.api import create_app
from txwtf.api.guests import GUEST_ROUTES, guest_route_allowed
from txwtf.api.ratelimit import resolve_tier
from txwtf.core import gen_user, guests, set_setting
from txwtf.core.codes import PermissionCode, PermissionGroups
from txwtf.core.content_retention import _as_root
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import (
    AuthorizedSession,
    Conversation,
    ConversationParticipant,
    DirectMessage,
    GroupAssociation,
    User,
    UserBlock,
)


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers=headers or {},
    ) as ac:
        yield ac


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


class FakeClock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class TestChallengeStore(unittest.IsolatedAsyncioTestCase):
    async def test_a_challenge_is_good_once(self):
        store = guests.GuestChallengeStore(redis=None)
        store._redis = lambda: None
        challenge = await store.issue()
        self.assertEqual(len(guests.b64url_decode(challenge)), 32)
        self.assertTrue(await store.consume(challenge))
        self.assertFalse(await store.consume(challenge))

    async def test_an_expired_challenge_is_refused(self):
        clock = FakeClock()
        store = guests.GuestChallengeStore(clock=clock)
        store._redis = lambda: None
        challenge = await store.issue()
        clock.now += guests.CHALLENGE_TTL_SECONDS + 1
        self.assertFalse(await store.consume(challenge))

    async def test_an_unknown_challenge_is_refused(self):
        store = guests.GuestChallengeStore()
        store._redis = lambda: None
        self.assertFalse(await store.consume("nope"))
        self.assertFalse(await store.consume(None))
        self.assertFalse(await store.consume("x" * 500))

    async def test_redis_keeps_only_a_hash(self):
        try:
            import fakeredis.aioredis as fakeaioredis
        except ImportError:  # pragma: no cover - dev dependency
            self.skipTest("fakeredis not available")
        redis = fakeaioredis.FakeRedis()
        store = guests.GuestChallengeStore(redis=redis)
        challenge = await store.issue()
        keys = [k.decode() for k in await redis.keys("*")]
        self.assertEqual(len(keys), 1)
        self.assertNotIn(challenge, keys[0])
        self.assertTrue(await store.consume(challenge))
        self.assertFalse(await store.consume(challenge))


class TestGuestId(unittest.TestCase):
    def test_same_key_same_id_and_salt_changes_it(self):
        key = bytes(range(32))
        a = guests.guest_id(b"\x01" * 32, key)
        self.assertEqual(a, guests.guest_id(b"\x01" * 32, key))
        self.assertNotEqual(a, guests.guest_id(b"\x02" * 32, key))
        self.assertRegex(a, r"^g[0-9a-f]{32}$")

    def test_the_signed_bytes(self):
        self.assertEqual(
            guests.signed_message("https://txwtf.test", "abc"),
            b"txwtf-guest-v1\0https://txwtf.test\0abc",
        )

    def test_guests_can_not_list_users_or_post(self):
        self.assertNotIn(PermissionCode.UserListReadAsGroup, PermissionGroups.guest)
        self.assertNotIn(PermissionCode.SocialPostCreateAsUser, PermissionGroups.guest)
        self.assertNotIn(PermissionCode.SocialFileUploadAsUser, PermissionGroups.guest)


class TestGuestRoutes(unittest.TestCase):
    def test_guest_routes_are_rate_limited_as_sign_ins(self):
        for path in ("/guest/challenge", "/guest/login", "/guest/merge"):
            self.assertEqual(resolve_tier("POST", path), "auth_strict", path)

    def test_the_allowlist(self):
        self.assertTrue(guest_route_allowed("GET", "/social/dm/conversations"))
        self.assertTrue(guest_route_allowed("POST", "/social/block/12"))
        self.assertFalse(guest_route_allowed("POST", "/social/posts"))
        self.assertFalse(guest_route_allowed("POST", "/social/dm/conversations/group"))
        self.assertFalse(guest_route_allowed("GET", "/user/list"))
        self.assertFalse(guest_route_allowed("POST", "/guest/merge"))


class TestGuestRoutesMatchTheApp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()
        self._openapi = self._app.openapi()["paths"]

    async def asyncTearDown(self):
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()

    def test_every_guest_route_is_a_live_route(self):
        dead = []
        for methods, pattern in GUEST_ROUTES:
            for method in methods:
                if not any(
                    pattern.match(path) and method.lower() in ops
                    for path, ops in self._openapi.items()
                ):
                    if method == "POST" and pattern.pattern == r"^/ws/ticket$":
                        continue  # mounted outside the OpenAPI schema
                    dead.append((method, pattern.pattern))
        self.assertEqual(dead, [])


class GuestAppCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        guests.set_challenge_store(guests.GuestChallengeStore())
        guests.get_challenge_store()._redis = lambda: None
        self._app = create_app()

    async def asyncTearDown(self):
        guests.set_challenge_store(None)
        if getattr(self._app, "_engine", None) is not None:
            await self._app._engine.dispose()

    async def _base_url(self):
        async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
            return await guests.instance_base_url(s)

    async def _sign_in(self, ac, key=None, base_url=None, tamper=False):
        key = key or Ed25519PrivateKey.generate()
        public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        resp = await ac.post("/guest/challenge")
        self.assertEqual(resp.status_code, 200, resp.text)
        challenge = resp.json()["challenge"]
        self.assertEqual(resp.json()["expires_in"], 60)
        message = guests.signed_message(base_url or await self._base_url(), challenge)
        signature = key.sign(message)
        if tamper:
            signature = bytes([signature[0] ^ 1]) + signature[1:]
        body = {
            "device_key": guests.b64url_encode(public),
            "challenge": challenge,
            "signature": guests.b64url_encode(signature),
        }
        return key, body, await ac.post("/guest/login", json=body)

    async def _register(self, ac, admin=False):
        fake = gen_user()
        username = f"{fake.username[:20]}_{uuid4().hex[:8]}"
        reg = await ac.post(
            "/user/register",
            json={
                "username": username,
                "password": fake.password,
                "verify_password": fake.password,
                "name": fake.name,
                "email": f"{uuid4().hex[:8]}_{fake.email}",
                "add_user_to_default_group": True,
            },
        )
        self.assertEqual(reg.status_code, 200, reg.text)
        uid = reg.json()["id"]
        if admin:
            async with get_session(self._app._engine) as session:
                await make_user_admin(session, uid)
        login = await ac.post(
            "/user/login", json={"username": username, "password": fake.password}
        )
        self.assertEqual(login.status_code, 200, login.text)
        return uid, username, fake.password, login.json()["token"]

    async def _set(self, key, value):
        async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
            with _as_root(s):
                await set_setting(s, "guests", key, value)


class TestGuestSignIn(GuestAppCase):
    async def test_sign_in_and_the_same_key_is_the_same_guest(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                key, _, resp = await self._sign_in(ac)
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                user = body["user"]
                self.assertTrue(user["is_guest"])
                self.assertNotIn("guest_key", user)
                self.assertRegex(user["username"], r"^guest-[0-9a-f]{12}$")
                self.assertEqual(user["email"], user["username"] + "@guest.invalid")

                _, _, again = await self._sign_in(ac, key=key)
                self.assertEqual(again.status_code, 200, again.text)
                self.assertEqual(again.json()["user"]["id"], user["id"])

                me = await ac.get("/user/", headers=_bearer(body["token"]))
                self.assertEqual(me.status_code, 200, me.text)
                self.assertTrue(me.json()["is_guest"])
                self.assertEqual(
                    [g["group_name"] for g in me.json()["groups"]], ["guests"]
                )

            async with get_session(self._app._engine) as s:
                row = await s.get(User, user["id"])
                self.assertTrue(row.is_guest)
                self.assertIsNotNone(row.guest_seen)
                # A guest session lasts at most a day.
                launched = (
                    await s.exec(
                        select(AuthorizedSession).where(
                            AuthorizedSession.uuid == body["session_uuid"]
                        )
                    )
                ).one()
                self.assertLessEqual(
                    launched.expires_time - launched.created_time,
                    timedelta(hours=24),
                )
                gid = await guests.guest_id_for(s, row)
                self.assertEqual(row.username, "guest-" + gid[1:13])
                self.assertEqual(row.name, "guest-" + gid[1:5])

    async def test_refusals(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                # Signed over another instance's URL.
                _, _, other = await self._sign_in(ac, base_url="https://elsewhere.test")
                self.assertEqual(other.status_code, 401, other.text)
                self.assertIn("GuestLoginRefused", other.text)
                # A bad signature.
                _, _, bad = await self._sign_in(ac, tamper=True)
                self.assertEqual(bad.status_code, 401, bad.text)
                # A reused challenge, even with a good signature.
                _, body, good = await self._sign_in(ac)
                self.assertEqual(good.status_code, 200, good.text)
                reused = await ac.post("/guest/login", json=body)
                self.assertEqual(reused.status_code, 401, reused.text)
                # A malformed key.
                body["device_key"] = "AAAA"
                malformed = await ac.post("/guest/login", json=body)
                self.assertEqual(malformed.status_code, 401, malformed.text)

    async def test_a_guest_can_not_sign_in_with_a_password(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, _, resp = await self._sign_in(ac)
                username = resp.json()["user"]["username"]
                login = await ac.post(
                    "/user/login", json={"username": username, "password": "!guest"}
                )
                self.assertEqual(login.status_code, 400, login.text)
                self.assertIn("InvalidCredentials", login.text)

    async def test_guests_off(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._set("enabled", "false")
            async with get_client(manager.app) as ac:
                resp = await ac.post("/guest/challenge")
                self.assertEqual(resp.status_code, 403, resp.text)
                self.assertIn("GuestsDisabled", resp.text)


class TestGuestCreateLimit(GuestAppCase):
    async def test_new_guests_per_address_are_limited(self):
        from unittest.mock import patch

        from txwtf.core import ratelimit as rl

        rl.reset_state()
        rl.configure_policies({"guest_create": rl.RatePolicy("guest_create", 2, 3600)})
        self.addCleanup(rl.reset_policies)
        self.addCleanup(rl.reset_state)
        with patch.dict("os.environ", {"TXWTF_RATE_LIMIT_ENABLED": "1"}):
            async with LifespanManager(self._app, startup_timeout=60) as manager:
                async with get_client(manager.app) as ac:
                    key, _, first = await self._sign_in(ac)
                    self.assertEqual(first.status_code, 200, first.text)
                    _, _, second = await self._sign_in(ac)
                    self.assertEqual(second.status_code, 200, second.text)
                    _, _, third = await self._sign_in(ac)
                    self.assertEqual(third.status_code, 429, third.text)
                    # A returning guest makes no row, so it isn't charged.
                    _, _, again = await self._sign_in(ac, key=key)
                    self.assertEqual(again.status_code, 200, again.text)


class TestGuestRouteAccess(GuestAppCase):
    async def test_a_guest_is_refused_on_an_account_route(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                uid, _, _, _ = await self._register(ac)
                _, _, resp = await self._sign_in(ac)
                headers = _bearer(resp.json()["token"])

                for method, path, kwargs in (
                    ("GET", "/user/list", {}),
                    ("POST", "/social/posts", {"json": {"content": "hi"}}),
                    ("GET", "/social/timeline/home", {}),
                    ("GET", "/bank/accounts", {}),
                    ("POST", "/guest/merge", {"json": {"guest_token": "x"}}),
                ):
                    r = await ac.request(method, path, headers=headers, **kwargs)
                    self.assertEqual(r.status_code, 403, (path, r.text))
                    self.assertIn("GuestNotAllowed", r.text, path)

                # The routes made for guests work.
                conv = await ac.post(
                    "/social/dm/conversations",
                    params={"other_user_id": uid},
                    headers=headers,
                )
                self.assertEqual(conv.status_code, 200, conv.text)
                sent = await ac.post(
                    f"/social/dm/conversations/{conv.json()['id']}/messages",
                    json={"content": "hello from a guest"},
                    headers=headers,
                )
                self.assertEqual(sent.status_code, 200, sent.text)
                block = await ac.post(f"/social/block/{uid}", headers=headers)
                self.assertEqual(block.status_code, 200, block.text)
                listed = await ac.get("/social/dm/conversations", headers=headers)
                self.assertEqual(listed.status_code, 200, listed.text)


class TestHubGuests(GuestAppCase):
    async def test_hub_login_needs_the_code_and_keys_by_client_id(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                # The first account is the instance's admin; the hub's
                # service account holds GuestLoginAsHub through that.
                _, _, _, hub = await self._register(ac, admin=True)
                _, _, _, plain = await self._register(ac)
                refused = await ac.post(
                    "/guest/login/hub",
                    json={"client_id": "nmdc-alice"},
                    headers=_bearer(plain),
                )
                self.assertIn(refused.status_code, (401, 403), refused.text)

                first = await ac.post(
                    "/guest/login/hub",
                    json={"client_id": "nmdc-alice"},
                    headers=_bearer(hub),
                )
                self.assertEqual(first.status_code, 200, first.text)
                again = await ac.post(
                    "/guest/login/hub",
                    json={"client_id": "nmdc-alice"},
                    headers=_bearer(hub),
                )
                self.assertEqual(again.json()["user"]["id"], first.json()["user"]["id"])
                other = await ac.post(
                    "/guest/login/hub",
                    json={"client_id": "nmdc-bob"},
                    headers=_bearer(hub),
                )
                self.assertNotEqual(
                    other.json()["user"]["id"], first.json()["user"]["id"]
                )
                bad = await ac.post(
                    "/guest/login/hub",
                    json={"client_id": "no spaces"},
                    headers=_bearer(hub),
                )
                self.assertEqual(bad.status_code, 400, bad.text)

            async with get_session(self._app._engine) as s:
                row = await s.get(User, first.json()["user"]["id"])
                self.assertEqual(row.guest_key, "hub:nmdc-alice")


class TestGuestMerge(GuestAppCase):
    async def _conversation(self, ac, token, other):
        resp = await ac.post(
            "/social/dm/conversations",
            params={"other_user_id": other},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["id"]

    async def _send(self, ac, token, conv, text):
        resp = await ac.post(
            f"/social/dm/conversations/{conv}/messages",
            json={"content": text},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    async def test_merge_moves_conversations_and_blocks(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, a_name, a_pw, a_token = await self._register(ac)
                b_id, _, _, b_token = await self._register(ac)
                c_id, _, _, c_token = await self._register(ac)
                d_id, _, _, _ = await self._register(ac)
                _, _, resp = await self._sign_in(ac)
                guest = resp.json()["user"]
                g_token = resp.json()["token"]

                # The guest talks to B (A already has a conversation with B),
                # to C (A has none) and to A, blocks D, and is in a group B
                # made.
                ab = await self._conversation(ac, a_token, b_id)
                await self._send(ac, a_token, ab, "a to b")
                gb = await self._conversation(ac, g_token, b_id)
                await self._send(ac, g_token, gb, "guest to b")
                await self._send(ac, b_token, gb, "b to guest")
                gc = await self._conversation(ac, g_token, c_id)
                await self._send(ac, g_token, gc, "guest to c")
                ga = await self._conversation(ac, g_token, a_id)
                await self._send(ac, g_token, ga, "guest to its own account")
                r = await ac.post(f"/social/block/{d_id}", headers=_bearer(g_token))
                self.assertEqual(r.status_code, 200, r.text)
                group = await ac.post(
                    "/social/dm/conversations/group",
                    json={"participant_ids": [c_id, guest["id"]], "name": "g"},
                    headers=_bearer(b_token),
                )
                self.assertEqual(group.status_code, 200, group.text)
                grp = group.json()["id"]
                await self._send(ac, g_token, grp, "guest in the group")

                # Signing in with the guest's token offers the merge.
                login = await ac.post(
                    "/user/login",
                    json={"username": a_name, "password": a_pw, "guest_token": g_token},
                )
                self.assertEqual(login.status_code, 200, login.text)
                offer = login.json()["guest_merge"]
                self.assertEqual(offer["guest"]["id"], guest["id"])
                self.assertEqual(offer["conversations"], 4)
                self.assertEqual(offer["blocks"], 1)
                a_token = login.json()["token"]

                # Both sessions are needed: a dead guest token does nothing.
                bogus = await ac.post(
                    "/guest/merge",
                    json={"guest_token": "not-a-token"},
                    headers=_bearer(a_token),
                )
                self.assertEqual(bogus.status_code, 401, bogus.text)

                merged = await ac.post(
                    "/guest/merge",
                    json={"guest_token": g_token},
                    headers=_bearer(a_token),
                )
                self.assertEqual(merged.status_code, 200, merged.text)
                self.assertEqual(merged.json()["blocks"], 1)

                # The guest is gone, and so is its session.
                dead = await ac.get("/user/", headers=_bearer(g_token))
                self.assertEqual(dead.status_code, 401, dead.text)

            async with get_session(self._app._engine) as s:
                self.assertIsNone(await s.get(User, guest["id"]))
                # B's messages with the guest are in A's conversation with B.
                texts = {
                    m.content: m.sender_id
                    for m in (
                        await s.exec(
                            select(DirectMessage).where(
                                DirectMessage.conversation_id == ab
                            )
                        )
                    ).all()
                }
                self.assertEqual(texts.get("guest to b"), a_id)
                self.assertEqual(texts.get("b to guest"), b_id)
                self.assertIsNone(await s.get(Conversation, gb))
                # The conversation with C is A's now.
                conv = await s.get(Conversation, gc)
                self.assertEqual(
                    {conv.participant_1_id, conv.participant_2_id}, {a_id, c_id}
                )
                # The one with A itself is gone.
                self.assertIsNone(await s.get(Conversation, ga))
                # A is in the group in the guest's place.
                members = (
                    await s.exec(
                        select(ConversationParticipant.user_id).where(
                            ConversationParticipant.conversation_id == grp
                        )
                    )
                ).all()
                self.assertIn(a_id, members)
                self.assertNotIn(guest["id"], members)
                blocks = (
                    await s.exec(
                        select(UserBlock.blocked_id).where(UserBlock.blocker_id == a_id)
                    )
                ).all()
                self.assertEqual(list(blocks), [d_id])

    async def test_no_offer_when_merging_is_off(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, a_name, a_pw, a_token = await self._register(ac)
                _, _, resp = await self._sign_in(ac)
                g_token = resp.json()["token"]
                await self._set("offer_merge_on_signin", "false")
                login = await ac.post(
                    "/user/login",
                    json={"username": a_name, "password": a_pw, "guest_token": g_token},
                )
                self.assertEqual(login.status_code, 200, login.text)
                self.assertIsNone(login.json().get("guest_merge"))
                merged = await ac.post(
                    "/guest/merge",
                    json={"guest_token": g_token},
                    headers=_bearer(a_token),
                )
                self.assertEqual(merged.status_code, 403, merged.text)
                # The guest stays.
                me = await ac.get("/user/", headers=_bearer(g_token))
                self.assertEqual(me.status_code, 200, me.text)


class TestIdleGuests(GuestAppCase):
    async def test_the_idle_job_removes_only_idle_guests(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                b_id, _, _, b_token = await self._register(ac)
                _, _, old = await self._sign_in(ac)
                _, _, fresh = await self._sign_in(ac)
                old_id = old.json()["user"]["id"]
                fresh_id = fresh.json()["user"]["id"]
                conv = await ac.post(
                    "/social/dm/conversations",
                    params={"other_user_id": b_id},
                    headers=_bearer(old.json()["token"]),
                )
                conv_id = conv.json()["id"]
                await ac.post(
                    f"/social/dm/conversations/{conv_id}/messages",
                    json={"content": "soon gone"},
                    headers=_bearer(old.json()["token"]),
                )
                await ac.post(f"/social/block/{old_id}", headers=_bearer(b_token))

            long_ago = datetime.now(timezone.utc) - timedelta(days=31)
            async with get_session(self._app._engine) as s:
                for uid in (old_id, b_id):
                    row = await s.get(User, uid)
                    row.guest_seen = long_ago
                    row.last_activity = long_ago
                    s.add(row)
                await s.commit()

            async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
                removed = await guests.remove_idle_guests(s)
            self.assertEqual(removed, 1)

            async with get_session(self._app._engine) as s:
                self.assertIsNone(await s.get(User, old_id))
                self.assertIsNotNone(await s.get(User, fresh_id))
                self.assertIsNotNone(await s.get(User, b_id))
                self.assertIsNone(await s.get(Conversation, conv_id))
                for model, column in (
                    (AuthorizedSession, AuthorizedSession.user_id),
                    (GroupAssociation, GroupAssociation.user_id),
                    (UserBlock, UserBlock.blocked_id),
                    (DirectMessage, DirectMessage.sender_id),
                ):
                    rows = (await s.exec(select(model).where(column == old_id))).all()
                    self.assertEqual(rows, [], model.__name__)

    async def test_remove_guest_refuses_an_account(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                uid, _, _, _ = await self._register(ac)
        async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
            self.assertFalse(await guests.remove_guest(s, uid))
            self.assertIsNotNone(await s.get(User, uid))


if __name__ == "__main__":
    unittest.main()
