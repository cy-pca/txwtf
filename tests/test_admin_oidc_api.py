"""
Tests for the OIDC client administration API (``/admin/oidc/clients``).

Registration used to be CLI-only, which meant onboarding a relying party
required shell access to whatever host held the database. These endpoints move
it to an authenticated HTTP surface, so the interesting properties are the ones
that make that safe: the permission gate, and the fact that a secret is shown
exactly once and is genuinely unrecoverable afterwards.
"""

import unittest

import httpx
from asgi_lifespan import LifespanManager
from sqlmodel import select

from tests.conftest import make_user_admin
from tests.utils import reset_test_database
from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.core.db import get_session
from txwtf.core.model import User

_CLIENTS = "/admin/oidc/clients"


class TestAdminOIDCAPI(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def _client(self, app, headers=None):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers=headers or {},
        )

    async def _register_user(self, app, *, admin: bool):
        fake = gen_user()
        async with await self._client(app) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": fake.username,
                    "password": fake.password,
                    "verify_password": fake.password,
                    "name": fake.name,
                    "email": fake.email,
                    "add_user_to_default_group": True,
                },
            )
            self.assertEqual(reg.status_code, 200, reg.text)
            login = await ac.post(
                "/user/login",
                json={"username": fake.username, "password": fake.password},
            )
            self.assertEqual(login.status_code, 200, login.text)
            token = login.json()["token"]

        if admin:
            # The app's own engine, not a fresh one: with no TXWTF_API_DB_URL
            # set the URL resolves to in-memory SQLite, where a second engine
            # is a second, empty database.
            # self._app, not the LifespanManager's wrapper: the engine is set
            # on the FastAPI instance by startup.
            async with get_session(self._app._engine) as session:
                row = (
                    await session.exec(
                        select(User).where(User.username == fake.username)
                    )
                ).first()
                await make_user_admin(session, row.id)
        return token

    # -- authorization ----------------------------------------------------

    async def test_requires_authentication(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with await self._client(m.app) as ac:
                resp = await ac.get(_CLIENTS)
                self.assertIn(resp.status_code, (401, 403), resp.text)

    async def test_ordinary_user_is_refused(self):
        """Registering a relying party is an administrative act.

        A plain account must not be able to mint an OIDC client -- that would
        let any user create an application able to ask other users for consent
        under this provider's name.

        Note the throwaway registration first. asyncSetUp resets the database,
        and registration promotes the genuine first user (id 1) to instance
        super-admin and puts them in the admin group. Without burning id 1, the
        "ordinary" user here would be a full admin and this test would assert
        the opposite of what it claims to.
        """
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._register_user(m.app, admin=False)  # consumes user id 1
            token = await self._register_user(m.app, admin=False)
            async with await self._client(
                m.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                resp = await ac.post(
                    _CLIENTS,
                    json={
                        "client_name": "sneaky",
                        "redirect_uris": ["https://evil.example/cb"],
                    },
                )
                self.assertIn(resp.status_code, (401, 403), resp.text)

    # -- lifecycle --------------------------------------------------------

    async def test_create_list_rotate_delete(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            token = await self._register_user(m.app, admin=True)
            async with await self._client(
                m.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                created = await ac.post(
                    _CLIENTS,
                    json={
                        "client_name": "cvcpkg.org",
                        "redirect_uris": ["https://cvcpkg.org/admin/oidc/callback"],
                        "scopes": "openid profile email groups",
                    },
                )
                self.assertEqual(created.status_code, 200, created.text)
                body = created.json()
                client_id = body["client_id"]
                first_secret = body["client_secret"]
                self.assertTrue(client_id)
                self.assertTrue(first_secret, "confidential client needs a secret")

                listed = await ac.get(_CLIENTS)
                self.assertEqual(listed.status_code, 200, listed.text)
                rows = listed.json()
                row = next(r for r in rows if r["client_id"] == client_id)
                self.assertEqual(row["client_name"], "cvcpkg.org")
                self.assertEqual(
                    row["redirect_uris"], ["https://cvcpkg.org/admin/oidc/callback"]
                )
                self.assertIn("groups", row["allowed_scopes"])
                self.assertTrue(row["is_confidential"])

                rotated = await ac.post(f"{_CLIENTS}/{client_id}/rotate-secret")
                self.assertEqual(rotated.status_code, 200, rotated.text)
                second_secret = rotated.json()["client_secret"]
                self.assertTrue(second_secret)
                self.assertNotEqual(
                    second_secret, first_secret, "rotation must change the secret"
                )

                deleted = await ac.delete(f"{_CLIENTS}/{client_id}")
                self.assertEqual(deleted.status_code, 200, deleted.text)
                self.assertTrue(deleted.json()["deleted"])

                after = await ac.get(_CLIENTS)
                self.assertNotIn(client_id, [r["client_id"] for r in after.json()])

    async def test_listing_never_carries_a_secret(self):
        """Only a hash is stored, so there is nothing to show -- assert it.

        A future change that serialised the row wholesale would leak the hash,
        which is still a credential-equivalent for offline attack.
        """
        async with LifespanManager(self._app, startup_timeout=30) as m:
            token = await self._register_user(m.app, admin=True)
            async with await self._client(
                m.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                await ac.post(
                    _CLIENTS,
                    json={
                        "client_name": "secretless",
                        "redirect_uris": ["https://rp.example/cb"],
                    },
                )
                listed = await ac.get(_CLIENTS)
                blob = listed.text.lower()
                self.assertNotIn("client_secret", blob)
                self.assertNotIn("secret_hash", blob)
                self.assertNotIn("scrypt", blob)

    async def test_public_client_gets_no_secret_and_cannot_rotate(self):
        """A public client authenticates as method ``none`` and relies on PKCE.

        Minting a secret for one would hand the RP a credential the token
        endpoint will never accept, which is worse than refusing.
        """
        async with LifespanManager(self._app, startup_timeout=30) as m:
            token = await self._register_user(m.app, admin=True)
            async with await self._client(
                m.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                created = await ac.post(
                    _CLIENTS,
                    json={
                        "client_name": "spa",
                        "redirect_uris": ["https://spa.example/cb"],
                        "is_confidential": False,
                    },
                )
                self.assertEqual(created.status_code, 200, created.text)
                self.assertIsNone(created.json()["client_secret"])
                client_id = created.json()["client_id"]

                rotated = await ac.post(f"{_CLIENTS}/{client_id}/rotate-secret")
                self.assertNotEqual(rotated.status_code, 200, rotated.text)

    async def test_deleting_an_unknown_client_reports_not_deleted(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            token = await self._register_user(m.app, admin=True)
            async with await self._client(
                m.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                resp = await ac.delete(f"{_CLIENTS}/does-not-exist")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertFalse(resp.json()["deleted"])

    async def test_redirect_uris_are_required(self):
        """A client with no redirect_uri could never complete a flow."""
        async with LifespanManager(self._app, startup_timeout=30) as m:
            token = await self._register_user(m.app, admin=True)
            async with await self._client(
                m.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                resp = await ac.post(
                    _CLIENTS, json={"client_name": "nope", "redirect_uris": []}
                )
                self.assertNotEqual(resp.status_code, 200, resp.text)

    async def test_an_unusable_redirect_uri_is_refused(self):
        """The same validation dynamic registration applies.

        A URI that cannot be matched exactly, or that would carry an
        authorization code over plaintext, is just as broken when an
        administrator types it as when a relying party registers itself.
        """
        async with LifespanManager(self._app, startup_timeout=30) as m:
            token = await self._register_user(m.app, admin=True)
            async with await self._client(
                m.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                for uri, expect in [
                    ("http://evil.example/cb", "loopback"),
                    ("https://rp.example/cb#frag", "fragment"),
                    ("https://*.example/cb", "wildcard"),
                ]:
                    with self.subTest(uri=uri):
                        resp = await ac.post(
                            _CLIENTS,
                            json={"client_name": "sloppy", "redirect_uris": [uri]},
                        )
                        self.assertEqual(resp.status_code, 400, resp.text)
                        self.assertIn(expect, resp.text)

    async def test_a_loopback_redirect_uri_is_still_allowed(self):
        # Native apps receive their callback on a locally-bound port
        # (RFC 8252 §7.3), so http is legitimate there.
        async with LifespanManager(self._app, startup_timeout=30) as m:
            token = await self._register_user(m.app, admin=True)
            async with await self._client(
                m.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                resp = await ac.post(
                    _CLIENTS,
                    json={
                        "client_name": "native app",
                        "redirect_uris": ["http://127.0.0.1:8765/cb"],
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.text)


if __name__ == "__main__":
    unittest.main()
