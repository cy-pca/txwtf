"""Unit tests for txwtf.core.mailbox_register.auto_provision_user_mailbox
and the new admin-side mailbox-transfer endpoint helper.

These tests use the same in-memory FakeMiaBClient strategy as
``tests/test_admin_mail.py``.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from sqlmodel import select

from txwtf.api import admin_mail
from txwtf.core import gen_user, register_user
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.mailbox_register import (
    _fallback_local_part,
    _sanitize_local_part,
    auto_provision_user_mailbox,
)
from txwtf.core import mailbox_register as mailbox_register_mod
from txwtf.core.mailinabox import save_miab_config_to_settings, MailInABoxConfig
from txwtf.core.model import (
    EmailAddress,
    EmailAddressType,
    MailboxStatus,
    NotificationType,
    Notification,
)

# ---------------------------------------------------------------------------
# Fake MiaB client (mirrors the one in tests/test_admin_mail.py)
# ---------------------------------------------------------------------------


class FakeMiaBClient:
    def __init__(self, users: Optional[List[Dict[str, Any]]] = None):
        self.users = users or []
        self.calls: List[tuple] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def get_user(self, email):
        self.calls.append(("get_user", email))
        for group in self.users:
            for u in group.get("users", []):
                if u.get("email", "").lower() == email.lower():
                    return u
        return None

    async def create_user(self, email, password, *, privileges=None, quota_mb=None):
        self.calls.append(("create_user", email, password, privileges, quota_mb))
        domain = email.split("@", 1)[1]
        # Reflect the new user back so subsequent get_user() sees it.
        for group in self.users:
            if group.get("domain") == domain:
                group["users"].append({"email": email})
                return
        self.users.append({"domain": domain, "users": [{"email": email}]})

    async def get_users(self):
        return self.users


def _patch_client(fake: FakeMiaBClient):
    # mailbox_register imports MailInABoxClient directly from
    # txwtf.core.mailinabox, while admin_mail (which _provision_account
    # lives in) imports its own module-local reference. Patch both so
    # neither path can leak through to the real network.
    return [
        patch.object(admin_mail, "MailInABoxClient", lambda cfg: fake),
        patch.object(mailbox_register_mod, "MailInABoxClient", lambda cfg: fake),
    ]


class _MultiPatch:
    def __init__(self, patches):
        self._patches = patches

    def __enter__(self):
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()
        return False


def _patched(fake: FakeMiaBClient):
    return _MultiPatch(_patch_client(fake))


async def _new_engine():
    eng = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(eng)
    return eng


async def _enable_miab(session, *, auto_provision: bool = True, domain: str = "tx.wtf"):
    cfg = MailInABoxConfig(
        api_url="https://miab.example.test",
        admin_email="admin@example.test",
        admin_password="hunter2",
        default_domain=domain,
        default_quota_mb=1024,
        enabled=True,
        auto_provision_on_register=auto_provision,
    )
    await save_miab_config_to_settings(session, cfg)
    await session.commit()


async def _make_user(session, *, username: str | None = None):
    fake = gen_user()
    return await register_user(
        session,
        username or fake.username,
        fake.password,
        fake.password,
        fake.name,
        fake.email,
        add_user_to_default_group=False,
    )


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_sanitize_local_part_lowercases_and_strips():
    assert _sanitize_local_part("Alice") == "alice"
    assert _sanitize_local_part("  Foo Bar!  ") == "foo-bar"
    # Disallowed chars collapse to a single dash, edges trimmed.
    assert _sanitize_local_part("--..hey..world--") == "hey-world"
    # Pure-junk input → empty so caller falls back.
    assert _sanitize_local_part("!!!") == ""
    # Length cap.
    assert len(_sanitize_local_part("x" * 100)) == 32


def test_fallback_local_part_appends_short_suffix():
    a = _fallback_local_part("alice")
    b = _fallback_local_part("alice")
    assert a.startswith("alice-") and len(a.split("-")[-1]) == 6
    assert a != b  # random


# ---------------------------------------------------------------------------
# auto_provision_user_mailbox
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_auto_provision_skipped_when_flag_disabled():
    eng = await _new_engine()
    async with get_session(eng) as session:
        await _enable_miab(session, auto_provision=False)
        user = await _make_user(session, username="bob")
    fake = FakeMiaBClient()
    async with get_session(eng) as session:
        with _patched(fake):
            result = await auto_provision_user_mailbox(session, user)
    assert result is None
    assert fake.calls == []


@pytest.mark.asyncio
async def test_auto_provision_happy_path_uses_username_and_default_domain():
    eng = await _new_engine()
    async with get_session(eng) as session:
        await _enable_miab(session)
        user = await _make_user(session, username="carol")
    fake = FakeMiaBClient()
    async with get_session(eng) as session:
        with _patched(fake):
            addr = await auto_provision_user_mailbox(session, user)
    assert addr is not None
    assert addr.email == "carol@tx.wtf"
    assert addr.owner_user_id == user.id
    assert addr.address_type == EmailAddressType.PRIMARY
    assert addr.status == MailboxStatus.ACTIVE


@pytest.mark.asyncio
async def test_auto_provision_collision_uses_fallback_and_notifies_user():
    eng = await _new_engine()
    async with get_session(eng) as session:
        await _enable_miab(session)
        user = await _make_user(session, username="dave")
    # Pre-seed a MiaB user occupying "dave@tx.wtf".
    fake = FakeMiaBClient(
        users=[{"domain": "tx.wtf", "users": [{"email": "dave@tx.wtf"}]}]
    )
    async with get_session(eng) as session:
        with _patched(fake):
            addr = await auto_provision_user_mailbox(session, user)
    assert addr is not None
    # Should NOT have reused the taken local-part.
    assert addr.email != "dave@tx.wtf"
    assert addr.email.startswith("dave-") and addr.email.endswith("@tx.wtf")
    # And the user got a notification telling them why.
    async with get_session(eng) as session:
        rows = (
            (
                await session.execute(
                    select(Notification).where(Notification.user_id == user.id)
                )
            )
            .scalars()
            .all()
        )
    types = [r.notification_type for r in rows]
    assert NotificationType.MAILBOX_USERNAME_GENERATED in types


@pytest.mark.asyncio
async def test_auto_provision_swallows_miab_failure():
    """If MiaB create_user blows up, registration must not fail and the
    user is allowed to have no inbox at all."""
    eng = await _new_engine()
    async with get_session(eng) as session:
        await _enable_miab(session)
        user = await _make_user(session, username="erin")

    class BoomClient(FakeMiaBClient):
        async def create_user(self, *a, **kw):
            from txwtf.core.mailinabox import MiaBError

            raise MiaBError(500, "miab is on fire")

    fake = BoomClient()
    async with get_session(eng) as session:
        with _patched(fake):
            result = await auto_provision_user_mailbox(session, user)
    assert result is None
    # No EmailAddress row was persisted.
    async with get_session(eng) as session:
        rows = (await session.execute(select(EmailAddress))).scalars().all()
    assert rows == []


@pytest.mark.asyncio
async def test_auto_provision_sanitizes_username_with_unicode_or_punctuation():
    """The sanitizer should be applied to the local-part even though
    register_user enforces stricter username validation. Bypass
    register_user and construct a User with an unusual username
    directly to exercise the sanitizer end-to-end."""
    from txwtf.core.model import User

    eng = await _new_engine()
    async with get_session(eng) as session:
        await _enable_miab(session)
    # Build a user row with a username that contains characters
    # register_user wouldn't accept, simulating legacy/imported users.
    async with get_session(eng) as session:
        user = User(
            username="Foo.Bar_42",  # mixed case + dot + underscore
            email="foobar42@example.test",
            name="Foo",
            password="x" * 60,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
    fake = FakeMiaBClient()
    async with get_session(eng) as session:
        with _patched(fake):
            addr = await auto_provision_user_mailbox(session, user)
    assert addr is not None
    # Lowercased; dot and underscore are valid local-part chars and
    # are preserved by the sanitizer.
    assert addr.email == "foo.bar_42@tx.wtf"


# ---------------------------------------------------------------------------
# transfer endpoint helper-level test (calls _provision_account then mutates
# the row directly, simulating what the HTTP handler does)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_transfer_reassigns_owner_and_notifies_both_sides():
    """End-to-end logic of the transfer endpoint exercised at the DB
    level: provision a mailbox for user A, then run the same mutation
    + notify the route does for transferring to user B."""
    from txwtf.core.mailbox_notify import (
        notify_mailbox_deleted,
        notify_mailbox_transferred,
    )
    from txwtf.api.admin_mail import _provision_account

    eng = await _new_engine()
    async with get_session(eng) as session:
        await _enable_miab(session)
        user_a = await _make_user(session, username="alpha")
        user_b = await _make_user(session, username="beta")

    fake = FakeMiaBClient()
    cfg = MailInABoxConfig(
        api_url="https://miab.example.test",
        admin_email="admin@example.test",
        admin_password="hunter2",
        default_domain="tx.wtf",
        default_quota_mb=1024,
    )
    async with get_session(eng) as session:
        with _patched(fake):
            addr, _pw = await _provision_account(
                session,
                cfg,
                email="shared@tx.wtf",
                owner_user_id=user_a.id,
                password=None,
                quota_mb=None,
                address_type=EmailAddressType.ADDITIONAL.value,
            )
            account_id = addr.id

    async with get_session(eng) as session:
        addr = await session.get(EmailAddress, account_id)
        old_owner = addr.owner_user_id
        addr.owner_user_id = user_b.id
        addr.owner_type = "user"
        session.add(addr)
        await session.commit()
        await notify_mailbox_transferred(
            session, addr, from_user_id=old_owner, to_user_id=user_b.id
        )
        await notify_mailbox_deleted(session, addr, user_id=old_owner)
        await session.commit()

    async with get_session(eng) as session:
        addr = await session.get(EmailAddress, account_id)
        assert addr.owner_user_id == user_b.id
        notifs = (await session.execute(select(Notification))).scalars().all()
        types_by_user = {(n.user_id, n.notification_type) for n in notifs}
    assert (user_b.id, NotificationType.MAILBOX_TRANSFERRED) in types_by_user
    assert (user_a.id, NotificationType.MAILBOX_DELETED) in types_by_user
