"""
Call policy (C1d of docs/roadmap/CALLS_AND_GUESTS.md section 4).

Each rule refuses on its own; a 1:1 refusal is the same 403 whatever the
reason; a group call goes ahead without the refused; the admin settings route;
the per-user ``calls_start`` limit; and call history past
``calls.history_days``.
"""

import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from asgi_lifespan import LifespanManager

from tests.test_calls import CallCase, RELAY
from tests.test_guests import _bearer, get_client
from txwtf.core import calls
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import Call, CallMember


class TestEachRule(CallCase):
    async def _policy(self, ac, token, **changes):
        if "from_" in changes:
            changes["from"] = changes.pop("from_")
        r = await ac.put("/calls/policy", json=changes, headers=_bearer(token))
        self.assertEqual(r.status_code, 200, r.text)

    async def test_each_rule_refuses_a_one_to_one_call_the_same_way(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                (a_id, _, _, a), (b_id, _, _, b), (c_id, _, _, c) = await self._users(
                    ac, 3
                )
                _, _, signed = await self._sign_in(ac)
                g = signed.json()["token"]
                refusals = []

                # The guest rules.
                gb = await self._dm(ac, g, b_id)
                await self._policy(ac, b, anonymous="block")
                refusals.append(await self._start(ac, g, gb, expect=403))
                await self._policy(ac, b, anonymous="allow", from_="accounts")
                refusals.append(await self._start(ac, g, gb, expect=403))
                await self._policy(ac, b, from_="everyone")
                await self._calls_on(allow_anonymous="false")
                refusals.append(await self._start(ac, g, gb, expect=403))
                await self._calls_on(allow_anonymous="true")
                ok = await self._start(ac, g, gb)
                await ac.post(f"/calls/{ok['id']}/leave", headers=_bearer(g))

                # from: contacts. A stranger is refused; once B has written
                # to A in their 1:1, A may ring.
                ab = await self._dm(ac, a, b_id)
                await self._policy(ac, b, from_="contacts")
                refusals.append(await self._start(ac, a, ab, expect=403))
                r = await ac.post(
                    f"/social/dm/conversations/{ab}/messages",
                    json={"content": "hi a"},
                    headers=_bearer(b),
                )
                self.assertEqual(r.status_code, 200, r.text)
                ok = await self._start(ac, a, ab)
                await ac.post(f"/calls/{ok['id']}/leave", headers=_bearer(a))
                await self._policy(ac, b, from_="everyone")

                # Countries: deny a listed one, allow only listed (ZZ refused).
                await self._policy(ac, b, countries_mode="deny", countries=["FR"])
                with patch.object(calls, "caller_country", lambda request: "FR"):
                    refusals.append(await self._start(ac, a, ab, expect=403))
                with patch.object(calls, "caller_country", lambda request: "DE"):
                    ok = await self._start(ac, a, ab)
                    await ac.post(f"/calls/{ok['id']}/leave", headers=_bearer(a))
                await self._policy(ac, b, countries_mode="allow", countries=["DE"])
                with patch.object(calls, "caller_country", lambda request: "ZZ"):
                    refusals.append(await self._start(ac, a, ab, expect=403))
                await self._policy(ac, b, countries_mode="off")

                # A block.
                r = await ac.post(f"/social/block/{a_id}", headers=_bearer(b))
                self.assertEqual(r.status_code, 200, r.text)
                refusals.append(await self._start(ac, a, ab, expect=403))

                self.assertEqual(len(refusals), 7)
                self.assertTrue(all(r == refusals[0] for r in refusals), refusals)
                self.assertNotIn("block", str(refusals[0]).lower())

    async def test_a_group_call_goes_ahead_without_the_refused(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                (a_id, _, _, a), (b_id, _, _, b), (c_id, _, _, c) = await self._users(
                    ac, 3
                )
                grp = await self._group(ac, a, [b_id, c_id])
                await self._policy(ac, b, countries_mode="deny", countries=["FR"])
                with patch.object(calls, "caller_country", lambda request: "FR"):
                    call = await self._start(ac, a, grp)
                self.assertEqual(self._sent("call.ringing", b_id), [])
                self.assertEqual(len(self._sent("call.ringing", c_id)), 1)
                async with get_session(self._app._engine) as s:
                    member = await calls.member(s, call["id"], b_id)
                self.assertEqual(member.state, "refused")
                # The refused member isn't shown the call at all.
                hidden = await ac.get(f"/calls/{call['id']}", headers=_bearer(b))
                self.assertEqual(hidden.status_code, 404, hidden.text)
                self.assertNotIn(b_id, [m["id"] for m in call["members"]])


class TestAdminSettings(CallCase):
    async def test_read_and_set(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, _, _, admin = await self._register(ac, admin=True)
                _, _, _, plain = await self._register(ac)
                got = await ac.get("/admin/calls/settings", headers=_bearer(admin))
                self.assertEqual(got.status_code, 200, got.text)
                self.assertEqual(
                    got.json(),
                    {
                        "calls.enabled": True,
                        "calls.allow_anonymous": True,
                        "calls.max_members": 8,
                        "calls.ring_seconds": 45,
                        "calls.relay_url": None,
                        "calls.history_days": 90,
                        "guests.enabled": True,
                        "guests.offer_merge_on_signin": True,
                        "guests.idle_days": 30,
                    },
                )
                self.assertNotIn("guests.salt", got.text)
                denied = await ac.get("/admin/calls/settings", headers=_bearer(plain))
                self.assertIn(denied.status_code, (401, 403), denied.text)
                denied = await ac.put(
                    "/admin/calls/settings",
                    json={"calls.max_members": 4},
                    headers=_bearer(plain),
                )
                self.assertIn(denied.status_code, (401, 403), denied.text)

                put = await ac.put(
                    "/admin/calls/settings",
                    json={
                        "calls.relay_url": RELAY,
                        "calls.max_members": 4,
                        "guests.idle_days": 7,
                    },
                    headers=_bearer(admin),
                )
                self.assertEqual(put.status_code, 200, put.text)
                self.assertEqual(put.json()["calls.max_members"], 4)
                config = (await ac.get("/calls/config")).json()
                self.assertEqual(config["max_members"], 4)
                self.assertTrue(config["enabled"])
                for bad in (
                    {"calls.max_members": 9},
                    {"calls.relay_url": "https://not-a-websocket"},
                    {"calls.enabled": "yes"},
                    {"guests.salt": "00"},
                    {"calls.nope": 1},
                ):
                    r = await ac.put(
                        "/admin/calls/settings", json=bad, headers=_bearer(admin)
                    )
                    self.assertEqual(r.status_code, 400, (bad, r.text))
                # Clearing the relay turns calls off.
                await ac.put(
                    "/admin/calls/settings",
                    json={"calls.relay_url": ""},
                    headers=_bearer(admin),
                )
                self.assertFalse((await ac.get("/calls/config")).json()["enabled"])


class TestLimitsAndHistory(CallCase):
    async def test_calls_start_is_per_user(self):
        from txwtf.core import ratelimit as rl

        rl.reset_state()
        self.addCleanup(rl.reset_state)
        with patch.dict("os.environ", {"TXWTF_RATE_LIMIT_ENABLED": "1"}):
            async with LifespanManager(self._app, startup_timeout=60) as manager:
                await self._calls_on()
                async with get_client(manager.app) as ac:
                    a_id, _, _, a = (await self._users(ac, 1))[0]
                    _, _, signed = await self._sign_in(ac)
                    g = signed.json()["token"]
                    conv = await self._dm(ac, g, a_id)
                    codes = []
                    for _ in range(4):
                        r = await ac.post(
                            "/calls",
                            json={"conversation_id": conv},
                            headers=_bearer(g),
                        )
                        codes.append(r.status_code)
                        if r.status_code == 200:
                            await ac.post(
                                f"/calls/{r.json()['id']}/leave", headers=_bearer(g)
                            )
                    self.assertEqual(codes, [200, 200, 200, 429])

    async def test_history_past_its_days_is_deleted(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            await self._calls_on()
            async with get_client(manager.app) as ac:
                (a_id, _, _, a), (b_id, _, _, b) = await self._users(ac, 2)
                conv = await self._dm(ac, a, b_id)
                old = await self._start(ac, a, conv)
                await ac.post(f"/calls/{old['id']}/leave", headers=_bearer(a))
                new = await self._start(ac, a, conv)
                await ac.post(f"/calls/{new['id']}/leave", headers=_bearer(a))
            async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
                row = await s.get(Call, old["id"])
                row.created_at = datetime.now(timezone.utc) - timedelta(days=91)
                s.add(row)
                await s.commit()
                self.assertEqual(await calls.prune_history(s), 1)
                self.assertIsNone(await s.get(Call, old["id"]))
                self.assertIsNotNone(await s.get(Call, new["id"]))
                self.assertIsNone(await calls.member(s, old["id"], b_id))


if __name__ == "__main__":
    unittest.main()
