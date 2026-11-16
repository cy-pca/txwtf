"""HTTP-level tests for user-initiated mailbox reset.

Mailbox reset purges all messages in every IMAP folder but keeps the
account itself and any active quota contract intact. Reset is
irreversible and requires explicit confirmation.
"""

import unittest
from unittest.mock import patch

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import gen_user, register_user
from txwtf.core.db import get_session
from txwtf.core.model import (
    ContractStatus,
    EmailAddress,
    EmailAddressType,
    MailboxStatus,
    QuotaContract,
)
from tests.test_mailbox_delete_api import (
    _make_active_contract,
    _make_mailbox_for,
)


class TestMailboxUserReset(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, ac):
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
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user, resp.json()["token"]

    async def test_reset_without_confirm_returns_400(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                async with get_session(self._app._engine) as session:
                    addr = await _make_mailbox_for(session, user.id)

                resp = await ac.post(
                    f"/mail/accounts/{addr.id}/reset",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertIn("confirm", resp.text.lower())

    async def test_reset_other_users_mailbox_403(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                victim, _ = await self._register_and_login(ac)
                _attacker, attacker_token = await self._register_and_login(ac)
                async with get_session(self._app._engine) as session:
                    addr = await _make_mailbox_for(session, victim.id)

                resp = await ac.post(
                    f"/mail/accounts/{addr.id}/reset?confirm=true",
                    headers={"Authorization": f"Bearer {attacker_token}"},
                )
                self.assertEqual(resp.status_code, 403, resp.text)

    async def test_reset_with_confirm_purges_and_keeps_contract(self):
        # We can't run a real IMAP session in unit tests; patch
        # _open_client + the MailInABoxClient config check so the
        # endpoint only exercises its own logic.
        from txwtf.api import mailbox as mailbox_api

        class _FakeMailboxClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return None

            async def purge_all_messages(self):
                return {"INBOX": 4, "Drafts": 1}

        async def _fake_open_client(session, addr, hostname):
            return _FakeMailboxClient()

        async def _fake_get_cfg(session):
            class _Cfg:
                configured = True
                api_base_url = "https://mx.test.invalid/admin"

            return _Cfg()

        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                user, token = await self._register_and_login(ac)
                async with get_session(self._app._engine) as session:
                    addr = await _make_mailbox_for(session, user.id)
                    contract = await _make_active_contract(session, user.id, addr.id)

                with (
                    patch.object(mailbox_api, "_open_client", _fake_open_client),
                    patch.object(
                        mailbox_api,
                        "get_miab_config_from_settings",
                        _fake_get_cfg,
                    ),
                ):
                    resp = await ac.post(
                        f"/mail/accounts/{addr.id}/reset?confirm=true",
                        headers={"Authorization": f"Bearer {token}"},
                    )

                self.assertEqual(resp.status_code, 200, resp.text)
                payload = resp.json()
                self.assertEqual(payload["total_deleted"], 5)
                self.assertEqual(
                    payload["deleted_per_folder"], {"INBOX": 4, "Drafts": 1}
                )
                self.assertEqual(payload["account"]["id"], addr.id)

                # Account still exists and its contract is still ACTIVE.
                async with get_session(self._app._engine) as session:
                    fresh_addr = await session.get(EmailAddress, addr.id)
                    self.assertEqual(fresh_addr.status, MailboxStatus.ACTIVE)
                    fresh_contract = await session.get(QuotaContract, contract.id)
                    self.assertEqual(fresh_contract.status, ContractStatus.ACTIVE)


if __name__ == "__main__":
    unittest.main()
