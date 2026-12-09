"""Privileged blocks run as the system principal.

``txwtf.core.scrip._root_context`` elevates a session to ``SYSTEM_USER_ID`` for
system bookkeeping (the treasury, federation reserve accounts, global settings)
and restores the caller's identity afterwards. These tests check the elevation
itself, and that a federated transfer sent from the sender's own session
escrows as the sender while its reserve account and refund run as the system
principal.
"""

from decimal import Decimal
import unittest

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core import (
    authorize_database_session,
    gen_user,
    get_session_user,
    register_user,
)
from txwtf.core import fed_value
from txwtf.core import scrip
from txwtf.core.codes import PermissionCode
from txwtf.core.db import SYSTEM_USER_ID, get_engine, get_session, init_db
from txwtf.core.errors import PermissionError
from txwtf.core.model import BankAccount, FederatedTransfer, FederatedTransferStatus

from tests.test_federation_propagation import PeerIdentity, _FederationDBTest

PERM = PermissionCode.SettingSet


async def _register(session, username=None, default_group=False) -> int:
    fake = gen_user()
    user = await register_user(
        session,
        username or fake.username,
        fake.password,
        fake.password,
        fake.name,
        fake.email,
        add_user_to_default_group=default_group,
    )
    return user.id


class TestRootContext(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._engine = get_engine("sqlite+aiosqlite://")
        await init_db(self._engine)
        async with get_session(self._engine, user_id=SYSTEM_USER_ID) as session:
            await _register(session)  # the first account is an admin
            self._uid = await _register(session)

    async def asyncTearDown(self):
        await self._engine.dispose()

    async def _assert_denied(self, session):
        with self.assertRaises(PermissionError):
            await authorize_database_session(session, PERM)

    async def test_elevates_to_the_system_principal_and_restores(self):
        async with get_session(self._engine, user_id=self._uid) as session:
            await self._assert_denied(session)
            with scrip._root_context(session) as elevated:
                self.assertIs(elevated, session)
                self.assertEqual(get_session_user(session), SYSTEM_USER_ID)
                await authorize_database_session(session, PERM)
            self.assertEqual(get_session_user(session), self._uid)
            await self._assert_denied(session)

    async def test_nested_blocks_restore_in_order(self):
        async with get_session(self._engine, user_id=self._uid) as session:
            with scrip._root_context(session):
                with scrip._root_context(session):
                    self.assertEqual(get_session_user(session), SYSTEM_USER_ID)
                self.assertEqual(get_session_user(session), SYSTEM_USER_ID)
            self.assertEqual(get_session_user(session), self._uid)

    async def test_restores_after_an_exception(self):
        async with get_session(self._engine, user_id=self._uid) as session:
            with self.assertRaises(RuntimeError):
                with scrip._root_context(session):
                    raise RuntimeError("boom")
            self.assertEqual(get_session_user(session), self._uid)
            await self._assert_denied(session)

    async def test_a_session_without_a_principal_gets_none_back(self):
        async with get_session(self._engine, user_id=None) as session:
            with scrip._root_context(session):
                self.assertEqual(get_session_user(session), SYSTEM_USER_ID)
            self.assertIsNone(get_session_user(session))
            await self._assert_denied(session)

        async with AsyncSession(self._engine) as session:
            with scrip._root_context(session):
                self.assertEqual(get_session_user(session), SYSTEM_USER_ID)
            self.assertFalse(hasattr(session, "__user_id"))


class TestTransferFromTheSendersSession(_FederationDBTest):
    """send_transfer as the API calls it: in a session bound to the sender."""

    async def _seed(self, default_group=True):
        await self._register_peer(
            PeerIdentity("peer.example"), base_trust=Decimal("0.9")
        )
        async with get_session(self._db_engine, user_id=SYSTEM_USER_ID) as session:
            await scrip.ensure_scrip_currency(session)
            await _register(session)  # the first account is an admin
            uid = await _register(session, "carol", default_group=default_group)
            await scrip.mint_scrip(session, uid, Decimal("500"), "test")
        return uid

    async def _send(self, uid, ok):
        async def deliver(url, envelope, headers):
            if ok:
                return {
                    "ok": True,
                    "status_code": 200,
                    "body": {"receipt_id": "peer.example/value.receipt/abc"},
                }
            return {"ok": False, "status_code": 502, "body": {}}

        async with get_session(self._db_engine, user_id=uid) as session:
            return await fed_value.send_transfer(
                session,
                from_user_id=uid,
                from_actor=f"@carol@{self.LOCAL_DOMAIN}",
                to_actor="@bob@peer.example",
                amount=Decimal("100"),
                currency="SCRIP",
                deliver=deliver,
            )

    async def _balances(self):
        async with get_session(self._db_engine, user_id=SYSTEM_USER_ID) as session:
            bank = scrip.Bank(session)
            carol = await bank.balance(await bank.account("carol"), "SCRIP")
            reserve = await fed_value.get_reserve_balance(
                session, "peer.example", "SCRIP"
            )
            owner = (
                await session.exec(
                    select(BankAccount.user_id).where(
                        BankAccount.name
                        == fed_value.reserve_account_name("peer.example", "SCRIP")
                    )
                )
            ).one()
        return carol, reserve, owner

    async def test_the_reserve_it_creates_belongs_to_the_system(self):
        uid = await self._seed()
        record = await self._send(uid, ok=True)
        self.assertEqual(record.status, FederatedTransferStatus.SETTLED)
        carol, reserve, owner = await self._balances()
        self.assertEqual(carol, Decimal("400"))
        self.assertEqual(reserve, Decimal("100"))
        self.assertEqual(owner, SYSTEM_USER_ID)

    async def test_a_failed_delivery_is_refunded_from_an_existing_reserve(self):
        uid = await self._seed()
        async with get_session(self._db_engine, user_id=SYSTEM_USER_ID) as session:
            await fed_value.ensure_reserve_account(session, "peer.example", "SCRIP")
        record = await self._send(uid, ok=False)
        self.assertEqual(record.status, FederatedTransferStatus.REFUNDED)
        carol, reserve, owner = await self._balances()
        self.assertEqual(carol, Decimal("500"))
        self.assertEqual(reserve, Decimal("0"))
        self.assertEqual(owner, SYSTEM_USER_ID)

    async def test_the_escrow_is_authorized_as_the_sender(self):
        # Without the default group the sender may not transfer from their
        # own account, so the escrow is refused and nothing moves.
        uid = await self._seed(default_group=False)
        with self.assertRaises(PermissionError):
            await self._send(uid, ok=True)
        async with get_session(self._db_engine, user_id=SYSTEM_USER_ID) as session:
            pending = (
                await session.exec(
                    select(FederatedTransfer).where(
                        FederatedTransfer.sender == f"@carol@{self.LOCAL_DOMAIN}"
                    )
                )
            ).all()
        # The transfer got as far as the escrow before it was refused.
        self.assertEqual([t.status for t in pending], [FederatedTransferStatus.PENDING])
        carol, reserve, _owner = await self._balances()
        self.assertEqual(carol, Decimal("500"))
        self.assertEqual(reserve, Decimal("0"))


if __name__ == "__main__":
    unittest.main()
