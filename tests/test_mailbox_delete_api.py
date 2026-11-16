"""HTTP-level tests for user-initiated permanent mailbox deletion.

Covers item-7 SPA requirements: the user can delete their own mailbox
(immediately cancelling any quota contract paying for it), but only
after explicit confirmation.
"""

import unittest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import (
    add_user_to_group,
    gen_user,
    get_or_create_admin_group,
    register_user,
)
from txwtf.core.codes import PermissionCode
from txwtf.core.db import get_session
from txwtf.core.errors import GroupError
from txwtf.core.model import (
    BillingSKU,
    ContractStatus,
    EmailAddress,
    EmailAddressType,
    MailboxStatus,
    QuotaContract,
    SKUKind,
)


async def _make_admin(session, user_id):
    g = await get_or_create_admin_group(session)
    try:
        await add_user_to_group(session, g.id, user_id, do_commit=False)
        await session.commit()
    except GroupError:
        pass


async def _make_mailbox_for(session, user_id):
    addr = EmailAddress(
        email=f"u{user_id}@tx.wtf",
        domain="tx.wtf",
        address_type=EmailAddressType.PRIMARY,
        owner_user_id=user_id,
        owner_type="user",
        status=MailboxStatus.ACTIVE,
    )
    session.add(addr)
    await session.commit()
    await session.refresh(addr)
    return addr


async def _make_active_contract(session, user_id, addr_id):
    sku = BillingSKU(
        code=f"mailbox-daily-{addr_id}",
        kind=SKUKind.QUOTA_MAILBOX,
        name="Mailbox daily",
        daily_scrip_cost=5,
    )
    session.add(sku)
    await session.commit()
    await session.refresh(sku)
    contract = QuotaContract(
        user_id=user_id,
        sku_id=sku.id,
        sku_code=sku.code,
        sku_kind=SKUKind.QUOTA_MAILBOX,
        daily_scrip_cost=5,
        email_address_id=addr_id,
        status=ContractStatus.ACTIVE,
    )
    session.add(contract)
    await session.commit()
    await session.refresh(contract)
    return contract


class TestMailboxUserDelete(unittest.IsolatedAsyncioTestCase):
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

    async def test_delete_without_confirm_returns_400(self):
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

                resp = await ac.delete(
                    f"/mail/accounts/{addr.id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertIn("confirm", resp.text.lower())

                # Mailbox is still active.
                async with get_session(self._app._engine) as session:
                    fresh = await session.get(EmailAddress, addr.id)
                    self.assertEqual(fresh.status, MailboxStatus.ACTIVE)

    async def test_delete_with_confirm_marks_deleted_and_cancels_contract(self):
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

                resp = await ac.delete(
                    f"/mail/accounts/{addr.id}?confirm=true",
                    headers={"Authorization": f"Bearer {token}"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertEqual(resp.json()["status"], "deleted")

                async with get_session(self._app._engine) as session:
                    fresh_addr = await session.get(EmailAddress, addr.id)
                    self.assertEqual(fresh_addr.status, MailboxStatus.DELETED)
                    fresh_contract = await session.get(QuotaContract, contract.id)
                    self.assertEqual(fresh_contract.status, ContractStatus.CANCELLED)
                    self.assertIsNotNone(fresh_contract.cancelled_time)

    async def test_delete_other_users_mailbox_403(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _victim, _ = await self._register_and_login(ac)
                attacker, attacker_token = await self._register_and_login(ac)
                async with get_session(self._app._engine) as session:
                    addr = await _make_mailbox_for(session, _victim.id)

                resp = await ac.delete(
                    f"/mail/accounts/{addr.id}?confirm=true",
                    headers={"Authorization": f"Bearer {attacker_token}"},
                )
                self.assertEqual(resp.status_code, 403, resp.text)


if __name__ == "__main__":
    unittest.main()
