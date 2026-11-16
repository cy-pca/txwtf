"""Hardening of the user-row email verification code and of code hashing.

- ``verify_email_code`` counts wrong guesses and burns the pending code once
  ``EMAIL_VERIFY_MAX_ATTEMPTS`` is reached, as ``confirm_password_reset`` does
  for reset codes. A new code starts the count again.
- Code hashes are keyed from the JWT secret the app runs with, whichever way
  that secret was supplied: ``create_app(jwt_secret=...)`` (the CLI's
  ``--jwt-secret`` / ``TXWTF_JWT_SECRET``) or ``TXWTF_API_JWT_SECRET``.
"""

import pytest
from sqlmodel import select

import txwtf.core as core
from txwtf.core import (
    EMAIL_VERIFY_MAX_ATTEMPTS,
    _hash_verification_code,
    _verify_verification_code,
    gen_user,
    generate_email_verification_code,
    register_user,
    set_code_hmac_key,
    verify_email_code,
)
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.errors import UserError
from txwtf.core.model import User


@pytest.fixture(autouse=True)
def _restore_code_key():
    saved = core._CODE_HMAC_KEY
    yield
    core._CODE_HMAC_KEY = saved


async def _engine_with_user():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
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
        user_id = user.id
    return engine, user_id


async def _user(engine, user_id) -> User:
    async with get_session(engine) as session:
        return (await session.exec(select(User).where(User.id == user_id))).one()


def _wrong(code: str) -> str:
    return "100000" if code != "100000" else "100001"


class TestEmailVerifyAttemptCap:
    @pytest.mark.asyncio
    async def test_wrong_guesses_are_counted(self):
        engine, user_id = await _engine_with_user()
        async with get_session(engine) as session:
            code = await generate_email_verification_code(session, user_id)
        for expected in (1, 2):
            async with get_session(engine) as session:
                with pytest.raises(UserError, match="Invalid verification code"):
                    await verify_email_code(session, user_id, _wrong(code))
            assert (await _user(engine, user_id)).email_verification_attempts == (
                expected
            )
        await engine.dispose()

    @pytest.mark.asyncio
    async def test_code_is_burned_at_the_cap(self):
        engine, user_id = await _engine_with_user()
        async with get_session(engine) as session:
            code = await generate_email_verification_code(session, user_id)
        for _ in range(EMAIL_VERIFY_MAX_ATTEMPTS):
            async with get_session(engine) as session:
                with pytest.raises(UserError, match="Invalid verification code"):
                    await verify_email_code(session, user_id, _wrong(code))

        user = await _user(engine, user_id)
        assert user.email_verification_code is None
        assert user.email_verification_code_expires is None
        assert not user.email_verified

        # The right code no longer works: it was burned.
        async with get_session(engine) as session:
            with pytest.raises(UserError):
                await verify_email_code(session, user_id, code)
        assert not (await _user(engine, user_id)).email_verified
        await engine.dispose()

    @pytest.mark.asyncio
    async def test_right_code_works_below_the_cap(self):
        engine, user_id = await _engine_with_user()
        async with get_session(engine) as session:
            code = await generate_email_verification_code(session, user_id)
        for _ in range(EMAIL_VERIFY_MAX_ATTEMPTS - 1):
            async with get_session(engine) as session:
                with pytest.raises(UserError):
                    await verify_email_code(session, user_id, _wrong(code))
        async with get_session(engine) as session:
            assert await verify_email_code(session, user_id, code) is True
        user = await _user(engine, user_id)
        assert user.email_verified
        assert user.email_verification_attempts == 0
        await engine.dispose()

    @pytest.mark.asyncio
    async def test_exhausted_row_is_burned_even_with_the_right_code(self):
        engine, user_id = await _engine_with_user()
        async with get_session(engine) as session:
            code = await generate_email_verification_code(session, user_id)
        async with get_session(engine) as session:
            user = (await session.exec(select(User).where(User.id == user_id))).one()
            user.email_verification_attempts = EMAIL_VERIFY_MAX_ATTEMPTS
            session.add(user)
            await session.commit()
        async with get_session(engine) as session:
            with pytest.raises(UserError, match="Invalid verification code"):
                await verify_email_code(session, user_id, code)
        user = await _user(engine, user_id)
        assert user.email_verification_code is None
        assert not user.email_verified
        await engine.dispose()

    @pytest.mark.asyncio
    async def test_new_code_resets_the_count(self):
        engine, user_id = await _engine_with_user()
        async with get_session(engine) as session:
            code = await generate_email_verification_code(session, user_id)
        async with get_session(engine) as session:
            with pytest.raises(UserError):
                await verify_email_code(session, user_id, _wrong(code))
        assert (await _user(engine, user_id)).email_verification_attempts == 1

        async with get_session(engine) as session:
            code = await generate_email_verification_code(session, user_id)
        assert (await _user(engine, user_id)).email_verification_attempts == 0
        async with get_session(engine) as session:
            assert await verify_email_code(session, user_id, code) is True
        await engine.dispose()


class TestCodeHmacKey:
    def test_key_comes_from_the_installed_secret(self):
        set_code_hmac_key("secret-one")
        stored = _hash_verification_code("123456")
        assert _verify_verification_code("123456", stored)

        set_code_hmac_key("secret-two")
        assert not _verify_verification_code("123456", stored)

    def test_key_is_derived_not_the_secret_itself(self):
        set_code_hmac_key("secret-one")
        assert core._code_hmac_key()
        assert core._code_hmac_key() != "secret-one"

    def test_txwtf_jwt_secret_env_keys_codes(self, monkeypatch):
        set_code_hmac_key(None)
        monkeypatch.delenv("TXWTF_API_JWT_SECRET", raising=False)
        monkeypatch.setenv("TXWTF_JWT_SECRET", "from-compose")
        assert core._code_hmac_key() == core._derive_code_hmac_key("from-compose")

    def test_api_jwt_secret_env_wins(self, monkeypatch):
        set_code_hmac_key(None)
        monkeypatch.setenv("TXWTF_API_JWT_SECRET", "api-secret")
        monkeypatch.setenv("TXWTF_JWT_SECRET", "other")
        assert core._code_hmac_key() == core._derive_code_hmac_key("api-secret")

    def test_create_app_keys_codes_from_its_jwt_secret(self, monkeypatch):
        """Production passes the secret as --jwt-secret (TXWTF_JWT_SECRET) and
        never sets TXWTF_API_JWT_SECRET; codes must still be keyed."""
        from txwtf.api import create_app

        set_code_hmac_key(None)
        monkeypatch.delenv("TXWTF_API_JWT_SECRET", raising=False)
        monkeypatch.delenv("TXWTF_JWT_SECRET", raising=False)
        assert core._code_hmac_key() == ""

        create_app(jwt_secret="passed-on-the-command-line")
        assert core._code_hmac_key() == core._derive_code_hmac_key(
            "passed-on-the-command-line"
        )
