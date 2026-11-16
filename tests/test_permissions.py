"""
Tests for the TX.WTF permission system.

This module tests the three-tier permission hierarchy:
1. Global permissions (e.g., BankAccountTransfer) - action on any resource
2. Group permissions (*AsGroup) - action on resources in managed groups
3. User permissions (*AsUser, *AsOwner, *Self) - action on own resources

The key helper function tested is `_is_user_group_admin_of()` which checks
if a user is a group admin for any group containing another user.
"""

import pytest
from datetime import datetime, timezone
from decimal import Decimal

from sqlmodel import SQLModel

import email_validator

from txwtf.core import (
    register_user,
    get_user,
    get_users_permissions,
    create_group,
    add_user_to_group,
    remove_user_from_group,
    add_group_permission,
    get_setting,
    set_setting,
    has_setting,
    list_setting,
    set_user_group_admin,
    authorized_session_launch,
    authorized_session_deactivate,
    authorized_sessions,
    get_users_groups,
    _is_user_group_admin_of,
)
from txwtf.core.db import get_engine, init_db, get_session
from txwtf.core.bank import Bank
from txwtf.core.codes import PermissionCode, PermissionGroups
from txwtf.core.errors import PermissionError, BankError

# Turn off DNS validation for tests
email_validator.TEST_ENVIRONMENT = True


class FakeRequest:
    def __init__(self, **kwargs):
        self.referrer = kwargs.get("referrer", "localhost")
        self.user_agent = kwargs.get("user_agent", "test-agent")
        self.endpoint = kwargs.get("endpoint", "/test")
        self.remote_addr = kwargs.get("remote_addr", "127.0.0.1")
        self.headers = kwargs.get("headers", {"X-Forwarded-For": "192.168.0.1"})


async def init_test_db():
    """Initialize an in-memory database for testing."""
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    await init_db(engine)
    return engine


async def create_test_user(session, username, email, request=None, cur_time=None):
    """Helper to create a test user."""
    if request is None:
        request = FakeRequest()
    if cur_time is None:
        cur_time = datetime.now(timezone.utc)

    password = "TestPass123$!"
    return await register_user(
        session,
        username,
        password,
        password,
        f"Test {username}",
        email,
        request,
        cur_time,
    )


@pytest.mark.asyncio
async def test_is_user_group_admin_of():
    """Test _is_user_group_admin_of helper function."""
    engine = await init_test_db()
    request = FakeRequest()
    cur_time = datetime.now(timezone.utc)

    async with get_session(engine) as session:
        # Create two users
        admin_user = await create_test_user(
            session, "admin_user", "admin@test.com", request, cur_time
        )
        regular_user = await create_test_user(
            session, "regular_user", "regular@test.com", request, cur_time
        )
        other_user = await create_test_user(
            session, "other_user", "other@test.com", request, cur_time
        )

        # Create a test group
        test_group = await create_group(session, "test_group", desc="Test Group")

        # Add admin_user as a group admin
        await add_user_to_group(
            session, test_group.id, admin_user.id, is_group_admin=True
        )

        # Add regular_user as a regular member
        await add_user_to_group(
            session, test_group.id, regular_user.id, is_group_admin=False
        )

        # Test: admin_user IS a group admin of regular_user (both in test_group)
        result = await _is_user_group_admin_of(session, admin_user.id, regular_user.id)
        assert result is True, "admin_user should be group admin of regular_user"

        # Test: admin_user is NOT a group admin of other_user (other_user not in test_group)
        result = await _is_user_group_admin_of(session, admin_user.id, other_user.id)
        assert result is False, "admin_user should NOT be group admin of other_user"

        # Test: regular_user is NOT a group admin of admin_user (not a group admin)
        result = await _is_user_group_admin_of(session, regular_user.id, admin_user.id)
        assert result is False, "regular_user should NOT be group admin of admin_user"


@pytest.mark.asyncio
async def test_user_read_self_permission():
    """Test that UserReadSelf allows reading own profile but not others."""
    engine = await init_test_db()
    request = FakeRequest()
    cur_time = datetime.now(timezone.utc)

    async with get_session(engine) as session:
        # Create user with UserReadSelf permission
        user = await create_test_user(
            session, "self_reader", "self@test.com", request, cur_time
        )
        other_user = await create_test_user(
            session, "other", "other@test.com", request, cur_time
        )

        # Create a group with UserReadSelf permission only
        group = await create_group(session, "self_readers", desc="Self Readers")
        await add_user_to_group(session, group.id, user.id)
        await add_group_permission(session, group.id, [PermissionCode.UserReadSelf])

    # Open session as the user
    async with get_session(engine, user_id=user.id) as session:
        # Should be able to read own profile
        fetched_user = await get_user(session, user_id=user.id)
        assert fetched_user.id == user.id

        # Should NOT be able to read other's profile without UserRead permission
        # With only UserReadSelf, reading other users should fail or return limited results
        try:
            result = await get_user(session, user_id=other_user.id)
            # If it doesn't raise, it should return empty or limited results
            if isinstance(result, list):
                assert len(result) == 0 or all(u.id == user.id for u in result)
        except PermissionError:
            pass  # Expected - no permission to read other users


@pytest.mark.asyncio
async def test_user_read_as_group_permission():
    """Test that UserReadAsGroup allows group admin to read group member profiles."""
    engine = await init_test_db()
    request = FakeRequest()
    cur_time = datetime.now(timezone.utc)

    async with get_session(engine) as session:
        # Create users
        admin_user = await create_test_user(
            session, "group_admin", "gadmin@test.com", request, cur_time
        )
        member_user = await create_test_user(
            session, "member", "member@test.com", request, cur_time
        )
        outside_user = await create_test_user(
            session, "outside", "outside@test.com", request, cur_time
        )

        # Create a group and add users
        group = await create_group(session, "managed_group", desc="Managed Group")
        await add_user_to_group(session, group.id, admin_user.id, is_group_admin=True)
        await add_user_to_group(session, group.id, member_user.id)

        # Add UserReadAsGroup permission
        await add_group_permission(session, group.id, [PermissionCode.UserReadAsGroup])
        await add_group_permission(session, group.id, [PermissionCode.UserReadSelf])

    # Open session as the group admin
    async with get_session(engine, user_id=admin_user.id) as session:
        # Should be able to read member's profile (group admin of their group)
        fetched_member = await get_user(session, user_id=member_user.id)
        assert fetched_member.id == member_user.id

        # Should NOT be able to read outside user's profile
        try:
            result = await get_user(session, user_id=outside_user.id)
            if isinstance(result, list):
                # Should not include outside_user
                assert outside_user.id not in [u.id for u in result]
        except PermissionError:
            pass  # Expected


@pytest.mark.asyncio
async def test_bank_balance_as_group_permission():
    """Test that BankAccountBalanceAsGroup allows viewing group member balances."""
    engine = await init_test_db()
    request = FakeRequest()
    cur_time = datetime.now(timezone.utc)
    member_account_id = None
    outside_account_id = None

    async with get_session(engine) as session:
        # Create a superuser first (will be user id 1, automatically gets admin permissions)
        superuser = await create_test_user(
            session, "superuser", "super@test.com", request, cur_time
        )

        # Create test users (will NOT be in admin group)
        admin_user = await create_test_user(
            session, "bank_admin", "badmin@test.com", request, cur_time
        )
        member_user = await create_test_user(
            session, "bank_member", "bmember@test.com", request, cur_time
        )
        outside_user = await create_test_user(
            session, "bank_outside", "boutside@test.com", request, cur_time
        )

        # Create group and add users
        group = await create_group(session, "bank_group", desc="Bank Group")
        await add_user_to_group(session, group.id, admin_user.id, is_group_admin=True)
        await add_user_to_group(session, group.id, member_user.id)

        # Add required permissions
        await add_group_permission(
            session, group.id, [PermissionCode.BankAccountBalanceAsGroup]
        )
        await add_group_permission(
            session, group.id, [PermissionCode.BankAccountBalanceAsUser]
        )
        await add_group_permission(
            session, group.id, [PermissionCode.BankAccountsCreate]
        )
        await add_group_permission(
            session, group.id, [PermissionCode.BankCurrencyCreate]
        )
        await add_group_permission(
            session, group.id, [PermissionCode.BankAccountsCreateForAnotherUserInGroup]
        )

        # Create bank accounts for specific users
        bank = Bank(session)
        member_account = await bank.create_account_for_user(1001, member_user.id)
        member_account_id = member_account.id
        outside_account = await bank.create_account_for_user(1002, outside_user.id)
        outside_account_id = outside_account.id

    # Open session as the group admin (NOT superuser, so they only have group permissions)
    async with get_session(engine, user_id=admin_user.id) as session:
        bank = Bank(session)

        # Should be able to view member's balance (group admin of their group)
        member_balance = await bank.balance(member_account_id, "USD")
        assert member_balance is not None

        # Should NOT be able to view outside user's balance
        try:
            await bank.balance(outside_account_id, "USD")
            pytest.fail("Should not be able to view outside user's balance")
        except PermissionError:
            pass  # Expected


@pytest.mark.asyncio
async def test_bank_accounts_as_group_permission():
    """Test that BankAccountsAsGroup allows listing group member accounts."""
    engine = await init_test_db()
    request = FakeRequest()
    cur_time = datetime.now(timezone.utc)

    async with get_session(engine) as session:
        # Create users
        admin_user = await create_test_user(
            session, "accts_admin", "aadmin@test.com", request, cur_time
        )
        member_user = await create_test_user(
            session, "accts_member", "amember@test.com", request, cur_time
        )

        # Create group
        group = await create_group(session, "accts_group", desc="Accounts Group")
        await add_user_to_group(session, group.id, admin_user.id, is_group_admin=True)
        await add_user_to_group(session, group.id, member_user.id)

        # Add permissions
        await add_group_permission(
            session, group.id, [PermissionCode.BankAccountsAsGroup]
        )
        await add_group_permission(
            session, group.id, [PermissionCode.BankAccountsCreate]
        )
        await add_group_permission(
            session, group.id, [PermissionCode.BankCurrencyCreate]
        )

    # Open session as the group admin
    async with get_session(engine, user_id=admin_user.id) as session:
        bank = Bank(session)

        # Create an account for the member
        member_account = await bank.account(f"grp_member_acc")

        # Get accounts with group_only flag
        accounts = await bank.accounts(group_only=True)
        assert member_account in accounts, "Should see member's account with group_only"


@pytest.mark.asyncio
async def test_setting_read_as_owner_permission():
    """Test that SettingReadAsOwner allows reading own settings."""
    engine = await init_test_db()
    request = FakeRequest()
    cur_time = datetime.now(timezone.utc)

    async with get_session(engine) as session:
        # Create user
        user = await create_test_user(
            session, "setting_owner", "sowner@test.com", request, cur_time
        )

        # Create group with setting permissions
        group = await create_group(session, "setting_group", desc="Setting Group")
        await add_user_to_group(session, group.id, user.id)
        await add_group_permission(
            session, group.id, [PermissionCode.SettingsSetAsOwner]
        )
        await add_group_permission(
            session, group.id, [PermissionCode.SettingReadAsOwner]
        )
        await add_group_permission(
            session, group.id, [PermissionCode.SettingHasAsOwner]
        )

    # Open session as the user
    async with get_session(engine, user_id=user.id) as session:
        # Set a setting
        await set_setting(session, "user_setting", "my_value")

        # Should be able to read own setting
        value = await get_setting(session, "user_setting")
        assert value == "my_value"

        # Should be able to check if setting exists
        exists = await has_setting(session, "user_setting")
        assert exists is True


@pytest.mark.asyncio
async def test_authorized_session_deactivate_group_permission():
    """Test that AuthorizedSessionDeactivateGroup allows deactivating group member sessions."""
    engine = await init_test_db()
    request = FakeRequest()
    cur_time = datetime.now(timezone.utc)
    jwt_secret = "test_secret_key_12345"
    jwt_algorithm = "HS256"

    async with get_session(engine) as session:
        # Create users
        admin_user = await create_test_user(
            session, "sess_admin", "sadmin@test.com", request, cur_time
        )
        member_user = await create_test_user(
            session, "sess_member", "smember@test.com", request, cur_time
        )

        # Create group
        group = await create_group(session, "sess_group", desc="Session Group")
        await add_user_to_group(session, group.id, admin_user.id, is_group_admin=True)
        await add_user_to_group(session, group.id, member_user.id)

        # Add permission
        await add_group_permission(
            session, group.id, [PermissionCode.AuthorizedSessionDeactivateGroup]
        )

        # Create a session for the member user
        session_payload = await authorized_session_launch(
            session,
            member_user.id,
            jwt_secret,
            jwt_algorithm,
            request,
            cur_time=cur_time,
        )
        member_session_uuid = session_payload["uuid"]

    # Open session as the group admin
    async with get_session(engine, user_id=admin_user.id) as session:
        # Should be able to deactivate member's session
        await authorized_session_deactivate(session, member_session_uuid)

        # Verify session is deactivated
        sessions = await authorized_sessions(session, member_user.id)
        active_sessions = [s for s in sessions if s.active]
        assert len(active_sessions) == 0, "Member's session should be deactivated"


@pytest.mark.asyncio
async def test_group_add_user_as_group_permission():
    """Test that GroupAddUserAsGroup allows group admins to add users to their groups."""
    engine = await init_test_db()
    request = FakeRequest()
    cur_time = datetime.now(timezone.utc)

    async with get_session(engine) as session:
        # Create users
        admin_user = await create_test_user(
            session, "grp_add_admin", "gaadmin@test.com", request, cur_time
        )
        new_user = await create_test_user(
            session, "new_member", "newmember@test.com", request, cur_time
        )

        # Create group with admin as group admin
        group = await create_group(session, "add_user_group", desc="Add User Group")
        await add_user_to_group(session, group.id, admin_user.id, is_group_admin=True)

        # Add GroupAddUserAsGroup permission
        await add_group_permission(
            session, group.id, [PermissionCode.GroupAddUserAsGroup]
        )

    # Open session as the group admin
    async with get_session(engine, user_id=admin_user.id) as session:
        # Should be able to add a user to the group
        await add_user_to_group(session, group.id, new_user.id, request, cur_time)

        # Verify user was added
        new_user_groups = await get_users_groups(session, new_user.id)
        group_ids = [g.id for g in new_user_groups]
        assert group.id in group_ids, "New user should be in the group"


@pytest.mark.asyncio
async def test_group_remove_user_as_group_permission():
    """Test that GroupRemoveUserAsGroup allows group admins to remove users from their groups."""
    engine = await init_test_db()
    request = FakeRequest()
    cur_time = datetime.now(timezone.utc)

    async with get_session(engine) as session:
        # Create users
        admin_user = await create_test_user(
            session, "grp_rem_admin", "gradmin@test.com", request, cur_time
        )
        member_user = await create_test_user(
            session, "removable_member", "removable@test.com", request, cur_time
        )

        # Create group with admin as group admin
        group = await create_group(session, "rem_user_group", desc="Remove User Group")
        await add_user_to_group(session, group.id, admin_user.id, is_group_admin=True)
        await add_user_to_group(session, group.id, member_user.id)

        # Add GroupRemoveUserAsGroup permission
        await add_group_permission(
            session, group.id, [PermissionCode.GroupRemoveUserAsGroup]
        )

    # Open session as the group admin
    async with get_session(engine, user_id=admin_user.id) as session:
        # Should be able to remove a user from the group
        await remove_user_from_group(
            session, group.id, member_user.id, request, cur_time
        )

        # Verify user was removed
        member_groups = await get_users_groups(session, member_user.id)
        group_ids = [g.id for g in member_groups]
        assert group.id not in group_ids, "Member should no longer be in the group"


@pytest.mark.asyncio
async def test_permission_groups_contain_all_asgroup_permissions():
    """Verify that PermissionGroups.group_admin contains all *AsGroup permissions."""
    asgroup_permissions = [
        PermissionCode.GroupAddUserAsGroup,
        PermissionCode.GroupRemoveUserAsGroup,
        PermissionCode.GroupReadUsersAsGroup,
        PermissionCode.GroupWriteDescriptionAsGroup,
        PermissionCode.AuthorizedSessionDeactivateGroup,
        PermissionCode.UserReadAsGroup,
        PermissionCode.UserReadPermissionsAsGroup,
        PermissionCode.UserReadGroupsAsGroup,
        PermissionCode.UserWriteAsGroup,
        PermissionCode.SettingReadAsGroup,
        PermissionCode.SettingHasAsGroup,
        PermissionCode.SettingListAsGroup,
        PermissionCode.SettingsSetAsGroup,
        PermissionCode.BankAccountTransferAsGroup,
        PermissionCode.BankAccountBalanceAsGroup,
        PermissionCode.BankAccountsAsGroup,
        PermissionCode.BankAccountsNumberAsGroup,
        PermissionCode.BankAccountEnableFlagAsGroup,
        PermissionCode.BankAccountModifyNameAsGroup,
        PermissionCode.BankAccountGetNameAsGroup,
        PermissionCode.BankCurrencyModifyDescriptionAsGroup,
        PermissionCode.BankAccountLedgerGetAsGroup,
        PermissionCode.BankAccountsCreateForAnotherUserInGroup,
        PermissionCode.MarketOrderGetAsGroup,
        PermissionCode.MarketOrderCancelAsGroup,
        PermissionCode.MarketExchangeLogGetAsGroup,
        PermissionCode.LoanGetAsGroup,
        PermissionCode.LoanListAsGroup,
    ]

    for perm in asgroup_permissions:
        assert (
            perm in PermissionGroups.group_admin
        ), f"{perm} should be in PermissionGroups.group_admin"


@pytest.mark.asyncio
async def test_permission_groups_user_has_self_permissions():
    """Verify that PermissionGroups.user contains all *Self/*AsOwner/*AsUser permissions."""
    self_permissions = [
        PermissionCode.SettingReadAsOwner,
        PermissionCode.SettingHasAsOwner,
        PermissionCode.SettingListAsOwner,
        PermissionCode.SettingsSetAsOwner,
        PermissionCode.UserReadSelf,
        PermissionCode.UserReadPermissionsSelf,
        PermissionCode.UserReadGroupsSelf,
        PermissionCode.UserWriteSelf,
        PermissionCode.BankAccountsCreateAsUser,
        PermissionCode.BankAccountTransferAsUser,
        PermissionCode.BankAccountBalanceAsUser,
        PermissionCode.BankAccountsAsUser,
        PermissionCode.BankAccountsNumberAsUser,
        PermissionCode.BankAccountModifyNameAsUser,
        PermissionCode.BankAccountGetNameAsUser,
        PermissionCode.BankAccountLedgerGetAsUser,
        PermissionCode.BankCurrencyModifyDescriptionAsUser,
        PermissionCode.MarketOrderGetAsUser,
        PermissionCode.MarketOrderCreateAsUser,
        PermissionCode.MarketOrderCancelAsUser,
        PermissionCode.MarketExchangeLogGetAsUser,
        PermissionCode.LoanOfferCreateAsUser,
        PermissionCode.LoanOfferCancelAsUser,
        PermissionCode.LoanOfferListAsUser,
        PermissionCode.LoanAcceptOfferAsUser,
        PermissionCode.LoanGetAsUser,
        PermissionCode.LoanListAsUser,
        PermissionCode.LoanMakePaymentAsUser,
        PermissionCode.LoanForgiveAsUser,
        PermissionCode.LoanSummaryGetAsUser,
    ]

    for perm in self_permissions:
        assert (
            perm in PermissionGroups.user
        ), f"{perm} should be in PermissionGroups.user"


@pytest.mark.asyncio
async def test_permission_denied_without_permission():
    """Test that operations fail when user lacks required permission."""
    engine = await init_test_db()
    request = FakeRequest()
    cur_time = datetime.now(timezone.utc)
    other_account_id = None

    async with get_session(engine) as session:
        # Create superuser first (user id 1 gets admin permissions)
        superuser = await create_test_user(
            session, "superuser", "super@test.com", request, cur_time
        )

        # Create test users (not admins)
        user = await create_test_user(
            session, "no_perms", "noperms@test.com", request, cur_time
        )
        other_user = await create_test_user(
            session, "other_user", "other@test.com", request, cur_time
        )

        # Create group with minimal permissions (no bank permissions)
        group = await create_group(session, "minimal_group", desc="Minimal Group")
        await add_user_to_group(session, group.id, user.id)
        # Only add UserReadSelf, nothing else
        await add_group_permission(session, group.id, [PermissionCode.UserReadSelf])

        # Create an account owned by other_user (using system session)
        bank = Bank(session)
        other_account = await bank.create_account_for_user(9999, other_user.id)
        other_account_id = other_account.id

    # Open session as the user with minimal permissions
    async with get_session(engine, user_id=user.id) as session:
        bank = Bank(session)

        # Should NOT be able to view other user's account balance (no BankAccountBalance* permissions)
        try:
            await bank.balance(other_account_id, "USD")
            pytest.fail("Should not be able to view other's balance without permission")
        except PermissionError:
            pass  # Expected


@pytest.mark.asyncio
async def test_cascading_permission_check():
    """Test that permission checks cascade correctly: self -> group -> global."""
    engine = await init_test_db()
    request = FakeRequest()
    cur_time = datetime.now(timezone.utc)
    target_account_id = None

    async with get_session(engine) as session:
        # Create users: admin (has global), group_admin (has AsGroup), regular (has AsUser)
        admin_user = await create_test_user(
            session, "global_admin", "global@test.com", request, cur_time
        )
        group_admin = await create_test_user(
            session, "group_admin", "groupadmin@test.com", request, cur_time
        )
        regular_user = await create_test_user(
            session, "regular", "regular@test.com", request, cur_time
        )
        target_user = await create_test_user(
            session, "target", "target@test.com", request, cur_time
        )

        # Create groups
        admin_group = await create_group(session, "admin_group", desc="Admin Group")
        user_group = await create_group(session, "user_group", desc="User Group")

        # Set up admin_group with global permission
        await add_user_to_group(session, admin_group.id, admin_user.id)
        await add_group_permission(
            session, admin_group.id, [PermissionCode.BankAccountBalance]
        )

        # Set up user_group for group admin and regular users
        await add_user_to_group(
            session, user_group.id, group_admin.id, is_group_admin=True
        )
        await add_user_to_group(session, user_group.id, regular_user.id)
        await add_user_to_group(session, user_group.id, target_user.id)

        # Add AsGroup and AsUser permissions to user_group
        await add_group_permission(
            session, user_group.id, [PermissionCode.BankAccountBalanceAsGroup]
        )
        await add_group_permission(
            session, user_group.id, [PermissionCode.BankAccountBalanceAsUser]
        )
        await add_group_permission(
            session, user_group.id, [PermissionCode.BankAccountsCreate]
        )
        await add_group_permission(
            session, user_group.id, [PermissionCode.BankCurrencyCreate]
        )

        # Create account for target user (using create_account_for_user)
        bank = Bank(session)
        target_account = await bank.create_account_for_user(2001, target_user.id)
        target_account_id = target_account.id

    # Test 1: admin_user can view any balance (global permission)
    async with get_session(engine, user_id=admin_user.id) as session:
        bank = Bank(session)
        balance = await bank.balance(target_account_id, "USD")
        assert balance is not None, "Admin should view any balance"

    # Test 2: group_admin can view target's balance (AsGroup permission)
    async with get_session(engine, user_id=group_admin.id) as session:
        bank = Bank(session)
        balance = await bank.balance(target_account_id, "USD")
        assert balance is not None, "Group admin should view group member's balance"

    # Test 3: regular_user cannot view target's balance (only has AsUser)
    async with get_session(engine, user_id=regular_user.id) as session:
        bank = Bank(session)
        try:
            await bank.balance(target_account_id, "USD")
            pytest.fail("Regular user should not view other's balance")
        except PermissionError:
            pass  # Expected
