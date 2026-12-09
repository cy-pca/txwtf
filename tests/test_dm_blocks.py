"""
Blocks on DMs, dms.guests and the call policy row (C1b of
docs/roadmap/CALLS_AND_GUESTS.md).

A block stops the blocked user from starting a conversation with, or sending a
DM to, the user who blocked them; existing conversations stay, read-only for
the blocked side. Blocks among a group's members don't stop anyone sending
there. A guest starts a 1:1 DM only with someone whose ``dms.guests`` allows
it, can be added to a group DM, and can't create one.
"""

import unittest

from asgi_lifespan import LifespanManager
from sqlmodel import select

from tests.test_guests import GuestAppCase, _bearer, get_client
from txwtf.core import e2ee_dm, guests, social
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.errors import SocialError
from txwtf.core.model import CallPolicy, ConversationParticipant, User


class DMBlockCase(GuestAppCase):
    async def _conversation(self, ac, token, other, expect=200):
        resp = await ac.post(
            "/social/dm/conversations",
            params={"other_user_id": other},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, expect, resp.text)
        return resp.json().get("id")

    async def _send(self, ac, token, conv, expect=200):
        resp = await ac.post(
            f"/social/dm/conversations/{conv}/messages",
            json={"content": "hello"},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, expect, resp.text)
        return resp

    async def _block(self, ac, token, other):
        resp = await ac.post(f"/social/block/{other}", headers=_bearer(token))
        self.assertEqual(resp.status_code, 200, resp.text)


class TestBlocksOnDMs(DMBlockCase):
    async def test_a_block_stops_new_conversations_and_sending(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                c_id, _, _, c = await self._register(ac)
                existing = await self._conversation(ac, b, a_id)
                await self._send(ac, b, existing)

                await self._block(ac, a, b_id)
                # B can't send in the old one...
                refused = await ac.post(
                    "/social/dm/conversations",
                    params={"other_user_id": a_id},
                    headers=_bearer(b),
                )
                # The old conversation is returned (it stays readable)...
                self.assertEqual(refused.status_code, 200, refused.text)
                self.assertEqual(refused.json()["id"], existing)
                sent = await self._send(ac, b, existing, expect=403)
                self.assertIn("ConversationAccessDenied", sent.text)
                # ...but can still read it, and A can still send.
                read = await ac.get(
                    f"/social/dm/conversations/{existing}/messages",
                    headers=_bearer(b),
                )
                self.assertEqual(read.status_code, 200, read.text)
                await self._send(ac, a, existing)

                # With no conversation yet, a block refuses starting one.
                d_id, _, _, d = await self._register(ac)
                await self._block(ac, d, b_id)
                new = await ac.post(
                    "/social/dm/conversations",
                    params={"other_user_id": d_id},
                    headers=_bearer(b),
                )
                self.assertEqual(new.status_code, 403, new.text)

    async def test_a_blocked_user_can_not_react_either(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                conv = await self._conversation(ac, b, a_id)
                sent = await self._send(ac, a, conv)
                message_id = sent.json()["id"]
                ok = await ac.post(
                    f"/social/dm/messages/{message_id}/reactions",
                    json={"emoji": "heart"},
                    headers=_bearer(b),
                )
                self.assertEqual(ok.status_code, 200, ok.text)
                await self._block(ac, a, b_id)
                refused = await ac.post(
                    f"/social/dm/messages/{message_id}/reactions",
                    json={"emoji": "thumbsup"},
                    headers=_bearer(b),
                )
                self.assertEqual(refused.status_code, 403, refused.text)
                # A still reacts to B's messages.
                theirs = await self._send(ac, a, conv)
                mine = await ac.post(
                    f"/social/dm/messages/{theirs.json()['id']}/reactions",
                    json={"emoji": "heart"},
                    headers=_bearer(a),
                )
                self.assertEqual(mine.status_code, 200, mine.text)

    async def test_groups_skip_those_who_blocked_the_adder(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                c_id, _, _, c = await self._register(ac)
                await self._block(ac, a, b_id)
                group = await ac.post(
                    "/social/dm/conversations/group",
                    json={"participant_ids": [a_id, c_id], "name": "g"},
                    headers=_bearer(b),
                )
                self.assertEqual(group.status_code, 200, group.text)
                grp = group.json()["id"]
                added = await ac.post(
                    f"/social/dm/conversations/{grp}/participants",
                    json={"user_ids": [a_id]},
                    headers=_bearer(b),
                )
                self.assertIn(added.status_code, (200, 201), added.text)
                async with get_session(self._app._engine) as s:
                    members = set(
                        (
                            await s.exec(
                                select(ConversationParticipant.user_id).where(
                                    ConversationParticipant.conversation_id == grp,
                                    ConversationParticipant.left_at == None,  # noqa
                                )
                            )
                        ).all()
                    )
                self.assertEqual(members, {b_id, c_id})

                # Blocks among a group's members don't stop sending there.
                await self._block(ac, c, b_id)
                await self._send(ac, b, grp)

    async def test_an_encrypted_send_is_refused_too(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                conv = await self._conversation(ac, b, a_id)
                await self._block(ac, a, b_id)
        async with get_session(self._app._engine, user_id=b_id) as s:
            with self.assertRaises(SocialError):
                await e2ee_dm.send_encrypted_message(
                    s,
                    conv,
                    b_id,
                    ciphertext="x",
                    recipient_keys=[
                        {"recipient": a_id, "wrapped_key": "k", "header": "h"}
                    ],
                )


class TestGuestsAndDMs(DMBlockCase):
    async def test_dms_guests_and_group_rules(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                c_id, _, _, c = await self._register(ac)
                _, _, signed = await self._sign_in(ac)
                g_id, g = signed.json()["user"]["id"], signed.json()["token"]

                closed = await ac.put(
                    "/calls/policy",
                    json={"dms": {"guests": "block"}},
                    headers=_bearer(a),
                )
                self.assertEqual(closed.status_code, 200, closed.text)
                self.assertEqual(closed.json()["dms"], {"guests": "block"})
                refused = await self._conversation(ac, g, a_id, expect=403)
                self.assertIsNone(refused)
                await self._conversation(ac, g, c_id)
                # An account may still start one with the guest.
                await self._conversation(ac, a, g_id)

                # A guest can't create a group DM, but can be added to one.
                group = await ac.post(
                    "/social/dm/conversations/group",
                    json={"participant_ids": [c_id], "name": "g"},
                    headers=_bearer(g),
                )
                self.assertEqual(group.status_code, 403, group.text)
                group = await ac.post(
                    "/social/dm/conversations/group",
                    json={"participant_ids": [c_id, g_id], "name": "g"},
                    headers=_bearer(a),
                )
                self.assertEqual(group.status_code, 200, group.text)
                await self._send(ac, g, group.json()["id"])

        # The core refuses a guest's group as well, whatever the route.
        async with get_session(self._app._engine, user_id=g_id) as s:
            with self.assertRaises(SocialError) as caught:
                await social.create_group_conversation(s, g_id, [c_id])
            self.assertEqual(caught.exception.args[0].name, "GuestNotAllowed")


class TestCallPolicyRoute(DMBlockCase):
    async def test_read_and_set(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, _, _, a = await self._register(ac)
                got = await ac.get("/calls/policy", headers=_bearer(a))
                self.assertEqual(got.status_code, 200, got.text)
                self.assertEqual(
                    got.json(),
                    {
                        "from": "everyone",
                        "anonymous": "allow",
                        "countries_mode": "off",
                        "countries": [],
                        "in_call": "mutuals",
                        "dms": {"guests": "allow"},
                    },
                )
                put = await ac.put(
                    "/calls/policy",
                    json={
                        "from": "contacts",
                        "countries_mode": "deny",
                        "countries": ["fr", "DE", "fr"],
                    },
                    headers=_bearer(a),
                )
                self.assertEqual(put.status_code, 200, put.text)
                self.assertEqual(put.json()["from"], "contacts")
                self.assertEqual(put.json()["countries"], ["DE", "FR"])
                self.assertEqual(put.json()["in_call"], "mutuals")
                for bad in (
                    {"from": "nobody"},
                    {"in_call": "hidden"},
                    {"countries": ["ZZ"]},
                    {"countries": ["France"]},
                    {"countries": ["QQ"]},  # well formed, but not assigned
                    {"countries": ["AA"] * 251},
                    {"dms": {"guests": "maybe"}},
                ):
                    r = await ac.put("/calls/policy", json=bad, headers=_bearer(a))
                    self.assertIn(r.status_code, (400, 422), (bad, r.text))
                self.assertEqual(
                    (await ac.get("/calls/policy", headers=_bearer(a))).json()["from"],
                    "contacts",
                )
                # A guest sets its own.
                _, _, signed = await self._sign_in(ac)
                mine = await ac.put(
                    "/calls/policy",
                    json={"anonymous": "block"},
                    headers=_bearer(signed.json()["token"]),
                )
                self.assertEqual(mine.status_code, 200, mine.text)

    async def test_the_country_cap_and_a_racing_first_put(self):
        from txwtf.core import call_policy

        everything = sorted(call_policy.ASSIGNED_COUNTRIES)
        self.assertEqual(len(everything), 250)
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                r = await ac.put(
                    "/calls/policy",
                    json={"countries_mode": "allow", "countries": everything},
                    headers=_bearer(a),
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(len(r.json()["countries"]), 250)
        # Another request made the row between this one's read and write.
        from sqlalchemy import delete

        async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
            await s.exec(delete(CallPolicy).where(CallPolicy.user_id == a_id))
            await s.commit()
        real = call_policy.get_call_policy
        calls = {"n": 0}

        async def racing(session, user_id):
            calls["n"] += 1
            if calls["n"] == 1:
                async with get_session(
                    self._app._engine, user_id=SYSTEM_USER_ID
                ) as other:
                    other.add(CallPolicy(user_id=user_id, in_call="busy"))
                    await other.commit()
                return None
            return await real(session, user_id)

        from unittest.mock import patch

        with patch.object(call_policy, "get_call_policy", racing):
            async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
                policy = await call_policy.set_call_policy(
                    s, a_id, {"dms": {"guests": "block"}}
                )
        self.assertEqual(policy.dms_guests, "block")
        self.assertEqual(policy.in_call, "busy")

    async def test_merge_moves_the_policy(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, _ = await self._register(ac)
                _, _, signed = await self._sign_in(ac)
                g_id, g = signed.json()["user"]["id"], signed.json()["token"]
                await ac.put(
                    "/calls/policy", json={"in_call": "busy"}, headers=_bearer(g)
                )
        async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
            guest = await s.get(User, g_id)
            account = await s.get(User, a_id)
            moved = await guests.merge_guest(s, guest, account)
            self.assertTrue(moved["policy"])
            policy = await s.get(CallPolicy, a_id)
            self.assertEqual(policy.in_call, "busy")
            self.assertIsNone(await s.get(CallPolicy, g_id))


if __name__ == "__main__":
    unittest.main()
