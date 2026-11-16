"""Tests for manual user-status management (set_user_manual_status, compute_user_status)."""

from datetime import datetime, timezone
import unittest

from sqlmodel import SQLModel, select

import txwtf.core
from txwtf.core import (
    gen_secret,
    register_user,
    compute_user_status,
    set_user_manual_status,
)
from txwtf.core.db import get_engine, init_db, get_session
from txwtf.core.defaults import DEFAULT_JWT_ALGORITHM
from txwtf.core.model import User, UserStatus

from tests.test_core import FakeRequest


class TestUserManualStatus(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._engine = get_engine("sqlite+aiosqlite://")
        await init_db(self._engine)
        self._jwt_secret = gen_secret()
        self._jwt_algorithm = DEFAULT_JWT_ALGORITHM

    async def asyncTearDown(self):
        async with self._engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.drop_all)

    async def _make_user(self) -> User:
        async with get_session(self._engine) as session:
            await register_user(
                session,
                "alice",
                "asDf1234#!1",
                "asDf1234#!1",
                "Alice",
                "alice@example.com",
                FakeRequest(
                    referrer="x",
                    user_agent="x",
                    endpoint="/x",
                    remote_addr="127.0.0.1",
                    headers={},
                ),
                datetime.now(timezone.utc),
            )
            user = (await session.exec(select(User))).first()
            return user

    async def test_online_clears_manual_status(self):
        """Passing 'online' is treated as clearing the manual override."""
        user = await self._make_user()
        async with get_session(self._engine) as session:
            user = await txwtf.core.get_user(session, user.id)
            # First set a manual override
            await set_user_manual_status(session, user, UserStatus.DND.value)
            user = await txwtf.core.get_user(session, user.id)
            self.assertEqual(user.manual_status, UserStatus.DND.value)

            # Now ask to go back online
            await set_user_manual_status(session, user, UserStatus.ONLINE.value)
            user = await txwtf.core.get_user(session, user.id)
            self.assertIsNone(user.manual_status)

    async def test_away_is_valid_manual_status(self):
        """Users can manually set themselves to AWAY."""
        user = await self._make_user()
        async with get_session(self._engine) as session:
            user = await txwtf.core.get_user(session, user.id)
            new_status = await set_user_manual_status(
                session, user, UserStatus.AWAY.value
            )
            user = await txwtf.core.get_user(session, user.id)
            self.assertEqual(user.manual_status, UserStatus.AWAY.value)
            # compute_user_status should honor the manual AWAY
            self.assertEqual(new_status, UserStatus.AWAY.value)

    async def test_offline_is_valid_manual_status(self):
        """Users can manually set themselves to OFFLINE."""
        user = await self._make_user()
        async with get_session(self._engine) as session:
            user = await txwtf.core.get_user(session, user.id)
            new_status = await set_user_manual_status(
                session, user, UserStatus.OFFLINE.value
            )
            self.assertEqual(new_status, UserStatus.OFFLINE.value)

    async def test_busy_and_dnd_still_valid(self):
        """Regression: existing BUSY / DND / INVISIBLE / None remain valid."""
        user = await self._make_user()
        async with get_session(self._engine) as session:
            user = await txwtf.core.get_user(session, user.id)
            for s in (
                UserStatus.BUSY.value,
                UserStatus.DND.value,
                UserStatus.INVISIBLE.value,
                None,
            ):
                await set_user_manual_status(session, user, s)
                user = await txwtf.core.get_user(session, user.id)
                self.assertEqual(user.manual_status, s)

    async def test_garbage_status_still_rejected(self):
        """Unknown status strings still raise ValueError."""
        user = await self._make_user()
        async with get_session(self._engine) as session:
            user = await txwtf.core.get_user(session, user.id)
            with self.assertRaises(ValueError):
                await set_user_manual_status(session, user, "definitely-not-a-status")

    async def test_compute_user_status_honors_manual_away(self):
        """compute_user_status returns manual AWAY regardless of session activity."""
        user = await self._make_user()
        async with get_session(self._engine) as session:
            user = await txwtf.core.get_user(session, user.id)
            user.manual_status = UserStatus.AWAY.value
            session.add(user)
            await session.commit()
            await session.refresh(user)
            status = await compute_user_status(session, user)
            self.assertEqual(status, UserStatus.AWAY.value)

    async def test_compute_user_status_honors_manual_offline(self):
        """compute_user_status returns manual OFFLINE even when other signals would say ONLINE."""
        user = await self._make_user()
        async with get_session(self._engine) as session:
            user = await txwtf.core.get_user(session, user.id)
            user.manual_status = UserStatus.OFFLINE.value
            user.last_activity = datetime.now(timezone.utc)
            session.add(user)
            await session.commit()
            await session.refresh(user)
            status = await compute_user_status(session, user)
            self.assertEqual(status, UserStatus.OFFLINE.value)


if __name__ == "__main__":
    unittest.main()
