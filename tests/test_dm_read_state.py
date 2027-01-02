"""
The caller's own read state in GET /social/dm/conversations: ``unread_count``
(messages from others since it last read the conversation) and
``last_read_at`` (when it did, by POST .../read). Only the caller's own, never
another participant's; a guest's too, since its routes cover the list. A
sublevels hub reads them for an NMDC user's "what came while you were away"
(sublevels docs/CLIENT_DMS.md, DM3b).
"""

from asgi_lifespan import LifespanManager

from tests.test_guests import GuestAppCase, _bearer, get_client


class ReadStateCase(GuestAppCase):
    async def _conversation(self, ac, token, other):
        resp = await ac.post(
            "/social/dm/conversations",
            params={"other_user_id": other},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def _send(self, ac, token, conv, text="hello"):
        resp = await ac.post(
            f"/social/dm/conversations/{conv}/messages",
            json={"content": text},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    async def _mine(self, ac, token, conv):
        resp = await ac.get("/social/dm/conversations", headers=_bearer(token))
        self.assertEqual(resp.status_code, 200, resp.text)
        (row,) = [c for c in resp.json() if c["id"] == conv]
        return row


class TestOwnReadState(ReadStateCase):
    async def test_a_count_from_the_other_side_cleared_by_reading(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                conv = (await self._conversation(ac, a, b_id))["id"]
                for text in ("one", "two", "three"):
                    await self._send(ac, a, conv, text)

                mine = await self._mine(ac, b, conv)
                self.assertEqual(mine["unread_count"], 3)
                self.assertIsNone(mine["last_read_at"])

                read = await ac.post(
                    f"/social/dm/conversations/{conv}/read", headers=_bearer(b)
                )
                self.assertEqual(read.status_code, 200, read.text)
                mine = await self._mine(ac, b, conv)
                self.assertEqual(mine["unread_count"], 0)
                self.assertIsNotNone(mine["last_read_at"])

                # one more after the read: counted again, the read time kept
                await self._send(ac, a, conv, "four")
                again = await self._mine(ac, b, conv)
                self.assertEqual(again["unread_count"], 1)
                self.assertEqual(again["last_read_at"], mine["last_read_at"])

    async def test_never_the_other_participants_count(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                conv = (await self._conversation(ac, a, b_id))["id"]
                await self._send(ac, a, conv)
                await self._send(ac, a, conv)
                # B has 2 unread; A, who sent them, sees its own: none
                self.assertEqual((await self._mine(ac, b, conv))["unread_count"], 2)
                sender = await self._mine(ac, a, conv)
                self.assertEqual(sender["unread_count"], 0)
                self.assertIsNone(sender["last_read_at"])

    async def test_a_guest_has_its_own_read_state(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                _, _, signed = await self._sign_in(ac)
                self.assertEqual(signed.status_code, 200, signed.text)
                guest = signed.json()["token"]
                conv = (await self._conversation(ac, guest, a_id))["id"]
                await self._send(ac, a, conv, "to the guest")
                mine = await self._mine(ac, guest, conv)
                self.assertEqual(mine["unread_count"], 1)
                self.assertIsNone(mine["last_read_at"])

    async def test_only_the_list_carries_it(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                started = await self._conversation(ac, a, b_id)
                self.assertIsNone(started.get("unread_count"))
                self.assertIsNone(started.get("last_read_at"))
