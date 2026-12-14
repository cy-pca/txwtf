"""
Encrypted conversations take no plaintext (DM3c point 6,
docs/ENCRYPTED_MESSAGING.md):

- a plaintext message into an end-to-end encrypted conversation is refused
  with a 409 (E2EEConversationEncrypted), with its own words for a guest;
  group system messages still go in as they did;
- guests have no /e2ee routes, so a conversation with an active guest can't
  be encrypted, and a guest can't join an encrypted group (409
  E2EEConversationHasGuest); a hub guest's answers as bridged;
- can_encrypt, on every conversation response, says which can be;
- a cutover tells each active participant, on their own events.user.<id>
  (social.dm_conversation_encrypted, the conversation id and the flag only),
  and nobody else.
"""

import asyncio
from unittest.mock import patch

from asgi_lifespan import LifespanManager
from sqlmodel import select

from tests.test_dm_bridged import BridgedCase
from tests.test_guests import _bearer, get_client
from tests.test_ws_session_revocation import LiveSocket
from txwtf.core import events as events_mod
from txwtf.core import notification as notification_mod
from txwtf.core.db import get_session
from txwtf.core.model import Conversation, DirectMessage

ENCRYPTED = "social.dm_conversation_encrypted"


class RefusalCase(BridgedCase):
    async def _send(self, ac, token, conv, text="hello"):
        return await ac.post(
            f"/social/dm/conversations/{conv}/messages",
            json={"content": text},
            headers=_bearer(token),
        )

    async def _guest(self, ac):
        _, _, signed = await self._sign_in(ac)
        self.assertEqual(signed.status_code, 200, signed.text)
        return signed.json()["user"]["id"], signed.json()["token"]

    async def _group(self, ac, token, others):
        resp = await ac.post(
            "/social/dm/conversations/group",
            json={"participant_ids": others, "name": "g"},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["id"]

    async def _add(self, ac, token, conv, user_ids):
        return await ac.post(
            f"/social/dm/conversations/{conv}/participants",
            json={"user_ids": user_ids},
            headers=_bearer(token),
        )

    async def _encrypt_behind_the_rule(self, conv):
        """Encrypted as it could be before this change, guest and all."""
        async with get_session(self._app._engine) as s:
            row = (
                await s.exec(select(Conversation).where(Conversation.id == conv))
            ).one()
            row.is_encrypted = True
            s.add(row)
            await s.commit()

    async def _plaintext_rows(self, conv):
        async with get_session(self._app._engine) as s:
            rows = await s.exec(
                select(DirectMessage).where(DirectMessage.conversation_id == conv)
            )
            return rows.all()

    async def _members(self, ac, token, conv):
        resp = await ac.get(
            f"/social/dm/conversations/{conv}/participants", headers=_bearer(token)
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return {p["user_id"] for p in resp.json()}

    def _refused(self, resp, code, words):
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertIn(code, resp.json()["detail"])
        self.assertIn(words, resp.json()["detail"])


class TestPlaintextRefused(RefusalCase):
    async def test_an_encrypted_conversation_takes_no_plaintext(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                conv = (await self._conversation(ac, a, b_id))["id"]
                sent = await self._send(ac, b, conv, "before")
                self.assertEqual(sent.status_code, 200, sent.text)
                resp = await self._encrypt(ac, a, conv)
                self.assertEqual(resp.status_code, 200, resp.text)
                before = len(await self._plaintext_rows(conv))

                for token in (a, b):
                    self._refused(
                        await self._send(ac, token, conv),
                        "E2EEConversationEncrypted",
                        "send the message encrypted",
                    )
                self.assertEqual(len(await self._plaintext_rows(conv)), before)
                ok = await self._encrypted_send(ac, b, conv, a_id)
                self.assertEqual(ok.status_code, 200, ok.text)

    async def test_a_guest_is_told_why_in_its_own_words(self):
        # A conversation encrypted before guests were refused (the rule
        # below), with its guest still in it.
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                _, g = await self._guest(ac)
                conv = (await self._conversation(ac, g, a_id))["id"]
                await self._encrypt_behind_the_rule(conv)
                self._refused(
                    await self._send(ac, g, conv),
                    "E2EEConversationEncrypted",
                    "Guests can't send in an end-to-end encrypted conversation",
                )

    async def test_a_plaintext_conversation_still_takes_plaintext(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, _, _, a = await self._register(ac)
                b_id, _, _, _ = await self._register(ac)
                conv = (await self._conversation(ac, a, b_id))["id"]
                resp = await self._send(ac, a, conv)
                self.assertEqual(resp.status_code, 200, resp.text)

    async def test_group_system_messages_still_go_into_an_encrypted_group(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, _, _, a = await self._register(ac)
                b_id, _, _, _ = await self._register(ac)
                c_id, _, _, _ = await self._register(ac)
                grp = await self._group(ac, a, [b_id])
                resp = await self._encrypt(ac, a, grp)
                self.assertEqual(resp.status_code, 200, resp.text)
                before = len(await self._plaintext_rows(grp))
                added = await self._add(ac, a, grp, [c_id])
                self.assertEqual(added.status_code, 200, added.text)
                rows = await self._plaintext_rows(grp)
                self.assertEqual(len(rows), before + 1)
                self.assertEqual(rows[-1].sender_id, 0)


class TestGuestsCantBeEncrypted(RefusalCase):
    async def test_a_conversation_with_a_guest_cant_be_encrypted(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                g_id, g = await self._guest(ac)
                conv = (await self._conversation(ac, g, a_id))["id"]
                words = "Guests can't use end-to-end encryption"
                self._refused(
                    await self._encrypt(ac, a, conv), "E2EEConversationHasGuest", words
                )
                self._refused(
                    await self._encrypted_send(ac, a, conv, g_id),
                    "E2EEConversationHasGuest",
                    words,
                )
                self.assertFalse((await self._listed(ac, a, conv))["is_encrypted"])
                # so the guest is never shut out of it
                resp = await self._send(ac, g, conv)
                self.assertEqual(resp.status_code, 200, resp.text)

    async def test_a_group_with_a_guest_cant_be_encrypted_until_it_leaves(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, _, _, a = await self._register(ac)
                b_id, _, _, _ = await self._register(ac)
                g_id, g = await self._guest(ac)
                grp = await self._group(ac, a, [b_id, g_id])
                self._refused(
                    await self._encrypt(ac, a, grp),
                    "E2EEConversationHasGuest",
                    "Guests can't use end-to-end encryption",
                )
                left = await ac.post(
                    f"/social/dm/conversations/{grp}/leave", headers=_bearer(g)
                )
                self.assertEqual(left.status_code, 200, left.text)
                resp = await self._encrypt(ac, a, grp)
                self.assertEqual(resp.status_code, 200, resp.text)

    async def test_a_guest_cant_join_an_encrypted_group(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, _ = await self._register(ac)
                c_id, _, _, _ = await self._register(ac)
                g_id, _ = await self._guest(ac)
                grp = await self._group(ac, a, [b_id])
                resp = await self._encrypt(ac, a, grp)
                self.assertEqual(resp.status_code, 200, resp.text)
                self._refused(
                    await self._add(ac, a, grp, [g_id]),
                    "E2EEConversationHasGuest",
                    "a guest can't join an encrypted group",
                )
                # an account listed before a guest isn't added either, nor
                # told it was (its notification would go out before a
                # rollback)
                sent = []

                async def capture(event):
                    sent.append(event)

                with (
                    patch.object(events_mod, "emit_event", capture),
                    patch.object(notification_mod, "emit_event", capture),
                ):
                    self._refused(
                        await self._add(ac, a, grp, [c_id, g_id]),
                        "E2EEConversationHasGuest",
                        "a guest can't join an encrypted group",
                    )
                self.assertEqual(
                    [e for e in sent if c_id in (e.target_user_ids or [])], []
                )
                self.assertEqual(await self._members(ac, a, grp), {a_id, b_id})
                added = await self._add(ac, a, grp, [c_id])
                self.assertEqual(added.status_code, 200, added.text)
                self.assertEqual(await self._members(ac, a, grp), {a_id, b_id, c_id})
                # a plaintext group takes guests as before
                other = await self._group(ac, a, [b_id])
                added = await self._add(ac, a, other, [g_id])
                self.assertEqual(added.status_code, 200, added.text)


class TestCanEncrypt(RefusalCase):
    """``can_encrypt`` on every ConversationResponse: false once encrypted,
    when bridged, or with an active guest."""

    def _flags(self, conv):
        return conv["bridged"], conv["can_encrypt"]

    async def test_each_case_in_the_list(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, _, _, hub = await self._register(ac, admin=True)
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, _ = await self._register(ac)
                c_id, _, _, _ = await self._register(ac)
                d_id, _, _, _ = await self._register(ac)
                _, g = await self._guest(ac)
                _, h = await self._hub_guest(ac, hub, "nmdc-zed.0101")

                plain = (await self._conversation(ac, a, b_id))["id"]
                with_guest = (await self._conversation(ac, g, a_id))["id"]
                with_hub_guest = (await self._conversation(ac, h, a_id))["id"]
                marked = (await self._conversation(ac, a, c_id))["id"]
                mark = await ac.post(
                    f"/social/dm/conversations/{marked}/bridged", headers=_bearer(a)
                )
                self.assertEqual(mark.status_code, 200, mark.text)
                encrypted = (await self._conversation(ac, a, d_id))["id"]
                resp = await self._encrypt(ac, a, encrypted)
                self.assertEqual(resp.status_code, 200, resp.text)

                expected = {
                    plain: (False, True),
                    with_guest: (False, False),
                    with_hub_guest: (True, False),
                    marked: (True, False),
                    encrypted: (False, False),
                }
                for conv, flags in expected.items():
                    row = await self._listed(ac, a, conv)
                    self.assertEqual(self._flags(row), flags, conv)

                # a hub guest is a guest too, but answers as bridged
                resp = await self._encrypt(ac, a, with_hub_guest)
                self._refused_as_bridged(resp)

    async def test_every_build_carries_it(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, _, _, a = await self._register(ac)
                b_id, _, _, _ = await self._register(ac)
                g_id, _ = await self._guest(ac)

                started = await self._conversation(ac, a, b_id)
                self.assertEqual(self._flags(started), (False, True))
                settings = await ac.put(
                    f"/social/dm/conversations/{started['id']}/settings",
                    json={"default_message_ttl": 3600},
                    headers=_bearer(a),
                )
                self.assertEqual(settings.status_code, 200, settings.text)
                self.assertEqual(self._flags(settings.json()), (False, True))

                group = await ac.post(
                    "/social/dm/conversations/group",
                    json={"participant_ids": [b_id, g_id], "name": "g"},
                    headers=_bearer(a),
                )
                self.assertEqual(group.status_code, 200, group.text)
                self.assertEqual(self._flags(group.json()), (False, False))
                renamed = await ac.put(
                    f"/social/dm/conversations/{group.json()['id']}",
                    json={"name": "renamed"},
                    headers=_bearer(a),
                )
                self.assertEqual(renamed.status_code, 200, renamed.text)
                self.assertEqual(self._flags(renamed.json()), (False, False))

    async def test_one_encrypted_before_this_change_stays_encrypted(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                _, g = await self._guest(ac)
                conv = (await self._conversation(ac, g, a_id))["id"]
                await self._encrypt_behind_the_rule(conv)

                row = await self._listed(ac, a, conv)
                self.assertTrue(row["is_encrypted"])
                self.assertFalse(row["can_encrypt"])
                # encrypting it again is the no-op it always was
                again = await self._encrypt(ac, a, conv)
                self.assertEqual(again.status_code, 200, again.text)
                self.assertTrue(again.json()["is_encrypted"])
                self.assertTrue((await self._listed(ac, a, conv))["is_encrypted"])


class TestTheEvent(RefusalCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.events = []

        async def capture(event):
            self.events.append(event)

        patcher = patch.object(events_mod, "emit_event", capture)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _sent(self):
        return [e for e in self.events if e.event_type == ENCRYPTED]

    async def test_each_active_participant_is_told_once(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                c_id, _, _, c = await self._register(ac)
                _, _, _, _ = await self._register(ac)  # an outsider, told nothing
                grp = await self._group(ac, a, [b_id, c_id])
                left = await ac.post(
                    f"/social/dm/conversations/{grp}/leave", headers=_bearer(c)
                )
                self.assertEqual(left.status_code, 200, left.text)

                resp = await self._encrypt(ac, a, grp)
                self.assertEqual(resp.status_code, 200, resp.text)
                sent = self._sent()
                self.assertEqual(
                    sorted(e.target_user_ids[0] for e in sent), sorted([a_id, b_id])
                )
                for e in sent:
                    uid = e.target_user_ids[0]
                    self.assertEqual(e.target_user_ids, [uid])
                    self.assertEqual(e.channel, f"events.user.{uid}")
                    self.assertEqual(
                        e.data, {"conversation_id": grp, "is_encrypted": True}
                    )

                # encrypting again changes nothing, and says nothing
                again = await self._encrypt(ac, b, grp)
                self.assertEqual(again.status_code, 200, again.text)
                self.assertEqual(len(self._sent()), 2)

    async def test_a_first_encrypted_send_tells_them_too(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                conv = (await self._conversation(ac, a, b_id))["id"]
                ok = await self._encrypted_send(ac, a, conv, b_id)
                self.assertEqual(ok.status_code, 200, ok.text)
                self.assertEqual(
                    sorted(e.target_user_ids[0] for e in self._sent()),
                    sorted([a_id, b_id]),
                )
                ok = await self._encrypted_send(ac, b, conv, a_id)
                self.assertEqual(ok.status_code, 200, ok.text)
                self.assertEqual(len(self._sent()), 2)

    async def test_a_refused_cutover_says_nothing(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                _, g = await self._guest(ac)
                conv = (await self._conversation(ac, g, a_id))["id"]
                resp = await self._encrypt(ac, a, conv)
                self.assertEqual(resp.status_code, 409, resp.text)
                self.assertEqual(self._sent(), [])


class TestTheEventOnTheSocket(RefusalCase):
    """The real bus and sockets: a participant's socket gets it, and a
    non-participant's never does."""

    async def _listening(self, channel):
        backend = events_mod.get_event_bus().backend
        for _ in range(500):
            if backend._subscribers.get(channel):
                return
            await asyncio.sleep(0.01)
        raise AssertionError(f"no socket subscribed to {channel}")

    async def test_a_non_participants_socket_never_sees_it(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                o_id, _, _, outsider = await self._register(ac)
                conv = (await self._conversation(ac, a, b_id))["id"]

                b_sock = LiveSocket(
                    manager.app, "/ws/events", f"channels=events.user.{b_id}&token={b}"
                )
                await b_sock.open()
                # the outsider asks for b's channel too, which it may not hold
                o_sock = LiveSocket(
                    manager.app,
                    "/ws/events",
                    f"channels=events.user.{o_id},events.user.{b_id}&token={outsider}",
                )
                connected = await o_sock.open()
                self.assertEqual(connected["channels"], [f"events.user.{o_id}"])
                await self._listening(f"events.user.{b_id}")
                await self._listening(f"events.user.{o_id}")

                resp = await self._encrypt(ac, a, conv)
                self.assertEqual(resp.status_code, 200, resp.text)

                frame = await b_sock.frame()
                self.assertEqual(frame["event_type"], ENCRYPTED)
                self.assertEqual(
                    frame["data"], {"conversation_id": conv, "is_encrypted": True}
                )
                # the outsider's next frame is the answer to its ping, not the event
                self.assertTrue(await o_sock.ping())
                await b_sock.hang_up()
                await o_sock.hang_up()
