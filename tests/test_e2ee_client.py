"""Tests for the Python ``txwtf.client`` E2EE surface (Phase E6).

See docs/roadmap/E2EE.md. The browser client (``api.js``) has long tracked the
full ``/e2ee/*`` surface; these tests prove the Python ``TxwtfClient`` now has
API parity for the zero-knowledge key directory, passphrase-wrapped key backup,
and client-encrypted media upload/download — so scripts, tests, and bots can
drive encrypted DMs. Only public keys and opaque ciphertext cross the wire; no
private key is ever derived here.

The server validates only that key material is well-formed base64 of the
expected length, so the tests use random bytes of the right size as stand-in
public keys / signatures.

Run CI-style with file-backed SQLite:

    TXWTF_TEST_MODE=1 \\
    TXWTF_API_DB_URL="sqlite+aiosqlite:////tmp/e2ee_client.db" \\
    TXWTF_API_DATABASE_URL="sqlite+aiosqlite:////tmp/e2ee_client.db" \\
    TXWTF_DISABLE_BG_JOBS=1 \\
    pytest -p no:cacheprovider -q tests/test_e2ee_client.py
"""

import base64
import os
import unittest
from unittest import mock

from asgi_lifespan import LifespanManager
import httpx

from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.client import TxwtfClient


def _b64(n: int) -> str:
    return base64.b64encode(os.urandom(n)).decode("ascii")


def _bundle_material():
    """Well-formed (random) public key material for a publish call."""
    return {
        "identity_key_ed25519": _b64(32),
        "identity_key_x25519": _b64(32),
        "registration_id": 4242,
        "signed_prekey": {
            "key_id": 1,
            "public_key": _b64(32),
            "signature": _b64(64),
        },
        "one_time_prekeys": [
            {"key_id": 1, "public_key": _b64(32)},
            {"key_id": 2, "public_key": _b64(32)},
        ],
    }


class TestE2EEClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    def _make_client(self, manager) -> TxwtfClient:
        client = TxwtfClient("http://test")
        client.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
        )
        return client

    async def _register_and_login(self, manager) -> TxwtfClient:
        client = self._make_client(manager)
        fakeuser = gen_user()
        await client.user.register(
            username=fakeuser.username,
            password=fakeuser.password,
            verify_password=fakeuser.password,
            name=fakeuser.name,
            email=fakeuser.email,
            add_user_to_default_group=True,
        )
        await client.login(fakeuser.username, fakeuser.password)
        client._username = fakeuser.username
        return client

    async def test_key_directory_publish_fetch_and_me(self):
        """Publish keys, read them back via /me, and fetch another user's
        bundle (consuming a one-time prekey)."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            alice = await self._register_and_login(manager)
            bob = await self._register_and_login(manager)
            try:
                mat = _bundle_material()
                pub = await bob.e2ee.publish_keys(
                    identity_key_ed25519=mat["identity_key_ed25519"],
                    identity_key_x25519=mat["identity_key_x25519"],
                    signed_prekey=mat["signed_prekey"],
                    registration_id=mat["registration_id"],
                    one_time_prekeys=mat["one_time_prekeys"],
                )
                self.assertTrue(pub["published"])
                self.assertEqual(pub["available_one_time_prekeys"], 2)

                # Bob reads his own published keys (no OPK consumption).
                me = await bob.e2ee.get_my_keys()
                self.assertEqual(
                    me["identity_key_ed25519"], mat["identity_key_ed25519"]
                )

                # Alice fetches Bob's bundle — consumes one OPK.
                bundle = await alice.e2ee.get_prekey_bundle(bob._username)
                self.assertEqual(
                    bundle["identity_key_ed25519"], mat["identity_key_ed25519"]
                )
                self.assertIn("signed_prekey", bundle)

                # Alice looks up Bob's identity by id — consumes nothing.
                ident = await alice.e2ee.get_identity_keys(bundle["user_id"])
                self.assertEqual(
                    ident["identity_key_x25519"], mat["identity_key_x25519"]
                )
                self.assertNotIn("signed_prekey", ident)

                # Replenish + confirm the pool grew and one was consumed.
                added = await bob.e2ee.add_one_time_prekeys(
                    [{"key_id": 3, "public_key": _b64(32)}]
                )
                self.assertEqual(added["added"], 1)
                # started 2, consumed 1 (=1), added 1 (=2)
                self.assertEqual(added["available_one_time_prekeys"], 2)
            finally:
                await alice.close()
                await bob.close()

    async def test_key_backup_lifecycle(self):
        """Passphrase-wrapped private-key backup put / get / delete."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            alice = await self._register_and_login(manager)
            try:
                ciphertext = _b64(128)
                salt = _b64(16)
                nonce = _b64(24)
                stored = await alice.e2ee.put_backup(
                    ciphertext=ciphertext,
                    kdf_salt=salt,
                    nonce=nonce,
                    kdf_params={"opslimit": 3, "memlimit": 67108864},
                    version=1,
                )
                self.assertTrue(stored["stored"])

                got = await alice.e2ee.get_backup()
                self.assertEqual(got["ciphertext"], ciphertext)
                self.assertEqual(got["kdf_salt"], salt)
                self.assertEqual(got["nonce"], nonce)

                deleted = await alice.e2ee.delete_backup()
                self.assertTrue(deleted["deleted"])
            finally:
                await alice.close()

    async def test_encrypted_file_upload_roundtrips_bytes(self):
        """The client uploads opaque ciphertext and reads it back byte-for-byte,
        with the encryption flag + metadata surfaced."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            alice = await self._register_and_login(manager)
            try:
                ciphertext = os.urandom(3072)
                nonce_b64 = base64.b64encode(os.urandom(24)).decode("ascii")

                info = await alice.social.upload_encrypted_file(
                    ciphertext,
                    encryption_algorithm="xchacha20poly1305",
                    encryption_nonce=nonce_b64,
                )
                self.assertTrue(info["is_encrypted"])
                self.assertEqual(info["encryption_algorithm"], "xchacha20poly1305")
                self.assertEqual(info["encryption_nonce"], nonce_b64)

                got = await alice.social.fetch_encrypted_file_bytes(info["url"])
                self.assertEqual(got, ciphertext)

                # get_file_info surfaces the flag too.
                meta = await alice.social.get_file_info(info["id"])
                self.assertTrue(meta["is_encrypted"])
                self.assertEqual(meta["encryption_nonce"], nonce_b64)
            finally:
                await alice.close()


class TestFetchEncryptedFileBytesOrigin(unittest.IsolatedAsyncioTestCase):
    """The session token goes only to the API server's own origin.

    On the S3 backend a file's ``url`` is a presigned link on the storage host.
    The presigned query string is its own authorization: S3 refuses a request
    that also carries an Authorization header, and the token must not leak to
    another host.
    """

    async def test_token_is_sent_to_the_api_and_never_to_storage(self):
        seen = []

        def handler(request):
            seen.append((str(request.url), request.headers.get("authorization")))
            return httpx.Response(200, content=b"ciphertext")

        transport = httpx.MockTransport(handler)
        client = TxwtfClient("https://api.example", token="tok")
        await client.client.aclose()
        client.client = httpx.AsyncClient(
            base_url="https://api.example", transport=transport
        )
        real_async_client = httpx.AsyncClient
        try:
            with mock.patch.object(
                httpx,
                "AsyncClient",
                lambda **kw: real_async_client(transport=transport, **kw),
            ):
                for url in (
                    "/uploads/2026/a.enc",
                    "https://api.example/uploads/2026/b.enc",
                    "https://s3.example/bucket/c.enc?X-Amz-Signature=sig",
                ):
                    got = await client.social.fetch_encrypted_file_bytes(url)
                    self.assertEqual(got, b"ciphertext")
        finally:
            await client.client.aclose()

        self.assertEqual(
            seen,
            [
                ("https://api.example/uploads/2026/a.enc", "Bearer tok"),
                ("https://api.example/uploads/2026/b.enc", "Bearer tok"),
                ("https://s3.example/bucket/c.enc?X-Amz-Signature=sig", None),
            ],
        )


if __name__ == "__main__":
    unittest.main()
