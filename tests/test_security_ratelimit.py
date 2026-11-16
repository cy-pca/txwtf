"""
Security regression tests: auth rate limiting, verification-code brute-force
lockout, and code hashing at rest.

These are anti-regression proofs for the security audit. Each test exercises the
attacker path and asserts it is blocked; reverting the corresponding fix makes
the test fail.

SECURITY FINDINGS PROVEN HERE
-----------------------------
1. AUTH RATE LIMITING (txwtf/api/ratelimit.py :: RateLimitMiddleware,
   txwtf/core/ratelimit.py :: check_rate_limit)
   Unauthenticated auth endpoints are throttled per client address.
   ``POST /user/login`` is capped at 10/min (``auth_strict``) and
   ``POST /user/password/reset/request`` at 5/min (``auth_email``); the
   (N+1)th request from the same client returns HTTP 429. Requests under the
   limit are never 429. The limiter is force-enabled here via
   ``TXWTF_RATE_LIMIT_ENABLED=1`` because it is deliberately disabled under the
   test suite (``TXWTF_TEST_MODE`` / pytest). Removing the middleware or the
   bucket accounting would let the flood through and fail these tests. Guards
   against brute-force / credential-stuffing / reset-spam.

   These originally covered a per-IP auth-only limiter in
   ``txwtf/api/__init__.py``; the general middleware superseded it and enforces
   the same observable contract, so they carried over unchanged. See
   docs/RATE_LIMITING.md.

2. VERIFICATION-CODE BRUTE-FORCE LOCKOUT
   (txwtf/core/email.py :: EmailService.verify_code, and
    txwtf/core :: confirm_password_reset)
   Wrong code guesses increment ``EmailVerification.attempts`` bound to the
   pending record (selected by user/purpose, NOT by the submitted code's hash),
   and once ``attempts >= max_attempts`` the record is burned so even the
   correct code is rejected. Proven for email-verification (EMAIL_VERIFY),
   withdrawal-2FA (WITHDRAWAL_2FA), and (mirroring
   test_password_reset.test_reset_code_locks_out_after_max_attempts) the
   password-reset flow. Reverting to a select-by-code-hash lookup would make
   wrong guesses match no row, never increment attempts, and leave the
   low-entropy 6-digit code brute-forceable.

3. VERIFICATION-CODE HASHING AT REST
   (txwtf/core/email.py :: EmailService.send_verification_email)
   After a code is generated, the persisted ``EmailVerification.code_hash`` is a
   keyed+salted HMAC, never the plaintext, and the plaintext ``code`` column is
   not populated with the real code -- yet the emailed plaintext still verifies.
   A database leak alone therefore cannot recover the codes. Reverting to
   storing the plaintext at rest would fail the "hash != plaintext" assertions.
"""

import os
import unittest
from unittest.mock import patch, AsyncMock

import pytest
from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import (
    gen_user,
    register_user,
    request_password_reset,
    confirm_password_reset,
)
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.errors import EmailError, UserError
from txwtf.core.email import (
    EmailService,
    EmailConfig,
    save_email_config_to_settings,
)
from txwtf.core.model import (
    EmailVerification,
    EmailVerificationPurpose,
    User,
)

# ---------------------------------------------------------------------------
# Core-level helpers (mirror tests/test_password_reset.py)
# ---------------------------------------------------------------------------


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
            u = (await session.exec(select(User).where(User.id == uid))).first()
            u.email_verified = True
            session.add(u)
            await session.commit()
    return uid, fake


async def _issue_verification(engine, uid, purpose, *, related_id=None):
    """Generate a real verification code via EmailService, returning
    ``(verification_id, plaintext_code)``.

    Email delivery is enabled (``EmailConfig(email_enabled=True)``) so the
    service does not short-circuit, but the actual SMTP send is stubbed so the
    test stays hermetic. ``send_verification_email`` returns the plaintext the
    way production hands it to the mailer, while only the HMAC is stored at rest.
    """
    async with get_session(engine) as session:
        await save_email_config_to_settings(session, EmailConfig(email_enabled=True))

    async with get_session(engine) as session:
        svc = EmailService(session)
        with patch.object(EmailService, "_send_email", new=AsyncMock()):
            verification, code = await svc.send_verification_email(
                uid,
                purpose,
                related_id=related_id,
                related_type=("withdrawal" if related_id is not None else None),
            )
        return verification.id, code


# ===========================================================================
# FINDING 2 + 3: EmailService.verify_code brute-force lockout & hashing at rest
# ===========================================================================


@pytest.mark.asyncio
async def test_email_verification_code_hashed_at_rest_but_plaintext_verifies():
    """FINDING 3 (EMAIL_VERIFY): the stored code_hash is a hash, not the
    plaintext, and the plaintext column does not leak the real code -- yet the
    emailed plaintext still verifies.
    """
    engine = await _engine()
    uid, _ = await _make_user(engine)

    vid, code = await _issue_verification(
        engine, uid, EmailVerificationPurpose.EMAIL_VERIFY
    )
    assert code and len(code) == 6

    # What is stored at rest must be the hash, never the plaintext.
    async with get_session(engine) as session:
        row = (
            await session.exec(
                select(EmailVerification).where(EmailVerification.id == vid)
            )
        ).first()
    assert row is not None
    assert row.code_hash
    assert row.code_hash != code  # persisted value is a hash
    assert row.code != code  # plaintext column does not carry the real code

    # The emailed plaintext still verifies through the service.
    async with get_session(engine) as session:
        svc = EmailService(session)
        ok = await svc.verify_code(uid, code, EmailVerificationPurpose.EMAIL_VERIFY)
    assert ok is True


@pytest.mark.asyncio
async def test_email_verification_locks_out_after_max_attempts():
    """FINDING 2 (EMAIL_VERIFY): wrong guesses increment attempts and, at
    max_attempts, burn the record so the correct code is also rejected.
    """
    engine = await _engine()
    uid, _ = await _make_user(engine)

    _, code = await _issue_verification(
        engine, uid, EmailVerificationPurpose.EMAIL_VERIFY
    )
    assert code and len(code) == 6

    # max_attempts defaults to 5. "000000" is outside the valid 6-digit range,
    # so every guess is guaranteed wrong. The fifth failure trips the lockout.
    for _ in range(5):
        async with get_session(engine) as session:
            svc = EmailService(session)
            with pytest.raises(EmailError):
                await svc.verify_code(
                    uid, "000000", EmailVerificationPurpose.EMAIL_VERIFY
                )

    # The correct code is now rejected because the record was burned.
    async with get_session(engine) as session:
        svc = EmailService(session)
        with pytest.raises(EmailError):
            await svc.verify_code(uid, code, EmailVerificationPurpose.EMAIL_VERIFY)


@pytest.mark.asyncio
async def test_withdrawal_2fa_code_hashed_at_rest_but_plaintext_verifies():
    """FINDING 3 (WITHDRAWAL_2FA): withdrawal-confirmation codes are hashed at
    rest and the emailed plaintext still verifies (scoped by related_id).
    """
    engine = await _engine()
    uid, _ = await _make_user(engine)

    withdrawal_id = 4242
    vid, code = await _issue_verification(
        engine,
        uid,
        EmailVerificationPurpose.WITHDRAWAL_2FA,
        related_id=withdrawal_id,
    )
    assert code and len(code) == 6

    async with get_session(engine) as session:
        row = (
            await session.exec(
                select(EmailVerification).where(EmailVerification.id == vid)
            )
        ).first()
    assert row is not None
    assert row.code_hash and row.code_hash != code
    assert row.code != code

    async with get_session(engine) as session:
        svc = EmailService(session)
        ok = await svc.verify_code(
            uid,
            code,
            EmailVerificationPurpose.WITHDRAWAL_2FA,
            related_id=withdrawal_id,
        )
    assert ok is True


@pytest.mark.asyncio
async def test_withdrawal_2fa_locks_out_after_max_attempts():
    """FINDING 2 (WITHDRAWAL_2FA): wrong withdrawal-2FA guesses lock the code so
    the correct code is also rejected -- 2FA cannot be brute-forced.
    """
    engine = await _engine()
    uid, _ = await _make_user(engine)

    withdrawal_id = 9001
    _, code = await _issue_verification(
        engine,
        uid,
        EmailVerificationPurpose.WITHDRAWAL_2FA,
        related_id=withdrawal_id,
    )
    assert code and len(code) == 6

    for _ in range(5):
        async with get_session(engine) as session:
            svc = EmailService(session)
            with pytest.raises(EmailError):
                await svc.verify_code(
                    uid,
                    "000000",
                    EmailVerificationPurpose.WITHDRAWAL_2FA,
                    related_id=withdrawal_id,
                )

    async with get_session(engine) as session:
        svc = EmailService(session)
        with pytest.raises(EmailError):
            await svc.verify_code(
                uid,
                code,
                EmailVerificationPurpose.WITHDRAWAL_2FA,
                related_id=withdrawal_id,
            )


@pytest.mark.asyncio
async def test_password_reset_code_locks_out_after_max_attempts():
    """FINDING 2 (PASSWORD_RESET): mirrors
    test_password_reset.test_reset_code_locks_out_after_max_attempts -- included
    here so all three verification-code flows are covered in one module.
    """
    engine = await _engine()
    uid, fake = await _make_user(engine, email_verified=True)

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


# ===========================================================================
# FINDING 1: HTTP auth rate limiting (429 after the per-IP window is full)
# ===========================================================================


class TestAuthRateLimiting(unittest.IsolatedAsyncioTestCase):
    """HTTP-level proof that the per-IP sliding-window limiter throttles
    unauthenticated auth endpoints (login, reset-request).

    Harness mirrors tests/test_password_reset.py::TestPasswordResetEndpoints:
    create_app() in asyncSetUp, LifespanManager, AsyncClient(ASGITransport).

    Enforcement now lives in ``txwtf.api.ratelimit.RateLimitMiddleware`` (see
    docs/RATE_LIMITING.md), which superseded the per-IP auth-only limiter these
    tests were originally written against. The observable contract asserted
    here is unchanged — login 10/min, reset-request 5/min, (N+1)th request is
    429 — so these remain valid anti-regression proofs.

    One behavioural note the new limiter adds: the ``X-Forwarded-For`` header
    is only honoured when the immediate peer is a trusted proxy. That holds
    here because ASGITransport presents a loopback peer, which is inside the
    default trusted set. Each test still uses a UNIQUE forwarded IP so its
    bucket cannot collide with another test's.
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

    async def test_login_rate_limited_after_10_per_minute(self):
        """The 11th ``POST /user/login`` from one client returns 429; the first
        10 (under the limit) never do. Limit is force-enabled via
        ``TXWTF_RATE_LIMIT_ENABLED=1`` since the suite disables it by default.
        """
        prior = os.environ.get("TXWTF_RATE_LIMIT_ENABLED")
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"
        try:
            async with LifespanManager(
                self._app, startup_timeout=30, shutdown_timeout=60
            ) as manager:
                _uid, fake = await self._make_verified_user()
                # Unique client IP so this test owns its own limiter bucket.
                headers = {"X-Forwarded-For": "198.51.100.7"}
                body = {"username": fake.username, "password": fake.password}
                async with AsyncClient(
                    transport=ASGITransport(app=manager.app),
                    base_url="http://localhost",
                    headers=headers,
                ) as ac:
                    # Limit is 10/min: the first 10 requests must pass the
                    # limiter (valid creds -> 200, and never 429).
                    for i in range(10):
                        resp = await ac.post("/user/login", json=body)
                        self.assertNotEqual(
                            resp.status_code,
                            429,
                            f"request {i + 1} was rate limited too early: {resp.text}",
                        )
                        self.assertEqual(resp.status_code, 200, resp.text)

                    # The 11th request from the same client is throttled.
                    resp = await ac.post("/user/login", json=body)
                    self.assertEqual(resp.status_code, 429, resp.text)
        finally:
            if prior is None:
                os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)
            else:
                os.environ["TXWTF_RATE_LIMIT_ENABLED"] = prior

    async def test_password_reset_request_rate_limited_after_5_per_minute(self):
        """The 6th ``POST /user/password/reset/request`` from one client returns
        429; the first 5 (under the limit) never do. Endpoint is intentionally
        silent (always 200) for unknown emails, so status is 200 until the
        limiter trips.
        """
        prior = os.environ.get("TXWTF_RATE_LIMIT_ENABLED")
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"
        try:
            async with LifespanManager(
                self._app, startup_timeout=30, shutdown_timeout=60
            ) as manager:
                headers = {"X-Forwarded-For": "198.51.100.23"}
                body = {"email": "nobody-unknown@example.com"}
                async with AsyncClient(
                    transport=ASGITransport(app=manager.app),
                    base_url="http://localhost",
                    headers=headers,
                ) as ac:
                    # Limit is 5/min: the first 5 requests pass (silent 200).
                    for i in range(5):
                        resp = await ac.post("/user/password/reset/request", json=body)
                        self.assertNotEqual(
                            resp.status_code,
                            429,
                            f"request {i + 1} was rate limited too early: {resp.text}",
                        )
                        self.assertEqual(resp.status_code, 200, resp.text)

                    # The 6th request from the same client is throttled.
                    resp = await ac.post("/user/password/reset/request", json=body)
                    self.assertEqual(resp.status_code, 429, resp.text)
        finally:
            if prior is None:
                os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)
            else:
                os.environ["TXWTF_RATE_LIMIT_ENABLED"] = prior
