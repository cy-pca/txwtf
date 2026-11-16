"""
Tests for email verification and notification email functionality.

Tests cover:
- EmailConfig construction and properties
- Email verification code generation and verification
- Verification code expiration handling
- Email verification on registration
- Notification email job manager lifecycle
- Notification email digest logic (who gets emailed, dedup)
- Email settings persistence (save/load)
"""

import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch, AsyncMock, MagicMock

from sqlmodel import select

from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.model import User, Notification, NotificationType
from txwtf.core.codes import ErrorCode, PermissionGroups, SystemLogEventCode
from txwtf.core.errors import EmailError, UserError
from txwtf.core import (
    gen_user,
    register_user,
    create_group,
    add_user_to_group,
    add_group_permission,
    generate_email_verification_code,
    verify_email_code,
    update_user,
)
from txwtf.core.email import (
    EmailConfig,
    send_email,
    send_verification_email,
    send_notification_digest_email,
    get_email_config_from_settings,
    save_email_config_to_settings,
    check_smtp_connection,
    check_imap_connection,
)
from txwtf.core.notification import create_notification
from txwtf.core.notification_email import (
    NotificationEmailJobManager,
    start_notification_email_job,
    stop_notification_email_job,
    get_notification_email_job_manager,
)

# =============================================================================
# Helpers
# =============================================================================


async def create_test_engine():
    """Create a fresh in-memory database engine."""
    db_url = "sqlite+aiosqlite:///:memory:"
    engine = get_engine(db_url)
    await init_db(engine)
    return engine


async def setup_test_users(engine):
    """Set up test users with appropriate permissions.

    Returns:
        Tuple of (user1_id, user2_id, user1_data, user2_data)
    """
    user1_fake = gen_user()
    user2_fake = gen_user()

    async with get_session(engine) as session:
        user1 = await register_user(
            session,
            user1_fake.username,
            user1_fake.password,
            user1_fake.password,
            user1_fake.name,
            user1_fake.email,
            add_user_to_default_group=False,
        )
        user1_id = user1.id

    async with get_session(engine) as session:
        user2 = await register_user(
            session,
            user2_fake.username,
            user2_fake.password,
            user2_fake.password,
            user2_fake.name,
            user2_fake.email,
            add_user_to_default_group=False,
        )
        user2_id = user2.id

    # Add permissions
    async with get_session(engine, user_id=user1_id) as session:
        group = await create_group(session, "email_test_users")
        await add_user_to_group(session, group.id, user1_id)
        await add_user_to_group(session, group.id, user2_id)
        await add_group_permission(session, group.id, list(PermissionGroups.user))

    return user1_id, user2_id, user1_fake, user2_fake


def deliverable_email_config() -> EmailConfig:
    """SMTP configured AND email enabled, so a send is actually attempted."""
    return EmailConfig(
        smtp_host="smtp.example.com",
        smtp_from_address="noreply@example.com",
        email_enabled=True,
    )


# =============================================================================
# EmailConfig Tests
# =============================================================================


class TestEmailConfig:
    """Tests for EmailConfig class."""

    def test_default_values(self):
        config = EmailConfig()
        assert config.smtp_host == ""
        assert config.smtp_port == 587
        assert config.smtp_use_tls is True
        assert config.smtp_use_ssl is False
        assert config.smtp_from_name == "tx.wtf"
        assert config.imap_port == 993
        assert config.imap_use_ssl is True

    def test_smtp_configured_false_when_empty(self):
        config = EmailConfig()
        assert config.smtp_configured is False

    def test_smtp_configured_true(self):
        config = EmailConfig(
            smtp_host="smtp.example.com", smtp_from_address="test@example.com"
        )
        assert config.smtp_configured is True

    def test_smtp_configured_needs_from_address(self):
        config = EmailConfig(smtp_host="smtp.example.com")
        assert config.smtp_configured is False

    def test_imap_configured_false_when_empty(self):
        config = EmailConfig()
        assert config.imap_configured is False

    def test_imap_configured_true(self):
        config = EmailConfig(imap_host="imap.example.com")
        assert config.imap_configured is True

    def test_to_dict_excludes_passwords(self):
        config = EmailConfig(
            smtp_host="smtp.example.com",
            smtp_password="secret",
            imap_host="imap.example.com",
            imap_password="secret2",
        )
        d = config.to_dict()
        assert "smtp_password" not in d
        assert "imap_password" not in d
        assert d["smtp_host"] == "smtp.example.com"
        assert d["imap_host"] == "imap.example.com"
        assert "smtp_configured" in d
        assert "imap_configured" in d

    def test_to_dict_all_fields(self):
        config = EmailConfig(
            smtp_host="smtp.example.com",
            smtp_port=465,
            smtp_username="user",
            smtp_use_tls=False,
            smtp_use_ssl=True,
            smtp_from_address="noreply@example.com",
            smtp_from_name="MyApp",
        )
        d = config.to_dict()
        assert d["smtp_port"] == 465
        assert d["smtp_username"] == "user"
        assert d["smtp_use_tls"] is False
        assert d["smtp_use_ssl"] is True
        assert d["smtp_from_address"] == "noreply@example.com"
        assert d["smtp_from_name"] == "MyApp"


# =============================================================================
# Email Sending Tests (mocked SMTP)
# =============================================================================


class TestEmailSending:
    """Tests for email sending with mocked SMTP."""

    @pytest.mark.asyncio
    async def test_send_email_unconfigured_returns_false(self):
        config = EmailConfig()
        result = await send_email(config, "test@example.com", "Subject", "Body")
        assert result is False

    @pytest.mark.asyncio
    @patch("txwtf.core.email.smtplib.SMTP")
    async def test_send_email_tls(self, mock_smtp_class):
        mock_server = MagicMock()
        mock_smtp_class.return_value = mock_server

        config = EmailConfig(
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_username="user",
            smtp_password="pass",
            smtp_use_tls=True,
            smtp_use_ssl=False,
            smtp_from_address="noreply@example.com",
            email_enabled=True,
        )

        result = await send_email(
            config, "recipient@example.com", "Test Subject", "Test Body", "<p>HTML</p>"
        )
        assert result is True
        mock_smtp_class.assert_called_once_with("smtp.example.com", 587)
        mock_server.starttls.assert_called_once()
        mock_server.login.assert_called_once_with("user", "pass")
        mock_server.sendmail.assert_called_once()
        mock_server.quit.assert_called_once()

    @pytest.mark.asyncio
    @patch("txwtf.core.email.smtplib.SMTP_SSL")
    async def test_send_email_ssl(self, mock_smtp_ssl_class):
        mock_server = MagicMock()
        mock_smtp_ssl_class.return_value = mock_server

        config = EmailConfig(
            smtp_host="smtp.example.com",
            smtp_port=465,
            smtp_use_tls=False,
            smtp_use_ssl=True,
            smtp_from_address="noreply@example.com",
            email_enabled=True,
        )

        result = await send_email(config, "recipient@example.com", "Test", "Body")
        assert result is True
        mock_smtp_ssl_class.assert_called_once_with("smtp.example.com", 465)

    @pytest.mark.asyncio
    @patch("txwtf.core.email.smtplib.SMTP")
    async def test_send_email_failure_returns_false(self, mock_smtp_class):
        mock_smtp_class.side_effect = Exception("Connection refused")

        config = EmailConfig(
            smtp_host="smtp.example.com",
            smtp_from_address="noreply@example.com",
            email_enabled=True,
        )

        result = await send_email(config, "recipient@example.com", "Test", "Body")
        assert result is False

    @pytest.mark.asyncio
    async def test_send_email_returns_false_when_disabled(self):
        """send_email should return False immediately when email_enabled is False."""
        config = EmailConfig(
            smtp_host="smtp.example.com",
            smtp_from_address="noreply@example.com",
            email_enabled=False,
        )
        result = await send_email(config, "recipient@example.com", "Test", "Body")
        assert result is False

    @pytest.mark.asyncio
    @patch("txwtf.core.email.smtplib.SMTP")
    async def test_send_verification_email(self, mock_smtp_class):
        mock_server = MagicMock()
        mock_smtp_class.return_value = mock_server

        config = EmailConfig(
            smtp_host="smtp.example.com",
            smtp_from_address="noreply@example.com",
            email_enabled=True,
        )

        result = await send_verification_email(
            config, "user@example.com", "testuser", "123456"
        )
        assert result is True
        # Verify the email was sent
        args = mock_server.sendmail.call_args
        assert "user@example.com" in args[0][1]
        # Verify the code appears in the email body
        email_body = args[0][2]
        assert "123456" in email_body

    @pytest.mark.asyncio
    @patch("txwtf.core.email.smtplib.SMTP")
    async def test_send_notification_digest_email(self, mock_smtp_class):
        mock_server = MagicMock()
        mock_smtp_class.return_value = mock_server

        config = EmailConfig(
            smtp_host="smtp.example.com",
            smtp_from_address="noreply@example.com",
            email_enabled=True,
        )

        summaries = ["You received 100 USD", "New order filled", "Loan payment due"]
        result = await send_notification_digest_email(
            config,
            "user@example.com",
            "testuser",
            3,
            summaries,
            site_name="tx.wtf",
            site_url="https://tx.wtf",
        )
        assert result is True
        email_body = mock_server.sendmail.call_args[0][2]
        assert "3 unread notification" in email_body
        assert "You received 100 USD" in email_body


# =============================================================================
# SMTP/IMAP Connection Tests (mocked)
# =============================================================================


class TestConnectionTests:
    """Tests for SMTP/IMAP connection testing."""

    @pytest.mark.asyncio
    async def test_smtp_connection_unconfigured(self):
        config = EmailConfig()
        result = await check_smtp_connection(config)
        assert result["success"] is False
        assert "not configured" in result["message"]

    @pytest.mark.asyncio
    @patch("txwtf.core.email.smtplib.SMTP")
    async def test_smtp_connection_success(self, mock_smtp_class):
        mock_server = MagicMock()
        mock_smtp_class.return_value = mock_server

        config = EmailConfig(
            smtp_host="smtp.example.com",
            smtp_from_address="test@example.com",
        )
        result = await check_smtp_connection(config)
        assert result["success"] is True

    @pytest.mark.asyncio
    @patch("txwtf.core.email.smtplib.SMTP")
    async def test_smtp_connection_failure(self, mock_smtp_class):
        mock_smtp_class.side_effect = Exception("Refused")

        config = EmailConfig(
            smtp_host="smtp.example.com",
            smtp_from_address="test@example.com",
        )
        result = await check_smtp_connection(config)
        assert result["success"] is False
        assert "Refused" in result["message"]

    @pytest.mark.asyncio
    async def test_imap_connection_unconfigured(self):
        config = EmailConfig()
        result = await check_imap_connection(config)
        assert result["success"] is False

    @pytest.mark.asyncio
    @patch("txwtf.core.email.imaplib.IMAP4_SSL")
    async def test_imap_connection_success(self, mock_imap_class):
        mock_mail = MagicMock()
        mock_imap_class.return_value = mock_mail

        config = EmailConfig(
            imap_host="imap.example.com",
            imap_port=993,
            imap_use_ssl=True,
        )
        result = await check_imap_connection(config)
        assert result["success"] is True


# =============================================================================
# Email Settings Persistence Tests
# =============================================================================


@pytest.mark.asyncio
async def test_save_and_load_email_settings():
    """Test that email settings round-trip through the database."""
    engine = await create_test_engine()
    # First user is admin
    user1_id, _, _, _ = await setup_test_users(engine)

    config = EmailConfig(
        smtp_host="smtp.example.com",
        smtp_port=465,
        smtp_username="mailuser",
        smtp_password="mailpass",
        smtp_use_tls=False,
        smtp_use_ssl=True,
        smtp_from_address="noreply@example.com",
        smtp_from_name="TestApp",
        imap_host="imap.example.com",
        imap_port=993,
        imap_username="imapuser",
        imap_password="imappass",
        imap_use_ssl=True,
    )

    async with get_session(engine) as session:
        await save_email_config_to_settings(session, config)

    async with get_session(engine) as session:
        loaded = await get_email_config_from_settings(session)

    assert loaded.smtp_host == "smtp.example.com"
    assert loaded.smtp_port == 465
    assert loaded.smtp_username == "mailuser"
    assert loaded.smtp_password == "mailpass"
    assert loaded.smtp_use_tls is False
    assert loaded.smtp_use_ssl is True
    assert loaded.smtp_from_address == "noreply@example.com"
    assert loaded.smtp_from_name == "TestApp"
    assert loaded.imap_host == "imap.example.com"
    assert loaded.imap_port == 993
    assert loaded.imap_username == "imapuser"
    assert loaded.imap_password == "imappass"
    assert loaded.imap_use_ssl is True

    await engine.dispose()


@pytest.mark.asyncio
async def test_save_email_settings_skips_empty_password():
    """Test that saving with empty password doesn't overwrite existing password."""
    engine = await create_test_engine()
    await setup_test_users(engine)

    # Save with password
    config1 = EmailConfig(
        smtp_host="smtp.example.com",
        smtp_password="original_pass",
        smtp_from_address="test@example.com",
    )
    async with get_session(engine) as session:
        await save_email_config_to_settings(session, config1)

    # Save again without password
    config2 = EmailConfig(
        smtp_host="smtp.updated.com",
        smtp_password="",  # Empty - should not overwrite
        smtp_from_address="test@example.com",
    )
    async with get_session(engine) as session:
        await save_email_config_to_settings(session, config2)

    # Verify password is preserved but host is updated
    async with get_session(engine) as session:
        loaded = await get_email_config_from_settings(session)

    assert loaded.smtp_host == "smtp.updated.com"
    assert loaded.smtp_password == "original_pass"

    await engine.dispose()


# =============================================================================
# Email Verification Core Tests
# =============================================================================


@pytest.mark.asyncio
async def test_generate_verification_code():
    """Test generating an email verification code.

    SECURITY: the plaintext code is returned to the caller (to be emailed) but
    is NEVER persisted; only a keyed/salted HMAC ("<salt>$<digest>") is stored
    at rest. The stored value must not equal the plaintext, yet the plaintext
    must still verify end-to-end through the real verify path.
    """
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        code = await generate_email_verification_code(session, user1_id)

    # The RETURNED value is the plaintext 6-digit code (delivered via email).
    assert len(code) == 6
    assert code.isdigit()

    # What is STORED is a keyed/salted hash, not the plaintext.
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        stored = user.email_verification_code
        assert stored  # non-empty
        assert stored != code  # not the plaintext
        assert "$" in stored  # salted-hash format "<salt>$<digest>"
        assert not stored.isdigit()  # definitely not the 6-digit plaintext
        assert user.email_verification_code_expires is not None
        # Expiry should be ~24 hours from now
        now = datetime.now(timezone.utc)
        # The expires time should be between 23 and 25 hours from now
        delta = user.email_verification_code_expires.replace(tzinfo=timezone.utc) - now
        assert timedelta(hours=23) < delta < timedelta(hours=25)

    # The code still works end-to-end via the real verify path: a wrong code
    # is rejected, and the correct returned plaintext succeeds.
    async with get_session(engine) as session:
        with pytest.raises(UserError, match="Invalid verification code"):
            await verify_email_code(session, user1_id, "000000")
    async with get_session(engine) as session:
        assert await verify_email_code(session, user1_id, code) is True

    await engine.dispose()


@pytest.mark.asyncio
async def test_verify_email_code_success():
    """Test successful email verification."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    # Generate code
    async with get_session(engine) as session:
        code = await generate_email_verification_code(session, user1_id)

    # Verify with correct code
    async with get_session(engine) as session:
        result = await verify_email_code(session, user1_id, code)
    assert result is True

    # Check user is verified
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        assert user.email_verified is True
        assert user.email_verification_code is None
        assert user.email_verification_code_expires is None

    await engine.dispose()


@pytest.mark.asyncio
async def test_verify_email_wrong_code():
    """Test verification with wrong code fails."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        await generate_email_verification_code(session, user1_id)

    async with get_session(engine) as session:
        with pytest.raises(UserError, match="Invalid verification code"):
            await verify_email_code(session, user1_id, "000000")

    await engine.dispose()


@pytest.mark.asyncio
async def test_verify_email_no_code_pending():
    """Test verification when no code has been generated."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    # Clear any verification code from registration
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        user.email_verification_code = None
        user.email_verification_code_expires = None
        session.add(user)
        await session.commit()

    async with get_session(engine) as session:
        with pytest.raises(UserError, match="No verification code pending"):
            await verify_email_code(session, user1_id, "123456")

    await engine.dispose()


@pytest.mark.asyncio
async def test_verify_email_expired_code():
    """Test verification with expired code fails."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    # Generate code
    async with get_session(engine) as session:
        code = await generate_email_verification_code(session, user1_id)

    # Manually expire the code
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        user.email_verification_code_expires = datetime.now(timezone.utc) - timedelta(
            hours=1
        )
        session.add(user)
        await session.commit()

    # Try verifying
    async with get_session(engine) as session:
        with pytest.raises(UserError, match="Verification code has expired"):
            await verify_email_code(session, user1_id, code)

    await engine.dispose()


@pytest.mark.asyncio
async def test_verify_nonexistent_user():
    """Test verification for non-existent user."""
    engine = await create_test_engine()
    await setup_test_users(engine)

    async with get_session(engine) as session:
        with pytest.raises(UserError):
            await verify_email_code(session, 9999, "123456")

    await engine.dispose()


@pytest.mark.asyncio
async def test_generate_code_nonexistent_user():
    """Test code generation for non-existent user."""
    engine = await create_test_engine()
    await setup_test_users(engine)

    async with get_session(engine) as session:
        with pytest.raises(UserError):
            await generate_email_verification_code(session, 9999)

    await engine.dispose()


@pytest.mark.asyncio
async def test_email_change_resets_verification():
    """Test that changing email resets email_verified to False."""
    engine = await create_test_engine()
    user1_id, _, user1_fake, _ = await setup_test_users(engine)

    # Verify user's email first
    async with get_session(engine) as session:
        code = await generate_email_verification_code(session, user1_id)
    async with get_session(engine) as session:
        await verify_email_code(session, user1_id, code)

    # Confirm verified
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        assert user.email_verified is True

    # Update email
    new_fake = gen_user()
    async with get_session(engine, user_id=user1_id) as session:
        await update_user(session, user1_id, email=new_fake.email)

    # Verify that email_verified is reset
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        assert user.email_verified is False

    await engine.dispose()


@pytest.mark.asyncio
async def test_regenerate_verification_code():
    """Test that generating a new code replaces the old one."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        code1 = await generate_email_verification_code(session, user1_id)

    async with get_session(engine) as session:
        code2 = await generate_email_verification_code(session, user1_id)

    # Old code should no longer work (unless by coincidence they're the same)
    if code1 != code2:
        async with get_session(engine) as session:
            with pytest.raises(UserError, match="Invalid verification code"):
                await verify_email_code(session, user1_id, code1)

    # New code should work
    async with get_session(engine) as session:
        result = await verify_email_code(session, user1_id, code2)
        assert result is True

    await engine.dispose()


# =============================================================================
# Registration Email Verification Tests
# =============================================================================


@pytest.mark.asyncio
async def test_registration_generates_verification_code():
    """Test that user registration generates a verification code."""
    engine = await create_test_engine()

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

    # Check that a verification code was generated and stored as a hash.
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user_id)
        result = await session.exec(stmt)
        user = result.one()
        assert user.email_verified is False
        stored = user.email_verification_code
        # SECURITY: registration must store only a keyed/salted HMAC of the
        # 6-digit code ("<salt>$<digest>"), never the plaintext (which is
        # emailed to the user).
        assert stored is not None
        assert stored  # non-empty
        assert "$" in stored  # salted-hash format, not plaintext
        assert not (stored.isdigit() and len(stored) == 6)  # not the plaintext code
        assert user.email_verification_code_expires is not None

    await engine.dispose()


# =============================================================================
# Notification Email Enabled Preference Tests
# =============================================================================


@pytest.mark.asyncio
async def test_notification_email_enabled_default():
    """Test that notification_email_enabled defaults to True."""
    engine = await create_test_engine()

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

    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user_id)
        result = await session.exec(stmt)
        user = result.one()
        assert user.notification_email_enabled is True

    await engine.dispose()


@pytest.mark.asyncio
async def test_update_notification_email_enabled():
    """Test updating the notification_email_enabled preference."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    # Disable
    async with get_session(engine, user_id=user1_id) as session:
        await update_user(session, user1_id, notification_email_enabled=False)

    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        assert user.notification_email_enabled is False

    # Re-enable
    async with get_session(engine, user_id=user1_id) as session:
        await update_user(session, user1_id, notification_email_enabled=True)

    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        assert user.notification_email_enabled is True

    await engine.dispose()


# =============================================================================
# Notification Email Job Manager Tests
# =============================================================================


@pytest.mark.asyncio
async def test_notification_email_job_lifecycle():
    """Test job manager start, status, and stop."""
    engine = await create_test_engine()
    await setup_test_users(engine)

    manager = NotificationEmailJobManager(engine, interval_minutes=5)
    assert manager.is_running is False
    assert manager.is_enabled is True

    status = manager.status()
    assert status["running"] is False
    assert status["enabled"] is True
    assert status["interval_minutes"] == 5

    await manager.start()
    assert manager.is_running is True

    await manager.stop()
    assert manager.is_running is False

    await engine.dispose()


@pytest.mark.asyncio
async def test_notification_email_job_status_reflects_running_state():
    """status() must report running=True after start() (regression: was always False)."""
    engine = await create_test_engine()
    manager = NotificationEmailJobManager(engine, interval_minutes=5)
    try:
        assert manager.status()["running"] is False
        await manager.start()
        assert manager.status()["running"] is True
    finally:
        await manager.stop()
        assert manager.status()["running"] is False
        await engine.dispose()


@pytest.mark.asyncio
async def test_notification_email_job_status_surfaces_skip_reason_disabled():
    """status()['last_error'] should expose the skip reason after a disabled run."""
    engine = await create_test_engine()
    await setup_test_users(engine)
    manager = NotificationEmailJobManager(engine, interval_minutes=5)
    manager.set_enabled(False)
    await manager.run_once()
    status = manager.status()
    assert status["last_error"] == "skipped: disabled"
    assert status["last_emails_sent"] == 0
    await engine.dispose()


@pytest.mark.asyncio
async def test_notification_email_job_status_surfaces_skip_reason_smtp():
    """status()['last_error'] should expose the skip reason when email is disabled."""
    engine = await create_test_engine()
    await setup_test_users(engine)
    manager = NotificationEmailJobManager(engine, interval_minutes=5)
    await manager.run_once()
    status = manager.status()
    assert status["last_error"] == "skipped: email disabled"
    assert status["last_emails_sent"] == 0
    await engine.dispose()


@pytest.mark.asyncio
async def test_notification_email_job_set_interval():
    """Test changing the job interval."""
    engine = await create_test_engine()

    manager = NotificationEmailJobManager(engine, interval_minutes=5)
    assert manager.interval_minutes == 5

    manager.set_interval(10)
    assert manager.interval_minutes == 10
    assert manager.interval_seconds == 600

    await engine.dispose()


@pytest.mark.asyncio
async def test_notification_email_job_set_enabled():
    """Test enabling/disabling the job."""
    engine = await create_test_engine()

    manager = NotificationEmailJobManager(engine, interval_minutes=5)
    assert manager.is_enabled is True

    manager.set_enabled(False)
    assert manager.is_enabled is False

    manager.set_enabled(True)
    assert manager.is_enabled is True

    await engine.dispose()


@pytest.mark.asyncio
async def test_notification_email_job_skips_when_disabled():
    """Test that the job skips execution when disabled."""
    engine = await create_test_engine()
    await setup_test_users(engine)

    manager = NotificationEmailJobManager(engine, interval_minutes=5)
    manager.set_enabled(False)

    result = await manager.run_once()
    assert result.data.get("skipped") is True
    assert result.data.get("reason") == "disabled"

    await engine.dispose()


@pytest.mark.asyncio
async def test_notification_email_job_skips_when_email_disabled():
    """Test that the job skips when email is globally disabled."""
    engine = await create_test_engine()
    await setup_test_users(engine)

    manager = NotificationEmailJobManager(engine, interval_minutes=5)

    result = await manager.run_once()
    assert result.data.get("skipped") is True
    assert result.data.get("reason") == "email disabled"

    await engine.dispose()


@pytest.mark.asyncio
async def test_notification_email_job_skips_when_smtp_not_configured():
    """Test that the job skips when SMTP is not configured but email is enabled."""
    engine = await create_test_engine()
    await setup_test_users(engine)

    # Enable email but don't configure SMTP
    async with get_session(engine) as session:
        await save_email_config_to_settings(session, EmailConfig(email_enabled=True))

    manager = NotificationEmailJobManager(engine, interval_minutes=5)

    result = await manager.run_once()
    assert result.data.get("skipped") is True
    assert result.data.get("reason") == "SMTP not configured"

    await engine.dispose()


@pytest.mark.asyncio
@patch("txwtf.core.email.send_notification_digest_email", new_callable=AsyncMock)
async def test_notification_email_job_sends_digest(mock_send):
    """Test that the job sends digest emails to eligible users."""
    mock_send.return_value = True
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    # Set up SMTP config
    smtp_config = EmailConfig(
        smtp_host="smtp.example.com",
        smtp_from_address="noreply@example.com",
        email_enabled=True,
    )
    async with get_session(engine) as session:
        await save_email_config_to_settings(session, smtp_config)

    # Verify user's email and enable notification emails
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        user.email_verified = True
        user.notification_email_enabled = True
        session.add(user)
        await session.commit()

    # Create an unread notification
    async with get_session(engine) as session:
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_RECEIVED,
            message="You received 100 USD from alice",
        )
        await session.commit()

    # Run the job
    manager = NotificationEmailJobManager(engine, interval_minutes=5)
    result = await manager.run_once()

    assert result.data["emails_sent"] == 1
    assert result.data["users_checked"] >= 1
    mock_send.assert_called_once()

    await engine.dispose()


@pytest.mark.asyncio
@patch("txwtf.core.email.send_notification_digest_email", new_callable=AsyncMock)
async def test_notification_email_job_skips_unverified_users(mock_send):
    """Test that the job doesn't email users with unverified emails."""
    mock_send.return_value = True
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    # Set up SMTP
    async with get_session(engine) as session:
        await save_email_config_to_settings(
            session,
            EmailConfig(
                smtp_host="smtp.example.com",
                smtp_from_address="noreply@example.com",
                email_enabled=True,
            ),
        )

    # Don't verify email - leave email_verified=False
    # Create notification
    async with get_session(engine) as session:
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_RECEIVED,
            message="You received 100 USD",
        )
        await session.commit()

    manager = NotificationEmailJobManager(engine, interval_minutes=5)
    result = await manager.run_once()

    # Should not send any emails
    assert result.data.get("emails_sent", 0) == 0
    mock_send.assert_not_called()

    await engine.dispose()


@pytest.mark.asyncio
@patch("txwtf.core.email.send_notification_digest_email", new_callable=AsyncMock)
async def test_notification_email_job_skips_disabled_users(mock_send):
    """Test that the job doesn't email users who disabled notification emails."""
    mock_send.return_value = True
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    # Set up SMTP
    async with get_session(engine) as session:
        await save_email_config_to_settings(
            session,
            EmailConfig(
                smtp_host="smtp.example.com",
                smtp_from_address="noreply@example.com",
                email_enabled=True,
            ),
        )

    # Verify email but disable notification emails
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        user.email_verified = True
        user.notification_email_enabled = False
        session.add(user)
        await session.commit()

    # Create notification
    async with get_session(engine) as session:
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_RECEIVED,
            message="You received 100 USD",
        )
        await session.commit()

    manager = NotificationEmailJobManager(engine, interval_minutes=5)
    result = await manager.run_once()

    assert result.data.get("emails_sent", 0) == 0
    mock_send.assert_not_called()

    await engine.dispose()


@pytest.mark.asyncio
@patch("txwtf.core.email.send_notification_digest_email", new_callable=AsyncMock)
async def test_notification_email_job_dedup_no_new_notifications(mock_send):
    """Test that the job doesn't re-email when no new notifications exist."""
    mock_send.return_value = True
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    # Set up SMTP
    async with get_session(engine) as session:
        await save_email_config_to_settings(
            session,
            EmailConfig(
                smtp_host="smtp.example.com",
                smtp_from_address="noreply@example.com",
                email_enabled=True,
            ),
        )

    # Verify email
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        user.email_verified = True
        user.notification_email_enabled = True
        session.add(user)
        await session.commit()

    # Create notification
    async with get_session(engine) as session:
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_RECEIVED,
            message="You received 100 USD",
        )
        await session.commit()

    manager = NotificationEmailJobManager(engine, interval_minutes=5)

    # First run - should send
    result1 = await manager.run_once()
    assert result1.data["emails_sent"] == 1

    # Second run - no new notifications, should not send again
    result2 = await manager.run_once()
    assert result2.data.get("emails_sent", 0) == 0

    # Send was called only once total
    assert mock_send.call_count == 1

    await engine.dispose()


@pytest.mark.asyncio
@patch("txwtf.core.email.send_notification_digest_email", new_callable=AsyncMock)
async def test_notification_email_job_sends_on_new_notifications(mock_send):
    """Test that the job sends again when new notifications arrive."""
    mock_send.return_value = True
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    # Set up SMTP
    async with get_session(engine) as session:
        await save_email_config_to_settings(
            session,
            EmailConfig(
                smtp_host="smtp.example.com",
                smtp_from_address="noreply@example.com",
                email_enabled=True,
            ),
        )

    # Verify email
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        user.email_verified = True
        user.notification_email_enabled = True
        session.add(user)
        await session.commit()

    # Create first notification
    async with get_session(engine) as session:
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.TRANSFER_RECEIVED,
            message="You received 100 USD",
        )
        await session.commit()

    manager = NotificationEmailJobManager(engine, interval_minutes=5)

    # First run
    result1 = await manager.run_once()
    assert result1.data["emails_sent"] == 1

    # Set last_notification_email_time to slightly in the past to ensure
    # the new notification is clearly after it (SQLite time resolution issue)
    async with get_session(engine) as session:
        stmt = select(User).where(User.id == user1_id)
        result = await session.exec(stmt)
        user = result.one()
        user.last_notification_email_time = datetime.now(timezone.utc) - timedelta(
            seconds=5
        )
        session.add(user)
        await session.commit()

    # Create a new notification (after the backdated last_notification_email_time)
    async with get_session(engine) as session:
        await create_notification(
            session=session,
            user_id=user1_id,
            notification_type=NotificationType.ORDER_FILLED,
            message="Your order was filled",
        )
        await session.commit()

    # Second run - should send again because of new notification
    result2 = await manager.run_once()
    assert result2.data["emails_sent"] == 1

    assert mock_send.call_count == 2

    await engine.dispose()


# =============================================================================
# Global Singleton Tests
# =============================================================================


@pytest.mark.asyncio
async def test_global_singleton_lifecycle():
    """Test start/stop/get for the global notification email job manager."""
    engine = await create_test_engine()

    # Initially None
    assert get_notification_email_job_manager() is None

    # Start
    manager = await start_notification_email_job(engine, interval_minutes=5)
    assert manager is not None
    assert manager.is_running is True
    assert get_notification_email_job_manager() is manager

    # Stop
    await stop_notification_email_job()
    assert get_notification_email_job_manager() is None

    await engine.dispose()


# =============================================================================
# System Log Events Tests
# =============================================================================


@pytest.mark.asyncio
async def test_verification_creates_system_log_events():
    """Test that email verification creates honest system log entries.

    With no SMTP configured the code is stored but NOT sent, so the log must
    record EmailVerificationSendFailed rather than EmailVerificationSent; only
    a send that actually succeeded records EmailVerificationSent.
    """
    from txwtf.core.model import SystemLog

    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async def count_events(event_code):
        async with get_session(engine) as session:
            stmt = select(SystemLog).where(SystemLog.event_code == event_code)
            result = await session.exec(stmt)
            return len(result.all())

    # No SMTP configured: stored, not sent, logged as a delivery failure.
    async with get_session(engine) as session:
        await generate_email_verification_code(session, user1_id)
    assert await count_events(SystemLogEventCode.EmailVerificationSent) == 0
    assert await count_events(SystemLogEventCode.EmailVerificationSendFailed) >= 1

    # SMTP configured and enabled, and the send succeeds: logged as sent.
    async with get_session(engine) as session:
        await save_email_config_to_settings(session, deliverable_email_config())
    with patch(
        "txwtf.core.email.send_verification_email",
        new=AsyncMock(return_value=True),
    ) as mock_send:
        async with get_session(engine) as session:
            code = await generate_email_verification_code(session, user1_id)
    mock_send.assert_awaited_once()
    assert await count_events(SystemLogEventCode.EmailVerificationSent) == 1

    # Verify the code
    async with get_session(engine) as session:
        await verify_email_code(session, user1_id, code)
    assert await count_events(SystemLogEventCode.EmailVerified) >= 1

    await engine.dispose()


# =============================================================================
# require_delivery (used by POST /email/verify/send) Tests
# =============================================================================


@pytest.mark.asyncio
async def test_generate_code_require_delivery_smtp_not_configured():
    """require_delivery=True raises EmailNotEnabled when SMTP is unset, but
    the code is still stored so it can be resent once email is fixed."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        with pytest.raises(EmailError) as excinfo:
            await generate_email_verification_code(
                session, user1_id, require_delivery=True
            )
    assert excinfo.value.args[0] == ErrorCode.EmailNotEnabled
    assert "not configured" in excinfo.value.args[1]

    async with get_session(engine) as session:
        result = await session.exec(select(User).where(User.id == user1_id))
        user = result.one()
        assert user.email_verification_code
        assert user.email_verified is False

    await engine.dispose()


@pytest.mark.asyncio
async def test_generate_code_require_delivery_email_disabled():
    """SMTP configured but email disabled: never attempted, EmailNotEnabled."""
    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        config = deliverable_email_config()
        config.email_enabled = False
        await save_email_config_to_settings(session, config)

    with patch(
        "txwtf.core.email.send_verification_email",
        new=AsyncMock(return_value=True),
    ) as mock_send:
        async with get_session(engine) as session:
            with pytest.raises(EmailError) as excinfo:
                await generate_email_verification_code(
                    session, user1_id, require_delivery=True
                )
    assert excinfo.value.args[0] == ErrorCode.EmailNotEnabled
    assert "disabled" in excinfo.value.args[1]
    mock_send.assert_not_awaited()

    await engine.dispose()


@pytest.mark.asyncio
async def test_generate_code_require_delivery_send_failed():
    """The send was attempted and failed: EmailSendFailed, code still stored."""
    from txwtf.core.model import SystemLog

    engine = await create_test_engine()
    user1_id, _, _, _ = await setup_test_users(engine)

    async with get_session(engine) as session:
        await save_email_config_to_settings(session, deliverable_email_config())

    with patch(
        "txwtf.core.email.send_verification_email",
        new=AsyncMock(return_value=False),
    ) as mock_send:
        async with get_session(engine) as session:
            with pytest.raises(EmailError) as excinfo:
                await generate_email_verification_code(
                    session, user1_id, require_delivery=True
                )
    assert excinfo.value.args[0] == ErrorCode.EmailSendFailed
    mock_send.assert_awaited_once()

    async with get_session(engine) as session:
        result = await session.exec(select(User).where(User.id == user1_id))
        assert result.one().email_verification_code
        stmt = select(SystemLog).where(
            SystemLog.event_code == SystemLogEventCode.EmailVerificationSendFailed
        )
        assert len((await session.exec(stmt)).all()) >= 1

    await engine.dispose()
