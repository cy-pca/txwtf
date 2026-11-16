"""Tests for the mailbox new-mail poll job.

Monkeypatches ``MailboxClient`` and ``decrypt_user_credentials`` so we
don't need a real IMAP server. Verifies that:

* First-ever poll for a mailbox seeds ``MailboxFolderState.last_seen_uid``
  to the current max UID **without** emitting notifications (so users
  don't get spammed about pre-existing mail).
* Subsequent polls emit one ``MAILBOX_MESSAGE_RECEIVED`` notification per
  new UID > watermark, advance the watermark, and don't double-fire on
  the next round.
"""

from dataclasses import dataclass
from typing import List, Tuple

import pytest
from sqlmodel import SQLModel, select

from txwtf.core.db import ensure_system_user, get_engine, get_session
from txwtf.core.model import (
    EmailAddress,
    EmailAddressType,
    MailboxFolderState,
    MailboxStatus,
    Notification,
    NotificationType,
    User,
)


@dataclass
class _FakeHeader:
    uid: int
    flags: list
    from_: str
    to: str
    cc: str
    subject: str
    date: str
    size: int = 0


class _FakeMailboxClient:
    """Replacement for ``MailboxClient`` that returns a canned UID list."""

    # Class-level: maps address -> list of fake headers to return.
    _by_address: dict = {}

    def __init__(self, address, password, server, **kw):
        self.address = address

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def list_messages(
        self, folder, limit=50, offset=0, search=None
    ) -> Tuple[int, List[_FakeHeader]]:
        headers = list(_FakeMailboxClient._by_address.get(self.address, []))
        return len(headers), headers


async def _fake_decrypt(session, user_id, address):
    return address, "fake-password"


async def _init_db():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    await ensure_system_user(engine)
    return engine


async def _make_user(s, user_id, username):
    s.add(
        User(
            id=user_id,
            username=username,
            email=f"{username}@example.invalid",
            password="x",
            name=username,
        )
    )
    await s.commit()


async def _make_addr(s, owner_id, email):
    addr = EmailAddress(
        email=email,
        domain=email.split("@", 1)[1],
        address_type=EmailAddressType.PRIMARY,
        owner_user_id=owner_id,
        owner_type="user",
        status=MailboxStatus.ACTIVE,
        miab_password_enc="dummy-cipher",
    )
    s.add(addr)
    await s.commit()
    await s.refresh(addr)
    return addr


def _hdr(uid, subject="hi", from_="a@b.c"):
    return _FakeHeader(
        uid=uid,
        flags=[],
        from_=from_,
        to="",
        cc="",
        subject=subject,
        date="",
    )


@pytest.fixture(autouse=True)
def _patch_mailbox(monkeypatch):
    import txwtf.core.mailbox_poll as mp

    monkeypatch.setattr(mp, "MailboxClient", _FakeMailboxClient)
    monkeypatch.setattr(mp, "decrypt_user_credentials", _fake_decrypt)
    _FakeMailboxClient._by_address = {}
    yield


async def _count_notifs(s, user_id, ntype):
    rows = (
        (
            await s.execute(
                select(Notification).where(
                    Notification.user_id == user_id,
                    Notification.notification_type == ntype,
                )
            )
        )
        .scalars()
        .all()
    )
    return len(rows)


@pytest.mark.asyncio
async def test_first_poll_seeds_watermark_without_notifying():
    """First poll for a mailbox seeds the watermark at max(uid) and
    emits zero notifications (so users don't get a flood of "new mail"
    notifications for messages that pre-date the feature)."""
    from txwtf.core.mailbox_poll import _poll_one_mailbox

    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, 1, "alice")
        addr = await _make_addr(s, 1, "alice@tx.wtf")

        _FakeMailboxClient._by_address[addr.email] = [
            _hdr(10),
            _hdr(11),
            _hdr(12),
        ]

        emitted = await _poll_one_mailbox(s, addr, "mx.example.com")
        await s.commit()

        assert emitted == 0
        assert (
            await _count_notifs(s, 1, NotificationType.MAILBOX_MESSAGE_RECEIVED)
        ) == 0

        state = (
            (
                await s.execute(
                    select(MailboxFolderState).where(
                        MailboxFolderState.email_address_id == addr.id,
                        MailboxFolderState.folder == "INBOX",
                    )
                )
            )
            .scalars()
            .one()
        )
        assert state.last_seen_uid == 12


@pytest.mark.asyncio
async def test_subsequent_poll_emits_for_new_uids_and_advances_watermark():
    from txwtf.core.mailbox_poll import _poll_one_mailbox

    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, 1, "alice")
        addr = await _make_addr(s, 1, "alice@tx.wtf")

        # Pre-seed watermark at 12 (as if first poll already ran).
        s.add(
            MailboxFolderState(
                email_address_id=addr.id,
                folder="INBOX",
                last_seen_uid=12,
            )
        )
        await s.commit()

        # Two new messages arrive.
        _FakeMailboxClient._by_address[addr.email] = [
            _hdr(10),
            _hdr(11),
            _hdr(12),
            _hdr(13, subject="new one"),
            _hdr(14, subject="new two"),
        ]

        emitted = await _poll_one_mailbox(s, addr, "mx.example.com")
        await s.commit()

        assert emitted == 2
        assert (
            await _count_notifs(s, 1, NotificationType.MAILBOX_MESSAGE_RECEIVED)
        ) == 2

        state = (
            (
                await s.execute(
                    select(MailboxFolderState).where(
                        MailboxFolderState.email_address_id == addr.id,
                    )
                )
            )
            .scalars()
            .one()
        )
        assert state.last_seen_uid == 14

        # Polling again with no new mail emits zero.
        emitted2 = await _poll_one_mailbox(s, addr, "mx.example.com")
        await s.commit()
        assert emitted2 == 0
        assert (
            await _count_notifs(s, 1, NotificationType.MAILBOX_MESSAGE_RECEIVED)
        ) == 2
