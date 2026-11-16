"""
Tests for the txwtf.core.invites module.

Tests invite code functionality including:
- Creating invite codes
- Validating invite codes
- Using invite codes during registration
- Optional mode (invite codes work but not required)
"""

import unittest
from datetime import datetime, timedelta, timezone

import email_validator
from sqlmodel import SQLModel, select

from txwtf.core.db import get_engine, init_db, get_session
from txwtf.core.model import User, InviteCode, InviteCodeUse
from txwtf.core.codes import ErrorCode
from txwtf.core.invites import (
    create_invite_code,
    validate_invite_code,
    use_invite_code,
    is_invite_only_mode,
    set_invite_only_mode,
    get_invite_code,
    invalidate_invite_code,
)
from txwtf.core import (
    register_user,
    gen_secret,
    RegistrationError,
)

# Turn off DNS validation for tests
email_validator.TEST_ENVIRONMENT = True


class FakeRequest:
    """Fake HTTP request for testing."""

    def __init__(self):
        self.referrer = "localhost"
        self.user_agent = "test-agent"
        self.endpoint = "/register"
        self.remote_addr = "127.0.0.1"
        self.headers = {"X-Forwarded-For": "192.168.0.1"}


class TestInviteCode(unittest.IsolatedAsyncioTestCase):
    """Test cases for invite code functionality."""

    async def asyncSetUp(self):
        self._engine = get_engine("sqlite+aiosqlite://")
        await init_db(self._engine)

    async def asyncTearDown(self):
        async with self._engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.drop_all)

    async def _create_user(self, session, username, email):
        """Helper to create a user without invite code."""
        # Disable invite-only mode first
        from txwtf.core import set_setting

        await set_setting(session, "registration", "invite_only", "false")
        await session.commit()

        return await register_user(
            session,
            username=username,
            password="TestP@ss123!",
            verify_password="TestP@ss123!",
            name=f"Test User {username}",
            email=email,
            request=FakeRequest(),
        )

    async def test_create_invite_code(self):
        """Test creating a new invite code."""
        async with get_session(self._engine) as session:
            # Create a user first
            user = await self._create_user(session, "creator1", "creator1@test.tx.wtf")

            # Create an invite code
            invite = await create_invite_code(
                session, creator_user_id=user.id, max_uses=5, note="Test invite"
            )

            self.assertIsNotNone(invite)
            self.assertIsNotNone(invite.code)
            self.assertEqual(len(invite.code), 16)
            self.assertEqual(invite.creator_user_id, user.id)
            self.assertEqual(invite.max_uses, 5)
            self.assertEqual(invite.note, "Test invite")
            self.assertTrue(invite.is_active)
            self.assertEqual(invite.use_count, 0)

    async def test_validate_invite_code_valid(self):
        """Test validating a valid invite code."""
        async with get_session(self._engine) as session:
            user = await self._create_user(session, "creator2", "creator2@test.tx.wtf")
            invite = await create_invite_code(session, creator_user_id=user.id)

            is_valid, error = await validate_invite_code(session, invite.code)

            self.assertTrue(is_valid)
            self.assertIsNone(error)

    async def test_validate_invite_code_invalid(self):
        """Test validating an invalid invite code."""
        async with get_session(self._engine) as session:
            is_valid, error = await validate_invite_code(session, "INVALID-CODE-123")

            self.assertFalse(is_valid)
            self.assertEqual(error, "Invalid invite code")

    async def test_validate_invite_code_expired(self):
        """Test validating an expired invite code."""
        async with get_session(self._engine) as session:
            user = await self._create_user(session, "creator3", "creator3@test.tx.wtf")

            # Create an already expired invite
            invite = await create_invite_code(
                session,
                creator_user_id=user.id,
                expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
            )

            is_valid, error = await validate_invite_code(session, invite.code)

            self.assertFalse(is_valid)
            self.assertEqual(error, "Invite code has expired")

    async def test_validate_invite_code_max_uses_reached(self):
        """Test validating an invite code that has reached max uses."""
        async with get_session(self._engine) as session:
            user = await self._create_user(session, "creator4", "creator4@test.tx.wtf")

            # Create invite with max_uses=1
            invite = await create_invite_code(
                session, creator_user_id=user.id, max_uses=1
            )

            # Simulate it being used
            invite.use_count = 1
            await session.commit()

            is_valid, error = await validate_invite_code(session, invite.code)

            self.assertFalse(is_valid)
            self.assertEqual(error, "Invite code has reached maximum uses")


class TestInviteCodeRegistration(unittest.IsolatedAsyncioTestCase):
    """Test cases for invite code usage during registration."""

    async def asyncSetUp(self):
        self._engine = get_engine("sqlite+aiosqlite://")
        await init_db(self._engine)

    async def asyncTearDown(self):
        async with self._engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.drop_all)

    async def _setup_invite_mode(self, session, enabled: bool):
        """Helper to set invite-only mode."""
        from txwtf.core import set_setting

        await set_setting(
            session, "registration", "invite_only", "true" if enabled else "false"
        )
        await session.commit()

    async def _create_user_without_invite(self, session, username, email):
        """Create a user with invite mode disabled."""
        await self._setup_invite_mode(session, False)
        return await register_user(
            session,
            username=username,
            password="TestP@ss123!",
            verify_password="TestP@ss123!",
            name=f"Test User {username}",
            email=email,
            request=FakeRequest(),
        )

    async def test_register_with_invite_required_success(self):
        """Test registration with a valid invite code when required."""
        async with get_session(self._engine) as session:
            # Create the first user (admin)
            admin = await self._create_user_without_invite(
                session, "admin1", "admin1@test.tx.wtf"
            )

            # Create an invite code
            invite = await create_invite_code(session, creator_user_id=admin.id)

            # Enable invite-only mode
            await self._setup_invite_mode(session, True)

            # Register new user with invite code
            new_user = await register_user(
                session,
                username="invited_user1",
                password="NewP@ss123!",
                verify_password="NewP@ss123!",
                name="Invited User",
                email="invited1@test.tx.wtf",
                request=FakeRequest(),
                invite_code=invite.code,
            )

            self.assertIsNotNone(new_user)
            self.assertEqual(new_user.username, "invited_user1")

            # Verify invite code was used
            await session.refresh(invite)
            self.assertEqual(invite.use_count, 1)

    async def test_register_with_invite_required_no_code(self):
        """Test registration without invite code when required."""
        async with get_session(self._engine) as session:
            # Create admin and enable invite mode
            await self._create_user_without_invite(
                session, "admin2", "admin2@test.tx.wtf"
            )
            await self._setup_invite_mode(session, True)

            # Try to register without invite code
            with self.assertRaises(RegistrationError) as context:
                await register_user(
                    session,
                    username="no_invite_user",
                    password="TestP@ss123!",
                    verify_password="TestP@ss123!",
                    name="No Invite User",
                    email="noinvite@test.tx.wtf",
                    request=FakeRequest(),
                )

            error_code, _ = context.exception.args
            self.assertEqual(error_code, ErrorCode.InviteRequired)

    async def test_register_with_invite_required_invalid_code(self):
        """Test registration with invalid invite code when required."""
        async with get_session(self._engine) as session:
            # Create admin and enable invite mode
            await self._create_user_without_invite(
                session, "admin3", "admin3@test.tx.wtf"
            )
            await self._setup_invite_mode(session, True)

            # Try to register with invalid invite code
            with self.assertRaises(RegistrationError) as context:
                await register_user(
                    session,
                    username="bad_invite_user",
                    password="TestP@ss123!",
                    verify_password="TestP@ss123!",
                    name="Bad Invite User",
                    email="badinvite@test.tx.wtf",
                    request=FakeRequest(),
                    invite_code="INVALID-CODE",
                )

            error_code, _ = context.exception.args
            self.assertEqual(error_code, ErrorCode.InvalidInviteCode)

    async def test_register_optional_mode_no_code(self):
        """Test registration without invite code when codes are optional."""
        async with get_session(self._engine) as session:
            # Create admin, keep invite mode disabled (optional)
            await self._create_user_without_invite(
                session, "admin4", "admin4@test.tx.wtf"
            )
            await self._setup_invite_mode(session, False)

            # Register without invite code - should succeed
            new_user = await register_user(
                session,
                username="optional_no_code",
                password="TestP@ss123!",
                verify_password="TestP@ss123!",
                name="Optional No Code User",
                email="optnocode@test.tx.wtf",
                request=FakeRequest(),
            )

            self.assertIsNotNone(new_user)
            self.assertEqual(new_user.username, "optional_no_code")

    async def test_register_optional_mode_with_valid_code(self):
        """Test registration with valid invite code when codes are optional."""
        async with get_session(self._engine) as session:
            # Create admin
            admin = await self._create_user_without_invite(
                session, "admin5", "admin5@test.tx.wtf"
            )

            # Create invite code
            invite = await create_invite_code(session, creator_user_id=admin.id)

            # Keep invite mode disabled (optional)
            await self._setup_invite_mode(session, False)

            # Register with invite code - should succeed and record usage
            new_user = await register_user(
                session,
                username="optional_with_code",
                password="TestP@ss123!",
                verify_password="TestP@ss123!",
                name="Optional With Code User",
                email="optwithcode@test.tx.wtf",
                request=FakeRequest(),
                invite_code=invite.code,
            )

            self.assertIsNotNone(new_user)
            self.assertEqual(new_user.username, "optional_with_code")

            # Verify invite code was used
            await session.refresh(invite)
            self.assertEqual(invite.use_count, 1)

            # Verify user has invite reference
            await session.refresh(new_user)
            self.assertEqual(new_user.invited_by_code_id, invite.id)
            self.assertEqual(new_user.invited_by, admin.id)

    async def test_register_optional_mode_with_invalid_code(self):
        """Test registration with invalid invite code when codes are optional.

        Even in optional mode, if a code is provided it should be validated.
        Invalid codes should be rejected.
        """
        async with get_session(self._engine) as session:
            # Create admin
            await self._create_user_without_invite(
                session, "admin6", "admin6@test.tx.wtf"
            )

            # Keep invite mode disabled (optional)
            await self._setup_invite_mode(session, False)

            # Try to register with invalid invite code
            with self.assertRaises(RegistrationError) as context:
                await register_user(
                    session,
                    username="optional_bad_code",
                    password="TestP@ss123!",
                    verify_password="TestP@ss123!",
                    name="Optional Bad Code User",
                    email="optbadcode@test.tx.wtf",
                    request=FakeRequest(),
                    invite_code="INVALID-CODE",
                )

            error_code, _ = context.exception.args
            self.assertEqual(error_code, ErrorCode.InvalidInviteCode)

    async def test_register_optional_mode_with_expired_code(self):
        """Test registration with expired invite code when codes are optional."""
        async with get_session(self._engine) as session:
            # Create admin
            admin = await self._create_user_without_invite(
                session, "admin7", "admin7@test.tx.wtf"
            )

            # Create expired invite code
            invite = await create_invite_code(
                session,
                creator_user_id=admin.id,
                expires_at=datetime.now(timezone.utc) - timedelta(hours=1),
            )

            # Keep invite mode disabled (optional)
            await self._setup_invite_mode(session, False)

            # Try to register with expired invite code
            with self.assertRaises(RegistrationError) as context:
                await register_user(
                    session,
                    username="optional_expired_code",
                    password="TestP@ss123!",
                    verify_password="TestP@ss123!",
                    name="Optional Expired Code User",
                    email="optexpired@test.tx.wtf",
                    request=FakeRequest(),
                    invite_code=invite.code,
                )

            error_code, _ = context.exception.args
            self.assertEqual(error_code, ErrorCode.InvalidInviteCode)

    async def test_register_optional_mode_with_maxed_code(self):
        """Test registration with maxed-out invite code when codes are optional."""
        async with get_session(self._engine) as session:
            # Create admin
            admin = await self._create_user_without_invite(
                session, "admin8", "admin8@test.tx.wtf"
            )

            # Create invite code with max_uses=1 that's already been used
            invite = await create_invite_code(
                session, creator_user_id=admin.id, max_uses=1
            )
            invite.use_count = 1
            await session.commit()

            # Keep invite mode disabled (optional)
            await self._setup_invite_mode(session, False)

            # Try to register with maxed-out invite code
            with self.assertRaises(RegistrationError) as context:
                await register_user(
                    session,
                    username="optional_maxed_code",
                    password="TestP@ss123!",
                    verify_password="TestP@ss123!",
                    name="Optional Maxed Code User",
                    email="optmaxed@test.tx.wtf",
                    request=FakeRequest(),
                    invite_code=invite.code,
                )

            error_code, _ = context.exception.args
            self.assertEqual(error_code, ErrorCode.InvalidInviteCode)


if __name__ == "__main__":
    unittest.main()
