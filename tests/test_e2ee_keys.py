"""
Tests for the E2EE key directory — server-side (see docs/roadmap/E2EE.md).

The server is zero-knowledge: it only stores *public* key material and an
opaque, passphrase-wrapped private-key backup. These tests exercise the
``/e2ee/*`` endpoints end-to-end (publish/rotate identity + prekeys, X3DH
bundle fetch with one-time-prekey consumption, and the wrapped-key backup),
using real X25519/Ed25519 key material so the server-side format validation is
covered.

Run CI-style with file-backed SQLite (the harness disposes engines, which
breaks bare in-memory SQLite):

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/e2ee.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/e2ee.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_e2ee_keys.py
"""

import base64
import os
import unittest
from contextlib import asynccontextmanager

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from fastapi import FastAPI

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from txwtf.api import create_app
from txwtf.core import gen_user
from tests.utils import reset_test_database


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _x25519_public() -> str:
    priv = X25519PrivateKey.generate()
    raw = priv.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return _b64(raw)


def make_key_material(*, num_one_time=5):
    """Build a valid published-keys payload with real key material."""
    ik_ed = Ed25519PrivateKey.generate()
    ik_ed_pub = ik_ed.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    ik_x = X25519PrivateKey.generate()
    ik_x_pub = ik_x.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )

    spk = X25519PrivateKey.generate()
    spk_pub = spk.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    # SPK signature by the identity signing key (Ed25519, 64 bytes).
    spk_sig = ik_ed.sign(spk_pub)

    one_time = [
        {"key_id": i + 1, "public_key": _x25519_public()} for i in range(num_one_time)
    ]

    return {
        "identity_key_ed25519": _b64(ik_ed_pub),
        "identity_key_x25519": _b64(ik_x_pub),
        "registration_id": 4242,
        "signed_prekey": {
            "key_id": 1,
            "public_key": _b64(spk_pub),
            "signature": _b64(spk_sig),
        },
        "one_time_prekeys": one_time,
    }


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class _E2EEHTTPTest(unittest.IsolatedAsyncioTestCase):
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


class TestPublishAndFetch(_E2EEHTTPTest):
    async def test_publish_then_fetch_bundle_consumes_one_time_prekey(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, alice_token, alice_name = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)

            payload = make_key_material(num_one_time=3)
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post("/e2ee/keys", json=payload)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertTrue(r.json()["published"])
                self.assertEqual(r.json()["available_one_time_prekeys"], 3)

            # Bob fetches Alice's bundle — should consume one OPK.
            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get(f"/e2ee/keys/{alice_name}")
                self.assertEqual(r.status_code, 200, r.text)
                bundle = r.json()
                self.assertEqual(
                    bundle["identity_key_ed25519"],
                    payload["identity_key_ed25519"],
                )
                self.assertEqual(bundle["registration_id"], 4242)
                self.assertEqual(
                    bundle["signed_prekey"]["public_key"],
                    payload["signed_prekey"]["public_key"],
                )
                self.assertIsNotNone(bundle["one_time_prekey"])

            # Alice checks her own pool decreased by one.
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.get("/e2ee/keys/me")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["available_one_time_prekeys"], 2)

    async def test_bundle_without_one_time_prekeys_still_serves(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, alice_token, alice_name = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)

            payload = make_key_material(num_one_time=0)
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post("/e2ee/keys", json=payload)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["available_one_time_prekeys"], 0)

            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get(f"/e2ee/keys/{alice_name}")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertIsNone(r.json()["one_time_prekey"])

    async def test_fetch_bundle_for_user_without_keys_404(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, alice_token, _ = await self._register_and_login(manager)
            _, bob_token, bob_name = await self._register_and_login(manager)

            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.get(f"/e2ee/keys/{bob_name}")
                self.assertEqual(r.status_code, 404, r.text)

    async def test_identity_lookup_by_id_consumes_nothing(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            alice, alice_token, alice_name = await self._register_and_login(manager)
            bob, bob_token, _ = await self._register_and_login(manager)

            payload = make_key_material(num_one_time=2)
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post("/e2ee/keys", json=payload)
                self.assertEqual(r.status_code, 200, r.text)

            async with get_client(manager.app, self._auth(bob_token)) as ac:
                for _ in range(3):
                    r = await ac.get(f"/e2ee/keys/identity/{alice['id']}")
                    self.assertEqual(r.status_code, 200, r.text)
                keys = r.json()
                self.assertEqual(keys["user_id"], alice["id"])
                self.assertEqual(keys["username"], alice_name)
                self.assertEqual(keys["registration_id"], 4242)
                self.assertEqual(
                    keys["identity_key_ed25519"], payload["identity_key_ed25519"]
                )
                self.assertEqual(
                    keys["identity_key_x25519"], payload["identity_key_x25519"]
                )
                # Identity keys only: no prekeys leave with it.
                self.assertNotIn("signed_prekey", keys)
                self.assertNotIn("one_time_prekey", keys)

                # Bob has published nothing; an unknown id is a 404 too.
                r = await ac.get(f"/e2ee/keys/identity/{bob['id']}")
                self.assertEqual(r.status_code, 404, r.text)
                r = await ac.get("/e2ee/keys/identity/999999")
                self.assertEqual(r.status_code, 404, r.text)

            # Three lookups later, alice's pool is untouched.
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.get("/e2ee/keys/me")
                self.assertEqual(r.json()["available_one_time_prekeys"], 2)

            async with get_client(manager.app) as ac:
                r = await ac.get(f"/e2ee/keys/identity/{alice['id']}")
                self.assertIn(r.status_code, (401, 403))

    async def test_top_up_one_time_prekeys_is_idempotent(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            payload = make_key_material(num_one_time=2)
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.post("/e2ee/keys", json=payload)
                self.assertEqual(r.status_code, 200, r.text)

                # Re-submitting existing key_ids adds nothing; new ones add.
                topup = {
                    "one_time_prekeys": [
                        {"key_id": 1, "public_key": _x25519_public()},  # dup
                        {"key_id": 10, "public_key": _x25519_public()},
                        {"key_id": 11, "public_key": _x25519_public()},
                    ]
                }
                r = await ac.post("/e2ee/keys/one-time", json=topup)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["added"], 2)
                self.assertEqual(r.json()["available_one_time_prekeys"], 4)

    async def test_invalid_key_material_rejected(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            bad = make_key_material()
            bad["identity_key_x25519"] = _b64(b"tooshort")
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.post("/e2ee/keys", json=bad)
                self.assertEqual(r.status_code, 400, r.text)
                self.assertIn("E2EEInvalidKeyMaterial", r.text)

    async def test_one_time_prekey_upload_limit_boundary(self):
        """Uploading the max batch (200) succeeds; one more (201) is rejected."""
        from txwtf.core.e2ee_keys import MAX_ONE_TIME_PREKEYS_PER_UPLOAD

        limit = MAX_ONE_TIME_PREKEYS_PER_UPLOAD
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            # Establish an identity with no one-time prekeys yet.
            base = make_key_material(num_one_time=0)
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.post("/e2ee/keys", json=base)
                self.assertEqual(r.status_code, 200, r.text)

                # Exactly at the limit: accepted, all added.
                at_limit = {
                    "one_time_prekeys": [
                        {"key_id": i + 1, "public_key": _x25519_public()}
                        for i in range(limit)
                    ]
                }
                r = await ac.post("/e2ee/keys/one-time", json=at_limit)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["added"], limit)
                self.assertEqual(r.json()["available_one_time_prekeys"], limit)

                # One over the limit in a single upload: rejected.
                over_limit = {
                    "one_time_prekeys": [
                        {"key_id": limit + i + 1, "public_key": _x25519_public()}
                        for i in range(limit + 1)
                    ]
                }
                r = await ac.post("/e2ee/keys/one-time", json=over_limit)
                self.assertEqual(r.status_code, 400, r.text)
                self.assertIn("E2EEInvalidKeyMaterial", r.text)
                # The over-limit batch added nothing.
                r = await ac.get("/e2ee/keys/me")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["available_one_time_prekeys"], limit)

    async def test_rotating_identity_wipes_stale_prekeys(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, alice_token, alice_name = await self._register_and_login(manager)
            _, bob_token, _ = await self._register_and_login(manager)

            first = make_key_material(num_one_time=4)
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post("/e2ee/keys", json=first)
                self.assertEqual(r.status_code, 200, r.text)

            # Publish with a *different* identity key → fresh directory.
            second = make_key_material(num_one_time=1)
            async with get_client(manager.app, self._auth(alice_token)) as ac:
                r = await ac.post("/e2ee/keys", json=second)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["available_one_time_prekeys"], 1)

            async with get_client(manager.app, self._auth(bob_token)) as ac:
                r = await ac.get(f"/e2ee/keys/{alice_name}")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(
                    r.json()["identity_key_ed25519"],
                    second["identity_key_ed25519"],
                )

    async def test_endpoints_require_auth(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            async with get_client(manager.app) as ac:
                self.assertIn((await ac.get("/e2ee/keys/me")).status_code, (401, 403))
                self.assertIn((await ac.get("/e2ee/backup")).status_code, (401, 403))


class TestKeyBackup(_E2EEHTTPTest):
    async def test_put_get_delete_backup(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            blob = {
                "ciphertext": _b64(os.urandom(128)),
                "kdf": "argon2id",
                "kdf_salt": _b64(os.urandom(16)),
                "kdf_params": {"opslimit": 3, "memlimit": 67108864},
                "nonce": _b64(os.urandom(24)),
                "version": 1,
            }
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.put("/e2ee/backup", json=blob)
                self.assertEqual(r.status_code, 200, r.text)
                self.assertTrue(r.json()["stored"])

                r = await ac.get("/e2ee/backup")
                self.assertEqual(r.status_code, 200, r.text)
                got = r.json()
                self.assertEqual(got["ciphertext"], blob["ciphertext"])
                self.assertEqual(got["kdf"], "argon2id")
                self.assertEqual(got["kdf_params"], blob["kdf_params"])

                # Upsert overwrites.
                blob2 = dict(blob, ciphertext=_b64(os.urandom(64)), version=2)
                r = await ac.put("/e2ee/backup", json=blob2)
                self.assertEqual(r.status_code, 200, r.text)
                r = await ac.get("/e2ee/backup")
                self.assertEqual(r.json()["ciphertext"], blob2["ciphertext"])
                self.assertEqual(r.json()["version"], 2)

                r = await ac.delete("/e2ee/backup")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertTrue(r.json()["deleted"])

                r = await ac.get("/e2ee/backup")
                self.assertEqual(r.status_code, 404, r.text)

    async def test_get_backup_when_none_404(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            _, token, _ = await self._register_and_login(manager)
            async with get_client(manager.app, self._auth(token)) as ac:
                r = await ac.get("/e2ee/backup")
                self.assertEqual(r.status_code, 404, r.text)


if __name__ == "__main__":
    unittest.main()
