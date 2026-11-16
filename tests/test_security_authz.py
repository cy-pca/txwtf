"""
Anti-regression security tests for core authorization / settings hardening.

These tests are audit proofs: each exercises the ATTACKER PATH and asserts it
is BLOCKED, and (where useful) that the LEGITIMATE path still works. Each test
is designed so that REVERTING the corresponding fix in
``txwtf/core/__init__.py`` makes the test FAIL.

Harness: mirrors ``tests/test_core.py`` -- ``unittest.IsolatedAsyncioTestCase``
with an in-memory ``sqlite+aiosqlite://`` engine created in ``asyncSetUp`` via
``get_engine`` + ``init_db``. Users/groups/permissions are seeded exactly like
test_core (``register_user`` + ``gen_user``, ``create_group``,
``add_group_permission``, ``add_user_to_group``), and a session is "bound" to a
principal via ``get_session(engine, user_id)`` / ``set_session_user``.

Security findings proven (see SECURITY_REVIEW.md):

- Finding #7  (Fail-open authorization default): ``authorize_database_session``
  is now fail-closed. Proven by:
    * ``test_authz_no_user_bound_is_denied`` -- a session with NO bound user
      (raw session with no ``__user_id`` attr, and a ``None`` user) is DENIED
      (previously fail-open ``return``).
    * ``test_authz_non_admin_without_permission_denied`` -- a non-admin user
      lacking the permission is denied a permissioned op.
    * ``test_authz_zero_groups_fail_open_removed`` -- a normal (non-admin) user
      is NO LONGER granted root merely because no/only-configured groups exist
      while real users are present (removed ``zero-groups => root``).
    * ``test_authz_system_principal_allowed`` -- system principal id 0 is still
      allowed (internal/root).
    * ``test_authz_is_admin_user_allowed`` -- an ``is_admin=True`` user is
      allowed (the previously-ignored ``is_admin`` grant is honored).
    * ``test_authz_bootstrap_window_still_grants_when_uninitialized`` -- the
      one-time bootstrap (no groups AND no real users) still grants, proving we
      did not over-restrict genuine first-run setup.

- Finding #7  (magic ``user_id == 1`` root backdoor REMOVED):
    * ``test_authz_user_id_one_is_not_root_backdoor`` -- user id 1 with no admin
      flag and no permissions is NOT root (previously ``user_id == 1`` returned
      root unconditionally).

- Finding #15 (Dual admin model): ``set_user_admin`` requires
  ``current_user.is_admin``.
    * ``test_set_user_admin_requires_admin_caller`` -- a genuinely non-admin
      caller is denied (PermissionError); an admin caller succeeds.

- Finding #8  (System-settings secrets owner-tier readable): SECRET system
  settings require the top-tier ``SettingRead``.
    * ``test_secret_system_setting_hidden_from_owner_tier`` -- an owner-tier
      user CANNOT read a SECRET system setting and it is excluded from
      ``list_setting``, but the SAME user CAN read a NON-secret system setting,
      and an internal read (``check_ownership=False`` -- the fed_search path)
      succeeds regardless.
"""

import unittest
import uuid
from datetime import datetime, timezone

from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

import txwtf.core
from txwtf.core import (
    gen_secret,
    gen_user,
    register_user,
    create_group,
    add_group_permission,
    add_user_to_group,
    set_session_user,
    authorize_database_session,
    get_setting_record,
    list_setting,
    set_setting,
    set_user_admin,
    _is_secret_setting_var,
)
from txwtf.core.db import get_engine, init_db, get_session
from txwtf.core.codes import PermissionCode
from txwtf.core.errors import TXWTFError, PermissionError
from txwtf.core.model import User
from txwtf.core.defaults import DEFAULT_JWT_ALGORITHM


class FakeRequest(object):
    def __init__(self, **kwargs):
        self.referrer = kwargs["referrer"]
        self.user_agent = kwargs["user_agent"]
        self.endpoint = kwargs["endpoint"]
        self.remote_addr = kwargs["remote_addr"]
        self.headers = kwargs["headers"]


def _request():
    return FakeRequest(
        referrer="localhost",
        user_agent="mozkilla 420.69",
        endpoint="/register",
        remote_addr="127.0.0.1",
        headers={"X-Forwarded-For": "192.168.0.1"},
    )


class TestSecurityAuthz(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Mirror tests/test_core.py: a fresh in-memory async sqlite engine per
        # test with the schema initialized. No system-user row is seeded (id 0
        # is treated as root by code, not by a table row), matching test_core.
        self._engine = get_engine("sqlite+aiosqlite://")
        await init_db(self._engine)
        self._jwt_secret = gen_secret()
        self._jwt_algorithm = DEFAULT_JWT_ALGORITHM

    async def asyncTearDown(self):
        async with self._engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.drop_all)

    # -- seeding helpers -----------------------------------------------------

    async def _register(self, session, cur_time=None):
        """Register a real user via the same path test_core uses."""
        if cur_time is None:
            cur_time = datetime.now(timezone.utc)
        fake = gen_user()
        return await register_user(
            session,
            fake.username,
            fake.password,
            fake.password,
            fake.name,
            fake.email,
            _request(),
            cur_time,
        )

    async def _insert_user(self, session, is_admin=False, user_id=None):
        """Insert a User row directly (bypassing register_user).

        Used to construct principals that register_user cannot produce: a
        non-admin user with id == 1, and a real user that belongs to NO group.
        """
        suffix = uuid.uuid4().hex[:12]
        user = User(
            username="u_" + suffix,
            email="u_{}@tx.wtf".format(suffix),
            password="x",
            name="u " + suffix,
            is_admin=is_admin,
        )
        if user_id is not None:
            user.id = user_id
        session.add(user)
        await session.commit()
        await session.refresh(user)
        return user

    # ------------------------------------------------------------------ #
    # Finding #7 -- fail-closed authorization
    # ------------------------------------------------------------------ #

    async def test_authz_no_user_bound_is_denied(self):
        """FAIL-CLOSED: a session with no bound user is DENIED.

        Attacker path: reach ``authorize_database_session`` on a session that
        was never bound to a principal. The pre-fix code returned (fail-open)
        when ``__user_id`` was absent; the fix raises AccessDenied. Reverting
        the fix makes both assertions below fail (no exception raised).
        """
        # (a) A raw session that never had a user bound: no __user_id attribute.
        async with AsyncSession(self._engine) as raw_session:
            ex = None
            try:
                await authorize_database_session(raw_session, PermissionCode.GroupsRead)
            except TXWTFError as e:
                ex = e
            self.assertIsInstance(ex, PermissionError)
            code, msg = ex.args
            self.assertEqual(code, txwtf.core.ErrorCode.AccessDenied)
            self.assertIn("no user", msg.lower())

        # (b) An explicitly None-bound session (get_session(engine, None)). On
        # this empty DB the pre-fix code would fall through to the zero-groups
        # fail-open and return; the fix denies immediately.
        ex = None
        try:
            async with get_session(self._engine, None) as session:
                await authorize_database_session(session, PermissionCode.GroupsRead)
        except TXWTFError as e:
            ex = e
        self.assertIsInstance(ex, PermissionError)
        self.assertEqual(ex.args[0], txwtf.core.ErrorCode.AccessDenied)
        self.assertIn("no user", ex.args[1].lower())

    async def test_authz_non_admin_without_permission_denied(self):
        """A non-admin user WITHOUT the needed permission is denied.

        Seed: a bootstrap admin (id 1, becomes the instance super-admin so the
        test user below is genuinely non-admin), a group, and a normal user in
        that group with an UNRELATED permission only. The user must not be able
        to perform a GroupsRead op it was never granted.
        """
        cur_time = datetime.now(timezone.utc)
        async with get_session(self._engine) as session:  # root/system session
            await self._register(session, cur_time)  # bootstrap admin (id 1)
            user = await self._register(session, cur_time)  # non-admin (id 2)
            self.assertFalse(user.is_admin)

            group = await create_group(session, "authz-normal")
            await add_user_to_group(session, group.id, user.id)
            # Grant something UNRELATED to GroupsRead.
            await add_group_permission(session, group.id, [PermissionCode.GroupCreate])

        ex = None
        try:
            async with get_session(self._engine, user.id) as session2:
                await authorize_database_session(session2, PermissionCode.GroupsRead)
        except TXWTFError as e:
            ex = e
        self.assertIsInstance(ex, PermissionError)
        self.assertEqual(ex.args[0], txwtf.core.ErrorCode.AccessDenied)

        # LEGITIMATE path: the permission it WAS granted still works.
        ex = None
        try:
            async with get_session(self._engine, user.id) as session2:
                await authorize_database_session(session2, PermissionCode.GroupCreate)
        except TXWTFError as e:
            ex = e
        self.assertIsNone(ex)

    async def test_authz_zero_groups_fail_open_removed(self):
        """Removed ``zero-groups => root`` fail-open no longer grants root.

        The pre-fix gate was ``if len(groups) == 0: return`` -- any bound user
        became root while no groups were configured. The fix additionally
        requires ``_real_user_count == 0`` (a genuinely uninitialized instance).

        Attacker path: a real, non-admin user exists but NO group is configured
        yet. Inserted directly (register_user would create the admin group for
        id 1 and add users to the default group), so groups == 0 while a real
        user is present. Pre-fix: GroupsRead granted (root). Fix: DENIED.
        """
        async with get_session(self._engine) as session:
            user = await self._insert_user(session, is_admin=False)
            self.assertFalse(user.is_admin)

        ex = None
        try:
            async with get_session(self._engine, user.id) as session2:
                await authorize_database_session(session2, PermissionCode.GroupsRead)
        except TXWTFError as e:
            ex = e
        self.assertIsInstance(ex, PermissionError)
        self.assertEqual(ex.args[0], txwtf.core.ErrorCode.AccessDenied)

        # Also the literal task scenario: create a user + a group, and assert
        # the (non-admin) user still cannot perform an admin op.
        async with get_session(self._engine) as session:
            await create_group(session, "authz-zg")
        ex = None
        try:
            async with get_session(self._engine, user.id) as session2:
                await authorize_database_session(session2, PermissionCode.GroupsRead)
        except TXWTFError as e:
            ex = e
        self.assertIsInstance(ex, PermissionError)
        self.assertEqual(ex.args[0], txwtf.core.ErrorCode.AccessDenied)

    async def test_authz_system_principal_allowed(self):
        """System principal id 0 IS still allowed (internal/root).

        Guards against an over-correction that would break trusted internal
        callers using ``get_session(engine)`` (default user 0).
        """
        async with get_session(self._engine) as session:
            await create_group(session, "authz-sys")

        ex = None
        try:
            async with get_session(self._engine, 0) as session2:
                await authorize_database_session(session2, PermissionCode.GroupsRead)
        except TXWTFError as e:
            ex = e
        self.assertIsNone(ex)

    async def test_authz_is_admin_user_allowed(self):
        """An ``is_admin=True`` user IS allowed even without group permissions.

        The pre-fix code had a ``# TODO: use __is_admin flag`` and NEVER
        consulted ``is_admin``; with groups present it would deny an is_admin
        user that has no group perms. The fix honors the flag. Reverting the
        is_admin grant makes this assertion fail (the op would be denied).
        """
        async with get_session(self._engine) as session:
            # Groups present + a real user present so we are past the bootstrap
            # window; the ONLY thing that can grant the admin user is the
            # is_admin flag.
            await create_group(session, "authz-admin")
            admin = await self._insert_user(session, is_admin=True)

        ex = None
        try:
            async with get_session(self._engine, admin.id) as session2:
                await authorize_database_session(session2, PermissionCode.GroupsRead)
        except TXWTFError as e:
            ex = e
        self.assertIsNone(ex)

    async def test_authz_bootstrap_window_still_grants_when_uninitialized(self):
        """One-time bootstrap still grants on a genuinely uninitialized instance.

        With NO groups and NO real users, an arbitrary bound principal is still
        granted so genuine first-run setup works. Proves the fail-closed change
        did not break the legitimate bootstrap path.
        """
        ex = None
        try:
            async with get_session(self._engine, 31337) as session:
                await authorize_database_session(session, PermissionCode.GroupsRead)
        except TXWTFError as e:
            ex = e
        self.assertIsNone(ex)

    async def test_authz_user_id_one_is_not_root_backdoor(self):
        """Finding #7: magic ``user_id == 1`` backdoor REMOVED.

        Attacker path: hold/forge a session bound to user id 1 that has no admin
        flag and no permissions. The pre-fix code returned root for
        ``user_id == 1`` unconditionally. The fix treats id 1 as an ordinary
        principal, so with the instance initialized (a group + a real user
        exist) the op is DENIED. Reverting the fix makes this fail (allowed).
        """
        async with get_session(self._engine) as session:
            # Directly insert a NON-admin user with id == 1 (register_user would
            # bootstrap id 1 as super-admin, which is not what we want to test).
            user1 = await self._insert_user(session, is_admin=False, user_id=1)
            self.assertEqual(user1.id, 1)
            self.assertFalse(user1.is_admin)
            await create_group(session, "authz-id1")

        ex = None
        try:
            async with get_session(self._engine, 1) as session2:
                await authorize_database_session(session2, PermissionCode.GroupsRead)
        except TXWTFError as e:
            ex = e
        self.assertIsInstance(ex, PermissionError)
        self.assertEqual(ex.args[0], txwtf.core.ErrorCode.AccessDenied)

    # ------------------------------------------------------------------ #
    # Finding #15 -- dual admin model (set_user_admin requires is_admin)
    # ------------------------------------------------------------------ #

    async def test_set_user_admin_requires_admin_caller(self):
        """Finding #15: ``set_user_admin`` requires ``current_user.is_admin``.

        A genuinely non-admin caller must be denied; an admin caller succeeds.
        A throwaway bootstrap admin is registered FIRST (the genuine id-1 user
        becomes the super-admin) so the acting user is truly non-admin -- see
        test_core.test_set_user_admin_requires_admin.
        """
        cur_time = datetime.now(timezone.utc)
        async with get_session(self._engine) as session:
            # Bootstrap super-admin (id 1) so the users below are non-admin.
            await self._register(session, cur_time)
            attacker = await self._register(session, cur_time)  # non-admin
            victim = await self._register(session, cur_time)
            self.assertFalse(attacker.is_admin)

            # Attacker path: non-admin tries to promote another user -> denied.
            set_session_user(session, attacker.id)
            with self.assertRaises(PermissionError):
                await set_user_admin(session, victim.id, True, _request(), cur_time)

            # Ensure the victim was NOT promoted by the failed attempt.
            refreshed = await session.get(User, victim.id)
            self.assertFalse(refreshed.is_admin)

            # LEGITIMATE path: a real admin can promote.
            admin = await self._insert_user(session, is_admin=True)
            set_session_user(session, admin.id)
            updated = await set_user_admin(
                session, victim.id, True, _request(), cur_time
            )
            self.assertTrue(updated.is_admin)

    # ------------------------------------------------------------------ #
    # Finding #8 -- secret system settings require top-tier SettingRead
    # ------------------------------------------------------------------ #

    async def test_secret_system_setting_hidden_from_owner_tier(self):
        """Finding #8: SECRET system settings are not owner/group-tier readable.

        Seed (as system/root): a SECRET system setting
        ``federation.signing_private_pem`` and a NON-secret sibling
        ``federation.enabled`` and a NON-secret top-level ``site_title`` --
        all unowned (user_id IS NULL) system settings.

        An owner-tier user (holding only ``SettingReadAsOwner`` /
        ``SettingListAsOwner``) must:
          * be DENIED reading the secret,
          * NOT see the secret in ``list_setting``,
          * still be able to read the NON-secret system setting,
        while an internal read (``check_ownership=False`` -- the fed_search
        path) returns the secret regardless. Reverting the secret-tier gate
        makes the owner read + list assertions fail (secret leaks).
        """
        # Sanity: the marker helper classifies the var as secret / non-secret.
        self.assertTrue(_is_secret_setting_var("signing_private_pem"))
        self.assertFalse(_is_secret_setting_var("enabled"))
        self.assertFalse(_is_secret_setting_var("site_title"))

        pem = "-----BEGIN PRIVATE KEY-----\nSUPERSECRET\n-----END PRIVATE KEY-----"
        cur_time = datetime.now(timezone.utc)

        async with get_session(self._engine) as session:  # root/system (user 0)
            # Bootstrap admin (id 1) so the owner-tier user is non-admin and the
            # instance is initialized (past the bootstrap window).
            await self._register(session, cur_time)
            owner = await self._register(session, cur_time)
            self.assertFalse(owner.is_admin)

            # Seed unowned SYSTEM settings as root (user 0 -> can_set_all, so
            # these stay user_id IS NULL / unowned system settings).
            await set_setting(session, "federation", "signing_private_pem", pem)
            await set_setting(session, "federation", "enabled", "1")
            await set_setting(session, "site_title", "My Cool Site")

            # Give the owner-tier user only the AsOwner settings permissions.
            group = await create_group(session, "settings-owner")
            await add_user_to_group(session, group.id, owner.id)
            await add_group_permission(
                session,
                group.id,
                [
                    PermissionCode.SettingReadAsOwner,
                    PermissionCode.SettingListAsOwner,
                ],
            )

            # Confirm the seeded settings are unowned system settings.
            fed = await get_setting_record(session, "federation", check_ownership=False)
            secret_rec = await get_setting_record(
                session, "federation", "signing_private_pem", check_ownership=False
            )
            self.assertIsNone(secret_rec.user_id)
            self.assertEqual(secret_rec.val, pem)

        # ATTACKER PATH: owner-tier user tries to read the SECRET -> DENIED.
        async with get_session(self._engine, owner.id) as osession:
            ex = None
            try:
                await get_setting_record(osession, "federation", "signing_private_pem")
            except TXWTFError as e:
                ex = e
            self.assertIsInstance(ex, PermissionError)
            self.assertEqual(ex.args[0], txwtf.core.ErrorCode.AccessDenied)

            # The secret is NOT in the owner-tier listing, but the non-secret
            # sibling IS -- proving filtering, not blanket emptiness.
            children = await list_setting(osession, "federation")
            self.assertNotIn("signing_private_pem", children)
            self.assertIn("enabled", children)

            # LEGITIMATE path: the SAME user CAN read a NON-secret system setting.
            site_rec = await get_setting_record(osession, "site_title")
            self.assertEqual(site_rec.val, "My Cool Site")

            # Internal read (fed_search path) bypasses the tier gate and returns
            # the secret regardless of the owner-tier session.
            internal = await get_setting_record(
                osession, "federation", "signing_private_pem", check_ownership=False
            )
            self.assertEqual(internal.val, pem)


if __name__ == "__main__":
    unittest.main()
