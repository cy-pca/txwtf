"""
Tests for per-device encrypted DMs, phase S3 of
docs/roadmap/MULTI_DEVICE_E2EE.md.

- The c1a0ec migration on SQLite.
- ``dr-v2`` sends: the coverage rule, 409 ``E2EEDeviceMismatch`` with
  ``missing`` and ``extra`` and nothing stored; revoked, pending and inactive
  devices not required; ``dr-v1`` keys for v1 participants and
  ``unreachable``.
- Listing by ``device_id``, the sender's other devices, ``for_other_device``,
  and the view without ``device_id``.
- Paid unlock across devices, per-device receipts, ``rewrap-v2`` rows,
  revocation deleting undelivered rows, backup version 2.

Run CI-style with file-backed SQLite:

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/e2ee.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/e2ee.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_e2ee_dm_devices.py
"""

import asyncio
import base64
import os
import tempfile
import unittest
import uuid
from decimal import Decimal

import sqlalchemy as sa
from asgi_lifespan import LifespanManager
from sqlmodel import func, select

from txwtf.core.db import get_session
from txwtf.core.model import (
    E2EEDevice,
    EncryptedMessage,
    EncryptedMessageKey,
)
from txwtf.core.scrip import get_scrip_balance, mint_scrip
from tests.test_e2ee_account import _AccountTest, account_body
from tests.test_e2ee_devices import _load_migration, _run, make_device_material
from tests.test_e2ee_keys import get_client


def _blob(prefix: str) -> str:
    return base64.b64encode(os.urandom(24)).decode("ascii") + f"::{prefix}"


class TestPerDeviceKeyMigration(unittest.TestCase):
    """c1a0ec on a SQLite database shaped like one before it."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.engine = sa.create_engine(
            f"sqlite:///{os.path.join(self._dir.name, 'pre_s3.db')}"
        )
        with self.engine.begin() as conn:
            for table in ("objectmetadata", '"user"', "conversation"):
                conn.execute(sa.text(f"CREATE TABLE {table} (id INTEGER PRIMARY KEY)"))
        for name in (
            "d0e1f2_add_e2ee_key_tables.py",
            "e1f2a3_add_encrypted_dm_tables.py",
            "c1a0ea_e2ee_devices.py",
            "c1a0eb_e2ee_account_keys.py",
        ):
            _run(self.engine, _load_migration(name).upgrade)
        self.s3 = _load_migration("c1a0ec_e2ee_per_device_message_keys.py")
        with self.engine.begin() as conn:
            conn.execute(sa.text('INSERT INTO "user" (id) VALUES (1), (2)'))
            conn.execute(sa.text("INSERT INTO conversation (id) VALUES (1)"))
            conn.execute(
                sa.text(
                    "INSERT INTO encrypted_message (id, conversation_id, sender_id,"
                    " ciphertext, algorithm, is_paid_content, unlock_count,"
                    " revenue_scrip, is_ephemeral, reaction_count, deleted)"
                    " VALUES (1, 1, 1, 'body', 'dr-v1', 0, 0, 0, 0, 0, 0)"
                )
            )
            conn.execute(
                sa.text(
                    "INSERT INTO encrypted_message_key (encrypted_message_id,"
                    " recipient_id, wrapped_key, header, released)"
                    " VALUES (1, 2, 'wrapped', 'header', 1)"
                )
            )

    def tearDown(self):
        self.engine.dispose()
        self._dir.cleanup()

    def _insert_key(self, conn, recipient_id, device_id):
        conn.execute(
            sa.text(
                "INSERT INTO encrypted_message_key (encrypted_message_id,"
                " recipient_id, recipient_device_id, algorithm, wrapped_key,"
                " released) VALUES (1, :r, :d, 'dr-v2', 'w', 1)"
            ),
            {"r": recipient_id, "d": device_id},
        )

    def test_upgrade_keeps_rows_as_device_1s_and_matches_the_models(self):
        _run(self.engine, self.s3.upgrade)
        _run(self.engine, self.s3.upgrade)  # a rerun changes nothing

        inspector = sa.inspect(self.engine)
        for model in (EncryptedMessage, EncryptedMessageKey):
            table = model.__table__
            self.assertEqual(
                {c["name"] for c in inspector.get_columns(table.name)},
                {c.name for c in table.columns},
            )
        self.assertEqual(
            {
                u["name"]
                for u in inspector.get_unique_constraints("encrypted_message_key")
            },
            {"uq_encrypted_message_key_msg_recipient_device"},
        )
        with self.engine.begin() as conn:
            self.assertEqual(
                conn.execute(
                    sa.text(
                        "SELECT recipient_device_id, algorithm, envelope,"
                        " wrapped_key FROM encrypted_message_key"
                    )
                ).all(),
                [(None, None, None, "wrapped")],
            )
            self.assertIsNone(
                conn.execute(
                    sa.text("SELECT sender_device_id FROM encrypted_message")
                ).scalar()
            )
            # One row per device of a recipient, and the sender's own.
            self._insert_key(conn, 2, 2)
            self._insert_key(conn, 1, 2)
        with self.assertRaises(sa.exc.IntegrityError):
            with self.engine.begin() as conn:
                self._insert_key(conn, 2, 2)

    def test_downgrade_keeps_device_1s_rows(self):
        _run(self.engine, self.s3.upgrade)
        with self.engine.begin() as conn:
            self._insert_key(conn, 2, 2)
        _run(self.engine, self.s3.downgrade)

        inspector = sa.inspect(self.engine)
        self.assertNotIn(
            "recipient_device_id",
            {c["name"] for c in inspector.get_columns("encrypted_message_key")},
        )
        self.assertNotIn(
            "sender_device_id",
            {c["name"] for c in inspector.get_columns("encrypted_message")},
        )
        self.assertEqual(
            {
                u["name"]
                for u in inspector.get_unique_constraints("encrypted_message_key")
            },
            {"uq_encrypted_message_key_msg_recipient"},
        )
        with self.engine.begin() as conn:
            self.assertEqual(
                conn.execute(
                    sa.text(
                        "SELECT recipient_id, wrapped_key FROM encrypted_message_key"
                    )
                ).all(),
                [(2, "wrapped")],
            )


class _DeviceDMTest(_AccountTest):
    """Accounts whose devices are on a signed list, and conversations."""

    async def _account(self, manager, *, new_devices=1, dual_stack=True):
        """A user with device 1 (dual-stack if ``dual_stack``) and
        ``new_devices`` more, all active.

        Returns a dict: ``user``, ``id``, ``token``, ``name``, ``ak``, ``abk``,
        ``devices`` and ``version`` (the list's).
        """
        user, token, name = await self._register_and_login(manager)
        async with get_client(manager.app, self._auth(token)) as ac:
            ak, abk, devices = await self._with_devices(ac, new_devices=new_devices)
            if dual_stack:
                r = await ac.post(
                    "/e2ee/devices",
                    json={
                        "claim_legacy": True,
                        "claim_id": uuid.uuid4().hex,
                        "identity_key_ed25519": devices[0]["identity_key_ed25519"],
                        "protocols": ["dr-v1", "dr-v2"],
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
            r = await ac.put(
                "/e2ee/account",
                json=account_body(ak, abk, user["id"], 1, devices),
            )
            self.assertEqual(r.status_code, 200, r.text)
        return {
            "user": user,
            "id": user["id"],
            "token": token,
            "name": name,
            "ak": ak,
            "abk": abk,
            "devices": await self._devices_of(manager, token),
            "version": 1,
        }

    async def _v1_user(self, manager):
        """A user with only a legacy identity, as an old client leaves it."""
        user, token, name = await self._register_and_login(manager)
        async with get_client(manager.app, self._auth(token)) as ac:
            r = await ac.post("/e2ee/keys", json=make_device_material()[0])
            self.assertEqual(r.status_code, 200, r.text)
        return {"user": user, "id": user["id"], "token": token, "name": name}

    async def _devices_of(self, manager, token):
        async with get_client(manager.app, self._auth(token)) as ac:
            return await self._devices(ac)

    async def _add_device(self, manager, account, *, activate=True):
        """Register one more device for ``account``; list it if ``activate``."""
        async with get_client(manager.app, self._auth(account["token"])) as ac:
            r = await ac.post("/e2ee/devices", json=make_device_material()[0])
            self.assertEqual(r.status_code, 200, r.text)
            device_id = r.json()["device_id"]
            if activate:
                devices = await self._devices(ac)
                listed = [d for d in devices if d["status"] in ("active", "pending")]
                revoked = [d["device_id"] for d in devices if d["status"] == "revoked"]
                account["version"] += 1
                r = await ac.put(
                    "/e2ee/account/devices",
                    json={
                        k: v
                        for k, v in account_body(
                            account["ak"],
                            account["abk"],
                            account["id"],
                            account["version"],
                            listed,
                            revoked,
                        ).items()
                        if k in ("device_list", "device_list_signature")
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
        return device_id

    async def _set_status(self, user_id, device_id, status):
        async with get_session(self._app._engine) as session:
            device = (
                await session.exec(
                    select(E2EEDevice).where(
                        E2EEDevice.user_id == user_id,
                        E2EEDevice.device_id == device_id,
                    )
                )
            ).first()
            device.status = status
            session.add(device)
            await session.commit()

    async def _conversation(self, manager, owner, *others):
        async with get_client(manager.app, self._auth(owner["token"])) as ac:
            if len(others) == 1:
                r = await ac.post(
                    f"/social/dm/conversations?other_user_id={others[0]['id']}"
                )
            else:
                r = await ac.post(
                    "/social/dm/conversations/group",
                    json={"participant_ids": [o["id"] for o in others], "name": "g"},
                )
            self.assertEqual(r.status_code, 200, r.text)
            return r.json()["id"]

    @staticmethod
    def _key(account, device_id, algorithm="dr-v2", **extra):
        return dict(
            recipient=account["id"],
            device_id=device_id,
            algorithm=algorithm,
            wrapped_key=_blob(f"{account['id']}:{device_id}"),
            header=_blob("header"),
            **extra,
        )

    async def _send(self, manager, sender, conv_id, keys, *, device_id, **extra):
        async with get_client(manager.app, self._auth(sender["token"])) as ac:
            return await ac.post(
                f"/e2ee/dm/conversations/{conv_id}/messages",
                params={"device_id": device_id} if device_id is not None else None,
                json=dict(
                    ciphertext=_blob("body"),
                    recipient_keys=keys,
                    algorithm="dr-v2",
                    **extra,
                ),
            )

    async def _list(self, manager, account, conv_id, device_id=None):
        async with get_client(manager.app, self._auth(account["token"])) as ac:
            r = await ac.get(
                f"/e2ee/dm/conversations/{conv_id}/messages",
                params={"device_id": device_id} if device_id is not None else None,
            )
            self.assertEqual(r.status_code, 200, r.text)
            return r.json()["messages"]

    async def _count(self, model):
        async with get_session(self._app._engine) as session:
            return (await session.exec(select(func.count()).select_from(model))).one()


class TestCoverage(_DeviceDMTest):
    async def test_missing_and_extra_devices_get_409_and_nothing_is_stored(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice = await self._account(manager, new_devices=1)
            bob = await self._account(manager, new_devices=1)
            conv_id = await self._conversation(manager, alice, bob)

            # From Alice's device 2: Bob's devices 1 and 2, and Alice's 1.
            r = await self._send(
                manager, alice, conv_id, [self._key(bob, 1)], device_id=2
            )
            self.assertEqual(r.status_code, 409, r.text)
            body = r.json()
            self.assertIn("E2EEDeviceMismatch", body["detail"])
            self.assertEqual(
                body["missing"],
                sorted(
                    [
                        {"user_id": alice["id"], "device_id": 1, "algorithm": "dr-v2"},
                        {"user_id": bob["id"], "device_id": 2, "algorithm": "dr-v2"},
                    ],
                    key=lambda e: (e["user_id"], e["device_id"]),
                ),
            )
            self.assertEqual(body["extra"], [])

            # Keys for the sending device itself and for devices Bob doesn't
            # have are extra.
            keys = [
                self._key(bob, 1),
                self._key(bob, 2),
                self._key(alice, 1),
                self._key(alice, 2),
                self._key(bob, 9),
            ]
            r = await self._send(manager, alice, conv_id, keys, device_id=2)
            self.assertEqual(r.status_code, 409, r.text)
            self.assertEqual(r.json()["missing"], [])
            self.assertEqual(
                r.json()["extra"],
                sorted(
                    [
                        {"user_id": alice["id"], "device_id": 2},
                        {"user_id": bob["id"], "device_id": 9},
                    ],
                    key=lambda e: (e["user_id"], e["device_id"]),
                ),
            )

            # Nothing was stored, the cutover included.
            self.assertEqual(await self._count(EncryptedMessage), 0)
            self.assertEqual(await self._count(EncryptedMessageKey), 0)
            async with get_client(manager.app, self._auth(alice["token"])) as ac:
                r = await ac.get("/social/dm/conversations")
                conv = next(c for c in r.json() if c["id"] == conv_id)
                self.assertFalse(conv["is_encrypted"])

            r = await self._send(
                manager,
                alice,
                conv_id,
                [self._key(bob, 1), self._key(bob, 2), self._key(alice, 1)],
                device_id=2,
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["sender_device_id"], 2)
            self.assertEqual(r.json()["algorithm"], "dr-v2")
            self.assertEqual(await self._count(EncryptedMessageKey), 3)

    async def test_revoked_pending_and_inactive_devices_are_not_required(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice = await self._account(manager, new_devices=1)
            bob = await self._account(manager, new_devices=3)
            conv_id = await self._conversation(manager, alice, bob)
            # Bob: 3 revoked, 4 inactive, 5 pending (on no list).
            async with get_client(manager.app, self._auth(bob["token"])) as ac:
                r = await ac.delete("/e2ee/devices/3")
                self.assertEqual(r.status_code, 200, r.text)
            await self._set_status(bob["id"], 4, "inactive")
            await self._add_device(manager, bob, activate=False)

            needed = [self._key(bob, 1), self._key(bob, 2), self._key(alice, 1)]
            for did in (3, 4, 5):
                r = await self._send(
                    manager, alice, conv_id, needed + [self._key(bob, did)], device_id=2
                )
                self.assertEqual(r.status_code, 409, r.text)
                self.assertEqual(r.json()["missing"], [])
                self.assertEqual(
                    r.json()["extra"], [{"user_id": bob["id"], "device_id": did}]
                )
            r = await self._send(manager, alice, conv_id, needed, device_id=2)
            self.assertEqual(r.status_code, 200, r.text)

    async def test_the_sending_device_must_be_named_active_and_v2(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice = await self._account(manager, new_devices=1, dual_stack=False)
            bob = await self._account(manager, new_devices=0)
            conv_id = await self._conversation(manager, alice, bob)
            pending = await self._add_device(manager, alice, activate=False)
            keys = [self._key(bob, 1), self._key(alice, 2)]

            r = await self._send(manager, alice, conv_id, keys, device_id=None)
            self.assertEqual(r.status_code, 400, r.text)
            # Device 1 never claimed dr-v2, and a pending device isn't listed.
            for did in (1, pending):
                r = await self._send(manager, alice, conv_id, keys, device_id=did)
                self.assertEqual(r.status_code, 400, r.text)
            r = await self._send(manager, alice, conv_id, keys, device_id=7)
            self.assertEqual(r.status_code, 404, r.text)
            self.assertIn("E2EEDeviceNotFound", r.text)
            self.assertEqual(await self._count(EncryptedMessage), 0)

            # dr-v1 is device 1's: another device can't send it.
            async with get_client(manager.app, self._auth(alice["token"])) as ac:
                for did, status in ((2, 400), (1, 200)):
                    r = await ac.post(
                        f"/e2ee/dm/conversations/{conv_id}/messages",
                        headers={"X-E2EE-Device": str(did)},
                        json={
                            "ciphertext": _blob("v1"),
                            "recipient_keys": [
                                {"recipient": bob["id"], "wrapped_key": _blob("w")}
                            ],
                        },
                    )
                    self.assertEqual(r.status_code, status, r.text)
                self.assertEqual(r.json()["sender_device_id"], 1)

    async def test_v1_participants_get_a_dr_v1_key_or_are_unreachable(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice = await self._account(manager, new_devices=1)
            bob = await self._account(manager, new_devices=1)
            carol = await self._v1_user(manager)
            conv_id = await self._conversation(manager, alice, bob, carol)
            v2_keys = [self._key(bob, 1), self._key(bob, 2)]

            # From device 2, Carol (no dr-v2 device) is missing, and a dr-v1
            # key for her is extra: only device 1 writes dr-v1.
            r = await self._send(
                manager, alice, conv_id, v2_keys + [self._key(alice, 1)], device_id=2
            )
            self.assertEqual(r.status_code, 409, r.text)
            self.assertEqual(
                r.json()["missing"],
                [{"user_id": carol["id"], "device_id": 1, "algorithm": "dr-v1"}],
            )
            r = await self._send(
                manager,
                alice,
                conv_id,
                v2_keys
                + [self._key(alice, 1), self._key(carol, 1, "dr-v1", envelope="x")],
                device_id=2,
            )
            self.assertEqual(r.status_code, 409, r.text)
            self.assertEqual(
                r.json()["extra"], [{"user_id": carol["id"], "device_id": 1}]
            )

            # Named unreachable, she gets nothing.
            r = await self._send(
                manager,
                alice,
                conv_id,
                v2_keys + [self._key(alice, 1)],
                device_id=2,
                unreachable=[carol["id"]],
            )
            self.assertEqual(r.status_code, 200, r.text)
            # unreachable is only for other participants.
            r = await self._send(
                manager,
                alice,
                conv_id,
                v2_keys + [self._key(alice, 1)],
                device_id=2,
                unreachable=[carol["id"], 99999],
            )
            self.assertEqual(r.status_code, 400, r.text)

            # Device 1 (dual-stack) writes Carol a dr-v1 key with its own
            # X3DH envelope, and covers Alice's device 2.
            carol_key = self._key(carol, 1, "dr-v1", envelope="carol-envelope")
            r = await self._send(
                manager,
                alice,
                conv_id,
                v2_keys + [self._key(alice, 2), carol_key],
                device_id=1,
            )
            self.assertEqual(r.status_code, 200, r.text)
            msg_id = r.json()["id"]

            # Carol's old client sees a plain dr-v1 message.
            seen = await self._list(manager, carol, conv_id)
            by_id = {m["id"]: m for m in seen}
            m = by_id[msg_id]
            self.assertEqual(m["algorithm"], "dr-v1")
            self.assertEqual(m["envelope"], "carol-envelope")
            self.assertEqual(m["wrapped_key"], carol_key["wrapped_key"])
            self.assertEqual(m["header"], carol_key["header"])
            self.assertIsNotNone(m["ciphertext"])
            # The earlier message had no key for her.
            other = next(x for x in seen if x["id"] != msg_id)
            self.assertIsNone(other["ciphertext"])
            self.assertIsNone(other["wrapped_key"])
            self.assertEqual(other["algorithm"], "dr-v2")


class TestListing(_DeviceDMTest):
    async def _setup(self, manager):
        alice = await self._account(manager, new_devices=1)
        bob = await self._account(manager, new_devices=2)
        conv_id = await self._conversation(manager, alice, bob)
        keys = {
            (bob["id"], 1): self._key(bob, 1),
            (bob["id"], 2): self._key(bob, 2),
            (bob["id"], 3): self._key(bob, 3),
            (alice["id"], 1): self._key(alice, 1),
        }
        r = await self._send(manager, alice, conv_id, list(keys.values()), device_id=2)
        self.assertEqual(r.status_code, 200, r.text)
        return alice, bob, conv_id, keys, r.json()["id"]

    async def test_each_device_sees_its_own_row(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, bob, conv_id, keys, msg_id = await self._setup(manager)

            for did in (1, 2, 3):
                (m,) = await self._list(manager, bob, conv_id, did)
                self.assertEqual(m["id"], msg_id)
                self.assertFalse(m["is_sender"])
                self.assertEqual(m["sender_device_id"], 2)
                self.assertEqual(m["algorithm"], "dr-v2")
                self.assertEqual(m["key_algorithm"], "dr-v2")
                self.assertEqual(
                    m["wrapped_key"], keys[(bob["id"], did)]["wrapped_key"]
                )
                self.assertEqual(m["header"], keys[(bob["id"], did)]["header"])
                self.assertFalse(m["for_other_device"])

            # The dedicated key endpoint agrees, by query or header.
            async with get_client(manager.app, self._auth(bob["token"])) as ac:
                r = await ac.get(
                    f"/e2ee/dm/messages/{msg_id}/key", headers={"X-E2EE-Device": "3"}
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(
                    r.json()["wrapped_key"], keys[(bob["id"], 3)]["wrapped_key"]
                )
                r = await ac.get(
                    f"/e2ee/dm/messages/{msg_id}/key",
                    params={"device_id": 2},
                    headers={"X-E2EE-Device": "3"},
                )
                self.assertEqual(r.status_code, 400, r.text)

    async def test_the_senders_other_devices_see_their_copy(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, bob, conv_id, keys, msg_id = await self._setup(manager)

            (m,) = await self._list(manager, alice, conv_id, 1)
            self.assertTrue(m["is_sender"])
            self.assertEqual(m["wrapped_key"], keys[(alice["id"], 1)]["wrapped_key"])
            self.assertIsNotNone(m["ciphertext"])
            self.assertFalse(m["for_other_device"])

            # The sending device keeps its plaintext: no row, nothing missing.
            (m,) = await self._list(manager, alice, conv_id, 2)
            self.assertTrue(m["is_sender"])
            self.assertIsNotNone(m["ciphertext"])
            self.assertIsNone(m["wrapped_key"])
            self.assertFalse(m["for_other_device"])

    async def test_for_other_device(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, bob, conv_id, keys, msg_id = await self._setup(manager)
            # A device Bob adds later has no key for the earlier message.
            new = await self._add_device(manager, bob)

            (m,) = await self._list(manager, bob, conv_id, new)
            self.assertTrue(m["for_other_device"])
            self.assertIsNone(m["ciphertext"])
            self.assertIsNone(m["wrapped_key"])

            # The same for a device Alice adds after sending.
            new_alice = await self._add_device(manager, alice)
            (m,) = await self._list(manager, alice, conv_id, new_alice)
            self.assertTrue(m["for_other_device"])
            self.assertIsNone(m["wrapped_key"])

    async def test_without_device_id_it_is_device_1s_view(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, bob, conv_id, keys, msg_id = await self._setup(manager)
            (m,) = await self._list(manager, bob, conv_id)
            self.assertEqual(m["wrapped_key"], keys[(bob["id"], 1)]["wrapped_key"])
            self.assertEqual(m["algorithm"], "dr-v2")

            async with get_client(manager.app, self._auth(bob["token"])) as ac:
                r = await ac.get(f"/e2ee/dm/messages/{msg_id}/key")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(
                    r.json()["wrapped_key"], keys[(bob["id"], 1)]["wrapped_key"]
                )

            # Revoke Bob's device 1: without device_id there's no row left,
            # and the others' rows say why.
            async with get_client(manager.app, self._auth(bob["token"])) as ac:
                r = await ac.delete("/e2ee/devices/1")
                self.assertEqual(r.status_code, 200, r.text)
            (m,) = await self._list(manager, bob, conv_id)
            self.assertIsNone(m["wrapped_key"])
            self.assertIsNone(m["ciphertext"])
            self.assertTrue(m["for_other_device"])

    async def test_device_id_must_be_a_live_device_of_the_caller(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, bob, conv_id, keys, msg_id = await self._setup(manager)
            before = {d["device_id"]: d["last_seen_at"] for d in bob["devices"]}
            # MySQL keeps DATETIME to the second: let the clock pass one so
            # the listing's touch is later than the setup's.
            await asyncio.sleep(1.1)
            await self._list(manager, bob, conv_id, 2)
            after = {
                d["device_id"]: d["last_seen_at"]
                for d in await self._devices_of(manager, bob["token"])
            }
            self.assertGreater(after[2], before[2])
            self.assertEqual(after[3], before[3])

            async with get_client(manager.app, self._auth(bob["token"])) as ac:
                r = await ac.delete("/e2ee/devices/3")
                self.assertEqual(r.status_code, 200, r.text)
                for did in (3, 9):
                    r = await ac.get(
                        f"/e2ee/dm/conversations/{conv_id}/messages",
                        params={"device_id": did},
                    )
                    self.assertEqual(r.status_code, 404, r.text)
                r = await ac.get(
                    f"/e2ee/dm/conversations/{conv_id}/messages",
                    headers={"X-E2EE-Device": "two"},
                )
                self.assertEqual(r.status_code, 400, r.text)

    async def test_receipts_are_per_device(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, bob, conv_id, keys, msg_id = await self._setup(manager)
            await self._list(manager, bob, conv_id, 2)
            async with get_client(manager.app, self._auth(bob["token"])) as ac:
                r = await ac.post(
                    f"/e2ee/dm/conversations/{conv_id}/read",
                    params={"device_id": 3},
                    json={"up_to_id": msg_id},
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["marked"], 1)

            (m,) = await self._list(manager, alice, conv_id, 2)
            receipts = {(r["user_id"], r["device_id"]): r for r in m["receipts"]}
            self.assertEqual(
                set(receipts), {(bob["id"], 1), (bob["id"], 2), (bob["id"], 3)}
            )
            self.assertIsNone(receipts[(bob["id"], 1)]["delivered_at"])
            self.assertIsNotNone(receipts[(bob["id"], 2)]["delivered_at"])
            self.assertIsNone(receipts[(bob["id"], 2)]["read_at"])
            self.assertIsNotNone(receipts[(bob["id"], 3)]["delivered_at"])
            self.assertIsNotNone(receipts[(bob["id"], 3)]["read_at"])


class TestPaidUnlock(_DeviceDMTest):
    async def test_an_unlock_releases_every_device_of_the_payer(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice = await self._account(manager, new_devices=1)
            bob = await self._account(manager, new_devices=1)
            conv_id = await self._conversation(manager, alice, bob)
            keys = [self._key(bob, 1), self._key(bob, 2), self._key(alice, 1)]
            r = await self._send(
                manager, alice, conv_id, keys, device_id=2, price_scrip="2.5"
            )
            self.assertEqual(r.status_code, 200, r.text)
            msg_id = r.json()["id"]

            # The sender's own copy is never locked.
            (m,) = await self._list(manager, alice, conv_id, 1)
            self.assertFalse(m["locked"])
            self.assertEqual(m["wrapped_key"], keys[2]["wrapped_key"])

            for did in (1, 2):
                (m,) = await self._list(manager, bob, conv_id, did)
                self.assertTrue(m["locked"])
                self.assertIsNone(m["wrapped_key"])

            async with get_session(self._app._engine) as session:
                await mint_scrip(session, bob["id"], Decimal("10"), "test_funding")
                await session.commit()
            async with get_client(manager.app, self._auth(bob["token"])) as ac:
                r = await ac.post(
                    f"/e2ee/dm/messages/{msg_id}/unlock", params={"device_id": 2}
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["wrapped_key"], keys[1]["wrapped_key"])
                self.assertEqual(Decimal(r.json()["amount_paid"]), Decimal("2.5"))
                # Again, from device 1: no second charge.
                r = await ac.post(f"/e2ee/dm/messages/{msg_id}/unlock")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["wrapped_key"], keys[0]["wrapped_key"])
                self.assertNotIn("amount_paid", r.json())

            for did, key in ((1, keys[0]), (2, keys[1])):
                (m,) = await self._list(manager, bob, conv_id, did)
                self.assertFalse(m["locked"])
                self.assertEqual(m["wrapped_key"], key["wrapped_key"])
                self.assertEqual(m["unlock_count"], 1)
            async with get_session(self._app._engine) as session:
                self.assertEqual(
                    await get_scrip_balance(session, bob["id"]), Decimal("7.5")
                )


class TestRewrap(_DeviceDMTest):
    async def _rewrap(self, manager, account, keys, device_id=None):
        async with get_client(manager.app, self._auth(account["token"])) as ac:
            return await ac.post(
                "/e2ee/dm/messages/keys",
                params={"device_id": device_id} if device_id is not None else None,
                json={"keys": keys},
            )

    @staticmethod
    def _entry(message_id, device_id):
        return {
            "message_id": message_id,
            "device_id": device_id,
            "wrapped_key": _blob(f"rewrap:{message_id}:{device_id}"),
            "header": _blob("from-device"),
        }

    async def test_rewrap_for_own_devices_on_readable_messages(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice = await self._account(manager, new_devices=0)
            bob = await self._account(manager, new_devices=0)
            conv_id = await self._conversation(manager, alice, bob)
            # A v1 message from Alice's device 1: Bob's device 1 only.
            async with get_client(manager.app, self._auth(alice["token"])) as ac:
                r = await ac.post(
                    f"/e2ee/dm/conversations/{conv_id}/messages",
                    json={
                        "ciphertext": _blob("v1"),
                        "recipient_keys": [
                            {"recipient": bob["id"], "wrapped_key": _blob("w")}
                        ],
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
                msg_id = r.json()["id"]
            bob_new = await self._add_device(manager, bob)
            alice_new = await self._add_device(manager, alice)

            entry = self._entry(msg_id, bob_new)
            r = await self._rewrap(manager, bob, [entry], device_id=1)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(
                r.json(),
                {
                    "added": [{"message_id": msg_id, "device_id": bob_new}],
                    "skipped": [],
                },
            )
            (m,) = await self._list(manager, bob, conv_id, bob_new)
            self.assertEqual(m["key_algorithm"], "rewrap-v2")
            self.assertEqual(m["wrapped_key"], entry["wrapped_key"])
            self.assertIsNotNone(m["ciphertext"])
            self.assertFalse(m["for_other_device"])

            # A device that has a key keeps it.
            r = await self._rewrap(
                manager, bob, [self._entry(msg_id, bob_new), self._entry(msg_id, 1)]
            )
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(r.json()["added"], [])
            self.assertEqual(len(r.json()["skipped"]), 2)
            (m,) = await self._list(manager, bob, conv_id, bob_new)
            self.assertEqual(m["wrapped_key"], entry["wrapped_key"])

            # The sender can re-wrap what it sent for its own devices.
            r = await self._rewrap(manager, alice, [self._entry(msg_id, alice_new)])
            self.assertEqual(r.status_code, 200, r.text)
            (m,) = await self._list(manager, alice, conv_id, alice_new)
            self.assertTrue(m["is_sender"])
            self.assertEqual(m["key_algorithm"], "rewrap-v2")

    async def test_rewrap_restrictions(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice = await self._account(manager, new_devices=1)
            bob = await self._account(manager, new_devices=0)
            carol = await self._account(manager, new_devices=3)
            conv_ab = await self._conversation(manager, alice, bob)
            conv_ac = await self._conversation(manager, alice, carol)

            async def send(conv_id, keys, **extra):
                r = await self._send(
                    manager, alice, conv_id, keys, device_id=2, **extra
                )
                self.assertEqual(r.status_code, 200, r.text)
                return r.json()["id"]

            ab_keys = [self._key(bob, 1), self._key(alice, 1)]
            to_bob = await send(conv_ab, ab_keys)
            paid = await send(conv_ab, ab_keys, price_scrip="1")
            fleeting = await send(conv_ab, ab_keys, expires_in=3600)
            ac_keys = [self._key(carol, d) for d in (1, 2, 3, 4)] + [
                self._key(alice, 1)
            ]
            to_carol = await send(conv_ac, ac_keys)
            # Bob gets a second device; Carol has 2-4 (3 pending, 4 revoked).
            bob_new = await self._add_device(manager, bob)
            await self._set_status(carol["id"], 3, "pending")
            async with get_client(manager.app, self._auth(carol["token"])) as ac:
                r = await ac.delete("/e2ee/devices/4")
                self.assertEqual(r.status_code, 200, r.text)

            cases = [
                # Rows are always the caller's: a device id Bob doesn't have
                # is refused.
                (bob, self._entry(to_bob, 9), 404, "E2EEDeviceNotFound"),
                # Not a participant of Alice and Carol's conversation.
                (bob, self._entry(to_carol, bob_new), 403, "ConversationAccessDenied"),
                # Paid and not unlocked.
                (bob, self._entry(paid, bob_new), 402, "E2EEKeyNotReleased"),
                # Disappearing messages are never re-wrapped.
                (bob, self._entry(fleeting, bob_new), 400, "InvalidInput"),
                # Only active devices: pending and revoked ones are refused.
                (carol, self._entry(to_carol, 3), 400, "InvalidInput"),
                (carol, self._entry(to_carol, 4), 404, "E2EEDeviceNotFound"),
                (bob, self._entry(999999, bob_new), 404, "E2EEMessageNotFound"),
            ]
            for account, entry, status, code in cases:
                r = await self._rewrap(manager, account, [entry])
                self.assertEqual(r.status_code, status, (entry, r.text))
                self.assertIn(code, r.text)

            # One bad entry refuses the whole call.
            r = await self._rewrap(
                manager,
                bob,
                [self._entry(to_bob, bob_new), self._entry(paid, bob_new)],
            )
            self.assertEqual(r.status_code, 402, r.text)
            async with get_session(self._app._engine) as session:
                rewrapped = (
                    await session.exec(
                        select(func.count())
                        .select_from(EncryptedMessageKey)
                        .where(EncryptedMessageKey.algorithm == "rewrap-v2")
                    )
                ).one()
            self.assertEqual(rewrapped, 0)

            # Once Bob has paid, his new device can have it.
            async with get_session(self._app._engine) as session:
                await mint_scrip(session, bob["id"], Decimal("5"), "test_funding")
                await session.commit()
            async with get_client(manager.app, self._auth(bob["token"])) as ac:
                r = await ac.post(f"/e2ee/dm/messages/{paid}/unlock")
                self.assertEqual(r.status_code, 200, r.text)
            r = await self._rewrap(manager, bob, [self._entry(paid, bob_new)])
            self.assertEqual(r.status_code, 200, r.text)
            self.assertEqual(len(r.json()["added"]), 1)


class TestRevocationAndBackup(_DeviceDMTest):
    async def test_revocation_deletes_undelivered_rows(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice = await self._account(manager, new_devices=1)
            bob = await self._account(manager, new_devices=1)
            conv_id = await self._conversation(manager, alice, bob)
            keys = [self._key(bob, 1), self._key(bob, 2), self._key(alice, 1)]
            r = await self._send(manager, alice, conv_id, keys, device_id=2)
            first = r.json()["id"]
            await self._list(manager, bob, conv_id, 2)  # delivered to device 2
            r = await self._send(manager, alice, conv_id, keys, device_id=2)
            second = r.json()["id"]

            async with get_client(manager.app, self._auth(bob["token"])) as ac:
                r = await ac.delete("/e2ee/devices/2")
                self.assertEqual(r.status_code, 200, r.text)

            async with get_session(self._app._engine) as session:
                rows = (
                    await session.exec(
                        select(
                            EncryptedMessageKey.encrypted_message_id,
                            EncryptedMessageKey.recipient_device_id,
                        ).where(EncryptedMessageKey.recipient_id == bob["id"])
                    )
                ).all()
            self.assertEqual(sorted(rows), [(first, 1), (first, 2), (second, 1)])

            # A signed list revoking device 1 does the same for its rows.
            async with get_client(manager.app, self._auth(alice["token"])) as ac:
                devices = await self._devices(ac)
                alice["version"] += 1
                r = await ac.put(
                    "/e2ee/account/devices",
                    json={
                        k: v
                        for k, v in account_body(
                            alice["ak"],
                            alice["abk"],
                            alice["id"],
                            alice["version"],
                            [devices[1]],
                            [1],
                        ).items()
                        if k in ("device_list", "device_list_signature")
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
            async with get_session(self._app._engine) as session:
                left = (
                    await session.exec(
                        select(func.count())
                        .select_from(EncryptedMessageKey)
                        .where(EncryptedMessageKey.recipient_id == alice["id"])
                    )
                ).one()
            self.assertEqual(left, 0)

    async def test_backup_version_2_is_accepted(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            blob = {
                "ciphertext": _blob("backup"),
                "kdf": "argon2id",
                "kdf_salt": base64.b64encode(os.urandom(16)).decode(),
                "kdf_params": {"opslimit": 3, "memlimit": 67108864},
                "nonce": base64.b64encode(os.urandom(24)).decode(),
            }
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.put("/e2ee/backup", json=dict(blob, version=2))
                self.assertEqual(r.status_code, 200, r.text)
                r = await ac.get("/e2ee/backup")
                self.assertEqual(r.json()["version"], 2)
                r = await ac.put("/e2ee/backup", json=dict(blob, version=3))
                self.assertEqual(r.status_code, 400, r.text)
                r = await ac.get("/e2ee/backup")
                self.assertEqual(r.json()["version"], 2)


if __name__ == "__main__":
    unittest.main()
