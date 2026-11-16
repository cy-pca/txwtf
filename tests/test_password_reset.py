"""
Tests for the forgot-password / password-reset flow.
"""

import unittest
from unittest.mock import patch, AsyncMock

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import (
    confirm_password_reset,
    gen_user,
    register_user,
    request_password_reset,
)
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.errors import UserError
from txwtf.core.model import EmailVerification, EmailVerificationPurpose, User
from werkzeug.security import check_password_hash


async def _engine():
    e = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(e)
    return e


async def _make_user(engine, email_verified=True):
    fake = gen_user()
    async with get_session(engine) as session:
        user = await register_user(
            session,
            fake.username,
            fake.password,
            fake.password,
            fake.name,
            fake.email,
            add_user_to_default_group=False,
        )
        uid = user.id
    if email_verified:
        async with get_session(engine) as session:
            stmt = select(User).where(User.id == uid)
            u = (await session.exec(stmt)).first()
            u.email_verified = True
            session.add(u)
            await session.commit()
    return uid, fake


@pytest.mark.asyncio
async def test_request_reset_unknown_email_is_silent():
    engine = await _engine()
    async with get_session(engine) as session:
        sent = await request_password_reset(session, "nobody@example.invalid")
    assert sent is False


@pytest.mark.asyncio
async def test_request_reset_unverified_email_is_silent():
    engine = await _engine()
    _, fake = await _make_user(engine, email_verified=False)
    async with get_session(engine) as session:
        sent = await request_password_reset(session, fake.email)
    assert sent is False
    # And no EmailVerification row should have been created for reset
    async with get_session(engine) as session:
        rows = (
            await session.exec(
                select(EmailVerification).where(
                    EmailVerification.purpose == EmailVerificationPurpose.PASSWORD_RESET
                )
            )
        ).all()
    assert rows == []


@pytest.mark.asyncio
async def test_full_password_reset_roundtrip():
    engine = await _engine()
    uid, fake = await _make_user(engine, email_verified=True)

    # SECURITY: the reset code is no longer persisted in plaintext -- only a
    # keyed HMAC lives in ``EmailVerification.code_hash`` -- so ``row.code`` can
    # no longer complete a reset. Obtain the plaintext the way production
    # delivers it: by capturing the ``code`` argument handed to
    # ``send_password_reset_email``. This mirrors the working pattern in
    # ``test_request_reset_dispatches_email_when_smtp_configured``.
    fake_cfg = AsyncMock()
    fake_cfg.smtp_configured = True

    async def _fake_get_cfg(session):
        return fake_cfg

    async def _fake_send(cfg, to_address, username, code, site_name="tx.wtf"):
        _fake_send.code = code
        return True

    _fake_send.code = None

    with (
        patch("txwtf.core.email.get_email_config_from_settings", _fake_get_cfg),
        patch("txwtf.core.email.send_password_reset_email", _fake_send),
    ):
        async with get_session(engine) as session:
            sent = await request_password_reset(session, fake.email)

    assert sent is True
    code = _fake_send.code
    assert code and len(code) == 6

    # SECURITY: what is stored at rest must be the hash, never the plaintext.
    async with get_session(engine) as session:
        row = (
            await session.exec(
                select(EmailVerification)
                .where(EmailVerification.user_id == uid)
                .where(
                    EmailVerification.purpose == EmailVerificationPurpose.PASSWORD_RESET
                )
            )
        ).first()
    assert row is not None
    assert row.code != code  # plaintext code is not stored at rest
    assert row.code_hash and row.code_hash != code

    new_password = "n3w-P@ssword!verylong"
    async with get_session(engine) as session:
        user = await confirm_password_reset(session, fake.email, code, new_password)
    assert user.id == uid

    # New password verifies, old one no longer does
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == uid)
        u = (await session.exec(stmt)).first()
    assert check_password_hash(u.password, new_password) is True
    assert check_password_hash(u.password, fake.password) is False

    # Code can't be reused
    async with get_session(engine) as session:
        with pytest.raises(UserError):
            await confirm_password_reset(session, fake.email, code, new_password)


@pytest.mark.asyncio
async def test_confirm_with_invalid_code_raises():
    engine = await _engine()
    _, fake = await _make_user(engine, email_verified=True)
    async with get_session(engine) as session:
        await request_password_reset(session, fake.email)
    async with get_session(engine) as session:
        with pytest.raises(UserError):
            await confirm_password_reset(
                session, fake.email, "000000", "n3w-P@ssword!verylong"
            )


@pytest.mark.asyncio
async def test_reset_code_locks_out_after_max_attempts():
    """Repeated wrong guesses exhaust ``EmailVerification.max_attempts`` and
    burn the code, so even the correct code can no longer complete the reset.
    """
    engine = await _engine()
    _, fake = await _make_user(engine, email_verified=True)

    # Capture the real plaintext code from the (mocked) email dispatch.
    fake_cfg = AsyncMock()
    fake_cfg.smtp_configured = True

    async def _fake_get_cfg(session):
        return fake_cfg

    async def _fake_send(cfg, to_address, username, code, site_name="tx.wtf"):
        _fake_send.code = code
        return True

    _fake_send.code = None

    with (
        patch("txwtf.core.email.get_email_config_from_settings", _fake_get_cfg),
        patch("txwtf.core.email.send_password_reset_email", _fake_send),
    ):
        async with get_session(engine) as session:
            await request_password_reset(session, fake.email)

    code = _fake_send.code
    assert code and len(code) == 6

    new_password = "n3w-P@ssword!verylong"
    # ``max_attempts`` defaults to 5. "000000" is outside the 100000-999999
    # code range, so every guess is guaranteed wrong. The fifth failure trips
    # the lockout and invalidates the record.
    for _ in range(5):
        async with get_session(engine) as session:
            with pytest.raises(UserError):
                await confirm_password_reset(
                    session, fake.email, "000000", new_password
                )

    # The correct code is now rejected because the record was burned.
    async with get_session(engine) as session:
        with pytest.raises(UserError):
            await confirm_password_reset(session, fake.email, code, new_password)


@pytest.mark.asyncio
async def test_request_reset_dispatches_email_when_smtp_configured():
    engine = await _engine()
    _, fake = await _make_user(engine, email_verified=True)

    fake_cfg = AsyncMock()
    fake_cfg.smtp_configured = True

    async def _fake_get_cfg(session):
        return fake_cfg

    async def _fake_send(cfg, to_address, username, code, site_name="tx.wtf"):
        _fake_send.calls.append((to_address, username, code))
        return True

    _fake_send.calls = []

    with (
        patch("txwtf.core.email.get_email_config_from_settings", _fake_get_cfg),
        patch("txwtf.core.email.send_password_reset_email", _fake_send),
    ):
        async with get_session(engine) as session:
            sent = await request_password_reset(session, fake.email)

    assert sent is True
    assert len(_fake_send.calls) == 1
    to_address, username, code = _fake_send.calls[0]
    assert to_address == fake.email
    assert username == fake.username
    assert code and len(code) == 6


class TestPasswordResetEndpoints(unittest.IsolatedAsyncioTestCase):
    """HTTP-level regression tests for the forgot-password endpoints
    ``POST /user/password/reset/request`` and
    ``POST /user/password/reset/confirm``.

    These guard against the routes being dropped while the underlying
    core functions remain (the endpoints were silently lost once before).
    """

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _make_verified_user(self):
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
            uid = user.id
        async with get_session(self._app._engine) as session:
            u = (await session.exec(select(User).where(User.id == uid))).first()
            u.email_verified = True
            session.add(u)
            await session.commit()
        return uid, fake

    def _capture_reset_email(self):
        """Patch the email layer so a reset request 'dispatches' an email and
        the plaintext code can be captured.

        The reset code is no longer stored in plaintext at rest (only a keyed
        HMAC in ``EmailVerification.code_hash``), so the endpoint test must
        obtain the code the way production delivers it: from the argument
        passed to ``send_password_reset_email``. Returns ``(patch_ctx,
        captured)`` where ``captured['code']`` is populated once the request
        runs inside ``with patch_ctx:``.
        """
        captured = {}
        fake_cfg = AsyncMock()
        fake_cfg.smtp_configured = True

        async def _fake_get_cfg(session):
            return fake_cfg

        async def _fake_send(cfg, to_address, username, code, site_name="tx.wtf"):
            captured["code"] = code
            return True

        patch_ctx = patch.multiple(
            "txwtf.core.email",
            get_email_config_from_settings=_fake_get_cfg,
            send_password_reset_email=_fake_send,
        )
        return patch_ctx, captured

    async def test_request_endpoint_unknown_email_is_silent_200(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                resp = await ac.post(
                    "/user/password/reset/request",
                    json={"email": "nobody-unknown@example.com"},
                )
                self.assertEqual(resp.status_code, 200, resp.text)

    async def test_reset_roundtrip_via_endpoints(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            _uid, fake = await self._make_verified_user()
            patch_ctx, captured = self._capture_reset_email()
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                with patch_ctx:
                    resp = await ac.post(
                        "/user/password/reset/request",
                        json={"email": fake.email},
                    )
                    self.assertEqual(resp.status_code, 200, resp.text)

                # The plaintext code is captured from the (mocked) email send,
                # not read from the DB (only its HMAC is stored at rest).
                code = captured.get("code")
                self.assertIsNotNone(code)
                self.assertEqual(len(code), 6)

                new_password = "n3w-P@ssword!verylong"
                resp = await ac.post(
                    "/user/password/reset/confirm",
                    json={
                        "email": fake.email,
                        "code": code,
                        "new_password": new_password,
                    },
                )
                self.assertEqual(resp.status_code, 200, resp.text)

                # Old password no longer works; new one does.
                resp = await ac.post(
                    "/user/login",
                    json={"username": fake.username, "password": fake.password},
                )
                self.assertNotEqual(resp.status_code, 200)

                resp = await ac.post(
                    "/user/login",
                    json={"username": fake.username, "password": new_password},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
