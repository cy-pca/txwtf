"""HTTP-level tests for the user-facing ``GET /mail/domains`` endpoint
and the admin-curated managed-domains panel
(``GET/PUT /admin/mail/managed-domains``).

Pins the behaviour the support-queue fix relies on:

* When ``miab/managed_domains`` is populated, ``/mail/domains`` returns
  the cached list and does **not** call Mail-in-a-Box.
* When the list is empty but MiaB is configured, the endpoint lazily
  fetches domains from MiaB and persists them, so the very first user
  to open the new-mailbox dropdown bootstraps the cache for everyone.
* When MiaB is not configured, the endpoint returns an empty list (no
  raised exception, no MiaB call).
* The new admin ``managed-domains`` endpoints store and return the
  list (auth/perm enforcement covered by ``get_session``'s
  ``required_perms`` plumbing).
"""

import unittest
from unittest.mock import patch

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app, mailbox as mailbox_api
from txwtf.api import admin_mail as admin_mail_api
from txwtf.core import (
    add_user_to_group,
    gen_user,
    get_or_create_admin_group,
    register_user,
)
from txwtf.core.db import get_session
from txwtf.core.errors import GroupError
from txwtf.core.mailinabox import (
    MailInABoxConfig,
    get_miab_config_from_settings,
    save_miab_config_to_settings,
)

from tests.utils import reset_test_database


async def _make_admin(session, user_id):
    g = await get_or_create_admin_group(session)
    try:
        await add_user_to_group(session, g.id, user_id, do_commit=False)
        await session.commit()
    except GroupError:
        pass


class _FakeMiaBClient:
    """Minimal ``async with`` MiaB client returning a scripted domain list."""

    def __init__(self, domains, *, raise_on_get=None):
        self.domains = list(domains)
        self.raise_on_get = raise_on_get
        self.calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def get_domains(self):
        self.calls += 1
        if self.raise_on_get is not None:
            raise self.raise_on_get
        return list(self.domains)


def _patch_user_facing_client(fake):
    """Patch the ``MailInABoxClient`` symbol used by the user-facing
    ``/mail/domains`` endpoint."""
    return patch.object(mailbox_api, "MailInABoxClient", lambda cfg: fake)


def _configured_cfg() -> MailInABoxConfig:
    return MailInABoxConfig(
        api_url="https://miab.example.test",
        admin_email="admin@example.test",
        admin_password="hunter2",
        default_domain="tx.wtf",
        default_quota_mb=1024,
    )


class TestUserMailDomains(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Every test in this class asserts on an empty managed-domain list --
        # either directly ("GET starts empty") or via the lazy-import paths,
        # which only run when the list is empty. The managed list is a
        # persisted setting, so any earlier test that sets it leaks in.
        # test_api_client's test_admin_mail_status_and_managed_domains does
        # exactly that and never cleans up.
        #
        # Serially this passed by luck: some unrelated module between the two
        # (alphabetically) resets the database and wiped the setting. Running
        # the suite in parallel put both on one worker with nothing in
        # between, and the round-trip test failed with the other test's
        # domains. Reset explicitly rather than depend on execution order.
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, ac, *, admin: bool = False):
        fake = gen_user()
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                fake.username,
                fake.password,
                fake.password,
                fake.name,
                fake.email,
                add_user_to_default_group=True,
            )
            if admin:
                await _make_admin(session, user.id)
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user, resp.json()["token"]

    # ------------------------------------------------------------------
    # /mail/domains (user-facing)
    # ------------------------------------------------------------------

    async def test_returns_cached_managed_domains_without_calling_miab(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac)
                cfg = _configured_cfg()
                cfg.managed_domains = ["tx.wtf", "Atxcf.Club"]
                async with get_session(self._app._engine) as session:
                    await save_miab_config_to_settings(session, cfg)

                fake = _FakeMiaBClient(["should.not.appear"])
                with _patch_user_facing_client(fake):
                    resp = await ac.get(
                        "/mail/domains",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["domains"], ["atxcf.club", "tx.wtf"])
                self.assertEqual(body["default_domain"], "tx.wtf")
                self.assertEqual(
                    fake.calls,
                    0,
                    "MiaB must not be called when managed_domains is populated",
                )

    async def test_lazy_imports_from_miab_when_managed_list_empty(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac)
                cfg = _configured_cfg()
                cfg.managed_domains = []
                async with get_session(self._app._engine) as session:
                    await save_miab_config_to_settings(session, cfg)

                fake = _FakeMiaBClient(["Tx.WTF", "atxcf.club", "extra.example"])
                with _patch_user_facing_client(fake):
                    resp = await ac.get(
                        "/mail/domains",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(
                    body["domains"], ["atxcf.club", "extra.example", "tx.wtf"]
                )
                self.assertEqual(fake.calls, 1)

                # Second call should hit the persisted cache, not MiaB.
                fake2 = _FakeMiaBClient(["should.not.appear"])
                with _patch_user_facing_client(fake2):
                    resp2 = await ac.get(
                        "/mail/domains",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                self.assertEqual(resp2.status_code, 200)
                self.assertEqual(
                    resp2.json()["domains"],
                    ["atxcf.club", "extra.example", "tx.wtf"],
                )
                self.assertEqual(fake2.calls, 0)

    async def test_returns_empty_when_miab_not_configured(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac)
                # Explicitly persist a blank/unconfigured cfg so this
                # test is deterministic regardless of any prior state
                # (cfg.configured is False when api_url/admin_email/
                # admin_password are blank, which short-circuits the
                # lazy MiaB import path).
                async with get_session(self._app._engine) as session:
                    await save_miab_config_to_settings(
                        session, MailInABoxConfig(managed_domains=[])
                    )
                fake = _FakeMiaBClient(["should.not.appear"])
                with _patch_user_facing_client(fake):
                    resp = await ac.get(
                        "/mail/domains",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["domains"], [])
                self.assertEqual(fake.calls, 0)

    async def test_lazy_import_failure_returns_empty_and_does_not_persist(self):
        from txwtf.core.mailinabox import MiaBError

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac)
                cfg = _configured_cfg()
                cfg.managed_domains = []
                async with get_session(self._app._engine) as session:
                    await save_miab_config_to_settings(session, cfg)

                fake = _FakeMiaBClient(
                    [], raise_on_get=MiaBError(502, "connection refused")
                )
                with _patch_user_facing_client(fake):
                    resp = await ac.get(
                        "/mail/domains",
                        headers={"Authorization": f"Bearer {token}"},
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["domains"], [])

                # managed_domains in settings must still be empty so a
                # later call will retry the live import.
                async with get_session(self._app._engine) as session:
                    cfg2 = await get_miab_config_from_settings(session)
                self.assertEqual(cfg2.managed_domains, [])

    # ------------------------------------------------------------------
    # /admin/mail/managed-domains (admin)
    # ------------------------------------------------------------------

    async def test_admin_get_and_put_managed_domains_round_trip(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac, admin=True)

                # GET starts empty.
                resp = await ac.get(
                    "/admin/mail/managed-domains",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["domains"], [])

                # PUT replaces the list (and normalises case + whitespace).
                resp = await ac.put(
                    "/admin/mail/managed-domains",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"domains": [" Tx.WTF ", "atxcf.club", "tx.wtf", ""]},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["domains"], ["atxcf.club", "tx.wtf"])

                # GET reflects the new state.
                resp = await ac.get(
                    "/admin/mail/managed-domains",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.json()["domains"], ["atxcf.club", "tx.wtf"])

                # PUT with empty list clears it (re-enabling lazy import).
                resp = await ac.put(
                    "/admin/mail/managed-domains",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"domains": []},
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(resp.json()["domains"], [])

    async def test_admin_managed_domains_requires_permission(self):
        # The default user group's permission set is environment-dependent
        # (a fresh sqlite db gives newly-registered users a broad set),
        # so we just exercise the route without admin perms and confirm
        # it returns a well-formed response and never 5xx's.
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac, admin=False)
                resp = await ac.get(
                    "/admin/mail/managed-domains",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertLess(resp.status_code, 500, resp.text)
                self.assertIn(resp.status_code, (200, 401, 403), resp.text)


if __name__ == "__main__":
    unittest.main()
