"""Unit tests for :mod:`txwtf.api.mailbox` helper functions.

The HTTP routes themselves are covered indirectly via the live e2e
smoke tests once deployed; these unit tests pin the pure helpers and
the model serialization layer.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

import pytest

from txwtf.api.mailbox import (
    AccountOut,
    MessageHeaderOut,
    SocialContactOut,
    _account_to_out,
    _get_owned_account,
    _get_social_contacts,
    _miab_hostname,
    _open_client,
)
from txwtf.core import gen_user, register_user
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.mail_crypto import encrypt_password
from txwtf.core.mailbox import MailboxClient, MailboxNotProvisioned
from txwtf.core.model import EmailAddress, EmailAddressType, Follow, MailboxStatus


async def _new_engine():
    eng = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    return eng


async def _make_user(session):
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


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_miab_hostname_extracts_host():
    assert _miab_hostname("https://mx.example.com/") == "mx.example.com"
    assert _miab_hostname("http://mx.example.com:8080") == "mx.example.com"
    assert _miab_hostname("") == ""
    # Garbage is returned as-is so we don't lose info.
    assert _miab_hostname("not a url") == "not a url"


def test_account_to_out_serializes_enums():
    addr = EmailAddress(
        id=42,
        email="a@tx.wtf",
        domain="tx.wtf",
        address_type=EmailAddressType.PRIMARY,
        owner_user_id=1,
        owner_type="user",
        quota_mb=1024,
        quota_used_bytes=12,
        status=MailboxStatus.ACTIVE,
    )
    out = _account_to_out(addr)
    assert isinstance(out, AccountOut)
    assert out.id == 42
    assert out.email == "a@tx.wtf"
    assert out.address_type == "primary"
    assert out.status == "active"


def test_message_header_out_aliases_from_keyword():
    h = MessageHeaderOut(
        uid=1,
        flags=[],
        **{"from": "a@b.test"},
        to="c@d.test",
        cc="",
        subject="hi",
        date="2026",
        size=10,
    )
    dumped = h.model_dump(by_alias=True)
    assert dumped["from"] == "a@b.test"
    assert "from_" not in dumped


# ---------------------------------------------------------------------------
# DB-backed helpers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_owned_account_returns_caller_owned_row():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        addr = EmailAddress(
            email="owned@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.PRIMARY,
            owner_user_id=user.id,
            owner_type="user",
            status=MailboxStatus.ACTIVE,
        )
        session.add(addr)
        await session.commit()
        await session.refresh(addr)
    async with get_session(eng) as session:
        got = await _get_owned_account(session, user.id, addr.id)
    assert got.email == "owned@tx.wtf"


@pytest.mark.asyncio
async def test_get_owned_account_rejects_other_users_row():
    from fastapi import HTTPException

    eng = await _new_engine()
    async with get_session(eng) as session:
        user_a = await _make_user(session)
        user_b = await _make_user(session)
        addr = EmailAddress(
            email="b@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.PRIMARY,
            owner_user_id=user_b.id,
            owner_type="user",
            status=MailboxStatus.ACTIVE,
        )
        session.add(addr)
        await session.commit()
        await session.refresh(addr)
    async with get_session(eng) as session:
        with pytest.raises(HTTPException) as exc_info:
            await _get_owned_account(session, user_a.id, addr.id)
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_get_owned_account_404_when_missing():
    from fastapi import HTTPException

    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with pytest.raises(HTTPException) as exc_info:
            await _get_owned_account(session, user.id, 99999)
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_get_owned_account_410_when_deleted():
    from fastapi import HTTPException

    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        addr = EmailAddress(
            email="gone@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.PRIMARY,
            owner_user_id=user.id,
            owner_type="user",
            status=MailboxStatus.DELETED,
        )
        session.add(addr)
        await session.commit()
        await session.refresh(addr)
    async with get_session(eng) as session:
        with pytest.raises(HTTPException) as exc_info:
            await _get_owned_account(session, user.id, addr.id)
    assert exc_info.value.status_code == 410


@pytest.mark.asyncio
async def test_open_client_decrypts_credential_into_mailbox_client():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        blob = await encrypt_password(session, "pw-123")
        addr = EmailAddress(
            email="me@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.PRIMARY,
            owner_user_id=user.id,
            owner_type="user",
            status=MailboxStatus.ACTIVE,
            miab_password_enc=blob,
        )
        session.add(addr)
        await session.commit()
        await session.refresh(addr)
    async with get_session(eng) as session:
        addr_db = await session.get(EmailAddress, addr.id)
        client = await _open_client(session, addr_db, "mx.example.com")
    assert isinstance(client, MailboxClient)
    assert client.address == "me@tx.wtf"
    assert client.password == "pw-123"
    assert client.server == "mx.example.com"


@pytest.mark.asyncio
async def test_open_client_raises_when_no_credential():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        addr = EmailAddress(
            email="no-pw@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.ALIAS,
            owner_user_id=user.id,
            owner_type="user",
            status=MailboxStatus.ACTIVE,
            miab_password_enc=None,
        )
        session.add(addr)
        await session.commit()
        await session.refresh(addr)
    async with get_session(eng) as session:
        addr_db = await session.get(EmailAddress, addr.id)
        with pytest.raises(MailboxNotProvisioned):
            await _open_client(session, addr_db, "mx.example.com")


# ---------------------------------------------------------------------------
# _get_social_contacts
# ---------------------------------------------------------------------------


async def _add_follow(session, follower_id: int, following_id: int) -> None:
    session.add(Follow(follower_id=follower_id, following_id=following_id))
    await session.commit()


@pytest.mark.asyncio
async def test_get_social_contacts_empty_graph_returns_empty():
    eng = await _new_engine()
    async with get_session(eng) as session:
        caller = await _make_user(session)
        contacts = await _get_social_contacts(session, caller_id=caller.id)
        assert contacts == []


@pytest.mark.asyncio
async def test_get_social_contacts_tags_following_only():
    eng = await _new_engine()
    async with get_session(eng) as session:
        caller = await _make_user(session)
        target = await _make_user(session)
        await _add_follow(session, follower_id=caller.id, following_id=target.id)

        contacts = await _get_social_contacts(session, caller_id=caller.id)
        assert len(contacts) == 1
        assert isinstance(contacts[0], SocialContactOut)
        assert contacts[0].user_id == target.id
        assert contacts[0].source == "following"


@pytest.mark.asyncio
async def test_get_social_contacts_tags_followers_only():
    eng = await _new_engine()
    async with get_session(eng) as session:
        caller = await _make_user(session)
        target = await _make_user(session)
        await _add_follow(session, follower_id=target.id, following_id=caller.id)

        contacts = await _get_social_contacts(session, caller_id=caller.id)
        assert len(contacts) == 1
        assert contacts[0].user_id == target.id
        assert contacts[0].source == "followers"


@pytest.mark.asyncio
async def test_get_social_contacts_tags_mutual_and_sorts_first():
    eng = await _new_engine()
    async with get_session(eng) as session:
        caller = await _make_user(session)
        mutual = await _make_user(session)
        only_following = await _make_user(session)
        only_follower = await _make_user(session)

        # caller <-> mutual
        await _add_follow(session, follower_id=caller.id, following_id=mutual.id)
        await _add_follow(session, follower_id=mutual.id, following_id=caller.id)
        # caller -> only_following
        await _add_follow(
            session, follower_id=caller.id, following_id=only_following.id
        )
        # only_follower -> caller
        await _add_follow(session, follower_id=only_follower.id, following_id=caller.id)

        contacts = await _get_social_contacts(session, caller_id=caller.id)
        assert len(contacts) == 3
        # Mutual is sorted first regardless of username.
        assert contacts[0].user_id == mutual.id
        assert contacts[0].source == "mutual"
        sources = {c.user_id: c.source for c in contacts}
        assert sources[only_following.id] == "following"
        assert sources[only_follower.id] == "followers"


@pytest.mark.asyncio
async def test_get_social_contacts_filters_by_query_ilike():
    eng = await _new_engine()
    async with get_session(eng) as session:
        caller = await _make_user(session)
        u1 = await _make_user(session)
        u2 = await _make_user(session)
        await _add_follow(session, follower_id=caller.id, following_id=u1.id)
        await _add_follow(session, follower_id=caller.id, following_id=u2.id)

        # Match by exact username substring on u1.
        token = u1.username[:3].upper()  # case-insensitive
        contacts = await _get_social_contacts(session, caller_id=caller.id, q=token)
        ids = {c.user_id for c in contacts}
        assert u1.id in ids
        # u2 should be excluded unless it coincidentally matches the token.
        # The query is a substring match (``%token%``) across username, email
        # and name, so the guard must be a substring check on all three. A
        # prefix-only check on the username made this test flaky: a random
        # username that merely *contained* the token was matched by the
        # query but not excused by the guard.
        if (
            token.lower() not in u2.username.lower()
            and token.lower() not in (u2.email or "").lower()
            and token.lower() not in (u2.name or "").lower()
        ):
            assert u2.id not in ids

        # No-match token returns empty.
        empty = await _get_social_contacts(
            session, caller_id=caller.id, q="zzz__no_such_token__zzz"
        )
        assert empty == []


@pytest.mark.asyncio
async def test_get_social_contacts_respects_limit():
    eng = await _new_engine()
    async with get_session(eng) as session:
        caller = await _make_user(session)
        targets = [await _make_user(session) for _ in range(5)]
        for t in targets:
            await _add_follow(session, follower_id=caller.id, following_id=t.id)

        contacts = await _get_social_contacts(session, caller_id=caller.id, limit=2)
        assert len(contacts) == 2
