"""
Tests for the EmailAddress / MailUserSession SQLModel tables (Item 1 of
MIAB_WEBMAIL_PLAN). Uses an in-memory sqlite engine and exercises CRUD,
unique-on-email, enum round-trip, and alias-with-null-credential.
"""

from datetime import datetime, timezone, timedelta

import pytest
from sqlmodel import select

from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.model import (
    EmailAddress,
    EmailAddressType,
    MailboxStatus,
    MailUserSession,
    User,
)
from txwtf.core import gen_user, register_user


async def _new_engine():
    eng = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    return eng


async def _make_user(session, username="alice"):
    fake = gen_user()
    return await register_user(
        session,
        fake.username,
        fake.password,
        fake.password,
        fake.name,
        fake.email,
        add_user_to_default_group=False,
    )


@pytest.mark.asyncio
async def test_email_address_create_and_read():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        ea = EmailAddress(
            email="alice@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.PRIMARY,
            owner_user_id=user.id,
            owner_type="user",
            status=MailboxStatus.ACTIVE,
            quota_mb=2048,
            miab_password_enc="v1:abcdef",
            miab_synced=True,
        )
        session.add(ea)
        await session.commit()
        await session.refresh(ea)
        assert ea.id is not None
        assert ea.created_at is not None

        result = await session.exec(
            select(EmailAddress).where(EmailAddress.email == "alice@tx.wtf")
        )
        fetched = result.one()
        assert fetched.address_type == EmailAddressType.PRIMARY
        assert fetched.status == MailboxStatus.ACTIVE
        assert fetched.quota_mb == 2048
        assert fetched.owner_user_id == user.id
        assert fetched.miab_synced is True
        assert fetched.forward_targets is None


@pytest.mark.asyncio
async def test_email_address_unique_email():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        session.add(
            EmailAddress(
                email="dup@tx.wtf",
                domain="tx.wtf",
                owner_user_id=user.id,
            )
        )
        await session.commit()
        session.add(
            EmailAddress(
                email="dup@tx.wtf",
                domain="tx.wtf",
                owner_user_id=user.id,
            )
        )
        with pytest.raises(Exception):
            await session.commit()
        await session.rollback()


@pytest.mark.asyncio
async def test_email_address_alias_allows_null_credential():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        ea = EmailAddress(
            email="hello@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.ALIAS,
            owner_user_id=user.id,
            forward_targets="alice@tx.wtf,bob@tx.wtf",
            miab_password_enc=None,
            status=MailboxStatus.ACTIVE,
        )
        session.add(ea)
        await session.commit()
        await session.refresh(ea)
        assert ea.miab_password_enc is None
        assert ea.forward_targets == "alice@tx.wtf,bob@tx.wtf"
        assert ea.address_type == EmailAddressType.ALIAS


@pytest.mark.asyncio
async def test_email_address_status_transitions():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        ea = EmailAddress(
            email="charlie@tx.wtf",
            domain="tx.wtf",
            owner_user_id=user.id,
            status=MailboxStatus.PENDING,
        )
        session.add(ea)
        await session.commit()
        await session.refresh(ea)

        ea.status = MailboxStatus.ACTIVE
        await session.commit()
        await session.refresh(ea)
        assert ea.status == MailboxStatus.ACTIVE

        ea.status = MailboxStatus.SUSPENDED
        await session.commit()
        await session.refresh(ea)
        assert ea.status == MailboxStatus.SUSPENDED

        ea.status = MailboxStatus.DELETED
        await session.commit()
        await session.refresh(ea)
        assert ea.status == MailboxStatus.DELETED


@pytest.mark.asyncio
async def test_mail_user_session_crud():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        ea = EmailAddress(
            email="dave@tx.wtf",
            domain="tx.wtf",
            owner_user_id=user.id,
            status=MailboxStatus.ACTIVE,
        )
        session.add(ea)
        await session.commit()
        await session.refresh(ea)

        expires = datetime.now(timezone.utc) + timedelta(minutes=30)
        mus = MailUserSession(
            user_id=user.id,
            address_id=ea.id,
            session_token="tok-abc-123",
            expires_at=expires,
        )
        session.add(mus)
        await session.commit()
        await session.refresh(mus)
        assert mus.id is not None

        result = await session.exec(
            select(MailUserSession).where(
                MailUserSession.session_token == "tok-abc-123"
            )
        )
        fetched = result.one()
        assert fetched.user_id == user.id
        assert fetched.address_id == ea.id


@pytest.mark.asyncio
async def test_mail_user_session_unique_token():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        ea = EmailAddress(
            email="eve@tx.wtf",
            domain="tx.wtf",
            owner_user_id=user.id,
            status=MailboxStatus.ACTIVE,
        )
        session.add(ea)
        await session.commit()
        await session.refresh(ea)

        expires = datetime.now(timezone.utc) + timedelta(minutes=30)
        session.add(
            MailUserSession(
                user_id=user.id,
                address_id=ea.id,
                session_token="dup-token",
                expires_at=expires,
            )
        )
        await session.commit()

        session.add(
            MailUserSession(
                user_id=user.id,
                address_id=ea.id,
                session_token="dup-token",
                expires_at=expires,
            )
        )
        with pytest.raises(Exception):
            await session.commit()
        await session.rollback()


def test_mail_permission_codes_defined():
    """The new mail permission codes are present and added to user group."""
    from txwtf.core.codes import PermissionCode, PermissionGroups

    expected_user = {
        PermissionCode.MailAccountListOwn,
        PermissionCode.MailAccountCreateOwn,
        PermissionCode.MailAccountUpdateOwn,
        PermissionCode.MailAccountDeleteOwn,
        PermissionCode.MailMessageRead,
        PermissionCode.MailMessageSend,
    }
    assert expected_user.issubset(set(PermissionGroups.user))

    # Admin gets all permissions including the admin-flagged mail ones.
    admin_set = set(PermissionGroups.admin)
    for code in (
        PermissionCode.MailAccountListAll,
        PermissionCode.MailAccountCreateAny,
        PermissionCode.MailAccountUpdateAny,
        PermissionCode.MailAccountDeleteAny,
        PermissionCode.MailAliasManage,
        PermissionCode.MailMiabAdmin,
    ):
        assert int(code) in admin_set
