"""
Unit tests for txwtf.api.admin_mail helper functions and provisioning flow.

Full HTTP-level tests would require booting the entire FastAPI app (auth,
permissions, DB); that's covered separately. These tests pin down the
business logic in isolation by injecting a fake MailInABoxClient.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest
from sqlmodel import select

from txwtf.api import admin_mail
from txwtf.api.admin_mail import (
    BulkRowError,
    _account_to_out,
    _flatten_users,
    _provision_account,
    _require_configured,
)
from txwtf.core import gen_user, register_user
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.mail_crypto import decrypt_password, encrypt_password
from txwtf.core.mailinabox import MailInABoxConfig
from txwtf.core.model import (
    EmailAddress,
    EmailAddressType,
    MailboxStatus,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class FakeMiaBClient:
    """Drop-in replacement for ``MailInABoxClient`` used in admin_mail.

    Records every call and returns scripted responses. Patch with::

        with patch.object(admin_mail, "MailInABoxClient", lambda cfg: client)
    """

    def __init__(
        self,
        users: Optional[List[Dict[str, Any]]] = None,
        domains: Optional[List[str]] = None,
        aliases: Optional[List[Dict[str, Any]]] = None,
    ):
        self.users = users or []
        self.domains = domains or ["tx.wtf", "atxcf.club"]
        self.aliases = aliases or []
        self.calls: List[tuple] = []
        # Test hooks: when set, create_user raises this MiaBError.
        self._create_user_error: Optional[Exception] = None
        self._create_user_recovers: bool = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None

    async def get_users(self):
        self.calls.append(("get_users",))
        return self.users

    async def get_domains(self):
        self.calls.append(("get_domains",))
        return self.domains

    async def get_aliases(self):
        self.calls.append(("get_aliases",))
        return self.aliases

    async def create_user(self, email, password, *, privileges=None, quota_mb=None):
        self.calls.append(("create_user", email, password, privileges, quota_mb))
        if self._create_user_error is not None:
            err = self._create_user_error
            # Optionally simulate the user being created server-side anyway,
            # so the recovery path can find it.
            if self._create_user_recovers:
                self.users.append(
                    {
                        "domain": email.split("@", 1)[1],
                        "users": [
                            {
                                "email": email,
                                "privileges": privileges or [],
                                "status": "active",
                                "quota": (str(quota_mb) + "M") if quota_mb else "",
                            }
                        ],
                    }
                )
            raise err

    async def get_user(self, email):
        self.calls.append(("get_user", email))
        for group in self.users:
            for u in group.get("users", []):
                if u.get("email", "").lower() == email.lower():
                    return u
        return None

    async def delete_user(self, email):
        self.calls.append(("delete_user", email))

    async def set_password(self, email, password):
        self.calls.append(("set_password", email, password))

    async def add_alias(self, address, forwards_to, permitted_senders=None):
        self.calls.append(("add_alias", address, list(forwards_to), permitted_senders))

    async def remove_alias(self, address):
        self.calls.append(("remove_alias", address))

    async def health_check(self):
        return {"success": True, "version": "v68"}


def _patch_client(fake: FakeMiaBClient):
    """Patch ``admin_mail.MailInABoxClient`` to return ``fake``."""
    return patch.object(admin_mail, "MailInABoxClient", lambda cfg: fake)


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


def _cfg(**kw) -> MailInABoxConfig:
    base = dict(
        api_url="https://miab.example.test",
        admin_email="admin@example.test",
        admin_password="hunter2",
        default_domain="tx.wtf",
        default_quota_mb=1024,
    )
    base.update(kw)
    return MailInABoxConfig(**base)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_flatten_users_handles_empty_and_grouped():
    assert _flatten_users([]) == []
    grouped = [
        {"domain": "tx.wtf", "users": [{"email": "a@tx.wtf"}]},
        {
            "domain": "atxcf.club",
            "users": [{"email": "b@atxcf.club"}, {"email": "c@atxcf.club"}],
        },
    ]
    flat = _flatten_users(grouped)
    assert [u["email"] for u in flat] == ["a@tx.wtf", "b@atxcf.club", "c@atxcf.club"]
    # Domain is propagated when missing on the user dict
    assert flat[0]["domain"] == "tx.wtf"
    assert flat[2]["domain"] == "atxcf.club"


def test_require_configured_raises_when_not_configured():
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        _require_configured(MailInABoxConfig())
    assert exc_info.value.status_code == 503

    # Configured config does not raise
    _require_configured(_cfg())


# ---------------------------------------------------------------------------
# mail_crypto round-trip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mail_crypto_round_trip():
    eng = await _new_engine()
    async with get_session(eng) as session:
        blob = await encrypt_password(session, "s3cret-mailbox-pw")
        assert blob.startswith("v1:")
    async with get_session(eng) as session:
        plain = await decrypt_password(session, blob)
    assert plain == "s3cret-mailbox-pw"


@pytest.mark.asyncio
async def test_mail_crypto_decrypt_garbage_returns_none():
    eng = await _new_engine()
    async with get_session(eng) as session:
        assert await decrypt_password(session, None) is None
        assert await decrypt_password(session, "no-version-prefix") is None
        assert await decrypt_password(session, "v9:not-real") is None


# ---------------------------------------------------------------------------
# _provision_account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provision_account_happy_path_generates_password():
    eng = await _new_engine()
    fake = FakeMiaBClient()
    cfg = _cfg()

    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with _patch_client(fake):
            addr, generated = await _provision_account(
                session,
                cfg,
                email="newbox@tx.wtf",
                owner_user_id=user.id,
                password=None,
                quota_mb=None,
                address_type=EmailAddressType.ADDITIONAL.value,
            )

    assert addr.email == "newbox@tx.wtf"
    assert addr.domain == "tx.wtf"
    assert addr.owner_user_id == user.id
    assert addr.status == MailboxStatus.ACTIVE
    assert addr.miab_synced is True
    assert addr.miab_password_enc and addr.miab_password_enc.startswith("v1:")
    assert generated and len(generated) > 10
    # MiaB was called with the same generated password and default quota
    create_calls = [c for c in fake.calls if c[0] == "create_user"]
    assert len(create_calls) == 1
    _, email, pw, privileges, quota = create_calls[0]
    assert email == "newbox@tx.wtf"
    assert pw == generated
    assert privileges is None
    assert quota == cfg.default_quota_mb

    # Encrypted blob round-trips back to the same plaintext.
    async with get_session(eng) as session:
        recovered = await decrypt_password(session, addr.miab_password_enc)
    assert recovered == generated


@pytest.mark.asyncio
async def test_provision_account_uses_explicit_password_and_quota():
    eng = await _new_engine()
    fake = FakeMiaBClient()
    cfg = _cfg(default_quota_mb=512)

    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with _patch_client(fake):
            addr, generated = await _provision_account(
                session,
                cfg,
                email="ops@tx.wtf",
                owner_user_id=user.id,
                password="manual-password-99",
                quota_mb=4096,
                address_type=EmailAddressType.PRIMARY.value,
                privileges=["admin"],
            )

    assert addr.address_type == EmailAddressType.PRIMARY
    assert addr.quota_mb == 4096
    assert generated is None  # not auto-generated -> not returned
    create_call = [c for c in fake.calls if c[0] == "create_user"][0]
    assert create_call[2] == "manual-password-99"
    assert create_call[3] == ["admin"]
    assert create_call[4] == 4096


@pytest.mark.asyncio
async def test_provision_account_rejects_duplicate():
    from fastapi import HTTPException

    eng = await _new_engine()
    fake = FakeMiaBClient()
    cfg = _cfg()
    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with _patch_client(fake):
            await _provision_account(
                session,
                cfg,
                email="dup@tx.wtf",
                owner_user_id=user.id,
                password="abc",
                quota_mb=None,
                address_type=EmailAddressType.ADDITIONAL.value,
            )
    async with get_session(eng) as session:
        with _patch_client(fake), pytest.raises(HTTPException) as exc_info:
            await _provision_account(
                session,
                cfg,
                email="dup@tx.wtf",
                owner_user_id=user.id,
                password="abc",
                quota_mb=None,
                address_type=EmailAddressType.ADDITIONAL.value,
            )
    assert exc_info.value.status_code == 409


@pytest.mark.asyncio
async def test_provision_account_rejects_missing_user():
    from fastapi import HTTPException

    eng = await _new_engine()
    fake = FakeMiaBClient()
    cfg = _cfg()
    async with get_session(eng) as session:
        with _patch_client(fake), pytest.raises(HTTPException) as exc_info:
            await _provision_account(
                session,
                cfg,
                email="ghost@tx.wtf",
                owner_user_id=99999,
                password="abc",
                quota_mb=None,
                address_type=EmailAddressType.ADDITIONAL.value,
            )
    assert exc_info.value.status_code == 404
    # MiaB was not called when validation fails up-front.
    assert all(c[0] != "create_user" for c in fake.calls)


@pytest.mark.asyncio
async def test_provision_account_rejects_invalid_email_or_type():
    from fastapi import HTTPException

    eng = await _new_engine()
    fake = FakeMiaBClient()
    cfg = _cfg()
    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with _patch_client(fake), pytest.raises(HTTPException) as exc_info:
            await _provision_account(
                session,
                cfg,
                email="not-an-email",
                owner_user_id=user.id,
                password="x",
                quota_mb=None,
                address_type=EmailAddressType.ADDITIONAL.value,
            )
    assert exc_info.value.status_code == 400
    async with get_session(eng) as session:
        with _patch_client(fake), pytest.raises(HTTPException) as exc_info:
            await _provision_account(
                session,
                cfg,
                email="ok@tx.wtf",
                owner_user_id=user.id,
                password="x",
                quota_mb=None,
                address_type="bogus",
            )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_provision_account_can_reactivate_soft_deleted_row():
    eng = await _new_engine()
    fake = FakeMiaBClient()
    cfg = _cfg()
    async with get_session(eng) as session:
        user = await _make_user(session)
        # Pre-insert a soft-deleted EmailAddress for the same email.
        row = EmailAddress(
            email="reuse@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.ADDITIONAL,
            owner_user_id=user.id,
            owner_type="user",
            status=MailboxStatus.DELETED,
        )
        session.add(row)
        await session.commit()

    async with get_session(eng) as session:
        with _patch_client(fake):
            addr, _ = await _provision_account(
                session,
                cfg,
                email="reuse@tx.wtf",
                owner_user_id=user.id,
                password="rebirth",
                quota_mb=2048,
                address_type=EmailAddressType.ADDITIONAL.value,
            )

    assert addr.status == MailboxStatus.ACTIVE
    assert addr.quota_mb == 2048
    # Only one row should exist for this email.
    async with get_session(eng) as session:
        rows = (
            (
                await session.execute(
                    select(EmailAddress).where(EmailAddress.email == "reuse@tx.wtf")
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1


# ---------------------------------------------------------------------------
# _account_to_out smoke
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_account_to_out_serializes_enum_values():
    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)
        row = EmailAddress(
            email="x@tx.wtf",
            domain="tx.wtf",
            address_type=EmailAddressType.PRIMARY,
            owner_user_id=user.id,
            owner_type="user",
            status=MailboxStatus.ACTIVE,
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
    out = _account_to_out(row, owner_username="alice")
    assert out.email == "x@tx.wtf"
    assert out.address_type == "primary"
    assert out.status == "active"
    assert out.owner_username == "alice"


# ---------------------------------------------------------------------------
# BulkRowError model sanity (catch field-name typos)
# ---------------------------------------------------------------------------


def test_bulk_row_error_model():
    e = BulkRowError(row=2, email="x@y.z", error="boom")
    assert e.row == 2 and e.email == "x@y.z" and e.error == "boom"


# ---------------------------------------------------------------------------
# 5xx recovery branch in _provision_account
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provision_account_recovers_when_miab_returns_504_but_user_exists():
    """MiaB's nginx often returns 504 from create_user even when the user
    was actually provisioned server-side. _provision_account should recover
    by polling get_user and continue.
    """
    from txwtf.core.mailinabox import MiaBError

    eng = await _new_engine()
    fake = FakeMiaBClient()
    fake._create_user_error = MiaBError(504, "Gateway Time-out", "")
    fake._create_user_recovers = True
    cfg = _cfg()

    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with _patch_client(fake):
            addr, generated = await _provision_account(
                session,
                cfg,
                email="recover@tx.wtf",
                owner_user_id=user.id,
                password=None,
                quota_mb=None,
                address_type=EmailAddressType.ADDITIONAL.value,
            )
    assert addr.email == "recover@tx.wtf"
    assert addr.status == MailboxStatus.ACTIVE
    assert generated and len(generated) > 10
    # Ensure recovery probe ran (get_user was called once).
    get_user_calls = [c for c in fake.calls if c[0] == "get_user"]
    assert len(get_user_calls) == 1
    assert get_user_calls[0][1] == "recover@tx.wtf"


@pytest.mark.asyncio
async def test_provision_account_raises_502_when_miab_5xx_and_user_missing():
    """If MiaB returns 5xx and the user is genuinely not provisioned, the
    helper must raise HTTPException(502) so the caller doesn't think it
    succeeded."""
    from fastapi import HTTPException
    from txwtf.core.mailinabox import MiaBError

    eng = await _new_engine()
    fake = FakeMiaBClient()
    fake._create_user_error = MiaBError(502, "Bad Gateway", "")
    fake._create_user_recovers = False  # user does NOT actually exist
    cfg = _cfg()

    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with _patch_client(fake):
            with pytest.raises(HTTPException) as exc_info:
                await _provision_account(
                    session,
                    cfg,
                    email="noluck@tx.wtf",
                    owner_user_id=user.id,
                    password=None,
                    quota_mb=None,
                    address_type=EmailAddressType.ADDITIONAL.value,
                )
    assert exc_info.value.status_code == 502
    # Local row should not have been persisted.
    async with get_session(eng) as session:
        rows = (
            await session.exec(
                select(EmailAddress).where(EmailAddress.email == "noluck@tx.wtf")
            )
        ).all()
    assert rows == []


@pytest.mark.asyncio
async def test_provision_account_does_not_recover_on_4xx():
    """4xx errors are real user errors (e.g. weak password); the recovery
    probe should not run."""
    from fastapi import HTTPException
    from txwtf.core.mailinabox import MiaBError

    eng = await _new_engine()
    fake = FakeMiaBClient()
    fake._create_user_error = MiaBError(400, "Bad Request", "weak password")
    fake._create_user_recovers = False
    cfg = _cfg()

    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with _patch_client(fake):
            with pytest.raises(HTTPException) as exc_info:
                await _provision_account(
                    session,
                    cfg,
                    email="bad@tx.wtf",
                    owner_user_id=user.id,
                    password="weak",
                    quota_mb=None,
                    address_type=EmailAddressType.ADDITIONAL.value,
                )
    assert exc_info.value.status_code == 502
    # Recovery probe must NOT run for 4xx.
    assert not any(c[0] == "get_user" for c in fake.calls)


# ---------------------------------------------------------------------------
# Per-domain stats query
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_domain_stats_groups_accounts_and_aliases_by_domain():
    """The domain-stats query splits ALIAS rows from mailbox rows per domain."""
    from sqlalchemy import select as sa_select, func, case

    eng = await _new_engine()
    async with get_session(eng) as session:
        user = await _make_user(session)

        # Two mailboxes + one alias on tx.wtf; one mailbox + two aliases on atxcf.club.
        rows = [
            EmailAddress(
                email="a@tx.wtf",
                domain="tx.wtf",
                address_type=EmailAddressType.PRIMARY,
                owner_user_id=user.id,
                owner_type="user",
                quota_mb=1024,
                quota_used_bytes=0,
                status=MailboxStatus.ACTIVE,
                miab_synced=True,
            ),
            EmailAddress(
                email="b@tx.wtf",
                domain="tx.wtf",
                address_type=EmailAddressType.ADDITIONAL,
                owner_user_id=user.id,
                owner_type="user",
                quota_mb=1024,
                quota_used_bytes=0,
                status=MailboxStatus.ACTIVE,
                miab_synced=True,
            ),
            EmailAddress(
                email="alias1@tx.wtf",
                domain="tx.wtf",
                address_type=EmailAddressType.ALIAS,
                owner_user_id=user.id,
                owner_type="user",
                quota_mb=0,
                quota_used_bytes=0,
                status=MailboxStatus.ACTIVE,
                miab_synced=True,
                forward_targets="a@tx.wtf",
            ),
            EmailAddress(
                email="c@atxcf.club",
                domain="atxcf.club",
                address_type=EmailAddressType.ADDITIONAL,
                owner_user_id=user.id,
                owner_type="user",
                quota_mb=1024,
                quota_used_bytes=0,
                status=MailboxStatus.ACTIVE,
                miab_synced=True,
            ),
            EmailAddress(
                email="alias2@atxcf.club",
                domain="atxcf.club",
                address_type=EmailAddressType.ALIAS,
                owner_user_id=user.id,
                owner_type="user",
                quota_mb=0,
                quota_used_bytes=0,
                status=MailboxStatus.ACTIVE,
                miab_synced=True,
                forward_targets="c@atxcf.club",
            ),
            EmailAddress(
                email="alias3@atxcf.club",
                domain="atxcf.club",
                address_type=EmailAddressType.ALIAS,
                owner_user_id=user.id,
                owner_type="user",
                quota_mb=0,
                quota_used_bytes=0,
                status=MailboxStatus.ACTIVE,
                miab_synced=True,
                forward_targets="c@atxcf.club",
            ),
        ]
        for r in rows:
            session.add(r)
        await session.commit()

        # Same query the endpoint uses.
        is_alias = EmailAddress.address_type == EmailAddressType.ALIAS
        stmt = (
            sa_select(
                EmailAddress.domain,
                func.sum(case((is_alias, 0), else_=1)).label("accounts"),
                func.sum(case((is_alias, 1), else_=0)).label("aliases"),
            )
            .group_by(EmailAddress.domain)
            .order_by(EmailAddress.domain)
        )
        result = (await session.execute(stmt)).all()
        by_domain = {r.domain: (int(r.accounts), int(r.aliases)) for r in result}

    assert by_domain == {
        "atxcf.club": (1, 2),
        "tx.wtf": (2, 1),
    }


# ---------------------------------------------------------------------------
# managed-domain validation + per-domain mailbox pricing wiring
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_provision_account_rejects_domain_not_in_managed_list():
    from fastapi import HTTPException

    eng = await _new_engine()
    fake = FakeMiaBClient()
    cfg = _cfg(managed_domains=["tx.wtf"])

    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with _patch_client(fake), pytest.raises(HTTPException) as exc_info:
            await _provision_account(
                session,
                cfg,
                email="someone@unmanaged.example",
                owner_user_id=user.id,
                password=None,
                quota_mb=None,
                address_type=EmailAddressType.ADDITIONAL.value,
            )
    assert exc_info.value.status_code == 400
    assert "managed" in str(exc_info.value.detail).lower()


@pytest.mark.asyncio
async def test_provision_account_allows_any_domain_when_managed_list_empty():
    """Legacy behaviour: empty ``managed_domains`` trusts MiaB."""
    eng = await _new_engine()
    fake = FakeMiaBClient()
    cfg = _cfg()  # default: managed_domains=[]

    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with _patch_client(fake):
            addr, _ = await _provision_account(
                session,
                cfg,
                email="bob@whatever.tld",
                owner_user_id=user.id,
                password=None,
                quota_mb=None,
                address_type=EmailAddressType.ADDITIONAL.value,
            )
    assert addr.email == "bob@whatever.tld"


@pytest.mark.asyncio
async def test_provision_account_creates_contract_when_mailbox_sku_exists():
    """Mailbox provisioning should attach a QuotaContract when a per-domain
    SKU is configured."""
    from decimal import Decimal

    from txwtf.core.billing import upsert_sku
    from txwtf.core.model import QuotaContract, SKUKind

    eng = await _new_engine()
    fake = FakeMiaBClient()
    cfg = _cfg(managed_domains=["tx.wtf"])

    async with get_session(eng) as session:
        user = await _make_user(session)
        await upsert_sku(
            session,
            code="quota-mailbox-tx.wtf",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Mailbox tx.wtf",
            daily_scrip_cost=Decimal("3"),
        )
        await session.commit()

    async with get_session(eng) as session:
        with _patch_client(fake):
            addr, _ = await _provision_account(
                session,
                cfg,
                email="alice@tx.wtf",
                owner_user_id=user.id,
                password=None,
                quota_mb=None,
                address_type=EmailAddressType.ADDITIONAL.value,
            )

    async with get_session(eng) as session:
        contracts = (
            (
                await session.execute(
                    select(QuotaContract).where(
                        QuotaContract.email_address_id == addr.id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(contracts) == 1


@pytest.mark.asyncio
async def test_provision_account_no_contract_when_no_sku():
    """No SKU configured for the domain (or a default) → no contract."""
    from txwtf.core.model import QuotaContract

    eng = await _new_engine()
    fake = FakeMiaBClient()
    cfg = _cfg()

    async with get_session(eng) as session:
        user = await _make_user(session)
    async with get_session(eng) as session:
        with _patch_client(fake):
            addr, _ = await _provision_account(
                session,
                cfg,
                email="alice@tx.wtf",
                owner_user_id=user.id,
                password=None,
                quota_mb=None,
                address_type=EmailAddressType.ADDITIONAL.value,
            )

    async with get_session(eng) as session:
        contracts = (
            (
                await session.execute(
                    select(QuotaContract).where(
                        QuotaContract.email_address_id == addr.id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert contracts == []
