"""
Tests for a user's own OIDC grants (``/user/oidc/consents``).

Persisted consent is what makes ``prompt=none`` work, but it also means a
grant made once keeps working until it is withdrawn. The properties worth
pinning are therefore about scoping and about withdrawal actually withdrawing
something: a user must see only their own grants, must not be able to revoke
anybody else's, and revoking must kill the application's live tokens rather
than merely flipping a flag.
"""

import unittest

import httpx
from asgi_lifespan import LifespanManager
from sqlmodel import select

from tests.utils import reset_test_database
from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.core import oidc_flow
from txwtf.core.db import get_session
from txwtf.core.model import OIDCToken, User

_CONSENTS = "/user/oidc/consents"


class TestUserOIDCConsents(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    def _client(self, app, headers=None):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers=headers or {},
        )

    async def _register_user(self, app):
        """Register and log in a throwaway user; returns (user_id, token)."""
        fake = gen_user()
        async with self._client(app) as ac:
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

        async with get_session(self._app._engine) as session:
            row = (
                await session.exec(select(User).where(User.username == fake.username))
            ).first()
            return row.id, token

    async def _make_client(self, name="test app"):
        async with get_session(self._app._engine) as session:
            client_id, _secret = await oidc_flow.register_oidc_client(
                session, name, ["https://app.example/cb"]
            )
            return client_id

    async def _grant(self, user_id, client_id, scope="openid profile"):
        async with get_session(self._app._engine) as session:
            await oidc_flow.record_consent(session, user_id, client_id, scope)

    # -- authorization ----------------------------------------------------

    async def test_requires_authentication(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with self._client(m.app) as ac:
                resp = await ac.get(_CONSENTS)
                self.assertIn(resp.status_code, (401, 403), resp.text)

    async def test_a_user_sees_only_their_own_grants(self):
        """The user id comes from the token, so one user's list cannot
        contain another's grants even though both consented to the same app."""
        async with LifespanManager(self._app, startup_timeout=30) as m:
            alice_id, alice_token = await self._register_user(m.app)
            bob_id, bob_token = await self._register_user(m.app)
            client_id = await self._make_client("shared app")
            await self._grant(alice_id, client_id)
            await self._grant(bob_id, client_id)

            async with self._client(
                m.app, {"Authorization": f"Bearer {alice_token}"}
            ) as ac:
                resp = await ac.get(_CONSENTS)
                self.assertEqual(resp.status_code, 200, resp.text)
                rows = resp.json()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["client_id"], client_id)

            # Alice withdrawing must not disturb Bob's grant.
            async with self._client(
                m.app, {"Authorization": f"Bearer {alice_token}"}
            ) as ac:
                revoke = await ac.delete(f"{_CONSENTS}/{client_id}")
                self.assertEqual(revoke.status_code, 200, revoke.text)

            async with self._client(
                m.app, {"Authorization": f"Bearer {bob_token}"}
            ) as ac:
                resp = await ac.get(_CONSENTS)
                self.assertEqual(len(resp.json()), 1, "Bob's grant was collateral")

    # -- listing ----------------------------------------------------------

    async def test_listing_carries_the_app_name_and_scopes(self):
        # A raw 32-character client_id tells the user nothing about what they
        # authorized, so the name and scopes have to be resolved server-side.
        async with LifespanManager(self._app, startup_timeout=30) as m:
            user_id, token = await self._register_user(m.app)
            client_id = await self._make_client("cvcpkg.org")
            await self._grant(user_id, client_id, "openid profile email groups")

            async with self._client(m.app, {"Authorization": f"Bearer {token}"}) as ac:
                rows = (await ac.get(_CONSENTS)).json()

            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["client_name"], "cvcpkg.org")
            self.assertEqual(
                sorted(rows[0]["scopes"]),
                sorted(["openid", "profile", "email", "groups"]),
            )

    async def test_empty_when_nothing_authorized(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _user_id, token = await self._register_user(m.app)
            async with self._client(m.app, {"Authorization": f"Bearer {token}"}) as ac:
                resp = await ac.get(_CONSENTS)
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json(), [])

    async def test_a_deleted_client_does_not_linger_in_the_list(self):
        """Deleting a registration revokes its consents.

        Otherwise the user is shown an entry for an application that no longer
        exists and cannot be meaningfully acted on.
        """
        async with LifespanManager(self._app, startup_timeout=30) as m:
            user_id, token = await self._register_user(m.app)
            client_id = await self._make_client("doomed app")
            await self._grant(user_id, client_id)

            async with get_session(self._app._engine) as session:
                self.assertTrue(await oidc_flow.delete_oidc_client(session, client_id))

            async with self._client(m.app, {"Authorization": f"Bearer {token}"}) as ac:
                self.assertEqual((await ac.get(_CONSENTS)).json(), [])

    # -- revocation -------------------------------------------------------

    async def test_revoking_removes_the_grant(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            user_id, token = await self._register_user(m.app)
            client_id = await self._make_client()
            await self._grant(user_id, client_id)

            async with self._client(m.app, {"Authorization": f"Bearer {token}"}) as ac:
                self.assertEqual(len((await ac.get(_CONSENTS)).json()), 1)
                revoke = await ac.delete(f"{_CONSENTS}/{client_id}")
                self.assertEqual(revoke.status_code, 200, revoke.text)
                self.assertEqual(revoke.json()["client_id"], client_id)
                self.assertEqual((await ac.get(_CONSENTS)).json(), [])

    async def test_revoking_kills_the_apps_live_tokens(self):
        """Withdrawal that left tokens alive would be cosmetic.

        The application would keep its access until the tokens aged out, which
        is exactly the thing the user was trying to stop.
        """
        async with LifespanManager(self._app, startup_timeout=30) as m:
            user_id, token = await self._register_user(m.app)
            client_id = await self._make_client()
            await self._grant(user_id, client_id)

            async with get_session(self._app._engine) as session:
                await oidc_flow.issue_access_token(
                    session, client_id, user_id, "openid profile"
                )

            async with get_session(self._app._engine) as session:
                live = (
                    await session.exec(
                        select(OIDCToken).where(
                            OIDCToken.client_id == client_id,
                            OIDCToken.revoked == False,  # noqa: E712
                        )
                    )
                ).all()
                self.assertEqual(len(live), 1, "precondition: a live token exists")

            async with self._client(m.app, {"Authorization": f"Bearer {token}"}) as ac:
                revoke = await ac.delete(f"{_CONSENTS}/{client_id}")
                self.assertEqual(revoke.status_code, 200, revoke.text)
                self.assertGreaterEqual(revoke.json()["revoked_tokens"], 1)

            async with get_session(self._app._engine) as session:
                live = (
                    await session.exec(
                        select(OIDCToken).where(
                            OIDCToken.client_id == client_id,
                            OIDCToken.revoked == False,  # noqa: E712
                        )
                    )
                ).all()
                self.assertEqual(len(live), 0, "tokens survived consent withdrawal")

    async def test_revoking_something_never_granted_is_harmless(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            _user_id, token = await self._register_user(m.app)
            async with self._client(m.app, {"Authorization": f"Bearer {token}"}) as ac:
                resp = await ac.delete(f"{_CONSENTS}/no-such-client")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["revoked_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
