"""Tests for mailbox retention purge (item 3 of MIAB billing branch)."""

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from txwtf.core.db import get_session, get_engine, init_db
from txwtf.core.mailbox_retention import purge_abandoned_mailboxes
from txwtf.core.model import (
    BillingSKU,
    ContractStatus,
    EmailAddress,
    EmailAddressType,
    MailboxStatus,
    QuotaContract,
    SKUKind,
)


def _now():
    return datetime.now(timezone.utc)


async def _mk_sku(session, code: str):
    sku = BillingSKU(
        code=code,
        kind=SKUKind.QUOTA_MAILBOX,
        name=code,
        daily_scrip_cost=Decimal("1"),
    )
    session.add(sku)
    await session.commit()
    await session.refresh(sku)
    return sku


async def _mk_addr(session, email: str, status: MailboxStatus, owner=42):
    addr = EmailAddress(
        email=email,
        domain=email.split("@", 1)[1],
        address_type=EmailAddressType.PRIMARY,
        owner_user_id=owner,
        owner_type="user",
        status=status,
    )
    session.add(addr)
    await session.commit()
    await session.refresh(addr)
    return addr


async def _mk_contract(
    session,
    *,
    addr_id,
    sku,
    status: ContractStatus,
    cancelled_time=None,
    lapsed_since=None,
    user_id=42,
):
    c = QuotaContract(
        user_id=user_id,
        sku_id=sku.id,
        sku_code=sku.code,
        sku_kind=SKUKind.QUOTA_MAILBOX,
        daily_scrip_cost=Decimal("1"),
        email_address_id=addr_id,
        status=status,
        cancelled_time=cancelled_time,
        lapsed_since=lapsed_since,
    )
    session.add(c)
    await session.commit()
    await session.refresh(c)
    return c


class TestMailboxRetention(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = get_engine("sqlite+aiosqlite://")
        await init_db(self.engine)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def test_user_deleted_purged_after_grace(self):
        async with get_session(self.engine) as session:
            addr = await _mk_addr(session, "old-deleted@x.io", MailboxStatus.DELETED)
            # Force updated_at to be 100 days ago.
            past = _now() - timedelta(days=100)
            addr.updated_at = past
            session.add(addr)
            await session.commit()
            old_id = addr.id

            # Recently-deleted should NOT be purged.
            recent = await _mk_addr(
                session, "fresh-deleted@x.io", MailboxStatus.DELETED
            )
            recent_id = recent.id

            result = await purge_abandoned_mailboxes(session, retention_days=90)

            self.assertEqual(result["user_deleted"], 1)
            self.assertEqual(result["total_deleted"], 1)

            self.assertIsNone(await session.get(EmailAddress, old_id))
            self.assertIsNotNone(await session.get(EmailAddress, recent_id))

    async def test_abandoned_active_mailbox_purged(self):
        async with get_session(self.engine) as session:
            sku = await _mk_sku(session, "mb-abandoned")
            addr = await _mk_addr(session, "abandoned@x.io", MailboxStatus.ACTIVE)
            cancelled_long_ago = _now() - timedelta(days=120)
            contract = await _mk_contract(
                session,
                addr_id=addr.id,
                sku=sku,
                status=ContractStatus.CANCELLED,
                cancelled_time=cancelled_long_ago,
            )

            # Mailbox with active contract should NOT be purged.
            sku2 = await _mk_sku(session, "mb-active")
            funded = await _mk_addr(session, "funded@x.io", MailboxStatus.ACTIVE)
            await _mk_contract(
                session,
                addr_id=funded.id,
                sku=sku2,
                status=ContractStatus.ACTIVE,
            )

            # Recently-cancelled (within grace) should NOT be purged.
            sku3 = await _mk_sku(session, "mb-recent")
            recent_addr = await _mk_addr(session, "recent@x.io", MailboxStatus.ACTIVE)
            await _mk_contract(
                session,
                addr_id=recent_addr.id,
                sku=sku3,
                status=ContractStatus.CANCELLED,
                cancelled_time=_now() - timedelta(days=5),
            )

            result = await purge_abandoned_mailboxes(session, retention_days=90)

            self.assertEqual(result["abandoned"], 1)
            self.assertEqual(result["total_deleted"], 1)
            self.assertIsNone(await session.get(EmailAddress, addr.id))
            self.assertIsNotNone(await session.get(EmailAddress, funded.id))
            self.assertIsNotNone(await session.get(EmailAddress, recent_addr.id))

            # Contract row preserved with email_address_id nulled out.
            await session.refresh(contract)
            self.assertIsNone(contract.email_address_id)

    async def test_dry_run_deletes_nothing(self):
        async with get_session(self.engine) as session:
            addr = await _mk_addr(session, "dry@x.io", MailboxStatus.DELETED)
            addr.updated_at = _now() - timedelta(days=200)
            session.add(addr)
            await session.commit()
            target_id = addr.id

            result = await purge_abandoned_mailboxes(
                session, retention_days=90, dry_run=True
            )

            self.assertEqual(result["user_deleted"], 1)
            self.assertEqual(result["total_deleted"], 0)
            self.assertIsNotNone(await session.get(EmailAddress, target_id))


if __name__ == "__main__":
    unittest.main()
