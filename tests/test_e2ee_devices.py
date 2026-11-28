"""
Tests for E2EE devices, phase S1 of docs/roadmap/MULTI_DEVICE_E2EE.md.

- The c1a0ea migration on SQLite: every published identity becomes its
  user's device 1 and keeps its prekeys.
- ``POST /e2ee/devices``, ``GET /e2ee/devices`` and
  ``POST /e2ee/devices/{device_id}/keys``: publishing or rotating one device's
  keys never touches another's, the legacy claim of device 1 (the first
  wins, a second gets 409), and auth.

The single-device endpoints are covered unchanged by tests/test_e2ee_keys.py.

Run CI-style with file-backed SQLite:

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/e2ee.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/e2ee.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_e2ee_devices.py
"""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from txwtf.core.e2ee_keys import MAX_DEVICES
from txwtf.core.model import E2EEDevice, UserOneTimePreKey, UserSignedPreKey
from tests.test_e2ee_keys import (
    _E2EEHTTPTest,
    _b64,
    _x25519_public,
    get_client,
    make_key_material,
)

VERSIONS = Path(__file__).resolve().parent.parent / "migrations" / "versions"


def _load_migration(filename):
    spec = importlib.util.spec_from_file_location(filename[:-3], VERSIONS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(engine, fn):
    with engine.begin() as conn:
        with Operations.context(MigrationContext.configure(conn)):
            fn()


def _spk_for(key_id, signer):
    """A fresh SPK signed by ``signer`` (Ed25519 private key)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    spk_pub = (
        X25519PrivateKey.generate()
        .public_key()
        .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    )
    return {
        "key_id": key_id,
        "public_key": _b64(spk_pub),
        "signature": _b64(signer.sign(spk_pub)),
    }


def make_device_material(*, num_one_time=3, spk_key_id=1):
    """Device keys whose SPK really is signed by the identity key.

    Returns ``(payload, identity_signing_key)``.
    """
    from cryptography.hazmat.primitives import serialization

    ik_ed = Ed25519PrivateKey.generate()
    payload = make_key_material(num_one_time=num_one_time)
    payload["identity_key_ed25519"] = _b64(
        ik_ed.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw
        )
    )
    payload["signed_prekey"] = _spk_for(spk_key_id, ik_ed)
    return payload, ik_ed


class TestDeviceMigration(unittest.TestCase):
    """c1a0ea on a SQLite database shaped like one before it."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.engine = sa.create_engine(
            f"sqlite:///{os.path.join(self._dir.name, 'pre_s1.db')}"
        )
        with self.engine.begin() as conn:
            conn.execute(
                sa.text("CREATE TABLE objectmetadata (id INTEGER PRIMARY KEY)")
            )
            conn.execute(sa.text('CREATE TABLE "user" (id INTEGER PRIMARY KEY)'))
        # The key tables as the migration that made them left them.
        _run(self.engine, _load_migration("d0e1f2_add_e2ee_key_tables.py").upgrade)
        self.s1 = _load_migration("c1a0ea_e2ee_devices.py")

        with self.engine.begin() as conn:
            for user_id in (1, 2, 3):
                conn.execute(sa.text(f'INSERT INTO "user" (id) VALUES ({user_id})'))
            # Users 1 and 2 published keys; user 3 never did.
            for user_id in (1, 2):
                conn.execute(
                    sa.text(
                        "INSERT INTO user_identity_key (user_id,"
                        " identity_key_ed25519, identity_key_x25519,"
                        " registration_id, created_at)"
                        " VALUES (:u, :ed, :x, :r, CURRENT_TIMESTAMP)"
                    ),
                    {
                        "u": user_id,
                        "ed": f"ed-{user_id}",
                        "x": f"x-{user_id}",
                        "r": 40 + user_id,
                    },
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO user_signed_prekey (user_id, key_id,"
                        " public_key, signature, active, created_at)"
                        " VALUES (:u, 1, :pk, 'sig', 1, CURRENT_TIMESTAMP)"
                    ),
                    {"u": user_id, "pk": f"spk-{user_id}"},
                )
                for key_id in (1, 2, 3):
                    conn.execute(
                        sa.text(
                            "INSERT INTO user_one_time_prekey (user_id, key_id,"
                            " public_key, consumed, created_at)"
                            " VALUES (:u, :k, :pk, :c, CURRENT_TIMESTAMP)"
                        ),
                        {
                            "u": user_id,
                            "k": key_id,
                            "pk": f"opk-{user_id}-{key_id}",
                            "c": key_id == 1,
                        },
                    )

    def tearDown(self):
        self.engine.dispose()
        self._dir.cleanup()

    def _rows(self, sql):
        with self.engine.connect() as conn:
            return [tuple(r) for r in conn.execute(sa.text(sql))]

    def test_every_identity_becomes_device_1_with_its_prekeys(self):
        _run(self.engine, self.s1.upgrade)

        self.assertEqual(
            self._rows(
                "SELECT user_id, device_id, identity_key_ed25519,"
                " identity_key_x25519, registration_id, protocols, status,"
                " claim_id FROM e2ee_device ORDER BY user_id"
            ),
            [
                (1, 1, "ed-1", "x-1", 41, "dr-v1", "active", None),
                (2, 1, "ed-2", "x-2", 42, "dr-v1", "active", None),
            ],
        )
        self.assertEqual(
            self._rows(
                "SELECT user_id, device_id, key_id, public_key, active"
                " FROM user_signed_prekey ORDER BY user_id"
            ),
            [(1, 1, 1, "spk-1", 1), (2, 1, 1, "spk-2", 1)],
        )
        self.assertEqual(
            self._rows(
                "SELECT user_id, device_id, key_id, consumed"
                " FROM user_one_time_prekey ORDER BY user_id, key_id"
            ),
            [(u, 1, k, int(k == 1)) for u in (1, 2) for k in (1, 2, 3)],
        )

    def test_schema_matches_the_models(self):
        _run(self.engine, self.s1.upgrade)
        inspector = sa.inspect(self.engine)
        for model in (E2EEDevice, UserSignedPreKey, UserOneTimePreKey):
            table = model.__table__
            self.assertEqual(
                {c["name"] for c in inspector.get_columns(table.name)},
                {c.name for c in table.columns},
                table.name,
            )
            self.assertEqual(
                {uc["name"] for uc in inspector.get_unique_constraints(table.name)},
                {
                    c.name
                    for c in table.constraints
                    if isinstance(c, sa.UniqueConstraint)
                },
                table.name,
            )

    def test_unique_keys_are_per_device(self):
        _run(self.engine, self.s1.upgrade)
        insert = sa.text(
            "INSERT INTO user_one_time_prekey (user_id, device_id, key_id,"
            " public_key, consumed, created_at)"
            " VALUES (1, :d, 2, 'opk', 0, CURRENT_TIMESTAMP)"
        )
        with self.engine.begin() as conn:
            # Key id 2 again, for device 2: allowed now.
            conn.execute(insert, {"d": 2})
        with self.assertRaises(sa.exc.IntegrityError):
            with self.engine.begin() as conn:
                conn.execute(insert, {"d": 2})
        # A row written without device_id (old code) is device 1's.
        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO user_signed_prekey (user_id, key_id, public_key,"
                    " signature, active, created_at)"
                    " VALUES (3, 7, 'spk', 'sig', 1, CURRENT_TIMESTAMP)"
                )
            )
        self.assertEqual(
            self._rows("SELECT device_id FROM user_signed_prekey WHERE user_id = 3"),
            [(1,)],
        )

    def test_rerun_adds_nothing_and_downgrade_restores(self):
        _run(self.engine, self.s1.upgrade)
        _run(self.engine, self.s1.upgrade)
        self.assertEqual(self._rows("SELECT COUNT(*) FROM e2ee_device"), [(2,)])

        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO user_one_time_prekey (user_id, device_id, key_id,"
                    " public_key, consumed, created_at)"
                    " VALUES (1, 2, 1, 'opk-dev2', 0, CURRENT_TIMESTAMP)"
                )
            )
        _run(self.engine, self.s1.downgrade)

        inspector = sa.inspect(self.engine)
        self.assertNotIn("e2ee_device", inspector.get_table_names())
        self.assertNotIn(
            "device_id",
            {c["name"] for c in inspector.get_columns("user_one_time_prekey")},
        )
        self.assertEqual(
            {
                uc["name"]
                for uc in inspector.get_unique_constraints("user_one_time_prekey")
            },
            {"uq_user_one_time_prekey_user_key"},
        )
        # Device 2's prekey is gone; device 1's are all still there.
        self.assertEqual(
            self._rows("SELECT COUNT(*) FROM user_one_time_prekey"), [(6,)]
        )


class TestDevices(_E2EEHTTPTest):
    async def test_register_and_list(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            legacy = make_key_material(num_one_time=3)
            device, _ = make_device_material(num_one_time=2)
            device["name"] = "Laptop"
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.get("/e2ee/devices")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json(), {"devices": []})

                r = await ac.post("/e2ee/keys", json=legacy)
                self.assertEqual(r.status_code, 200, r.text)

                r = await ac.post("/e2ee/devices", json=device)
                self.assertEqual(r.status_code, 200, r.text)
                got = r.json()
                self.assertEqual(got["device_id"], 2)
                self.assertEqual(got["status"], "pending")
                self.assertEqual(got["protocols"], ["dr-v2"])
                self.assertEqual(got["name"], "Laptop")
                self.assertEqual(got["available_one_time_prekeys"], 2)
                self.assertNotIn("claim_id", got)

                r = await ac.get("/e2ee/devices")
                self.assertEqual(r.status_code, 200, r.text)
                devices = r.json()["devices"]
                self.assertEqual([d["device_id"] for d in devices], [1, 2])
                one = devices[0]
                self.assertEqual(one["status"], "active")
                self.assertEqual(one["protocols"], ["dr-v1"])
                self.assertFalse(one["claimed"])
                self.assertEqual(
                    one["identity_key_ed25519"], legacy["identity_key_ed25519"]
                )
                self.assertEqual(
                    one["signed_prekey"]["public_key"],
                    legacy["signed_prekey"]["public_key"],
                )
                self.assertEqual(one["available_one_time_prekeys"], 3)

    async def test_new_devices_never_get_device_1(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                ids = []
                for _ in range(2):
                    r = await ac.post("/e2ee/devices", json=make_device_material()[0])
                    self.assertEqual(r.status_code, 200, r.text)
                    ids.append(r.json()["device_id"])
                self.assertEqual(ids, [2, 3])
                # The old endpoints still see no keys: device 1 doesn't exist.
                r = await ac.get("/e2ee/keys/me")
                self.assertEqual(r.status_code, 404, r.text)

    async def test_rejects_bad_registrations(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            legacy = make_key_material()
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.post("/e2ee/keys", json=legacy)
                self.assertEqual(r.status_code, 200, r.text)

                bad_sig, _ = make_device_material()
                bad_sig["signed_prekey"]["signature"] = _b64(os.urandom(64))
                r = await ac.post("/e2ee/devices", json=bad_sig)
                self.assertEqual(r.status_code, 400, r.text)
                self.assertIn("E2EEInvalidKeyMaterial", r.text)

                v1, _ = make_device_material()
                v1["protocols"] = ["dr-v1", "dr-v2"]
                r = await ac.post("/e2ee/devices", json=v1)
                self.assertEqual(r.status_code, 400, r.text)

                # Device 1's own identity, registered as a new device.
                copy, _ = make_device_material()
                copy["identity_key_x25519"] = legacy["identity_key_x25519"]
                r = await ac.post("/e2ee/devices", json=copy)
                self.assertEqual(r.status_code, 409, r.text)
                self.assertIn("E2EEIdentityMismatch", r.text)

                r = await ac.get("/e2ee/devices")
                self.assertEqual([d["device_id"] for d in r.json()["devices"]], [1])

    async def test_device_limit(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                for _ in range(MAX_DEVICES):
                    r = await ac.post(
                        "/e2ee/devices", json=make_device_material(num_one_time=0)[0]
                    )
                    self.assertEqual(r.status_code, 200, r.text)
                r = await ac.post(
                    "/e2ee/devices", json=make_device_material(num_one_time=0)[0]
                )
                self.assertEqual(r.status_code, 409, r.text)
                self.assertIn("E2EEDeviceLimitExceeded", r.text)


class TestPerDeviceKeys(_E2EEHTTPTest):
    async def test_rotating_one_device_leaves_the_others_alone(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, alice_token, alice_name = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)
            legacy = make_key_material(num_one_time=3)
            device, device_signer = make_device_material(num_one_time=2)
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post("/e2ee/keys", json=legacy)
                self.assertEqual(r.status_code, 200, r.text)
                r = await ac.post("/e2ee/devices", json=device)
                self.assertEqual(r.status_code, 200, r.text)

                # Device 2: a new SPK, and OPK key ids device 1 already uses.
                new_spk = _spk_for(9, device_signer)
                r = await ac.post(
                    "/e2ee/devices/2/keys",
                    json={
                        "signed_prekey": new_spk,
                        "one_time_prekeys": [
                            {"key_id": 1, "public_key": _x25519_public()},  # dup
                            {"key_id": 50, "public_key": _x25519_public()},
                        ],
                    },
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(
                    r.json(),
                    {"device_id": 2, "added": 1, "available_one_time_prekeys": 3},
                )

                r = await ac.get("/e2ee/keys/me")
                self.assertEqual(r.json()["available_one_time_prekeys"], 3)
                self.assertEqual(
                    r.json()["signed_prekey"]["public_key"],
                    legacy["signed_prekey"]["public_key"],
                )

                # Device 1's SPK must be signed by device 1's key, not 2's.
                r = await ac.post(
                    "/e2ee/devices/1/keys",
                    json={"signed_prekey": _spk_for(5, device_signer)},
                )
                self.assertEqual(r.status_code, 400, r.text)

                # The old endpoint rotates device 1's identity: only device 1's
                # prekeys are wiped.
                rotated = make_key_material(num_one_time=1)
                r = await ac.post("/e2ee/keys", json=rotated)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["available_one_time_prekeys"], 1)

                r = await ac.get("/e2ee/devices")
                one, two = r.json()["devices"]
                self.assertEqual(
                    one["identity_key_ed25519"], rotated["identity_key_ed25519"]
                )
                self.assertEqual(one["available_one_time_prekeys"], 1)
                self.assertEqual(two["signed_prekey"], new_spk)
                self.assertEqual(two["available_one_time_prekeys"], 3)

            # A peer's bundle is device 1's and uses up device 1's OPK only.
            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get(f"/e2ee/keys/{alice_name}")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(
                    r.json()["identity_key_ed25519"], rotated["identity_key_ed25519"]
                )
                self.assertIsNotNone(r.json()["one_time_prekey"])
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                one, two = (await ac.get("/e2ee/devices")).json()["devices"]
                self.assertEqual(one["available_one_time_prekeys"], 0)
                self.assertEqual(two["available_one_time_prekeys"], 3)

    async def test_device_keys_need_a_body(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.post("/e2ee/devices", json=make_device_material()[0])
                self.assertEqual(r.status_code, 200, r.text)
                r = await ac.post("/e2ee/devices/2/keys", json={})
                self.assertEqual(r.status_code, 400, r.text)


class TestLegacyClaim(_E2EEHTTPTest):
    async def test_first_claim_wins(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            legacy = make_key_material()
            claim = {
                "claim_legacy": True,
                "claim_id": "store-a",
                "identity_key_ed25519": legacy["identity_key_ed25519"],
                "name": "Browser",
                "protocols": ["dr-v1", "dr-v2"],
            }
            async with get_client(manager.app, self._auth(token)) as ac:
                # No legacy identity yet: nothing to claim.
                r = await ac.post("/e2ee/devices", json=claim)
                self.assertEqual(r.status_code, 404, r.text)
                self.assertIn("E2EEDeviceNotFound", r.text)

                r = await ac.post("/e2ee/keys", json=legacy)
                self.assertEqual(r.status_code, 200, r.text)

                r = await ac.post("/e2ee/devices", json=claim)
                self.assertEqual(r.status_code, 200, r.text)
                got = r.json()
                self.assertEqual(got["device_id"], 1)
                self.assertEqual(got["status"], "active")
                self.assertTrue(got["claimed"])
                self.assertEqual(got["name"], "Browser")
                self.assertEqual(got["protocols"], ["dr-v1", "dr-v2"])

                # A retry of the same claim is answered the same way.
                r = await ac.post("/e2ee/devices", json=claim)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["device_id"], 1)

                # A second store restored from the same backup loses.
                r = await ac.post("/e2ee/devices", json=dict(claim, claim_id="store-b"))
                self.assertEqual(r.status_code, 409, r.text)
                self.assertIn("E2EEDeviceConflict", r.text)

                # Claiming with some other identity key is refused.
                other = make_key_material()["identity_key_ed25519"]
                r = await ac.post(
                    "/e2ee/devices",
                    json=dict(claim, claim_id="store-c", identity_key_ed25519=other),
                )
                self.assertEqual(r.status_code, 409, r.text)
                self.assertIn("E2EEIdentityMismatch", r.text)

                r = await ac.post("/e2ee/devices", json=dict(claim, claim_id=""))
                self.assertEqual(r.status_code, 400, r.text)

                # The old endpoints are unchanged by the claim.
                r = await ac.get("/e2ee/keys/me")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(
                    r.json()["identity_key_ed25519"], legacy["identity_key_ed25519"]
                )

                # A new legacy identity is a new device 1, claimable again.
                rotated = make_key_material()
                r = await ac.post("/e2ee/keys", json=rotated)
                self.assertEqual(r.status_code, 200, r.text)
                r = await ac.post(
                    "/e2ee/devices",
                    json=dict(
                        claim,
                        claim_id="store-b",
                        identity_key_ed25519=rotated["identity_key_ed25519"],
                    ),
                )
                self.assertEqual(r.status_code, 200, r.text)

    async def test_claims_are_per_account(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, alice_token, _ = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)
            alice_keys = make_key_material()
            bob_keys = make_key_material()
            for token, keys in ((alice_token, alice_keys), (bob_token, bob_keys)):
                async with get_client(manager.app, self._auth(token)) as ac:
                    r = await ac.post("/e2ee/keys", json=keys)
                    self.assertEqual(r.status_code, 200, r.text)
                    r = await ac.post(
                        "/e2ee/devices",
                        json={
                            "claim_legacy": True,
                            "claim_id": "same-id",
                            "identity_key_ed25519": keys["identity_key_ed25519"],
                        },
                    )
                    self.assertEqual(r.status_code, 200, r.text)
                    self.assertEqual(r.json()["device_id"], 1)


class TestDeviceAuth(_E2EEHTTPTest):
    async def test_endpoints_require_auth(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                self.assertIn((await ac.get("/e2ee/devices")).status_code, (401, 403))
                r = await ac.post("/e2ee/devices", json=make_device_material()[0])
                self.assertIn(r.status_code, (401, 403))
                r = await ac.post(
                    "/e2ee/devices/1/keys",
                    json={
                        "one_time_prekeys": [
                            {"key_id": 1, "public_key": _x25519_public()}
                        ]
                    },
                )
                self.assertIn(r.status_code, (401, 403))

    async def test_devices_are_per_account(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, alice_token, _ = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post("/e2ee/devices", json=make_device_material()[0])
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["device_id"], 2)

            opk = {"one_time_prekeys": [{"key_id": 7, "public_key": _x25519_public()}]}
            async with get_client(manager.app, self._auth(bob_token)) as ac:
                # Bob has no device 2; Alice's isn't his to write to.
                r = await ac.post("/e2ee/devices/2/keys", json=opk)
                self.assertEqual(r.status_code, 404, r.text)
                self.assertIn("E2EEDeviceNotFound", r.text)
                r = await ac.get("/e2ee/devices")
                self.assertEqual(r.json(), {"devices": []})

            async with get_client(manager.app, self._auth(alice_token)) as ac:
                (device,) = (await ac.get("/e2ee/devices")).json()["devices"]
                self.assertEqual(device["available_one_time_prekeys"], 3)
                r = await ac.post("/e2ee/devices/99/keys", json=opk)
                self.assertEqual(r.status_code, 404, r.text)


if __name__ == "__main__":
    unittest.main()
