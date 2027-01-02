# TX.WTF Permission System

## Overview

The TX.WTF permission system provides fine-grained access control through a hierarchical permission model. Permissions are assigned to groups, and users inherit permissions from all groups they belong to.

## Permission Hierarchy

The system uses a three-tier permission hierarchy for most operations:

```
┌────────────────────────────────────────────────────┐
│                Global Permissions                   │
│        (e.g., BankAccountTransfer)                 │
│        Action on ANY resource                       │
└────────────────────────────────────────────────────┘
                        │
                        ▼
┌────────────────────────────────────────────────────┐
│               Group Permissions                     │
│        (e.g., BankAccountTransferAsGroup)          │
│   Action on resources owned by users in groups     │
│        where current user is a group admin         │
└────────────────────────────────────────────────────┘
                        │
                        ▼
┌────────────────────────────────────────────────────┐
│                User Permissions                     │
│        (e.g., BankAccountTransferAsUser)           │
│        Action on own resources                      │
└────────────────────────────────────────────────────┘
```

### Permission Check Flow

When a function needs to authorize an action, it follows this cascading check:

1. **Own Resource Check**: If the target resource belongs to the current user, check for `*AsUser`, `*AsOwner`, or `*Self` permission
2. **Group Admin Check**: If the current user is a group admin for any group that the target resource's owner belongs to, check for `*AsGroup` permission
3. **Global Check**: Check for the global (no suffix) permission

```python
# Example: Checking balance permission
if account.user_id == current_user_id:
    # Own account - check AsUser permission
    authorize(PermissionCode.BankAccountBalanceAsUser)
elif await _is_user_group_admin_of(session, current_user_id, account.user_id):
    # Group admin of account owner - check AsGroup permission
    authorize(PermissionCode.BankAccountBalanceAsGroup)
else:
    # Any account - check global permission
    authorize(PermissionCode.BankAccountBalance)
```

## Permission Naming Convention

Permissions follow a consistent naming pattern:

| Suffix | Meaning |
|--------|---------|
| (none) | Global - can act on any resource (typically ADMIN) |
| `AsGroup` | Can act on resources owned by users in groups where current user is admin |
| `AsUser` / `AsOwner` / `Self` | Can act on own resources only |

### Examples

| Permission | Description |
|------------|-------------|
| `BankAccountTransfer` | Transfer from any account (ADMIN) |
| `BankAccountTransferAsGroup` | Transfer from accounts owned by managed group members |
| `BankAccountTransferAsUser` | Transfer from own account |

## Permission Categories

### Settings Permissions

| Permission | Description |
|------------|-------------|
| `SettingRead` | Read any setting (ADMIN) |
| `SettingReadAsOwner` | Read settings owned by current user |
| `SettingReadAsGroup` | Read settings owned by users in managed groups |
| `SettingHas` | Check if any setting exists (ADMIN) |
| `SettingHasAsOwner` | Check if own settings exist |
| `SettingHasAsGroup` | Check if settings exist for managed group users |
| `SettingList` | List children of any setting (ADMIN) |
| `SettingListAsOwner` | List children of own settings |
| `SettingListAsGroup` | List children of settings for managed group users |
| `SettingSet` | Modify any setting (ADMIN) |
| `SettingsSetAsOwner` | Create or modify own settings |
| `SettingsSetAsGroup` | Create or modify settings for managed group users |

### User Permissions

| Permission | Description |
|------------|-------------|
| `UserRead` | Read any user's profile (ADMIN) |
| `UserReadAsGroup` | Read profiles of users in managed groups |
| `UserReadSelf` | Read own profile |
| `UserReadLimited` | Read any user with limited fields (username, name, avatar) |
| `UserWrite` | Modify any user's profile (ADMIN) |
| `UserWriteAsGroup` | Modify profiles of users in managed groups |
| `UserWriteSelf` | Modify own profile (excluding password/enabled) |
| `UserReadPermissions` | Read any user's permissions (ADMIN) |
| `UserReadPermissionsAsGroup` | Read permissions of users in managed groups |
| `UserReadPermissionsSelf` | Read own permissions |
| `UserReadGroups` | Read any user's group memberships (ADMIN) |
| `UserReadGroupsAsGroup` | Read group memberships of users in managed groups |
| `UserReadGroupsSelf` | Read own group memberships |
| `UserListRead` | List all users with pagination (ADMIN) |
| `UserListReadAsGroup` | List users in shared groups |

### Group Permissions

| Permission | Description |
|------------|-------------|
| `GroupsRead` | List all groups |
| `GroupRead` | Read a specific group |
| `GroupHas` | Check if a group exists |
| `GroupCreate` | Create new groups (ADMIN) |
| `GroupRemove` | Delete groups (ADMIN) |
| `GroupHasUser` | Check if user is in group |
| `GroupAddUser` | Add user to any group (ADMIN) |
| `GroupAddUserAsGroup` | Add user to groups where you are admin |
| `GroupRemoveUser` | Remove user from any group (ADMIN) |
| `GroupRemoveUserAsGroup` | Remove user from groups where you are admin |
| `GroupAddPermission` | Add permissions to any group (ADMIN) |
| `GroupRemovePermission` | Remove permissions from any group (ADMIN) |
| `GroupReadPermissions` | Read permissions of any group (ADMIN) |
| `GroupReadPermissionsAsGroup` | Read permissions of groups you belong to |
| `GroupReadUsers` | List users in any group (ADMIN) |
| `GroupReadUsersAsGroup` | List users in groups where you are admin |
| `GroupReadDescription` | Read any group's description |
| `GroupWriteDescription` | Modify any group's description (ADMIN) |
| `GroupWriteDescriptionAsGroup` | Modify description of groups where you are admin |

### Bank Permissions

| Permission | Description |
|------------|-------------|
| `BankAccountTransfer` | Transfer from any account (ADMIN) |
| `BankAccountTransferAsGroup` | Transfer from accounts owned by managed group members |
| `BankAccountTransferAsUser` | Transfer from own account |
| `BankAccountBalance` | View any account balance (ADMIN) |
| `BankAccountBalanceAsGroup` | View balances of managed group members |
| `BankAccountBalanceAsUser` | View own balance |
| `BankAccountsCreate` | Create any account (ADMIN) |
| `BankAccountsCreateAsUser` | Create own accounts |
| `BankAccountsCreateForAnotherUser` | Create accounts for any user (ADMIN) |
| `BankAccountsCreateForAnotherUserInGroup` | Create accounts for managed group members |
| `BankAccountsGet` | List any accounts (ADMIN) |
| `BankAccountsAsGroup` | List accounts of managed group members |
| `BankAccountsAsUser` | List own accounts |
| `BankAccountsNumber` | Count all accounts (ADMIN) |
| `BankAccountsNumberAsGroup` | Count accounts of managed group members |
| `BankAccountsNumberAsUser` | Count own accounts |
| `BankAccountEnableFlag` | Enable/disable any account (ADMIN) |
| `BankAccountEnableFlagAsGroup` | Enable/disable accounts of managed group members |
| `BankAccountAllowNegative` | Allow negative balance (ADMIN) |
| `BankAccountModifyName` | Rename any account (ADMIN) |
| `BankAccountModifyNameAsGroup` | Rename accounts of managed group members |
| `BankAccountModifyNameAsUser` | Rename own accounts |
| `BankAccountGetName` | Get any account name (ADMIN) |
| `BankAccountGetNameAsGroup` | Get account names of managed group members |
| `BankAccountGetNameAsUser` | Get own account names |
| `BankAccountLedgerGet` | View any ledger (ADMIN) |
| `BankAccountLedgerGetAsGroup` | View ledgers of managed group members |
| `BankAccountLedgerGetAsUser` | View own ledger |
| `BankCurrencies` | List all currencies |
| `BankCurrencyCreate` | Create currencies |
| `BankCurrencyModifyDescription` | Modify any currency description (ADMIN) |
| `BankCurrencyModifyDescriptionAsGroup` | Modify currency descriptions for managed groups |
| `BankCurrencyModifyDescriptionAsUser` | Modify own currency descriptions |
| `BankCurrencyGetDescription` | Read currency descriptions |
| `BankCurrencyGetSymbol` | Get currency symbol from ID |
| `BankCurrencyGetDetails` | View currency bank details (ADMIN) |
| `BankCurrencySetMaxIssuance` | Set currency max issuance (ADMIN) |

### Session Permissions

| Permission | Description |
|------------|-------------|
| `AuthorizedSessionDeactivateAny` | Deactivate any session (ADMIN) |
| `AuthorizedSessionDeactivateGroup` | Deactivate sessions of managed group members |

### Market/Order Permissions

| Permission | Description |
|------------|-------------|
| `MarketOrderGet` | Get any user's orders (ADMIN) |
| `MarketOrderGetAsGroup` | Get orders for managed group members |
| `MarketOrderGetAsUser` | Get own orders |
| `MarketOrderCreate` | Create orders for any account (ADMIN) |
| `MarketOrderCreateAsGroup` | Create orders for managed group members |
| `MarketOrderCreateAsUser` | Create orders for own accounts |
| `MarketOrderCancel` | Cancel any order (ADMIN) |
| `MarketOrderCancelAsGroup` | Cancel orders of managed group members |
| `MarketOrderCancelAsUser` | Cancel own orders |
| `MarketOrderBookGet` | View order book for any trading pair |
| `MarketExchangeLogGet` | View all exchange logs (ADMIN) |
| `MarketExchangeLogGetAsGroup` | View exchange logs for managed group members |
| `MarketExchangeLogGetAsUser` | View own exchange logs |
| `MarketTradingPairsGet` | View list of trading pairs |
| `MarketLastPriceGet` | Get last price for a trading pair |

### Loan Permissions

| Permission | Description |
|------------|-------------|
| `LoanOfferCreate` | Create loan offers for any user (ADMIN) |
| `LoanOfferCreateAsUser` | Create loan offers as lender |
| `LoanOfferCancel` | Cancel any loan offer (ADMIN) |
| `LoanOfferCancelAsUser` | Cancel own loan offers |
| `LoanOfferList` | List all loan offers (ADMIN) |
| `LoanOfferListAsUser` | List available/own loan offers |
| `LoanAcceptOffer` | Accept offers for any user (ADMIN) |
| `LoanAcceptOfferAsUser` | Accept loan offers as borrower |
| `LoanGet` | Get any loan details (ADMIN) |
| `LoanGetAsGroup` | Get loan details for managed group members |
| `LoanGetAsUser` | Get own loan details |
| `LoanList` | List all loans (ADMIN) |
| `LoanListAsGroup` | List loans for managed group members |
| `LoanListAsUser` | List own loans |
| `LoanMakePayment` | Make payment on any loan (ADMIN) |
| `LoanMakePaymentAsUser` | Make payment on own loans (borrower) |
| `LoanForgive` | Forgive any loan (ADMIN) |
| `LoanForgiveAsUser` | Forgive own loans (lender) |
| `LoanProcessDefaults` | Process loan defaults (ADMIN) |
| `LoanSummaryGet` | Get summary for any loan (ADMIN) |
| `LoanSummaryGetAsUser` | Get summary for own loans |

### Site Settings Permissions

| Permission | Description |
|------------|-------------|
| `SiteLogoGet` / `SiteLogoSet` | Site logo URL |
| `SiteLogoSmallGet` / `SiteLogoSmallSet` | Small logo URL |
| `SiteAdminGroupGet` / `SiteAdminGroupSet` | Admin group name |
| `SiteDefaultAvatarGet` / `SiteDefaultAvatarSet` | Default avatar |
| `SiteDefaultCardImageGet` / `SiteDefaultCardImageSet` | Default card image |
| `SiteDefaultHeaderImageGet` / `SiteDefaultHeaderImageSet` | Default header |
| `SitePasswordSpecialSymbolsGet` / `SitePasswordSpecialSymbolsSet` | Password symbols |
| `SitePasswordMinLengthGet` / `SitePasswordMinLengthSet` | Min password length |
| `SitePasswordMaxLengthGet` / `SitePasswordMaxLengthSet` | Max password length |
| `SitePassword*EnabledGet` / `SitePassword*EnabledSet` | Password requirements |
| `SiteDefaultUserGroupGet` / `SiteDefaultUserGroupSet` | Default user group |
| `SiteEmailValidateDeliverabilityGet` / `SiteEmailValidateDeliverabilitySet` | Email validation |
| `SiteSettingGet` / `SiteSettingSet` | Generic settings |

### System Log Permissions

| Permission | Description |
|------------|-------------|
| `SystemLogRead` | Read all system logs |
| `SystemLogReadSelf` | Read own system log entries |

### Data Retention Permissions

| Permission | Description |
|------------|-------------|
| `DataRetentionGet` | View data retention settings (ADMIN) |
| `DataRetentionSet` | Modify data retention settings (ADMIN) |
| `DataRetentionExport` | Export data for archival before deletion (ADMIN) |
| `DataRetentionPurge` | Manually trigger data purge operations (ADMIN) |

These permissions control access to the data retention policy system which manages
how long various types of data (logs, statistics, etc.) are kept before automatic
deletion. See [DATA_RETENTION.md](DATA_RETENTION.md) for full documentation.

## Permission Groups

Pre-defined permission bundles for common roles:

### `PermissionGroups.admin`
All permissions (superuser access).

### `PermissionGroups.bank_admin`
Full bank management:
- Create accounts and currencies
- Transfer from any account
- Allow negative balances
- View all ledgers
- Manage account names and enable flags
- Full market and loan access

### `PermissionGroups.group_admin`
Manage users within managed groups:
- Add/remove users from groups you admin
- View/modify group settings and descriptions
- Transfer on behalf of group members
- View group member ledgers and balances
- Create accounts for group members
- Read group information
- Manage orders and loans for group members
- Deactivate sessions of group members

### `PermissionGroups.site_admin`
Site configuration:
- All site branding settings
- Password requirements
- Default user group
- Email validation settings
- System log access
- User list access

### `PermissionGroups.user`
Basic user permissions:
- Self-service settings (SettingReadAsOwner, SettingsSetAsOwner, etc.)
- Own profile management (UserReadSelf, UserWriteSelf)
- Own bank operations (BankAccountTransferAsUser, BankAccountBalanceAsUser)
- View own groups and group members
- Market operations (own orders only)
- Loan operations (as borrower or lender)

### `PermissionGroups.guest`
The `guests` group, which every guest account is in and nothing else
([CALLS_AND_GUESTS.md](roadmap/CALLS_AND_GUESTS.md)):
- Its own record (UserReadSelf), and reading site settings as it is shown
- DMs it is in, and starting a 1:1 DM (SocialDMSendAsUser, SocialDMReadAsUser,
  the DM reaction codes, SocialConversationCreateAsUser)
- Blocking (the SocialFollow*AsUser codes, which blocks are checked with)

It has no user-list, posting, storage, wallet or settings-write codes. Routes
also refuse a guest session outside the guest route list
(`txwtf.api.guests.GUEST_ROUTES`) with `GuestNotAllowed`, whatever it holds.

`GuestLoginAsHub` (admin) lets a sublevels hub's service account sign its NMDC
clients in as guests (`POST /guest/login/hub`). `CallSettingsGet` and
`CallSettingsSet` (admin) read and change the calls and guest settings
(`/admin/calls/settings`).

FreeIPA and machines ([FREEIPA.md](FREEIPA.md)):

| Code | Who has it by default | What it allows |
|---|---|---|
| `FreeIPAAdmin` | admin | `/admin/freeipa/*`: settings, status, a sync now, group mapping, linking and overriding accounts |
| `MachineOwn` | nobody: an admin grants it to the groups that may have machines | `POST /machines`, and managing your own machines' grants and enrollment passwords |
| `MachineAdmin` | admin | Every machine and grant; resetting an enrolled machine |
| `SSHKeyManageSelf` | `user` | `/user/ssh-keys`: your own SSH public keys |
| `SSHKeyAdmin` | admin | `/admin/users/{id}/ssh-keys`: any user's keys |

## Group Admin Functionality

Users can be designated as **group admins** within a group. Group admins can use `*AsGroup` permissions to manage users and resources within their groups.

### Group Association Model

```python
GroupAssociation:
    user_id: int
    group_id: int
    is_group_admin: bool  # True = group admin
```

### Setting a User as Group Admin

```python
await set_user_group_admin(session, group_id, user_id, is_group_admin=True)
```

Or when adding a user to a group:

```python
await add_user_to_group(session, group_id, user_id, is_group_admin=True)
```

### Checking Group Admin Status

The `_is_user_group_admin_of()` function checks if a user is a group admin for any group containing another user:

```python
async def _is_user_group_admin_of(
    session: AsyncSession,
    admin_user_id: int,
    target_user_id: int
) -> bool:
    """
    Returns True if admin_user is a group admin for any group 
    that target_user belongs to.
    
    This enables delegated management - a group admin can manage
    all users within their groups without needing global permissions.
    """
```

### Example: Group Admin Managing a User

```python
# Check if current user can manage target user
if await _is_user_group_admin_of(session, current_user_id, target_user_id):
    # Current user is a group admin of a group containing target_user
    # Can use *AsGroup permissions
    pass
```

## Permission Checking

### In Core Layer

```python
from txwtf.core import authorize_database_session
from txwtf.core.codes import PermissionCode

async with get_session(engine, user_id=current_user_id) as session:
    # This will raise PermissionError if user lacks permission
    await authorize_database_session(
        session, 
        PermissionCode.BankAccountTransfer
    )
```

### Cascading Permission Check Pattern

The standard pattern for implementing tiered permissions:

```python
async def some_operation(session, target_user_id, ...):
    current_user_id = get_session_user(session)
    
    # Check if operating on own resource
    if target_user_id == current_user_id:
        await authorize_database_session(
            session, PermissionCode.SomeActionAsUser)
    # Check if group admin of target
    elif await _is_user_group_admin_of(session, current_user_id, target_user_id):
        await authorize_database_session(
            session, PermissionCode.SomeActionAsGroup)
    # Otherwise need global permission
    else:
        await authorize_database_session(
            session, PermissionCode.SomeAction)
    
    # Proceed with operation...
```

### In Frontend

```javascript
// Check permission from cached user permissions
function hasPermission(permissionName) {
    return state.permissions && state.permissions.includes(permissionName);
}

// Usage
if (hasPermission('BankCurrencyGetDetails')) {
    showCurrenciesButton();
}
```

## Error Handling

When a permission check fails, the system raises a `PermissionError`:

```python
PermissionError(ErrorCode.AccessDenied, "Permission denied")
```

In the API, this is converted to an HTTP 401 response:

```json
{
    "detail": "Permission denied (AccessDenied)"
}
```

## Best Practices

### Principle of Least Privilege
Grant only the minimum permissions needed for each role.

### Use Group Permissions
Leverage `*AsGroup` permissions for departmental/team control instead of global permissions.

### Regular Audits
Periodically review group memberships and permissions.

### Group Admin Delegation
Use group admins to delegate management without granting global permissions.

### Custom Permission Groups
Create custom groups with specific permission combinations for specialized roles.
