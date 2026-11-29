"""
Tests for account keys and signed device lists, phase S2 of
docs/roadmap/MULTI_DEVICE_E2EE.md.

- The c1a0eb migration on SQLite.
- ``PUT /e2ee/account``: the first AK and ABK must be device 1's identity
  keys unless ``reset``; rotation statements; reset.
- ``PUT /e2ee/account/devices``: bad signature, wrong AK and lower versions
  refused; listed devices become active, taken-off ones revoked.
- Revocation, signed and unsigned (``DELETE /e2ee/devices/{id}``).
- ``GET /e2ee/keys/{user}?devices=all``: one OPK per device, ``device_ids``.
- Device messages for linking, and auth.

Run CI-style with file-backed SQLite:

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/e2ee.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/e2ee.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_e2ee_account.py
"""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import sqlalchemy as sa
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from txwtf.core.e2ee_account import (
    DEVICE_LIST_CONTEXT,
    MAX_PENDING_DEVICE_MESSAGES,
    ROTATION_CONTEXT,
)
from txwtf.core.model import E2EEDeviceMessage, UserAccountKey
from tests.test_e2ee_devices import _load_migration, _run, make_device_material
from tests.test_e2ee_keys import (
    _E2EEHTTPTest,
    _b64,
    _x25519_public,
    get_client,
    make_key_material,
)


def _public(key: Ed25519PrivateKey) -> str:
    return _b64(
        key.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
    )


def signed_list(ak, user_id, version, abk, devices, revoked=()):
    """A device list statement signed by ``ak``, as the upload body."""
    raw = json.dumps(
        {
            "v": 1,
            "user_id": user_id,
            "version": version,
            "account_box_x25519": abk,
            "devices": [
                {
                    "device_id": d["device_id"],
                    "identity_key_ed25519": d["identity_key_ed25519"],
                    "identity_key_x25519": d["identity_key_x25519"],
                }
                for d in devices
            ],
            "revoked": sorted(revoked),
        }
    )
    return {
        "device_list": raw,
        "device_list_signature": _b64(ak.sign(DEVICE_LIST_CONTEXT + raw.encode())),
    }


def account_body(ak, abk, user_id, version, devices, revoked=(), **extra):
    return dict(
        signed_list(ak, user_id, version, abk, devices, revoked),
        account_key_ed25519=_public(ak),
        account_box_x25519=abk,
        **extra,
    )


class TestAccountMigration(unittest.TestCase):
    def test_upgrade_rerun_and_downgrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            engine = sa.create_engine(f"sqlite:///{os.path.join(tmp, 's2.db')}")
            with engine.begin() as conn:
                conn.execute(
                    sa.text("CREATE TABLE objectmetadata (id INTEGER PRIMARY KEY)")
                )
                conn.execute(sa.text('CREATE TABLE "user" (id INTEGER PRIMARY KEY)'))
            for name in ("d0e1f2_add_e2ee_key_tables.py", "c1a0ea_e2ee_devices.py"):
                _run(engine, _load_migration(name).upgrade)
            s2 = _load_migration("c1a0eb_e2ee_account_keys.py")
            _run(engine, s2.upgrade)
            _run(engine, s2.upgrade)

            inspector = sa.inspect(engine)
            for model in (UserAccountKey, E2EEDeviceMessage):
                table = model.__table__
                self.assertEqual(
                    {c["name"] for c in inspector.get_columns(table.name)},
                    {c.name for c in table.columns},
                )
                self.assertEqual(
                    {i["name"] for i in inspector.get_indexes(table.name)},
                    {i.name for i in table.indexes},
                )
            self.assertEqual(
                {
                    u["name"]
                    for u in inspector.get_unique_constraints("user_account_key")
                },
                {"uq_user_account_key_user"},
            )

            _run(engine, s2.downgrade)
            tables = set(sa.inspect(engine).get_table_names())
            self.assertFalse({"user_account_key", "e2ee_device_message"} & tables)
            self.assertIn("e2ee_device", tables)
            engine.dispose()


class _AccountTest(_E2EEHTTPTest):
    async def _with_devices(self, ac, *, new_devices=1, num_one_time=3):
        """Publish a legacy identity and register new devices.

        Returns ``(ak, abk, devices)``: device 1's identity signing key (the
        AK), its X25519 key (the ABK) and ``GET /e2ee/devices``.
        """
        legacy, ak = make_device_material(num_one_time=num_one_time)
        r = await ac.post("/e2ee/keys", json=legacy)
        self.assertEqual(r.status_code, 200, r.text)
        for _ in range(new_devices):
            r = await ac.post(
                "/e2ee/devices", json=make_device_material(num_one_time=num_one_time)[0]
            )
            self.assertEqual(r.status_code, 200, r.text)
        return ak, legacy["identity_key_x25519"], await self._devices(ac)

    async def _devices(self, ac):
        r = await ac.get("/e2ee/devices")
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()["devices"]

    async def _statuses(self, ac):
        return {d["device_id"]: d["status"] for d in await self._devices(ac)}


class TestFirstUpload(_AccountTest):
    async def test_first_ak_must_be_device_1s_identity(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, token, alice_name = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)
            uid = alice["id"]
            async with get_client(manager.app, self._auth(token)) as ac:
                ak, abk, devices = await self._with_devices(ac)

                other = Ed25519PrivateKey.generate()
                r = await ac.put(
                    "/e2ee/account", json=account_body(other, abk, uid, 1, devices)
                )
                self.assertEqual(r.status_code, 409, r.text)
                self.assertIn("E2EEIdentityMismatch", r.text)

                other_abk = _x25519_public()
                r = await ac.put(
                    "/e2ee/account", json=account_body(ak, other_abk, uid, 1, devices)
                )
                self.assertEqual(r.status_code, 409, r.text)

                # Signed by another key than the AK it names.
                body = account_body(ak, abk, uid, 1, devices)
                body["device_list_signature"] = signed_list(
                    other, uid, 1, abk, devices
                )["device_list_signature"]
                r = await ac.put("/e2ee/account", json=body)
                self.assertEqual(r.status_code, 400, r.text)
                self.assertIn("E2EEDeviceListInvalid", r.text)

                # A device's keys on the list must be its registered keys.
                wrong = [dict(devices[1], identity_key_x25519=_x25519_public())]
                r = await ac.put(
                    "/e2ee/account",
                    json=account_body(ak, abk, uid, 1, [devices[0]] + wrong),
                )
                self.assertEqual(r.status_code, 400, r.text)

                # The list is for another account.
                r = await ac.put(
                    "/e2ee/account", json=account_body(ak, abk, uid + 1000, 1, devices)
                )
                self.assertEqual(r.status_code, 400, r.text)

                r = await ac.get("/e2ee/account")
                self.assertEqual(r.status_code, 404, r.text)
                self.assertIn("E2EEAccountNotFound", r.text)

                good = account_body(ak, abk, uid, 1, devices)
                r = await ac.put("/e2ee/account", json=good)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["device_list_version"], 1)
                self.assertEqual(await self._statuses(ac), {1: "active", 2: "active"})

                r = await ac.put("/e2ee/account", json=good)
                self.assertEqual(r.status_code, 409, r.text)
                self.assertIn("E2EEDeviceListStale", r.text)

            # Anyone can read it, as sent, without using up prekeys.
            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get(f"/e2ee/account/{alice_name}")
                self.assertEqual(r.status_code, 200, r.text)
                got = r.json()
                self.assertEqual(got["account_key_ed25519"], _public(ak))
                self.assertEqual(got["account_box_x25519"], abk)
                self.assertEqual(got["device_list"], good["device_list"])
                self.assertEqual(
                    got["device_list_signature"], good["device_list_signature"]
                )
                self.assertEqual(got["rotations"], [])

    async def test_account_without_a_legacy_identity_picks_its_ak(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, token, _ = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.post("/e2ee/devices", json=make_device_material()[0])
                self.assertEqual(r.status_code, 200, r.text)
                ak = Ed25519PrivateKey.generate()
                r = await ac.put(
                    "/e2ee/account",
                    json=account_body(
                        ak, _x25519_public(), user["id"], 1, await self._devices(ac)
                    ),
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(await self._statuses(ac), {2: "active"})


class TestDeviceLists(_AccountTest):
    async def test_updates_and_signed_revocation(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, token, _ = await self._register_and_login(manager)
            uid = user["id"]
            async with get_client(manager.app, self._auth(token)) as ac:
                ak, abk, devices = await self._with_devices(ac, new_devices=2)
                one, two, three = devices
                r = await ac.put(
                    "/e2ee/account", json=account_body(ak, abk, uid, 1, [one, two])
                )
                self.assertEqual(r.status_code, 200, r.text)
                # Device 3 is on no list yet: still pending.
                self.assertEqual(
                    await self._statuses(ac), {1: "active", 2: "active", 3: "pending"}
                )

                def put_list(version, listed, revoked=(), signer=ak, box=abk):
                    return ac.put(
                        "/e2ee/account/devices",
                        json=signed_list(signer, uid, version, box, listed, revoked),
                    )

                # Taking device 2 off needs it in revoked.
                r = await put_list(2, [one, three])
                self.assertEqual(r.status_code, 400, r.text)
                # A list signed by some other key.
                r = await put_list(2, [one, three], [2], Ed25519PrivateKey.generate())
                self.assertEqual(r.status_code, 400, r.text)
                # The box key can't change here.
                r = await put_list(2, [one, three], [2], box=_x25519_public())
                self.assertEqual(r.status_code, 400, r.text)
                # Not newer than the stored list.
                r = await put_list(1, [one, three], [2])
                self.assertEqual(r.status_code, 409, r.text)

                r = await put_list(2, [one, three], [2])
                self.assertEqual(r.status_code, 200, r.text)
                after = {d["device_id"]: d for d in await self._devices(ac)}
                self.assertEqual(after[2]["status"], "revoked")
                self.assertIsNotNone(after[2]["revoked_at"])
                self.assertIsNone(after[2]["signed_prekey"])
                self.assertEqual(after[2]["available_one_time_prekeys"], 0)
                self.assertEqual(after[3]["status"], "active")
                self.assertEqual(after[1]["available_one_time_prekeys"], 3)

                # A revoked device stays revoked, and stays in revoked.
                r = await put_list(3, [one, two, three])
                self.assertEqual(r.status_code, 400, r.text)
                r = await put_list(3, [one, three])
                self.assertEqual(r.status_code, 400, r.text)
                r = await ac.post(
                    "/e2ee/devices/2/keys",
                    json={
                        "one_time_prekeys": [
                            {"key_id": 99, "public_key": _x25519_public()}
                        ]
                    },
                )
                self.assertEqual(r.status_code, 404, r.text)

                # A pending device can be turned down through revoked.
                r = await ac.post("/e2ee/devices", json=make_device_material()[0])
                self.assertEqual(r.json()["device_id"], 4)
                r = await put_list(3, [one, three], [2, 4])
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(
                    await self._statuses(ac),
                    {1: "active", 2: "revoked", 3: "active", 4: "revoked"},
                )

                # Without an account there is nothing to update.
                _, other_token, _ = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(other_token)) as ac:
                r = await ac.put(
                    "/e2ee/account/devices",
                    json=signed_list(ak, uid, 9, abk, [one]),
                )
                self.assertEqual(r.status_code, 404, r.text)

    async def test_rotation_needs_both_signatures(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, token, _ = await self._register_and_login(manager)
            uid = user["id"]
            async with get_client(manager.app, self._auth(token)) as ac:
                ak, abk, devices = await self._with_devices(ac)
                r = await ac.put(
                    "/e2ee/account", json=account_body(ak, abk, uid, 1, devices)
                )
                self.assertEqual(r.status_code, 200, r.text)

                new_ak, new_abk = Ed25519PrivateKey.generate(), _x25519_public()
                raw = json.dumps(
                    {
                        "v": 1,
                        "user_id": uid,
                        "from": _public(ak),
                        "to": _public(new_ak),
                        "account_box_x25519": new_abk,
                        "device_list_version": 2,
                    }
                )

                def rotation(old=ak, new=new_ak):
                    return {
                        "statement": raw,
                        "old_signature": _b64(
                            old.sign(ROTATION_CONTEXT + raw.encode())
                        ),
                        "new_signature": _b64(
                            new.sign(ROTATION_CONTEXT + raw.encode())
                        ),
                    }

                r = await ac.put(
                    "/e2ee/account",
                    json=account_body(new_ak, new_abk, uid, 2, devices),
                )
                self.assertEqual(r.status_code, 409, r.text)
                r = await ac.put(
                    "/e2ee/account",
                    json=account_body(
                        new_ak,
                        new_abk,
                        uid,
                        2,
                        devices,
                        rotation=rotation(old=Ed25519PrivateKey.generate()),
                    ),
                )
                self.assertEqual(r.status_code, 400, r.text)
                # The statement must be for this list's version.
                r = await ac.put(
                    "/e2ee/account",
                    json=account_body(
                        new_ak, new_abk, uid, 3, devices, rotation=rotation()
                    ),
                )
                self.assertEqual(r.status_code, 400, r.text)

                r = await ac.put(
                    "/e2ee/account",
                    json=account_body(
                        new_ak, new_abk, uid, 2, devices, rotation=rotation()
                    ),
                )
                self.assertEqual(r.status_code, 200, r.text)
                got = (await ac.get("/e2ee/account")).json()
                self.assertEqual(got["account_key_ed25519"], _public(new_ak))
                self.assertEqual(got["account_box_x25519"], new_abk)
                # Ed25519 signatures are deterministic: the same three strings.
                self.assertEqual(got["rotations"], [rotation()])

                # Lists now need the new AK.
                r = await ac.put(
                    "/e2ee/account/devices",
                    json=signed_list(ak, uid, 3, new_abk, devices),
                )
                self.assertEqual(r.status_code, 400, r.text)
                r = await ac.put(
                    "/e2ee/account/devices",
                    json=signed_list(new_ak, uid, 3, new_abk, devices),
                )
                self.assertEqual(r.status_code, 200, r.text)

    async def test_reset_revokes_every_older_device(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, token, name = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)
            uid = user["id"]
            async with get_client(manager.app, self._auth(token)) as ac:
                ak, abk, devices = await self._with_devices(ac)
                r = await ac.put(
                    "/e2ee/account", json=account_body(ak, abk, uid, 1, devices)
                )
                self.assertEqual(r.status_code, 200, r.text)
                r = await ac.post("/e2ee/devices", json=make_device_material()[0])
                self.assertEqual(r.status_code, 200, r.text)
                fresh = r.json()

                new_ak, new_abk = Ed25519PrivateKey.generate(), _x25519_public()
                # A reset can't keep an older device.
                r = await ac.put(
                    "/e2ee/account",
                    json=account_body(
                        new_ak, new_abk, uid, 2, [devices[1], fresh], [1], reset=True
                    ),
                )
                self.assertEqual(r.status_code, 400, r.text)
                # Every older device must be named in revoked.
                r = await ac.put(
                    "/e2ee/account",
                    json=account_body(
                        new_ak, new_abk, uid, 2, [fresh], [1], reset=True
                    ),
                )
                self.assertEqual(r.status_code, 400, r.text)

                r = await ac.put(
                    "/e2ee/account",
                    json=account_body(
                        new_ak, new_abk, uid, 2, [fresh], [1, 2], reset=True
                    ),
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["rotations"], [])
                self.assertEqual(
                    await self._statuses(ac), {1: "revoked", 2: "revoked", 3: "active"}
                )

                # Device 1 was the legacy identity: the old endpoints stop.
                r = await ac.post("/e2ee/keys", json=make_key_material())
                self.assertEqual(r.status_code, 404, r.text)
                r = await ac.get("/e2ee/keys/me")
                self.assertEqual(r.status_code, 404, r.text)
            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get(f"/e2ee/keys/{name}")
                self.assertEqual(r.status_code, 404, r.text)
                r = await ac.get(f"/e2ee/keys/identity/{uid}")
                self.assertEqual(r.status_code, 404, r.text)
                r = await ac.get(f"/e2ee/keys/{name}?devices=all")
                self.assertEqual(
                    [d["device_id"] for d in r.json()["devices"]], [3], r.text
                )

    async def test_legacy_identity_rotation_puts_device_1_back_to_pending(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, token, name = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)
            uid = user["id"]
            async with get_client(manager.app, self._auth(token)) as ac:
                ak, abk, devices = await self._with_devices(ac)
                r = await ac.put(
                    "/e2ee/account", json=account_body(ak, abk, uid, 1, devices)
                )
                self.assertEqual(r.status_code, 200, r.text)

                # An old client loses its store and publishes a new identity.
                rotated = make_key_material()
                r = await ac.post("/e2ee/keys", json=rotated)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(await self._statuses(ac), {1: "pending", 2: "active"})

            async with get_client(manager.app, self._auth(bob_token)) as ac:
                # v1 peers still reach it; v2 peers don't until a list names it.
                r = await ac.get(f"/e2ee/keys/{name}")
                self.assertEqual(
                    r.json()["identity_key_ed25519"], rotated["identity_key_ed25519"]
                )
                r = await ac.get(f"/e2ee/keys/{name}?devices=all")
                self.assertEqual([d["device_id"] for d in r.json()["devices"]], [2])

            async with get_client(manager.app, self._auth(token)) as ac:
                stale = signed_list(ak, uid, 2, abk, devices)
                r = await ac.put("/e2ee/account/devices", json=stale)
                self.assertEqual(r.status_code, 400, r.text)
                r = await ac.put(
                    "/e2ee/account/devices",
                    json=signed_list(ak, uid, 2, abk, await self._devices(ac)),
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(await self._statuses(ac), {1: "active", 2: "active"})


class TestBundlesAndRevocation(_AccountTest):
    async def test_devices_all_consumes_one_opk_per_device(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, token, name = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)
            _, carol_token, carol = await self._register_and_login(manager)
            uid = alice["id"]
            async with get_client(manager.app, self._auth(token)) as ac:
                ak, abk, devices = await self._with_devices(ac, new_devices=2)
                body = account_body(ak, abk, uid, 1, devices)
                r = await ac.put("/e2ee/account", json=body)
                self.assertEqual(r.status_code, 200, r.text)
                # Device 4: pending, never served.
                r = await ac.post("/e2ee/devices", json=make_device_material()[0])
                self.assertEqual(r.status_code, 200, r.text)
            async with get_client(manager.app, self._auth(carol_token)) as ac:
                r = await ac.post("/e2ee/keys", json=make_key_material())
                self.assertEqual(r.status_code, 200, r.text)

            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get(f"/e2ee/keys/{name}?devices=all")
                self.assertEqual(r.status_code, 200, r.text)
                got = r.json()
                self.assertEqual(got["account"]["device_list"], body["device_list"])
                self.assertEqual([d["device_id"] for d in got["devices"]], [1, 2, 3])
                for bundle, device in zip(got["devices"], devices):
                    self.assertEqual(
                        bundle["identity_key_x25519"], device["identity_key_x25519"]
                    )
                    self.assertEqual(bundle["signed_prekey"], device["signed_prekey"])
                    self.assertIsNotNone(bundle["one_time_prekey"])

                r = await ac.get(f"/e2ee/keys/{name}?devices=all&device_ids=2,4")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual([d["device_id"] for d in r.json()["devices"]], [2])

                for bad in ("devices=some", "device_ids=2", "devices=all&device_ids=x"):
                    r = await ac.get(f"/e2ee/keys/{name}?{bad}")
                    self.assertEqual(r.status_code, 400, bad)

                # An account that never uploaded an AK: device 1 only.
                r = await ac.get(f"/e2ee/keys/{carol}?devices=all")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertIsNone(r.json()["account"])
                self.assertEqual([d["device_id"] for d in r.json()["devices"]], [1])

            async with get_client(manager.app, self._auth(token)) as ac:
                left = {
                    d["device_id"]: d["available_one_time_prekeys"]
                    for d in await self._devices(ac)
                }
                self.assertEqual(left, {1: 2, 2: 1, 3: 2, 4: 3})

    async def test_unsigned_revocation(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            user, token, name = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)
            uid = user["id"]
            async with get_client(manager.app, self._auth(token)) as ac:
                ak, abk, devices = await self._with_devices(ac, new_devices=2)
                r = await ac.put(
                    "/e2ee/account", json=account_body(ak, abk, uid, 1, devices)
                )
                self.assertEqual(r.status_code, 200, r.text)

                r = await ac.delete("/e2ee/devices/2")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["status"], "revoked")
                self.assertEqual(r.json()["available_one_time_prekeys"], 0)
                r = await ac.delete("/e2ee/devices/2")
                self.assertEqual(r.status_code, 404, r.text)
                r = await ac.delete("/e2ee/devices/99")
                self.assertEqual(r.status_code, 404, r.text)

                # The next signed list must say so.
                r = await ac.put(
                    "/e2ee/account/devices",
                    json=signed_list(ak, uid, 2, abk, [devices[0], devices[2]]),
                )
                self.assertEqual(r.status_code, 400, r.text)
                r = await ac.put(
                    "/e2ee/account/devices",
                    json=signed_list(ak, uid, 2, abk, [devices[0], devices[2]], [2]),
                )
                self.assertEqual(r.status_code, 200, r.text)

                # Revoking device 1 ends the legacy identity.
                r = await ac.delete("/e2ee/devices/1")
                self.assertEqual(r.status_code, 200, r.text)
                r = await ac.post(
                    "/e2ee/keys/one-time",
                    json={
                        "one_time_prekeys": [
                            {"key_id": 77, "public_key": _x25519_public()}
                        ]
                    },
                )
                self.assertEqual(r.status_code, 404, r.text)
                r = await ac.post(
                    "/e2ee/devices",
                    json={
                        "claim_legacy": True,
                        "claim_id": "late",
                        "identity_key_ed25519": devices[0]["identity_key_ed25519"],
                    },
                )
                self.assertEqual(r.status_code, 404, r.text)

            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get(f"/e2ee/keys/{name}")
                self.assertEqual(r.status_code, 404, r.text)
                r = await ac.get(f"/e2ee/keys/{name}?devices=all")
                self.assertEqual([d["device_id"] for d in r.json()["devices"]], [3])
                # Bob can't revoke Alice's devices: ids are per account.
                r = await ac.delete("/e2ee/devices/3")
                self.assertEqual(r.status_code, 404, r.text)


class TestDeviceMessages(_AccountTest):
    async def test_leave_and_take(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                await self._with_devices(ac, new_devices=1, num_one_time=0)

                r = await ac.post(
                    "/e2ee/devices/2/messages",
                    json={"body": "boxed-ak-and-abk", "from_device_id": 1},
                )
                self.assertEqual(r.status_code, 200, r.text)
                r = await ac.post("/e2ee/devices/2/messages", json={"body": "second"})
                self.assertEqual(r.status_code, 200, r.text)

                r = await ac.get("/e2ee/devices/2/messages")
                self.assertEqual(r.status_code, 200, r.text)
                got = r.json()["messages"]
                self.assertEqual(
                    [m["body"] for m in got], ["boxed-ak-and-abk", "second"]
                )
                self.assertEqual([m["from_device_id"] for m in got], [1, None])
                # Fetched once, then gone.
                r = await ac.get("/e2ee/devices/2/messages")
                self.assertEqual(r.json()["messages"], [])

                for bad, status in (
                    ({"body": ""}, 400),
                    ({"body": "x" * (64 * 1024 + 1)}, 400),
                    ({"body": "x", "from_device_id": 9}, 404),
                ):
                    r = await ac.post("/e2ee/devices/2/messages", json=bad)
                    self.assertEqual(r.status_code, status, r.text)
                r = await ac.post("/e2ee/devices/7/messages", json={"body": "x"})
                self.assertEqual(r.status_code, 404, r.text)

                for i in range(MAX_PENDING_DEVICE_MESSAGES):
                    r = await ac.post("/e2ee/devices/1/messages", json={"body": f"{i}"})
                    self.assertEqual(r.status_code, 200, r.text)
                r = await ac.post("/e2ee/devices/1/messages", json={"body": "over"})
                self.assertEqual(r.status_code, 409, r.text)
                self.assertIn("E2EEDeviceMessageLimitExceeded", r.text)

                # After a day they are gone, fetched or not.
                old = datetime.now(timezone.utc) - timedelta(hours=25)
                async with self._app._engine.begin() as conn:
                    await conn.execute(
                        sa.text("UPDATE e2ee_device_message SET created_at = :t"),
                        {"t": old},
                    )
                r = await ac.get("/e2ee/devices/1/messages")
                self.assertEqual(r.json()["messages"], [])

                r = await ac.post("/e2ee/devices/2/messages", json={"body": "kept"})
                self.assertEqual(r.status_code, 200, r.text)
                # A revoked device's messages go with it.
                r = await ac.delete("/e2ee/devices/2")
                self.assertEqual(r.status_code, 200, r.text)
                r = await ac.get("/e2ee/devices/2/messages")
                self.assertEqual(r.status_code, 404, r.text)

            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get("/e2ee/devices/1/messages")
                self.assertEqual(r.status_code, 404, r.text)
                r = await ac.post("/e2ee/devices/1/messages", json={"body": "x"})
                self.assertEqual(r.status_code, 404, r.text)

    async def test_endpoints_require_auth(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                for method, path in (
                    ("get", "/e2ee/account"),
                    ("get", "/e2ee/account/someone"),
                    ("put", "/e2ee/account"),
                    ("put", "/e2ee/account/devices"),
                    ("delete", "/e2ee/devices/1"),
                    ("get", "/e2ee/devices/1/messages"),
                    ("post", "/e2ee/devices/1/messages"),
                    ("get", "/e2ee/keys/someone?devices=all"),
                ):
                    kwargs = {"json": {}} if method in ("put", "post") else {}
                    r = await getattr(ac, method)(path, **kwargs)
                    self.assertIn(r.status_code, (401, 403), f"{method} {path}")


if __name__ == "__main__":
    unittest.main()
