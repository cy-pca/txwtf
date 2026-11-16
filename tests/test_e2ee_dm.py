"""
Tests for end-to-end-encrypted direct messages — server side (Phase E2).

See docs/roadmap/E2EE.md. The server stores only opaque ciphertext plus, per
recipient, the content key wrapped to that recipient's ratchet session. These
tests drive the ``/e2ee/dm/*`` endpoints end-to-end: sending, listing (with the
per-recipient wrapped key), participant enforcement, paid-content gating, and
the plaintext-history cutover.

Run CI-style with file-backed SQLite:

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/e2ee_dm.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/e2ee_dm.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_e2ee_dm.py
"""

import base64
import os
import unittest
from contextlib import asynccontextmanager

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI

from txwtf.api import create_app
from txwtf.core import gen_user
from tests.utils import reset_test_database


def _blob(prefix: str) -> str:
    """An opaque base64 blob standing in for client-produced ciphertext/keys."""
    return base64.b64encode(os.urandom(48)).decode("ascii") + f"::{prefix}"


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


class _E2EEDMHTTPTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager):
        fakeuser = gen_user()
        async with get_client(manager.app) as ac:
            data = {
                "username": fakeuser.username,
                "password": fakeuser.password,
                "verify_password": fakeuser.password,
                "name": fakeuser.name,
                "email": fakeuser.email,
                "add_user_to_default_group": True,
            }
            r = await ac.post("/user/register", json=data)
            self.assertEqual(r.status_code, 200, r.text)
            user = r.json()
            r = await ac.post(
                "/user/login",
                json={
                    "username": fakeuser.username,
                    "password": fakeuser.password,
                },
            )
            self.assertEqual(r.status_code, 200, r.text)
            token = r.json()["token"]
        return user, token, fakeuser.username

    @staticmethod
    def _auth(token):
        return {"Authorization": f"Bearer {token}"}

    async def _start_conversation(self, manager, token, other_user_id):
        async with get_client(manager.app, self._auth(token)) as ac:
            r = await ac.post(f"/social/dm/conversations?other_user_id={other_user_id}")
            self.assertEqual(r.status_code, 200, r.text)
            return r.json()["id"]


class TestEncryptedDM(_E2EEDMHTTPTest):
    async def test_send_and_list_encrypted_message(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, alice_token, _ = await self._register_and_login(manager)
            bob, bob_token, _ = await self._register_and_login(manager)
            conv_id = await self._start_conversation(manager, alice_token, bob["id"])

            ciphertext = _blob("body")
            wrapped = _blob("wrapped")
            header = _blob("header")

            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post(
                    f"/e2ee/dm/conversations/{conv_id}/messages",
                    json={
                        "ciphertext": ciphertext,
                        "recipient_keys": [
                            {
                                "recipient": bob["id"],
                                "wrapped_key": wrapped,
                                "header": header,
                            }
                        ],
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
                msg = r.json()
                self.assertFalse(msg["is_paid_content"])

            # Bob (recipient) sees ciphertext + his wrapped key + header.
            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get(f"/e2ee/dm/conversations/{conv_id}/messages")
                self.assertEqual(r.status_code, 200, r.text)
                msgs = r.json()["messages"]
                self.assertEqual(len(msgs), 1)
                m = msgs[0]
                self.assertFalse(m["is_sender"])
                self.assertFalse(m["locked"])
                self.assertEqual(m["ciphertext"], ciphertext)
                self.assertEqual(m["wrapped_key"], wrapped)
                self.assertEqual(m["header"], header)

                # Dedicated key endpoint returns the same material.
                r = await ac.get(f"/e2ee/dm/messages/{msg['id']}/key")
                self.assertEqual(r.status_code, 200, r.text)
                key = r.json()
                self.assertEqual(key["wrapped_key"], wrapped)

            # Alice (sender) sees the ciphertext but no wrapped key.
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.get(f"/e2ee/dm/conversations/{conv_id}/messages")
                self.assertEqual(r.status_code, 200, r.text)
                m = r.json()["messages"][0]
                self.assertTrue(m["is_sender"])
                self.assertEqual(m["ciphertext"], ciphertext)
                self.assertIsNone(m["wrapped_key"])

    async def test_conversation_list_exposes_is_encrypted(self):
        """The conversations list reflects opt-in encryption state so the SPA
        can render the lock indicator (see docs/ENCRYPTED_MESSAGING.md)."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, alice_token, _ = await self._register_and_login(manager)
            bob, _, _ = await self._register_and_login(manager)
            conv_id = await self._start_conversation(manager, alice_token, bob["id"])

            # Fresh conversation is not encrypted.
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.get("/social/dm/conversations")
                self.assertEqual(r.status_code, 200, r.text)
                conv = next(c for c in r.json() if c["id"] == conv_id)
                self.assertIn("is_encrypted", conv)
                self.assertFalse(conv["is_encrypted"])

            # Turn on the lock.
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post(f"/e2ee/dm/conversations/{conv_id}/encrypt")
                self.assertEqual(r.status_code, 200, r.text)

            # Now both participants see it flagged encrypted.
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.get("/social/dm/conversations")
                self.assertEqual(r.status_code, 200, r.text)
                conv = next(c for c in r.json() if c["id"] == conv_id)
                self.assertTrue(conv["is_encrypted"])

    async def test_recipient_keys_must_cover_participants(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, alice_token, _ = await self._register_and_login(manager)
            bob, _, _ = await self._register_and_login(manager)
            conv_id = await self._start_conversation(manager, alice_token, bob["id"])

            async with get_client(manager.app, self._auth(alice_token)) as ac:
                # Empty recipient_keys — does not cover Bob.
                r = await ac.post(
                    f"/e2ee/dm/conversations/{conv_id}/messages",
                    json={"ciphertext": _blob("x"), "recipient_keys": []},
                )
                self.assertEqual(r.status_code, 400, r.text)

    async def test_non_participant_cannot_send(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, alice_token, _ = await self._register_and_login(manager)
            bob, _, _ = await self._register_and_login(manager)
            carol, carol_token, _ = await self._register_and_login(manager)
            conv_id = await self._start_conversation(manager, alice_token, bob["id"])

            async with get_client(manager.app, self._auth(carol_token)) as ac:
                r = await ac.post(
                    f"/e2ee/dm/conversations/{conv_id}/messages",
                    json={
                        "ciphertext": _blob("x"),
                        "recipient_keys": [
                            {"recipient": bob["id"], "wrapped_key": _blob("w")}
                        ],
                    },
                )
                self.assertEqual(r.status_code, 403, r.text)

    async def _create_group(self, manager, token, participant_ids, name="Crew"):
        async with get_client(manager.app, self._auth(token)) as ac:
            r = await ac.post(
                "/social/dm/conversations/group",
                json={"participant_ids": participant_ids, "name": name},
            )
            self.assertEqual(r.status_code, 200, r.text)
            return r.json()["id"]

    async def test_group_encrypted_message_fans_out_per_recipient(self):
        """A group encrypted message stores one opaque body plus a distinct
        wrapped key per other participant; each recipient sees only their own
        key, and a non-participant is refused. This is the server contract the
        SPA's per-pair ratchet fan-out (algorithm ``grp-dr-v1``) relies on."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, alice_token, _ = await self._register_and_login(manager)
            bob, bob_token, _ = await self._register_and_login(manager)
            carol, carol_token, _ = await self._register_and_login(manager)
            dave, dave_token, _ = await self._register_and_login(manager)
            conv_id = await self._create_group(
                manager, alice_token, [bob["id"], carol["id"]]
            )

            ciphertext = _blob("group-body")
            bob_wrapped, bob_header = _blob("bob-wrapped"), _blob("bob-header")
            carol_wrapped, carol_header = _blob("carol-wrapped"), _blob("carol-header")

            # Alice fans the single body out to both members with per-pair keys.
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post(
                    f"/e2ee/dm/conversations/{conv_id}/messages",
                    json={
                        "ciphertext": ciphertext,
                        "algorithm": "grp-dr-v1",
                        "recipient_keys": [
                            {
                                "recipient": bob["id"],
                                "wrapped_key": bob_wrapped,
                                "header": bob_header,
                            },
                            {
                                "recipient": carol["id"],
                                "wrapped_key": carol_wrapped,
                                "header": carol_header,
                            },
                        ],
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)

            # Bob gets his own wrapped key + header and the shared body.
            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get(f"/e2ee/dm/conversations/{conv_id}/messages")
                self.assertEqual(r.status_code, 200, r.text)
                m = r.json()["messages"][0]
                self.assertFalse(m["is_sender"])
                self.assertEqual(m["algorithm"], "grp-dr-v1")
                self.assertEqual(m["ciphertext"], ciphertext)
                self.assertEqual(m["wrapped_key"], bob_wrapped)
                self.assertEqual(m["header"], bob_header)

            # Carol gets a DIFFERENT wrapped key for the same body.
            async with get_client(manager.app, self._auth(carol_token)) as ac:
                r = await ac.get(f"/e2ee/dm/conversations/{conv_id}/messages")
                self.assertEqual(r.status_code, 200, r.text)
                m = r.json()["messages"][0]
                self.assertEqual(m["ciphertext"], ciphertext)
                self.assertEqual(m["wrapped_key"], carol_wrapped)
                self.assertNotEqual(m["wrapped_key"], bob_wrapped)

            # Dave is not a participant and cannot read the group at all.
            async with get_client(manager.app, self._auth(dave_token)) as ac:
                r = await ac.get(f"/e2ee/dm/conversations/{conv_id}/messages")
                self.assertEqual(r.status_code, 403, r.text)

    async def test_group_message_must_cover_all_other_participants(self):
        """Omitting a member from ``recipient_keys`` is rejected, so no group
        member is silently left unable to decrypt."""
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, alice_token, _ = await self._register_and_login(manager)
            bob, _, _ = await self._register_and_login(manager)
            carol, _, _ = await self._register_and_login(manager)
            conv_id = await self._create_group(
                manager, alice_token, [bob["id"], carol["id"]]
            )

            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post(
                    f"/e2ee/dm/conversations/{conv_id}/messages",
                    json={
                        "ciphertext": _blob("body"),
                        "algorithm": "grp-dr-v1",
                        # Only Bob covered — Carol is missing.
                        "recipient_keys": [
                            {"recipient": bob["id"], "wrapped_key": _blob("w")}
                        ],
                    },
                )
                self.assertEqual(r.status_code, 400, r.text)

    async def test_paid_message_locked_until_unlock(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, alice_token, _ = await self._register_and_login(manager)
            bob, bob_token, _ = await self._register_and_login(manager)
            conv_id = await self._start_conversation(manager, alice_token, bob["id"])

            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post(
                    f"/e2ee/dm/conversations/{conv_id}/messages",
                    json={
                        "ciphertext": _blob("paid"),
                        "recipient_keys": [
                            {
                                "recipient": bob["id"],
                                "wrapped_key": _blob("w"),
                                "header": _blob("h"),
                            }
                        ],
                        "price_scrip": "2.5",
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
                msg_id = r.json()["id"]
                self.assertTrue(r.json()["is_paid_content"])

            # Bob sees it locked: no ciphertext, no key.
            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get(f"/e2ee/dm/conversations/{conv_id}/messages")
                m = r.json()["messages"][0]
                self.assertTrue(m["locked"])
                self.assertIsNone(m["ciphertext"])
                self.assertIsNone(m["wrapped_key"])

                # Fetching the key before payment is gated (402).
                r = await ac.get(f"/e2ee/dm/messages/{msg_id}/key")
                self.assertEqual(r.status_code, 402, r.text)

    async def test_legacy_plaintext_hidden_on_cutover(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, alice_token, _ = await self._register_and_login(manager)
            bob, bob_token, _ = await self._register_and_login(manager)
            conv_id = await self._start_conversation(manager, alice_token, bob["id"])

            # Legacy plaintext message exists first.
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post(
                    f"/social/dm/conversations/{conv_id}/messages",
                    json={"content": "legacy plaintext"},
                )
                self.assertEqual(r.status_code, 200, r.text)

                r = await ac.get(f"/social/dm/conversations/{conv_id}/messages")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertGreaterEqual(len(r.json()), 1)

                # Cut the conversation over to encrypted mode.
                r = await ac.post(f"/e2ee/dm/conversations/{conv_id}/encrypt")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertTrue(r.json()["is_encrypted"])

                # Plaintext history is now hidden.
                r = await ac.get(f"/social/dm/conversations/{conv_id}/messages")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(len(r.json()), 0)


if __name__ == "__main__":
    unittest.main()
