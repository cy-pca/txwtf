"""
The settings functions as they were before LC2, over ``globalsettings``.

docs/roadmap/LIBCVC_INTEGRATION.md section 3: LC2 moved settings onto the
state tree (txwtf.core.settings). These are txwtf.core's ``get_setting_record``,
``has_setting``, ``list_setting``, ``set_setting``, ``get_setting`` and the
preference functions copied unchanged from before it (cy-pca/txwtf master at
e01b5d9), so a test can ask
both the old code and the new the same question over the same settings and
compare: tests/test_settings_access.py. Remove it with the old tables.
"""

import logging
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy.exc import NoResultFound
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core import (
    _is_user_group_admin_of,
    authorize_database_session,
    create_system_object,
    get_session_user,
)
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.errors import PermissionError, SettingsError
from txwtf.core.model import GlobalSettings, UserPreference

logger = logging.getLogger(__name__)


def valid_identifier(value):
    """
    Return whether the value is a valid identifier string for
    usernames, hashtags, settings names and other objects in the system.

    Valid identifiers:
    - Start with underscore or letter
    - Contain letters, digits, underscores, or hyphens
    - 1-31 characters total
    """
    # Extended identifier regex (allows hyphens for settings names)
    ident_re = r"^[_a-zA-Z][_a-zA-Z0-9-]{0,30}$"
    return re.match(ident_re, value) is not None


# Settings that hold a SECRET (private keys or credentials). Only these
# unowned/system settings are restricted to the top-tier SettingRead/Has/List
# -- restricting ALL unowned settings broke legitimate readers (e.g. federated
# search reading non-secret federation config).
#
# Every credential the code itself stores is flagged explicitly here by its
# full dotted path; add new ones when you add a credential setting.
_SECRET_SETTING_PATHS = frozenset(
    {
        "email.smtp.password",
        "email.imap.password",
        "square.access_token",
        "square.webhook_signature_key",
        "miab.admin_password",
        "miab.encryption_key",
        # Keys the guest ids (txwtf.core.guests): with it, a guest's device key
        # can be matched to its id.
        "guests.salt",
    }
)

# As a backstop, a var whose own name contains one of these is treated as
# secret wherever it sits in the tree. "passwd" is deliberately absent: the
# passwd_* settings are the password POLICY, not passwords.
_SECRET_SETTING_MARKERS = (
    "private_pem",
    "private_key",
    "signing_private",
    "_pem",
    "password",
    "client_secret",
    "secret_key",
    "access_key_secret",
    "access_token",
    "refresh_token",
    "api_key",
    "signature_key",
    "encryption_key",
)


def _is_secret_setting_var(var: Optional[str], parents: Sequence[str] = ()) -> bool:
    """Whether a setting holds a secret (signing keys / credentials).

    ``var`` is the setting's own name and ``parents`` the names above it, so
    ``("email", "smtp")`` and ``"password"`` is ``email.smtp.password``.

    Secret system settings must never be exposed through the owner/group
    settings tiers -- only the top-tier ``SettingRead``. Non-secret system
    settings remain readable at the lower tiers as before.
    """
    if not var:
        return False
    v = var.lower()
    if any(marker in v for marker in _SECRET_SETTING_MARKERS):
        return True
    path = ".".join([str(p).lower() for p in parents] + [v])
    return path in _SECRET_SETTING_PATHS


async def _setting_row(
    session: AsyncSession, var: str, parent_id: Optional[int]
) -> Optional[GlobalSettings]:
    """The settings row named ``var`` under ``parent_id``, or None.

    Two callers creating the same setting at once can leave two rows (tx.wtf
    had two root ``retention`` rows from 2026-02-11, which made every read
    raise "Multiple rows were found" and stopped the retention and traffic
    rollup jobs). The oldest row (lowest id) is the setting; reads and writes
    both go through here, so they agree on it, and a duplicate is logged.
    """
    statement = (
        select(GlobalSettings)
        .where(GlobalSettings.var == var, GlobalSettings.parent_id == parent_id)
        .order_by(GlobalSettings.id)
    )
    rows = (await session.exec(statement)).all()
    if len(rows) > 1:
        logger.warning(
            "settings: %d rows for %r under parent %s (ids %s); using id %s",
            len(rows),
            var,
            parent_id,
            [r.id for r in rows],
            rows[0].id,
        )
    return rows[0] if rows else None


async def get_setting_record(
    session: AsyncSession,
    *args,
    parent_id: Optional[int] = None,
    create: Optional[bool] = False,
    default: Optional[Any] = None,
    now: Optional[datetime] = None,
    check_ownership: Optional[bool] = True,
) -> GlobalSettings:
    """
    Get a setting record from the database.

    Permission logic:
    - SettingRead: Can read any setting (admin)
    - SettingReadAsOwner: Can read settings owned by current user
    - SettingReadAsGroup: Can read settings owned by users in groups where current user is admin
    """
    session_user_id = get_session_user(session)

    # Check permissions
    can_read_all = False
    can_read_owner = False
    can_read_group = False

    # Permission enforcement applies to CALLER-FACING reads (check_ownership=
    # True, the default). Internal/system reads pass check_ownership=False to
    # read non-secret global config regardless of the session's settings
    # permissions (federation/site config, etc.); those callers use fixed var
    # names, never user-controlled input. (Without this gate the fail-closed
    # authz denies internal config reads under low-privilege sessions.)
    if check_ownership:
        try:
            await authorize_database_session(session, PermissionCode.SettingRead)
            can_read_all = True
        except PermissionError:
            pass

        if not can_read_all:
            try:
                await authorize_database_session(
                    session, PermissionCode.SettingReadAsOwner
                )
                can_read_owner = True
            except PermissionError:
                pass

        if not can_read_all:
            try:
                await authorize_database_session(
                    session, PermissionCode.SettingReadAsGroup
                )
                can_read_group = True
            except PermissionError:
                pass

        if not can_read_all and not can_read_owner and not can_read_group:
            raise PermissionError(
                ErrorCode.AccessDenied, "No permission to read settings"
            )

    if now is None:
        now = datetime.now(timezone.utc)

    setting = None
    for idx, var in enumerate(args):
        if not valid_identifier(var):
            raise SettingsError(
                ErrorCode.InvalidIdentifier, "Invalid identifier " + var
            )
        val = None
        if idx == len(args) - 1:
            # Convert default value to string since GlobalSettings.val is VARCHAR
            val = str(default) if default is not None else None

        setting = await _setting_row(session, var, parent_id)

        # Check ownership permissions on the setting
        if setting is not None and check_ownership and not can_read_all:
            if can_read_owner and setting.user_id == session_user_id:
                pass  # Can read own settings
            elif (
                can_read_group
                and setting.user_id is not None
                and await _is_user_group_admin_of(
                    session, session_user_id, setting.user_id
                )
            ):
                pass  # Can read settings from users in groups where current user is admin
            elif setting.user_id is None:
                # SECURITY: SECRET system settings (federation/OIDC private
                # keys, SMTP credentials) require the TOP-tier SettingRead
                # permission — the owner/group tiers must NOT read them.
                # Non-secret system settings stay readable at the lower tiers
                # (restricting all of them broke legitimate readers).
                if _is_secret_setting_var(setting.var, args[:idx]):
                    raise PermissionError(
                        ErrorCode.AccessDenied, "No permission to read this setting"
                    )
                # non-secret unowned setting -> readable at owner/group tier
            elif can_read_owner or can_read_group:
                raise PermissionError(
                    ErrorCode.AccessDenied, "No permission to read this setting"
                )

        if setting is not None:
            setting.accessed_time = now
        if setting is None and create:
            # Lazy-default materialization: this is a system/global
            # setting (user wrote no value, we're filling in the default),
            # so it must NOT be owned by the requesting user. Stamping it
            # with the caller's user_id would make subsequent callers
            # unable to read it under SettingReadAsOwner.
            setting = await create_system_object(
                session,
                GlobalSettings,
                var=var,
                val=val,
                parent_id=parent_id,
                user_id=None,
                created_time=now,
                modified_time=now,
                accessed_time=now,
            )
        if create or setting is not None:
            await session.commit()
        if setting is None and not create:
            parent_id_str = ""
            if parent_id is not None:
                parent_id_str = "{}:".format(parent_id)
            raise SettingsError(
                ErrorCode.SettingDoesntExist,
                "{}{}".format(parent_id_str, ".".join(args[: idx + 1])),
            )
        parent_id = setting.id

    return setting


async def has_setting(
    session: AsyncSession, *args, parent_id: Optional[int] = None
) -> bool:
    """
    Returns whether args with parent id points to an existing record.

    Permission logic:
    - SettingHas: Can check any setting (admin)
    - SettingHasAsOwner: Can check settings owned by current user
    - SettingHasAsGroup: Can check settings owned by users in groups where current user is admin
    """
    session_user_id = get_session_user(session)

    # Check permissions
    can_check_all = False
    can_check_owner = False
    can_check_group = False

    try:
        await authorize_database_session(session, PermissionCode.SettingHas)
        can_check_all = True
    except PermissionError:
        pass

    if not can_check_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingHasAsOwner)
            can_check_owner = True
        except PermissionError:
            pass

    if not can_check_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingHasAsGroup)
            can_check_group = True
        except PermissionError:
            pass

    if not can_check_all and not can_check_owner and not can_check_group:
        raise PermissionError(ErrorCode.AccessDenied, "No permission to check settings")

    for idx, var in enumerate(args):
        setting = await _setting_row(session, var, parent_id)

        if setting is None:
            return False

        # Check ownership permissions
        if not can_check_all:
            if setting.user_id is None:
                # SECURITY: hide SECRET system settings (keys/creds) from the
                # owner/group tiers. Non-secret system settings remain visible.
                if _is_secret_setting_var(setting.var, args[:idx]):
                    return False
                # non-secret unowned -> present at owner/group tier
            elif can_check_owner and setting.user_id == session_user_id:
                pass  # Can check own settings
            elif (
                can_check_group
                and setting.user_id is not None
                and await _is_user_group_admin_of(
                    session, session_user_id, setting.user_id
                )
            ):
                pass  # Can check settings from users in groups where current user is admin
            elif can_check_owner or can_check_group:
                # Setting exists but user doesn't have permission to see it
                return False

        parent_id = setting.id
    return True


async def list_setting(
    session: AsyncSession, *args, parent_id: Optional[int] = None
) -> List[str]:
    """
    Returns a list of child vars for this setting.

    Permission logic:
    - SettingList: Can list any setting's children (admin)
    - SettingListAsOwner: Can list children of settings owned by current user
    - SettingListAsGroup: Can list children of settings owned by users in groups where current user is admin
    """
    session_user_id = get_session_user(session)

    # Check permissions
    can_list_all = False
    can_list_owner = False
    can_list_group = False

    try:
        await authorize_database_session(session, PermissionCode.SettingList)
        can_list_all = True
    except PermissionError:
        pass

    if not can_list_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingListAsOwner)
            can_list_owner = True
        except PermissionError:
            pass

    if not can_list_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingListAsGroup)
            can_list_group = True
        except PermissionError:
            pass

    if not can_list_all and not can_list_owner and not can_list_group:
        raise PermissionError(ErrorCode.AccessDenied, "No permission to list settings")

    retval = []
    # Use check_ownership=False since we'll filter ourselves based on permissions
    setting = await get_setting_record(
        session, *args, parent_id=parent_id, check_ownership=False
    )
    if setting is None:
        return retval

    statement = select(GlobalSettings).where(GlobalSettings.parent_id == setting.id)
    results = await session.exec(statement)
    children = None
    try:
        children = results.all()
    except NoResultFound:
        pass

    if children is not None:
        for child in children:
            # Filter based on ownership permissions
            if not can_list_all:
                if child.user_id is None:
                    # SECURITY: exclude SECRET system settings (keys/creds)
                    # from owner/group-tier listings; non-secret system
                    # settings are listed as before.
                    if not _is_secret_setting_var(child.var, args):
                        retval.append(child.var)
                elif can_list_owner and child.user_id == session_user_id:
                    retval.append(child.var)
                elif (
                    can_list_group
                    and child.user_id is not None
                    and await _is_user_group_admin_of(
                        session, session_user_id, child.user_id
                    )
                ):
                    retval.append(child.var)
                # If neither, don't include this child
            else:
                retval.append(child.var)
    return retval


async def set_setting(
    session: AsyncSession,
    *args,
    parent_id: Optional[int] = None,
    now: Optional[datetime] = None,
    do_commit: Optional[bool] = True,
) -> GlobalSettings:
    """
    Sets a setting to the global settings table.

    Permission logic:
    - SettingSet: Can set any setting (admin)
    - SettingsSetAsOwner: Can create new settings or set settings owned by current user
    - SettingsSetAsGroup: Can create new settings or set settings owned by users in groups where current user is admin
    """
    session_user_id = get_session_user(session)

    # Check permissions
    can_set_all = False
    can_set_owner = False
    can_set_group = False

    try:
        await authorize_database_session(session, PermissionCode.SettingSet)
        can_set_all = True
    except PermissionError:
        pass

    if not can_set_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingsSetAsOwner)
            can_set_owner = True
        except PermissionError:
            pass

    if not can_set_all:
        try:
            await authorize_database_session(session, PermissionCode.SettingsSetAsGroup)
            can_set_group = True
        except PermissionError:
            pass

    if not can_set_all and not can_set_owner and not can_set_group:
        raise PermissionError(ErrorCode.AccessDenied, "No permission to set settings")

    var = args[:-1]
    value = str(args[-1])

    # First check if the setting exists to determine if this is create or update
    existing_setting = None
    try:
        existing_setting = await get_setting_record(
            session, *var, parent_id=parent_id, create=False, check_ownership=False
        )
    except SettingsError:
        pass  # Setting doesn't exist, will be created

    # Check ownership permissions for existing settings
    if existing_setting is not None and not can_set_all:
        if can_set_owner and existing_setting.user_id == session_user_id:
            pass  # Can set own settings
        elif (
            can_set_group
            and existing_setting.user_id is not None
            and await _is_user_group_admin_of(
                session, session_user_id, existing_setting.user_id
            )
        ):
            pass  # Can set settings from users in groups where current user is admin
        elif can_set_owner or can_set_group:
            raise PermissionError(
                ErrorCode.AccessDenied, "No permission to modify this setting"
            )

    # Now get or create the setting
    setting = await get_setting_record(
        session,
        *var,
        parent_id=parent_id,
        create=True,
        default=value,
        now=now,
        check_ownership=False,  # We already checked ownership above
    )

    # SECURITY (settings tiers): stamp a setting NEWLY created by a non-admin
    # (owner/group tier) caller as owned by that caller. Reads restrict
    # system/unowned settings (user_id IS NULL) to the top-tier SettingRead, so
    # without this an owner-tier user could never read back a setting they just
    # created. Admin/system callers (can_set_all) leave user_id=None, keeping
    # system settings (e.g. federation/OIDC keys, SMTP creds) unowned and thus
    # readable only via the top tier.
    dirty = False
    if (
        setting is not None
        and existing_setting is None
        and not can_set_all
        and setting.user_id is None
        and session_user_id
    ):
        setting.user_id = session_user_id
        dirty = True

    if setting is not None and setting.val != value:
        setting.val = value
        setting.modified_time = datetime.now(timezone.utc)
        dirty = True

    if setting is not None and dirty and do_commit:
        await session.commit()
    return setting


async def get_setting(
    session: AsyncSession,
    *args,
    default: Optional[Any] = None,
    parent_id: Optional[int] = None,
    check_ownership: bool = True,
) -> str:
    create = False
    if default is not None:
        create = True
    setting = await get_setting_record(
        session,
        *args,
        parent_id=parent_id,
        default=default,
        create=create,
        check_ownership=check_ownership,
    )
    if setting is not None:
        return setting.val
    return None


async def get_user_preference(
    session: AsyncSession, user_id: int, key: str, default: Optional[str] = None
) -> Optional[str]:
    """Get a user preference value.

    Args:
        session: Database session
        user_id: User ID
        key: Preference key
        default: Default value if preference not set

    Returns:
        The preference value, or default if not set
    """
    statement = select(UserPreference).where(
        UserPreference.user_id == user_id, UserPreference.key == key
    )
    results = await session.exec(statement)
    try:
        pref = results.one()
        return pref.value
    except NoResultFound:
        return default


async def set_user_preference(
    session: AsyncSession, user_id: int, key: str, value: str, do_commit: bool = True
) -> UserPreference:
    """Set a user preference value.

    Args:
        session: Database session
        user_id: User ID
        key: Preference key
        value: Preference value
        do_commit: Whether to commit the transaction

    Returns:
        The created or updated UserPreference record
    """
    session_user_id = get_session_user(session)

    # Users can only set their own preferences, unless admin
    if session_user_id != user_id:
        await authorize_database_session(session, PermissionCode.SettingSet)

    statement = select(UserPreference).where(
        UserPreference.user_id == user_id, UserPreference.key == key
    )
    results = await session.exec(statement)
    try:
        pref = results.one()
        pref.value = value
        pref.modified_time = datetime.now(timezone.utc)
    except NoResultFound:
        pref = UserPreference(
            user_id=user_id,
            key=key,
            value=value,
            created_time=datetime.now(timezone.utc),
        )
        session.add(pref)

    if do_commit:
        await session.commit()
        await session.refresh(pref)

    return pref


async def delete_user_preference(
    session: AsyncSession, user_id: int, key: str, do_commit: bool = True
) -> bool:
    """Delete a user preference.

    Args:
        session: Database session
        user_id: User ID
        key: Preference key
        do_commit: Whether to commit the transaction

    Returns:
        True if deleted, False if not found
    """
    session_user_id = get_session_user(session)

    # Users can only delete their own preferences, unless admin
    if session_user_id != user_id:
        await authorize_database_session(session, PermissionCode.SettingSet)

    statement = select(UserPreference).where(
        UserPreference.user_id == user_id, UserPreference.key == key
    )
    results = await session.exec(statement)
    try:
        pref = results.one()
        await session.delete(pref)
        if do_commit:
            await session.commit()
        return True
    except NoResultFound:
        return False


async def get_all_user_preferences(
    session: AsyncSession, user_id: int
) -> Dict[str, str]:
    """Get all preferences for a user.

    Args:
        session: Database session
        user_id: User ID

    Returns:
        Dictionary of preference key -> value
    """
    statement = select(UserPreference).where(UserPreference.user_id == user_id)
    results = await session.exec(statement)
    prefs = results.all()
    return {p.key: p.value for p in prefs}
