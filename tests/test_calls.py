"""
Call signalling (C1c of docs/roadmap/CALLS_AND_GUESTS.md).

Ring, accept on one device and ``answered_elsewhere`` on the other, decline,
the ring timeout (missed, then ``no_answer``), busy, ``CallFull`` in a group of
ten, leaving down to one member, ``blocked_present``, and ``in_call`` seen by a
mutual follow but not by others, or as busy. Events are captured where
``emit_event`` publishes them.
"""

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import jwt
from asgi_lifespan import LifespanManager

from tests.test_call_tokens import VECTOR_DK
from tests.test_guests import GuestAppCase, _bearer, get_client
from txwtf.core import call_presence, calls, set_setting
from txwtf.core import events as events_mod
from txwtf.core import federation as fed
from txwtf.core.content_retention import _as_root
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import Call, CallMember

RELAY = "wss://txwtf.test/relay"


class CallCase(GuestAppCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.events = []

        async def capture(event):
            self.events.append(event)

        patcher = patch.object(events_mod, "emit_event", capture)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _calls_on(self, **extra):
        async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
            await fed.set_local_domain(s, "txwtf.test")
            with _as_root(s):
                await set_setting(s, "calls", "relay_url", RELAY)
                for key, value in extra.items():
                    await set_setting(s, "calls", key, str(value))

    def _sent(self, event_type, user_id=None):
        return [
            e
            for e in self.events
            if e.event_type == event_type
            and (user_id is None or e.target_user_ids == [user_id])
        ]

    async def _users(self, ac, n):
        return [await self._register(ac) for _ in range(n)]

    async def _dm(self, ac, token, other):
        resp = await ac.post(
            "/social/dm/conversations",
            params={"other_user_id": other},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["id"]

    async def _group(self, ac, token, others):
        resp = await ac.post(
            "/social/dm/conversations/group",
            json={"participant_ids": others, "name": "g"},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["id"]

    async def _start(self, ac, token, conv, video=False, expect=200):
        resp = await ac.post(
            "/calls",
            json={"conversation_id": conv, "video": video},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, expect, resp.text)
        return resp.json()

    async def _accept(self, ac, token, call_id, media="audio", expect=200):
        resp = await ac.post(
            f"/calls/{call_id}/accept",
            json={"device_key": VECTOR_DK, "media": media},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, expect, resp.text)
        return resp.json()

    async def _login_again(self, ac, username, password):
        resp = await ac.post(
            "/user/login", json={"username": username, "password": password}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()


class TestRinging(CallCase):
    async def test_ring_accept_and_answered_elsewhere(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                (a_id, a_name, _, a), (b_id, b_name, b_pw, b) = await self._users(ac, 2)
                second = await self._login_again(ac, b_name, b_pw)
                conv = await self._dm(ac, a, b_id)

                call = await self._start(ac, a, conv, video=True)
                self.assertTrue(call["created"])
                self.assertEqual(call["state"], "ringing")
                ringing = self._sent("call.ringing", b_id)
                self.assertEqual(len(ringing), 1)
                data = ringing[0].data
                self.assertEqual(data["call"], call["id"])
                self.assertEqual(data["conversation"], conv)
                self.assertEqual(data["from"]["id"], a_id)
                # the display name may be null; the username is always there
                self.assertEqual(data["from"]["username"], a_name)
                self.assertEqual(
                    {m["id"]: m["username"] for m in data["members"]}[a_id], a_name
                )
                self.assertTrue(data["video"])
                self.assertFalse(data["group"])
                self.assertEqual(data["expires_in"], 45)
                self.assertFalse(data["blocked_present"])
                self.assertEqual(ringing[0].channel, f"events.user.{b_id}")
                self.assertEqual(ringing[0].category, events_mod.EventCategory.CALL)
                self.assertEqual(self._sent("call.ringing", a_id), [])

                # Starting again returns the live call.
                again = await self._start(ac, b, conv)
                self.assertEqual(again["id"], call["id"])
                self.assertFalse(again["created"])

                accepted = await self._accept(
                    ac, second["token"], call["id"], media="video"
                )
                self.assertEqual(accepted["relay_url"], RELAY)
                keys = (await ac.get("/calls/keys")).json()["keys"]
                header = jwt.get_unverified_header(accepted["token"])
                jwk = next(k for k in keys if k["kid"] == header["kid"])
                claims = jwt.decode(
                    accepted["token"],
                    jwt.PyJWK(jwk).key,
                    algorithms=["EdDSA"],
                    audience=RELAY,
                    issuer="https://txwtf.test",
                )
                self.assertEqual(claims["call"], call["id"])
                self.assertEqual(claims["sub"], str(b_id))
                self.assertEqual(claims["media"], "video")
                self.assertEqual(claims["dk"], VECTOR_DK)
                self.assertEqual(claims["max"], 8)

                elsewhere = self._sent("call.answered_elsewhere", b_id)
                self.assertEqual(len(elsewhere), 1)
                self.assertEqual(elsewhere[0].data["state"], "accepted")
                self.assertEqual(elsewhere[0].data["session"], second["session_uuid"])
                updated = self._sent("call.updated", a_id)
                self.assertEqual(updated[-1].data["state"], "active")

                live = await ac.get("/calls", params={"live": 1}, headers=_bearer(b))
                self.assertEqual([c["id"] for c in live.json()["calls"]], [call["id"]])
                # The caller gets a token through /token.
                tok = await ac.post(
                    f"/calls/{call['id']}/token",
                    json={"device_key": VECTOR_DK},
                    headers=_bearer(a),
                )
                self.assertEqual(tok.status_code, 200, tok.text)

                # Leaving down to one member ends it.
                left = await ac.post(f"/calls/{call['id']}/leave", headers=_bearer(b))
                self.assertEqual(left.status_code, 200, left.text)
                self.assertEqual(left.json()["state"], "ended")
                self.assertEqual(left.json()["end_reason"], "hangup")
                ended = self._sent("call.ended", a_id)
                self.assertEqual(
                    ended[-1].data, {"call": call["id"], "reason": "hangup"}
                )
                gone = await ac.post(
                    f"/calls/{call['id']}/token",
                    json={"device_key": VECTOR_DK},
                    headers=_bearer(a),
                )
                self.assertEqual(gone.status_code, 409, gone.text)

    async def test_decline_and_refusals(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                (a_id, _, _, a), (b_id, _, _, b), (c_id, _, _, c) = await self._users(
                    ac, 3
                )
                conv = await self._dm(ac, a, b_id)
                # No relay set: calls are off.
                off = await self._start(ac, a, conv, expect=403)
                self.assertIn("CallUnavailable", json.dumps(off))
                config = (await ac.get("/calls/config")).json()
                self.assertFalse(config["enabled"])

                await self._calls_on()
                config = (await ac.get("/calls/config")).json()
                self.assertEqual(
                    config,
                    {
                        "enabled": True,
                        "allow_anonymous": True,
                        "relay_url": RELAY,
                        "max_members": 8,
                    },
                )
                site = (await ac.get("/social/site-info")).json()
                self.assertEqual(site["calls"], config)

                # Not in the conversation; a block either way.
                await self._start(ac, c, conv, expect=403)
                ac_conv = await self._dm(ac, a, c_id)
                r = await ac.post(f"/social/block/{a_id}", headers=_bearer(c))
                self.assertEqual(r.status_code, 200, r.text)
                await self._start(ac, a, ac_conv, expect=403)
                await self._start(ac, c, ac_conv, expect=403)
                self.assertEqual(self._sent("call.ringing"), [])

                call = await self._start(ac, a, conv)
                other = await ac.get(f"/calls/{call['id']}", headers=_bearer(c))
                self.assertEqual(other.status_code, 404, other.text)
                declined = await ac.post(
                    f"/calls/{call['id']}/decline", headers=_bearer(b)
                )
                self.assertEqual(declined.status_code, 200, declined.text)
                self.assertEqual(declined.json()["state"], "ended")
                self.assertEqual(declined.json()["end_reason"], "declined")
                self.assertEqual(
                    self._sent("call.answered_elsewhere", b_id)[-1].data["state"],
                    "declined",
                )
                self.assertEqual(
                    self._sent("call.ended", a_id)[-1].data["reason"], "declined"
                )

    async def test_missed_then_no_answer_and_busy(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                (a_id, _, _, a), (b_id, _, _, b), (c_id, _, _, c) = await self._users(
                    ac, 3
                )
                ab = await self._dm(ac, a, b_id)
                call = await self._start(ac, a, ab)
                async with get_session(self._app._engine) as s:
                    # Not yet: 30 s in.
                    early = datetime.now(timezone.utc) + timedelta(seconds=30)
                    self.assertEqual((await calls.sweep(s, early))["missed"], 0)
                    late = datetime.now(timezone.utc) + timedelta(seconds=46)
                    swept = await calls.sweep(s, late)
                self.assertEqual(swept, {"missed": 1, "ended": 1})
                view = (await ac.get(f"/calls/{call['id']}", headers=_bearer(a))).json()
                self.assertEqual(view["state"], "ended")
                self.assertEqual(view["end_reason"], "no_answer")
                self.assertEqual(
                    [m["state"] for m in view["members"] if m["id"] == b_id], ["missed"]
                )

                # B in a call with A; C rings B: B is busy and isn't rung.
                call = await self._start(ac, a, ab)
                await self._accept(ac, b, call["id"])
                bc = await self._dm(ac, c, b_id)
                self.events.clear()
                busy = await self._start(ac, c, bc)
                self.assertEqual(self._sent("call.ringing"), [])
                self.assertEqual(busy["state"], "ended")
                async with get_session(self._app._engine) as s:
                    member = await calls.member(s, busy["id"], b_id)
                self.assertEqual(member.state, "busy")
                # A caller in a call can't start another (409 CallBusy).
                ac_conv = await self._dm(ac, a, c_id)
                again = await self._start(ac, a, ac_conv, expect=409)
                self.assertIn("CallBusy", json.dumps(again))


class TestGroupCalls(CallCase):
    async def test_call_full_in_a_group_of_ten_and_leaving(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                users = await self._users(ac, 10)
                a_id, _, _, a = users[0]
                grp = await self._group(ac, a, [u[0] for u in users[1:]])
                call = await self._start(ac, a, grp)
                self.assertEqual(len(self._sent("call.ringing")), 9)
                for _, _, _, token in users[1:8]:
                    await self._accept(ac, token, call["id"])
                full = await self._accept(ac, users[8][3], call["id"], expect=409)
                self.assertIn("CallFull", json.dumps(full))
                # A group call goes on while two or more are in it.
                for _, _, _, token in users[1:7]:
                    r = await ac.post(
                        f"/calls/{call['id']}/leave", headers=_bearer(token)
                    )
                    self.assertEqual(r.json()["state"], "active", r.text)
                r = await ac.post(
                    f"/calls/{call['id']}/leave", headers=_bearer(users[7][3])
                )
                # Two members still ringing keep it alive with the caller.
                self.assertEqual(r.json()["state"], "active", r.text)
                for _, _, _, token in users[8:]:
                    await ac.post(
                        f"/calls/{call['id']}/decline", headers=_bearer(token)
                    )
                view = (await ac.get(f"/calls/{call['id']}", headers=_bearer(a))).json()
                self.assertEqual(view["state"], "ended")
                self.assertEqual(view["end_reason"], "hangup")

    async def test_blocked_present(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                (a_id, _, _, a), (b_id, _, _, b), (c_id, _, _, c) = await self._users(
                    ac, 3
                )
                grp = await self._group(ac, a, [b_id, c_id])
                r = await ac.post(f"/social/block/{c_id}", headers=_bearer(b))
                self.assertEqual(r.status_code, 200, r.text)
                await self._start(ac, a, grp)
                self.assertTrue(
                    self._sent("call.ringing", b_id)[0].data["blocked_present"]
                )
                self.assertFalse(
                    self._sent("call.ringing", c_id)[0].data["blocked_present"]
                )

    async def test_blocked_present_when_a_member_joins_late(self):
        # Each recipient's own: the newcomer is warned of whom it blocked, and
        # whoever blocked the newcomer is warned of it. Neither is refused.
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                users = await self._users(ac, 4)
                (a_id, _, _, a), (b_id, _, _, b), (c_id, _, _, c), (d_id, _, _, d) = (
                    users
                )
                grp = await self._group(ac, a, [b_id, c_id, d_id])
                # B (in the call) blocked C; D (joining late) blocked B
                for blocker, blocked in ((b, c_id), (d, b_id)):
                    r = await ac.post(
                        f"/social/block/{blocked}", headers=_bearer(blocker)
                    )
                    self.assertEqual(r.status_code, 200, r.text)
                call = await self._start(ac, a, grp)
                await self._accept(ac, b, call["id"])
                for token in (c, d):
                    r = await ac.post(
                        f"/calls/{call['id']}/decline", headers=_bearer(token)
                    )
                    self.assertEqual(r.status_code, 200, r.text)
                # an update that adds nobody says nothing of blocks
                self.assertTrue(self._sent("call.updated", a_id))
                self.assertNotIn(
                    "blocked_present", self._sent("call.updated", a_id)[-1].data
                )

                # C asks to join again (rung again): B, who blocked C, is told
                self.events.clear()
                again = await self._start(ac, c, grp)
                self.assertEqual(again["id"], call["id"])
                told = {
                    u: self._sent("call.updated", u)[-1].data["blocked_present"]
                    for u in (a_id, b_id, c_id)
                }
                self.assertEqual(told, {a_id: False, b_id: True, c_id: False})
                await self._accept(ac, c, call["id"])

                # D accepts straight away: D blocked B, who is in the call
                self.events.clear()
                await self._accept(ac, d, call["id"])
                told = {
                    u: self._sent("call.updated", u)[-1].data["blocked_present"]
                    for u in (a_id, b_id, c_id, d_id)
                }
                # B blocked C (still in it), so B's stays true
                self.assertEqual(
                    told, {a_id: False, b_id: True, c_id: False, d_id: True}
                )
                # nobody was refused
                states = {
                    m["id"]: m["state"]
                    for m in self._sent("call.updated", a_id)[-1].data["members"]
                }
                self.assertEqual(states[c_id], "accepted")
                self.assertEqual(states[d_id], "accepted")


class TestInCall(CallCase):
    async def _follow(self, ac, token, other):
        r = await ac.post(
            "/social/follow", json={"user_id": other}, headers=_bearer(token)
        )
        self.assertIn(r.status_code, (200, 201), r.text)

    async def test_mutuals_see_in_a_call_and_busy_hides_it(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                (
                    (a_id, a_name, _, a),
                    (b_id, _, _, b),
                    (c_id, _, _, c),
                    (
                        d_id,
                        _,
                        _,
                        d,
                    ),
                ) = await self._users(ac, 4)
                await self._follow(ac, a, b_id)
                await self._follow(ac, b, a_id)
                await self._follow(ac, c, a_id)  # one way only
                await ac.post("/user/heartbeat", headers=_bearer(a))
                conv = await self._dm(ac, a, d_id)
                call = await self._start(ac, a, conv)
                await self._accept(ac, d, call["id"])
                await call_presence.drain()

                seen = await ac.get(f"/user/{a_name}/status", headers=_bearer(b))
                self.assertTrue(seen.json()["in_call"], seen.text)
                unseen = await ac.get(f"/user/{a_name}/status", headers=_bearer(c))
                self.assertIsNone(unseen.json()["in_call"], unseen.text)
                mine = await ac.get("/user/status", headers=_bearer(a))
                self.assertTrue(mine.json()["in_call"])
                told = self._sent("user.in_call", b_id)
                self.assertTrue(told and told[-1].data["in_call"])
                self.assertEqual(self._sent("user.in_call", c_id), [])
                await ac.post(f"/calls/{call['id']}/leave", headers=_bearer(a))
                await call_presence.drain()
                self.assertFalse(self._sent("user.in_call", b_id)[-1].data["in_call"])

                # With in_call "busy", nobody sees it and the status is busy.
                r = await ac.put(
                    "/calls/policy", json={"in_call": "busy"}, headers=_bearer(a)
                )
                self.assertEqual(r.status_code, 200, r.text)
                await call_presence.drain()
                self.events.clear()
                call = await self._start(ac, a, conv)
                await self._accept(ac, d, call["id"])
                await call_presence.drain()
                seen = await ac.get(f"/user/{a_name}/status", headers=_bearer(b))
                self.assertIsNone(seen.json()["in_call"], seen.text)
                self.assertEqual(seen.json()["status"], "busy")
                self.assertFalse(
                    any(e.data["in_call"] for e in self._sent("user.in_call"))
                )
                # Switching back to mutuals mid-call tells B at once.
                r = await ac.put(
                    "/calls/policy", json={"in_call": "mutuals"}, headers=_bearer(a)
                )
                await call_presence.drain()
                self.assertTrue(self._sent("user.in_call", b_id)[-1].data["in_call"])
                self.assertEqual(
                    self._sent("user.in_call", b_id)[-1].category,
                    events_mod.EventCategory.USER,
                )
                # And an invisible user is never shown in a call.
                r = await ac.put(
                    "/user/status", json={"status": "invisible"}, headers=_bearer(a)
                )
                self.assertEqual(r.status_code, 200, r.text)
                await ac.post(f"/calls/{call['id']}/leave", headers=_bearer(a))
                await call_presence.drain()
                self.events.clear()
                call = await self._start(ac, a, conv)
                await self._accept(ac, d, call["id"])
                await call_presence.drain()
                told = self._sent("user.in_call", b_id)
                self.assertTrue(told and not any(e.data["in_call"] for e in told))
                await ac.post(f"/calls/{call['id']}/leave", headers=_bearer(a))
                await call_presence.drain()
                after = await ac.get(f"/user/{a_name}/status", headers=_bearer(b))
                self.assertNotEqual(after.json()["status"], "busy")


class TestReviewFixes(CallCase):
    async def test_device_key_and_token_rules(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                (a_id, _, _, a), (b_id, b_name, b_pw, b), (c_id, _, _, c) = (
                    await self._users(ac, 3)
                )
                conv = await self._dm(ac, a, b_id)
                call = await self._start(ac, a, conv)
                for bad in ("AAAA", VECTOR_DK + "=", VECTOR_DK[:-1] + "!", "x" * 44):
                    r = await ac.post(
                        f"/calls/{call['id']}/accept",
                        json={"device_key": bad},
                        headers=_bearer(b),
                    )
                    self.assertEqual(r.status_code, 422, (bad, r.text))
                async with get_session(self._app._engine) as s:
                    self.assertEqual(
                        (await calls.member(s, call["id"], b_id)).state, "ringing"
                    )
                # Not a member: no token.
                r = await ac.post(
                    f"/calls/{call['id']}/token",
                    json={"device_key": VECTOR_DK},
                    headers=_bearer(c),
                )
                self.assertEqual(r.status_code, 404, r.text)
                # Accepted on one device: another device gets neither an
                # accept nor a token.
                await self._accept(ac, b, call["id"])
                other = (await self._login_again(ac, b_name, b_pw))["token"]
                again = await self._accept(ac, other, call["id"], expect=409)
                self.assertIn("another device", json.dumps(again))
                r = await ac.post(
                    f"/calls/{call['id']}/token",
                    json={"device_key": VECTOR_DK},
                    headers=_bearer(other),
                )
                self.assertEqual(r.status_code, 409, r.text)
                # The accepting device may accept again or ask for a token.
                await self._accept(ac, b, call["id"])

    async def test_a_refused_member_is_refused_the_live_call_too(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                (a_id, _, _, a), (b_id, _, _, b), (c_id, _, _, c) = await self._users(
                    ac, 3
                )
                grp = await self._group(ac, a, [b_id, c_id])
                r = await ac.post(f"/social/block/{a_id}", headers=_bearer(c))
                self.assertEqual(r.status_code, 200, r.text)
                call = await self._start(ac, a, grp)
                refused = await self._start(ac, c, grp, expect=403)
                unknown = await self._start(ac, c, 999999, expect=403)
                self.assertEqual(refused, unknown)
                r = await self._accept(ac, c, call["id"], expect=404)

    async def test_late_join(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on(max_members=3)
            async with get_client(manager.app) as ac:
                users = await self._users(ac, 5)
                (a_id, _, _, a), (b_id, _, _, b), (c_id, _, _, c) = users[:3]
                (d_id, _, _, d), (e_id, _, _, e) = users[3:]
                grp = await self._group(ac, a, [b_id, c_id, d_id])
                call = await self._start(ac, a, grp)
                await self._accept(ac, b, call["id"])
                r = await ac.post(f"/calls/{call['id']}/decline", headers=_bearer(c))
                self.assertEqual(r.json()["state"], "active", r.text)
                # C declined, then asks to join: rung again, and accepts.
                self.events.clear()
                again = await self._start(ac, c, grp)
                self.assertEqual(again["id"], call["id"])
                self.assertFalse(again["created"])
                self.assertTrue(self._sent("call.updated", a_id))
                joined = await self._accept(ac, c, call["id"])
                self.assertEqual(joined["call"], call["id"])
                states = {
                    m["id"]: m["state"]
                    for m in self._sent("call.updated", b_id)[-1].data["members"]
                }
                self.assertEqual(states[c_id], "accepted")
                # D, missed by the sweep, can't join a full call (max 3)...
                async with get_session(self._app._engine) as s:
                    later = datetime.now(timezone.utc) + timedelta(seconds=60)
                    await calls.sweep(s, later)
                full = await self._accept(ac, d, call["id"], expect=409)
                self.assertIn("CallFull", json.dumps(full))
                # ...until someone leaves; then accepting directly works.
                await ac.post(f"/calls/{call['id']}/leave", headers=_bearer(b))
                await self._accept(ac, d, call["id"])
                # E joined the group after the call began: it may join too.
                r = await ac.post(
                    f"/social/dm/conversations/{grp}/participants",
                    json={"user_ids": [e_id]},
                    headers=_bearer(a),
                )
                self.assertIn(r.status_code, (200, 201), r.text)
                await ac.post(f"/calls/{call['id']}/leave", headers=_bearer(c))
                await self._start(ac, e, grp)
                await self._accept(ac, e, call["id"])

    async def test_an_accept_after_the_sweep_ended_the_call(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                (a_id, _, _, a), (b_id, _, _, b) = await self._users(ac, 2)
                conv = await self._dm(ac, a, b_id)
                call = await self._start(ac, a, conv)
                async with get_session(self._app._engine) as s:
                    later = datetime.now(timezone.utc) + timedelta(seconds=60)
                    self.assertEqual((await calls.sweep(s, later))["ended"], 1)
                late = await self._accept(ac, b, call["id"], expect=409)
                self.assertIn("CallEnded", json.dumps(late))
                view = (await ac.get(f"/calls/{call['id']}", headers=_bearer(a))).json()
                self.assertEqual(view["state"], "ended")
                # B isn't left busy: A can ring B again.
                again = await self._start(ac, a, conv)
                self.assertTrue(again["created"])

    async def test_two_starts_at_once_share_one_call(self):
        """Simulates a start that looked before another committed, which the
        conversation lock rules out; what remains is the partial unique
        index, which MySQL lacks (TestConcurrencyOnAServer covers it there)."""
        import os

        if (os.environ.get("TXWTF_API_DB_URL") or "").startswith("mysql"):
            self.skipTest("MySQL has no partial unique index")
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                (a_id, _, _, a), (b_id, _, _, b) = await self._users(ac, 2)
                conv = await self._dm(ac, a, b_id)
                first = await self._start(ac, a, conv)
                real = calls.live_call_for_conversation
                seen = {"n": 0}

                async def blind_once(session, conversation_id):
                    # B's request looked before A's call was committed.
                    seen["n"] += 1
                    if seen["n"] == 1:
                        return None
                    return await real(session, conversation_id)

                async def not_yet(session, user_id):
                    return None  # A's call wasn't committed when B looked

                with (
                    patch.object(calls, "live_call_for_conversation", blind_once),
                    patch.object(calls, "in_live_call", not_yet),
                ):
                    second = await self._start(ac, b, conv)
                self.assertEqual(second["id"], first["id"])
                self.assertFalse(second["created"])

    async def test_deleting_a_group_that_had_calls(self):
        """With foreign keys enforced, as PostgreSQL does."""
        import tempfile

        from sqlalchemy import event

        from txwtf.core import social
        from txwtf.core.db import get_engine, init_db
        from txwtf.core.model import Conversation, ConversationParticipant, User

        with tempfile.TemporaryDirectory() as d:
            engine = get_engine(f"sqlite+aiosqlite:///{d}/fk.db")

            @event.listens_for(engine.sync_engine, "connect")
            def _fk_on(dbapi_conn, _record):
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

            try:
                await init_db(engine)
                async with get_session(engine, user_id=SYSTEM_USER_ID) as s:
                    users = [
                        User(
                            username=f"u{i}",
                            email=f"u{i}@example.invalid",
                            password="!",
                            name=f"u{i}",
                        )
                        for i in range(2)
                    ]
                    s.add_all(users)
                    await s.flush()
                    conv = Conversation(is_group=True, creator_id=users[0].id)
                    s.add(conv)
                    await s.flush()
                    for u in users:
                        s.add(
                            ConversationParticipant(
                                conversation_id=conv.id,
                                user_id=u.id,
                                role="owner" if u is users[0] else "member",
                            )
                        )
                    call = Call(
                        id=calls.new_call_id(),
                        conversation_id=conv.id,
                        creator_id=users[0].id,
                        state="ended",
                    )
                    s.add(call)
                    await s.flush()
                    s.add(
                        CallMember(call_id=call.id, user_id=users[1].id, state="missed")
                    )
                    await s.commit()
                    conv_id, owner = conv.id, users[0].id
                async with get_session(engine, user_id=SYSTEM_USER_ID) as s:
                    self.assertTrue(
                        await social.delete_group(
                            s, conv_id, owner, emit_event=False, _force=True
                        )
                    )
                async with get_session(engine, user_id=SYSTEM_USER_ID) as s:
                    self.assertIsNone(await s.get(Conversation, conv_id))
                    self.assertIsNone(await s.get(Call, call.id))
            finally:
                await engine.dispose()


class TestDrain(unittest.IsolatedAsyncioTestCase):
    async def test_a_finished_fan_out_still_listed_does_not_spin(self):
        """A fan-out that finished just before drain looked stays in _pending
        until its done callback runs, which needs drain to yield. Before, drain
        spun on it and the test timed out (seen on MySQL)."""
        import asyncio

        task = asyncio.get_running_loop().create_task(asyncio.sleep(0))
        await task
        call_presence._pending.add(task)  # as if its done callback hadn't run
        try:
            await asyncio.wait_for(call_presence.drain(), 5)
        finally:
            call_presence._pending.discard(task)


class TestLocksRefusePendingChanges(unittest.IsolatedAsyncioTestCase):
    """lock_call and lock_conversation commit the session's read-only
    transaction before locking, so a change the caller hadn't written yet
    would be committed early, outside the lock. They refuse instead."""

    async def test_a_session_with_changes_is_refused(self):
        from sqlalchemy.orm import make_transient_to_detached
        from sqlmodel import SQLModel
        from sqlmodel.ext.asyncio.session import AsyncSession

        from txwtf.core.db import get_engine

        engine = get_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(SQLModel.metadata.create_all)
            async with AsyncSession(engine, expire_on_commit=False) as s:
                self.assertIsNone(await calls.lock_call(s, "x" * 22))  # clean: fine

                added = Call(id="a" * 22, conversation_id=1, creator_id=1)
                s.add(added)
                with self.assertRaisesRegex(RuntimeError, "lock_call"):
                    await calls.lock_call(s, added.id)
                with self.assertRaisesRegex(RuntimeError, "lock_conversation"):
                    await calls.lock_conversation(s, 1)
                self.assertIn(added, s.new)
                s.expunge(added)

                loaded = Call(id="b" * 22, conversation_id=1, creator_id=1)
                make_transient_to_detached(loaded)
                s.add(loaded)  # as if read earlier, then changed
                loaded.state = "ended"
                with self.assertRaisesRegex(RuntimeError, "lock_call"):
                    await calls.lock_call(s, loaded.id)
            async with AsyncSession(engine) as s:
                self.assertIsNone(await s.get(Call, added.id))  # nothing committed
        finally:
            await engine.dispose()


class TestConcurrencyOnAServer(unittest.IsolatedAsyncioTestCase):
    """Row locks only exist on a database server, so these run in the
    PostgreSQL and MySQL lanes (TXWTF_API_DB_URL) and skip on SQLite."""

    async def asyncSetUp(self):
        import os

        from txwtf.core.db import get_engine

        url = os.environ.get("TXWTF_API_DB_URL") or ""
        if not url.startswith(("postgresql", "mysql")):
            self.skipTest("needs a PostgreSQL or MySQL TXWTF_API_DB_URL")
        self.engine = get_engine(
            url, use_null_pool=os.environ.get("TXWTF_TEST_MODE", "0") == "1"
        )
        await self._reset()

    async def _reset(self):
        from tests.utils import reset_test_database

        await call_presence.drain()  # fan-outs still reading would block it
        await reset_test_database()

    async def asyncTearDown(self):
        await call_presence.drain()
        await self.engine.dispose()

    async def _setup(self, members, max_members):
        from txwtf.core.model import Conversation, ConversationParticipant, User

        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            with _as_root(s):
                await set_setting(s, "calls", "relay_url", RELAY)
                await set_setting(s, "calls", "max_members", str(max_members))
            users = [
                User(
                    username=f"p{i}",
                    email=f"p{i}@example.invalid",
                    password="!",
                    name=f"p{i}",
                )
                for i in range(members)
            ]
            s.add_all(users)
            await s.flush()
            conv = Conversation(is_group=True, creator_id=users[0].id)
            s.add(conv)
            await s.flush()
            for u in users:
                s.add(ConversationParticipant(conversation_id=conv.id, user_id=u.id))
            call = Call(
                id=calls.new_call_id(),
                conversation_id=conv.id,
                creator_id=users[0].id,
                state="ringing",
                created_at=datetime.now(timezone.utc),
            )
            s.add(call)
            await s.flush()
            s.add(CallMember(call_id=call.id, user_id=users[0].id, state="accepted"))
            for u in users[1:]:
                s.add(
                    CallMember(
                        call_id=call.id,
                        user_id=u.id,
                        state="ringing",
                        rung_at=datetime.now(timezone.utc),
                    )
                )
            await s.commit()
            return call.id, [u.id for u in users]

    async def _accept(self, call_id, user_id):
        import asyncio

        from txwtf.core.model import User

        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            user = await s.get(User, user_id)
            try:
                await calls.accept(s, call_id, user, f"session-{user_id}")
                return "accepted"
            except calls.CallError as exc:
                return exc.args[0].name

    async def test_concurrent_accepts_respect_the_cap(self):
        import asyncio

        call_id, ids = await self._setup(4, 2)
        real = calls.members_of

        async def slow_members_of(session, call_id_):
            # Widen the window between counting the members and writing, so
            # without the lock all three would count one and accept.
            rows = await real(session, call_id_)
            await asyncio.sleep(0.3)
            return rows

        with patch.object(calls, "members_of", slow_members_of):
            results = await asyncio.gather(*(self._accept(call_id, u) for u in ids[1:]))
        self.assertEqual(sorted(results), ["CallFull", "CallFull", "accepted"])

    async def test_two_starts_at_once_make_one_call(self):
        """Two members start a call in one conversation at the same moment:
        one call, on PostgreSQL and on MySQL (which has no partial index, so
        the conversation's row lock is what holds it)."""
        import asyncio

        from txwtf.core.model import User

        for _ in range(3):
            call_id, ids = await self._setup(2, 8)
            async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
                conv_id = (await s.get(Call, call_id)).conversation_id
                await calls.delete_calls(s, Call.id == call_id)
                await s.commit()
            real = calls.live_call_for_conversation

            async def slow_look(session, conversation_id):
                found = await real(session, conversation_id)
                await asyncio.sleep(0.3)  # both look before either inserts
                return found

            async def start(user_id):
                async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
                    user = await s.get(User, user_id)
                    call, _ = await calls.start_call(s, user, conv_id, False)
                    return call.id

            with patch.object(calls, "live_call_for_conversation", slow_look):
                first, second = await asyncio.gather(*(start(u) for u in ids))
            self.assertEqual(first, second)
            await self._reset()

    async def test_an_accept_racing_the_sweep_never_revives_the_call(self):
        import asyncio

        real = calls.members_of

        async def slow_members_of(session, call_id_):
            rows = await real(session, call_id_)
            await asyncio.sleep(0.2)
            return rows

        for _ in range(3):
            call_id, ids = await self._setup(2, 8)
            later = datetime.now(timezone.utc) + timedelta(seconds=60)

            async def sweep():
                async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
                    return await calls.sweep(s, later)

            with patch.object(calls, "members_of", slow_members_of):
                result, _ = await asyncio.gather(self._accept(call_id, ids[1]), sweep())
            async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
                row = await s.get(Call, call_id)
                member = await calls.member(s, call_id, ids[1])
            if result == "accepted":
                self.assertEqual((row.state, member.state), ("active", "accepted"))
            else:
                self.assertEqual(result, "CallEnded")
                self.assertEqual((row.state, member.state), ("ended", "missed"))
            await self._reset()


class TestGuestCalls(CallCase):
    async def test_a_guest_rings_and_gets_a_guest_token(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                a_id, _, _, a = (await self._users(ac, 1))[0]
                _, _, signed = await self._sign_in(ac)
                g_id, g = signed.json()["user"]["id"], signed.json()["token"]
                conv = await self._dm(ac, g, a_id)
                call = await self._start(ac, g, conv)
                self.assertTrue(
                    self._sent("call.ringing", a_id)[0].data["from"]["guest"]
                )
                await self._accept(ac, a, call["id"])
                tok = await ac.post(
                    f"/calls/{call['id']}/token",
                    json={"device_key": VECTOR_DK},
                    headers=_bearer(g),
                )
                self.assertEqual(tok.status_code, 200, tok.text)
                claims = jwt.decode(
                    tok.json()["token"], options={"verify_signature": False}
                )
                self.assertTrue(claims["sub"].startswith("guest:g"))
                self.assertTrue(claims["guest"])
                # Its own rules route still answers (not taken for a call id).
                policy = await ac.get("/calls/policy", headers=_bearer(g))
                self.assertEqual(policy.status_code, 200, policy.text)

            # Removing the guest removes its calls too.
            from txwtf.core import guests

            async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
                self.assertTrue(await guests.remove_guest(s, g_id))
                self.assertIsNone(await s.get(Call, call["id"]))


if __name__ == "__main__":
    unittest.main()
