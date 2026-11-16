"""Tests for the federated-authentication admin API (``/admin/federation/auth``).

The operator surface for identity brokering (docs/FEDERATED_AUTH.md). The
properties worth pinning down are the ones that decide who gets in and what they
get once they are in:

* the permission gate on every endpoint,
* that an upstream provider's client secret is never returned by a read,
* that the group policy — "whose groups grant what here" — round-trips and is
  validated,
* that removing a provider or disabling an identity actually ends sessions
  rather than only blocking future logins,
* that the subject format cannot be set to a value the token path would not
  understand.

Single-instance, so no mesh is booted; the cross-instance flow lives in
tests/test_federated_auth.py.
"""

import unittest

import httpx
from asgi_lifespan import LifespanManager
from sqlmodel import select

from tests.conftest import make_user_admin
from tests.utils import reset_test_database
from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.core import fed_auth
from txwtf.core.db import get_session
from txwtf.core.model import User

_SETTINGS = "/admin/federation/auth/settings"
_PROVIDERS = "/admin/federation/auth/providers"
_IDENTITIES = "/admin/federation/auth/identities"


class TestAdminFedAuthAPI(unittest.IsolatedAsyncioTestCase):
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
            async with get_session(self._app._engine) as session:
                row = (
                    await session.exec(
                        select(User).where(User.username == fake.username)
                    )
                ).first()
                await make_user_admin(session, row.id)
        return token, fake

    async def _admin_client(self, app):
        token, fake = await self._register_user(app, admin=True)
        return await self._client(app, {"Authorization": f"Bearer {token}"}), fake

    async def _seed_provider(self, domain="beta.example", **kwargs):
        """Insert a hand-configured provider directly, bypassing bootstrap.

        Must be called with the app's lifespan already started: ``_engine`` is
        attached to the FastAPI instance at startup.
        """
        async with get_session(self._app._engine) as session:
            return await fed_auth.upsert_provider(
                session,
                domain,
                issuer=f"https://{domain}",
                client_id="client-" + domain.split(".")[0],
                client_secret="shhh-this-is-secret",
                display_name=domain.title(),
                **kwargs,
            )

    # -- authorization ----------------------------------------------------

    async def test_requires_authentication(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            async with await self._client(m.app) as ac:
                for path in (_SETTINGS, _PROVIDERS, _IDENTITIES):
                    resp = await ac.get(path)
                    self.assertIn(resp.status_code, (401, 403), f"{path}: {resp.text}")

    async def test_ordinary_user_is_refused(self):
        """Adding an upstream provider decides whose users can sign in here.

        A plain account must not be able to do it: that would let any user point
        this deployment at an instance they control and mint local accounts.

        The throwaway registration first burns user id 1, whom registration
        promotes to instance super-admin -- without it the "ordinary" user would
        be an admin and this test would assert the opposite of what it claims.
        """
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._register_user(m.app, admin=False)  # consumes user id 1
            token, _fake = await self._register_user(m.app, admin=False)
            async with await self._client(
                m.app, {"Authorization": f"Bearer {token}"}
            ) as ac:
                resp = await ac.post(
                    _PROVIDERS,
                    json={
                        "domain": "evil.example",
                        "issuer": "https://evil.example",
                        "client_id": "x",
                    },
                )
                self.assertIn(resp.status_code, (401, 403), resp.text)

    # -- settings ---------------------------------------------------------

    async def test_settings_default_closed(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            ac, _fake = await self._admin_client(m.app)
            async with ac:
                resp = await ac.get(_SETTINGS)
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
        # Every switch that could let a peer in is off out of the box.
        self.assertFalse(body["enabled"])
        self.assertEqual(body["provisioning"], "disabled")
        self.assertFalse(body["allow_discovery"])
        self.assertEqual(body["subject_format"], "legacy")

    async def test_settings_round_trip(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            ac, _fake = await self._admin_client(m.app)
            async with ac:
                resp = await ac.put(
                    _SETTINGS,
                    json={
                        "enabled": True,
                        "provisioning": "auto",
                        "allow_discovery": True,
                        "subject_format": "federated",
                        "default_groups": ["federated-users", "guests"],
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["provisioning"], "auto")

                again = await ac.get(_SETTINGS)
                body = again.json()
        self.assertTrue(body["enabled"])
        self.assertTrue(body["allow_discovery"])
        self.assertEqual(body["subject_format"], "federated")
        self.assertEqual(body["default_groups"], ["federated-users", "guests"])

    async def test_invalid_provisioning_mode_is_refused(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            ac, _fake = await self._admin_client(m.app)
            async with ac:
                resp = await ac.put(_SETTINGS, json={"provisioning": "whatever"})
                self.assertGreaterEqual(resp.status_code, 400, resp.text)
                # The rejected write must not have taken effect.
                body = (await ac.get(_SETTINGS)).json()
        self.assertEqual(body["provisioning"], "disabled")

    async def test_invalid_subject_format_is_refused(self):
        """A `sub` format the token path does not understand would break every
        relying party at once, so it is rejected rather than stored."""
        async with LifespanManager(self._app, startup_timeout=30) as m:
            ac, _fake = await self._admin_client(m.app)
            async with ac:
                resp = await ac.put(_SETTINGS, json={"subject_format": "nonsense"})
                self.assertGreaterEqual(resp.status_code, 400, resp.text)
                body = (await ac.get(_SETTINGS)).json()
        self.assertEqual(body["subject_format"], "legacy")

    # -- providers --------------------------------------------------------

    async def test_create_and_list_provider(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            ac, _fake = await self._admin_client(m.app)
            async with ac:
                resp = await ac.post(
                    _PROVIDERS,
                    json={
                        "domain": "Beta.Example",
                        "display_name": "Beta",
                        "issuer": "https://beta.example",
                        "client_id": "abc123",
                        "client_secret": "shhh",
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                created = resp.json()
                listed = (await ac.get(_PROVIDERS)).json()

        self.assertEqual(created["domain"], "beta.example")  # normalised
        self.assertTrue(created["has_secret"])
        # The secret itself is a live credential; a read must never carry it.
        self.assertNotIn("client_secret", created)
        self.assertFalse(created["auto_registered"])
        self.assertEqual(created["group_policy"], "ignore")
        self.assertEqual([p["domain"] for p in listed], ["beta.example"])

    async def test_group_policy_round_trips(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._seed_provider()
            ac, _fake = await self._admin_client(m.app)
            async with ac:
                resp = await ac.patch(
                    f"{_PROVIDERS}/beta.example",
                    json={
                        "group_policy": "map",
                        "group_policy_config": {
                            "map": {"moderators": "beta-moderators"},
                            "deny": ["root"],
                        },
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
        self.assertEqual(body["group_policy"], "map")
        self.assertEqual(
            body["group_policy_config"]["map"], {"moderators": "beta-moderators"}
        )
        self.assertEqual(body["group_policy_config"]["deny"], ["root"])

    async def test_disable_provider(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._seed_provider()
            ac, _fake = await self._admin_client(m.app)
            async with ac:
                resp = await ac.patch(
                    f"{_PROVIDERS}/beta.example", json={"enabled": False}
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertFalse(resp.json()["enabled"])
                # A disabled provider is not offered in the chooser.
                chooser = (await ac.get("/auth/federated/providers")).json()
        self.assertEqual(chooser["providers"], [])

    async def test_patch_unknown_provider_is_404(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            ac, _fake = await self._admin_client(m.app)
            async with ac:
                resp = await ac.patch(
                    f"{_PROVIDERS}/nope.example", json={"enabled": False}
                )
        self.assertEqual(resp.status_code, 404, resp.text)

    async def test_delete_provider_ends_its_sessions(self):
        """Removing the instance we trusted must not leave its users signed in."""
        provider_domain = "beta.example"
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._seed_provider(provider_domain)
            ac, fake = await self._admin_client(m.app)
            async with ac:
                async with get_session(self._app._engine) as session:
                    user = (
                        await session.exec(
                            select(User).where(User.username == fake.username)
                        )
                    ).first()
                    await fed_auth.link_identity(
                        session, provider_domain, "remote-sub-1", user.id
                    )

                resp = await ac.request("DELETE", f"{_PROVIDERS}/{provider_domain}")
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertTrue(body["deleted"])
                # The admin's own session was the one brokered here, so the
                # very next authenticated call must be refused.
                after = await ac.get(_PROVIDERS)
        self.assertGreaterEqual(body["sessions_ended"], 1)
        self.assertIn(after.status_code, (401, 403), after.text)

    async def test_delete_unknown_provider_reports_not_deleted(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            ac, _fake = await self._admin_client(m.app)
            async with ac:
                resp = await ac.request("DELETE", f"{_PROVIDERS}/nope.example")
                self.assertEqual(resp.status_code, 200, resp.text)
        self.assertFalse(resp.json()["deleted"])

    # -- identities -------------------------------------------------------

    async def test_link_and_list_identity(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._seed_provider()
            ac, fake = await self._admin_client(m.app)
            async with ac:
                async with get_session(self._app._engine) as session:
                    user = (
                        await session.exec(
                            select(User).where(User.username == fake.username)
                        )
                    ).first()
                    user_id = user.id

                resp = await ac.post(
                    f"{_IDENTITIES}/link",
                    json={
                        "origin_domain": "Beta.Example",
                        "remote_subject": "sub-42",
                        "user_id": user_id,
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                listed = (await ac.get(_IDENTITIES)).json()

        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["origin_domain"], "beta.example")
        self.assertEqual(listed[0]["remote_subject"], "sub-42")
        self.assertEqual(listed[0]["user_id"], user_id)
        self.assertEqual(listed[0]["link_method"], "linked")
        self.assertEqual(listed[0]["username"], fake.username)

    async def test_identities_can_be_filtered_by_domain(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._seed_provider("beta.example")
            await self._seed_provider("gamma.example")
            ac, fake = await self._admin_client(m.app)
            async with ac:
                async with get_session(self._app._engine) as session:
                    user = (
                        await session.exec(
                            select(User).where(User.username == fake.username)
                        )
                    ).first()
                    await fed_auth.link_identity(
                        session, "beta.example", "sub-b", user.id
                    )
                    await fed_auth.link_identity(
                        session, "gamma.example", "sub-g", user.id
                    )

                everything = (await ac.get(_IDENTITIES)).json()
                just_beta = (
                    await ac.get(_IDENTITIES, params={"domain": "beta.example"})
                ).json()

        self.assertEqual(len(everything), 2)
        self.assertEqual([i["remote_subject"] for i in just_beta], ["sub-b"])

    async def test_linking_a_taken_subject_to_another_user_is_refused(self):
        """A remote identity belongs to exactly one local account, permanently."""
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._seed_provider()
            ac, fake = await self._admin_client(m.app)
            async with ac:
                async with get_session(self._app._engine) as session:
                    first = (
                        await session.exec(
                            select(User).where(User.username == fake.username)
                        )
                    ).first()
                    await fed_auth.link_identity(
                        session, "beta.example", "sub-42", first.id
                    )

                other_token, other = await self._register_user(m.app, admin=False)
                async with get_session(self._app._engine) as session:
                    victim = (
                        await session.exec(
                            select(User).where(User.username == other.username)
                        )
                    ).first()
                    victim_id = victim.id

                resp = await ac.post(
                    f"{_IDENTITIES}/link",
                    json={
                        "origin_domain": "beta.example",
                        "remote_subject": "sub-42",
                        "user_id": victim_id,
                    },
                )
        self.assertEqual(resp.status_code, 403, resp.text)
        self.assertIsNotNone(other_token)

    async def test_disable_identity_ends_sessions(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._seed_provider()
            ac, fake = await self._admin_client(m.app)
            async with ac:
                async with get_session(self._app._engine) as session:
                    user = (
                        await session.exec(
                            select(User).where(User.username == fake.username)
                        )
                    ).first()
                    await fed_auth.link_identity(
                        session, "beta.example", "sub-42", user.id
                    )

                resp = await ac.post(
                    f"{_IDENTITIES}/disable",
                    json={
                        "origin_domain": "beta.example",
                        "remote_subject": "sub-42",
                        "user_id": user.id,
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
        self.assertTrue(body["disabled"])
        self.assertGreaterEqual(body["sessions_ended"], 1)

    async def test_disable_unknown_identity_is_404(self):
        async with LifespanManager(self._app, startup_timeout=30) as m:
            await self._seed_provider()
            ac, fake = await self._admin_client(m.app)
            async with ac:
                async with get_session(self._app._engine) as session:
                    user = (
                        await session.exec(
                            select(User).where(User.username == fake.username)
                        )
                    ).first()
                    user_id = user.id
                resp = await ac.post(
                    f"{_IDENTITIES}/disable",
                    json={
                        "origin_domain": "beta.example",
                        "remote_subject": "no-such-sub",
                        "user_id": user_id,
                    },
                )
        self.assertEqual(resp.status_code, 404, resp.text)
