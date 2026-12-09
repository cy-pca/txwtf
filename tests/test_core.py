"""
Tests for the txwtf.core module.
"""

import asyncio
import os
import tempfile
from datetime import datetime, timedelta, timezone
import time
import unittest
import uuid

from unittest.mock import patch

import email_validator
from werkzeug.security import check_password_hash

from sqlmodel import SQLModel, Session, select

import txwtf.core


def normalize_datetime(dt: datetime) -> datetime:
    """
    Normalize a datetime to UTC timezone-aware.

    PostgreSQL returns timezone-aware datetimes, SQLite returns naive.
    This helper ensures consistent comparison by making all datetimes UTC-aware.
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        # Assume naive datetimes are UTC
        return dt.replace(tzinfo=timezone.utc)
    return dt


def datetimes_equal(dt1: datetime, dt2: datetime) -> bool:
    """Compare two datetimes for equality, normalizing timezone handling."""
    return normalize_datetime(dt1) == normalize_datetime(dt2)


from txwtf.core.codes import (
    ErrorCode,
    SystemLogEventCode,
    PermissionCode,
    PermissionCodeNames,
    PermissionGroups,
)
from txwtf.core import (
    sign_jwt,
    decode_jwt,
    authorized_session_launch,
    authorized_sessions,
    authorized_session_deactivate,
    authorized_session_verify,
    hash,
    gen_secret,
    get_setting,
    get_setting_record,
    has_setting,
    list_setting,
    set_setting,
    get_site_logo,
    get_default_avatar,
    get_default_card_image,
    get_default_header_image,
    get_password_lower_enabled,
    get_password_max_length,
    get_password_max_length_enabled,
    get_password_min_length,
    get_password_min_length_enabled,
    get_password_special_symbols,
    get_password_special_symbols_enabled,
    get_password_digit_enabled,
    get_password_upper_enabled,
    get_email_validate_deliverability_enabled,
    password_check,
    register_user,
    execute_login,
    execute_logout,
    get_user,
    get_group,
    get_groups,
    has_group,
    create_group,
    remove_group,
    is_user_in_group,
    add_user_to_group,
    remove_user_from_group,
    get_users_groups,
    get_users_permissions,
    authorize_database_session,
    add_group_permission,
    remove_group_permission,
    get_groups_users,
    get_permission_codes,
    get_group_description,
    set_group_description,
    get_default_user_group,
    get_default_group,
    get_group_permissions,
    create_default_global_avatar,
)
from txwtf.core.defaults import (
    SITE_LOGO,
    AVATAR,
    CARD_IMAGE,
    HEADER_IMAGE,
    PASSWORD_SPECIAL_SYMBOLS,
    PASSWORD_MINIMUM_LENGTH,
    PASSWORD_MAXIMUM_LENGTH,
    PASSWORD_SPECIAL_SYMBOLS_ENABLED,
    PASSWORD_MINIMUM_LENGTH_ENABLED,
    PASSWORD_MAXIMUM_LENGTH_ENABLED,
    PASSWORD_DIGIT_ENABLED,
    PASSWORD_UPPER_ENABLED,
    PASSWORD_LOWER_ENABLED,
    EMAIL_VALIDATE_DELIVERABILITY_ENABLED,
    DEFAULT_JWT_ALGORITHM,
)
from txwtf.core.errors import (
    TXWTFError,
    SettingsError,
    PasswordError,
    RegistrationError,
    LoginError,
    LogoutError,
    AuthorizedSessionError,
    UserError,
    GroupError,
    PermissionError,
)
from txwtf.core.db import get_engine, init_db, get_session
from txwtf.core.model import (
    AuthorizedSession,
    GlobalSettings,
    User,
    SystemLog,
    UserFile,
)

# Turn off DNS validation for tests
email_validator.TEST_ENVIRONMENT = True


class FakeRequest(object):
    def __init__(self, **kwargs):
        self.referrer = kwargs["referrer"]
        self.user_agent = kwargs["user_agent"]
        self.endpoint = kwargs["endpoint"]
        self.remote_addr = kwargs["remote_addr"]
        self.headers = kwargs["headers"]


class TestCore(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._engine = get_engine("sqlite+aiosqlite://")
        await init_db(self._engine)

        self._jwt_secret = gen_secret()
        self._jwt_algorithm = DEFAULT_JWT_ALGORITHM

    async def asyncTearDown(self):
        async with self._engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.drop_all)

    def test_valid_identifier(self):
        """
        Test valid_identifier - validates usernames, hashtags, setting names, etc.
        """
        # with
        good_values = [
            "b0llocks",
            "clownworld",
            "__test",
            "_test0",
            "__test__",
            "post-truncation-length",
            "user-away-timeout",
            "some-setting-name",
        ]
        bad_values = [
            "1clown",
            "f00.",
            "#asdf",
            r"%fff",
            r"{ff1...}",
            "fasd^",
            "",
            "-starts-with-hyphen",
        ]

        # when
        gv = [txwtf.core.valid_identifier(val) for val in good_values]
        nbv = [not txwtf.core.valid_identifier(val) for val in bad_values]

        # then
        self.assertTrue(all(gv))
        self.assertTrue(all(nbv))

    async def test_get_setting_default(self):
        """
        Test that get setting returns None when no setting is available.
        """
        async with get_session(self._engine) as session:
            # when
            code = None
            try:
                await get_setting(session, "nothing")
            except TXWTFError as e:
                self.assertIsInstance(e, SettingsError)
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.SettingDoesntExist)
            self.assertFalse(await has_setting(session, "nothing"))

    async def test_get_setting(self):
        """
        Test that get setting returns what is set.
        """
        async with get_session(self._engine) as session:
            # with
            var = "test_setting"
            val = "value"

            # when
            await set_setting(session, var, val)

            # then
            self.assertEqual(await get_setting(session, var), val)
            self.assertTrue(await has_setting(session, var))

    async def test_duplicate_setting_rows_use_the_oldest(self):
        """
        Two rows for one setting (two callers created it at once) must not
        break reads: the oldest row is the setting, for reads and writes.
        """
        async with get_session(self._engine) as session:
            now = datetime.now()
            rows = []
            for val in ("first", "second"):
                row = GlobalSettings(
                    var="dup_setting",
                    val=val,
                    parent_id=None,
                    created_time=now,
                    modified_time=now,
                    accessed_time=now,
                )
                session.add(row)
                await session.commit()
                rows.append(row)

            self.assertEqual(await get_setting(session, "dup_setting"), "first")
            self.assertTrue(await has_setting(session, "dup_setting"))
            record = await get_setting_record(session, "dup_setting")
            self.assertEqual(record.id, min(r.id for r in rows))

            await set_setting(session, "dup_setting", "updated")
            self.assertEqual(await get_setting(session, "dup_setting"), "updated")
            other = await session.get(GlobalSettings, max(r.id for r in rows))
            self.assertEqual(other.val, "second")

    async def test_get_setting_record_recursive(self):
        """
        Test that we can get child settings.
        """
        async with get_session(self._engine) as session:
            # with
            var0 = "test_root"
            val0 = "q"
            var1 = "test_nested"
            val1 = "r"

            # when
            now0 = datetime.now()
            setting0 = GlobalSettings(
                var=var0,
                val=val0,
                parent_id=None,
                created_time=now0,
                modified_time=now0,
                accessed_time=now0,
            )
            session.add(setting0)
            await session.commit()
            now1 = datetime.now()
            setting1 = GlobalSettings(
                var=var1,
                val=val1,
                parent_id=setting0.id,
                created_time=now1,
                modified_time=now1,
                accessed_time=now1,
            )
            session.add(setting1)
            await session.commit()

            # then
            self.assertEqual(setting0, await get_setting_record(session, var0))

            code = None
            try:
                await get_setting_record(session, var1)
            except TXWTFError as e:
                self.assertIsInstance(e, SettingsError)
                code, _ = e.args
            self.assertEqual(code, ErrorCode.SettingDoesntExist)
            self.assertEqual(
                setting1, await get_setting_record(session, var1, parent_id=setting0.id)
            )
            self.assertEqual(setting1, await get_setting_record(session, var0, var1))

    async def test_get_setting_record_recursive_create(self):
        """
        Test that we can get child settings, creating
        records on demand.
        """
        async with get_session(self._engine) as session:
            # with
            var0 = "test_root"
            val0 = "q"
            var1 = "test_nested"
            val1 = "r"

            # when
            now0 = datetime.now()
            setting0 = GlobalSettings(
                var=var0,
                val=val0,
                parent_id=None,
                created_time=now0,
                modified_time=now0,
                accessed_time=now0,
            )
            session.add(setting0)
            await session.commit()

            # then
            setting1 = await get_setting_record(
                session, var0, var1, create=True, default=val1, now=now0
            )
            self.assertIsNotNone(setting1)
            self.assertEqual(setting1.parent_id, setting0.id)
            self.assertEqual(setting1.val, val1)
            self.assertEqual(setting1.created_time, now0)

    async def test_set_setting_child(self):
        """
        Test that we can get child settings.
        """
        async with get_session(self._engine) as session:
            # with
            var0 = "test_root"
            val0 = "q"
            var1 = "test_nested"
            val1 = "r"

            # when
            await set_setting(session, var0, val0)
            await set_setting(session, var0, var1, val1)

            # then
            self.assertEqual(val0, await get_setting(session, var0))
            self.assertEqual(val1, await get_setting(session, var0, var1))
            self.assertTrue(await has_setting(session, var0, var1))
            # import pdb; pdb.set_trace()
            val = await list_setting(session, var0)
            self.assertEqual(set(val), {var1})
            self.assertEqual(set(await list_setting(session, var0, var1)), set())

    async def test_get_setting_parent_none(self):
        """
        Test verify that parent nodes return none
        """
        async with get_session(self._engine) as session:
            # with
            var0 = "test_root"
            var1 = "test_nested"
            val1 = "r"

            # when
            await set_setting(session, var0, var1, val1)

            # then
            self.assertIsNone(await get_setting(session, var0))
            self.assertEqual(await get_setting(session, var0, var1), val1)
            self.assertTrue(await has_setting(session, var0, var1))

    async def test_get_setting_parent_not_none(self):
        """
        Test verify that parent nodes can return a value
        """
        async with get_session(self._engine) as session:
            # with
            var0 = "test_root"
            val0 = "q"
            var1 = "test_nested"
            val1 = "r"

            # when
            await set_setting(session, var0, var1, val1)
            await set_setting(session, var0, val0)

            # then
            self.assertEqual(await get_setting(session, var0), val0)
            self.assertEqual(await get_setting(session, var0, var1), val1)
            self.assertTrue(await has_setting(session, var0, var1))

    async def test_site_logo(self):
        """
        Test default site logo setting.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(await get_site_logo(session), SITE_LOGO)

    async def test_site_logo_change(self):
        """
        Test changing site logo setting.
        """
        async with get_session(self._engine) as session:
            # with
            site_logo = "test.png"

            # when
            await set_setting(session, "site_logo", site_logo)

            # then
            self.assertEqual(await get_site_logo(session), site_logo)

    async def test_default_avatar(self):
        """
        Test default avatar setting.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(await get_default_avatar(session), AVATAR)

    async def test_default_avatar_change(self):
        """
        Test changing default avatar setting.
        """
        async with get_session(self._engine) as session:
            # with
            avatar = "test.png"

            # when
            await set_setting(session, "default_avatar", avatar)

            # then
            self.assertEqual(await get_default_avatar(session), avatar)

    async def test_create_default_global_avatar_populates_checksum(self):
        """Ensure default avatar seeding stores a file with a checksum and is idempotent."""
        async with get_session(self._engine) as session:
            with (
                tempfile.TemporaryDirectory() as tmpdir,
                patch("os.getcwd", return_value=tmpdir),
                patch.dict(os.environ),
            ):
                # The <cwd>/uploads fallback: CI and conftest set
                # TXWTF_STORAGE_PATH, which would take precedence (see
                # test_create_default_global_avatar_uses_storage_path).
                os.environ.pop("TXWTF_STORAGE_PATH", None)
                result = await create_default_global_avatar(session, self._engine)
                self.assertTrue(result["created"])
                self.assertIsNotNone(result["file_id"])

                stmt = select(UserFile).where(UserFile.id == result["file_id"])
                user_file = (await session.exec(stmt)).one()
                self.assertEqual(len(user_file.checksum_sha256), 64)
                self.assertTrue(
                    all(
                        c in "0123456789abcdef"
                        for c in user_file.checksum_sha256.lower()
                    )
                )

                stored_path = os.path.join(tmpdir, "uploads", user_file.storage_key)
                self.assertTrue(os.path.exists(stored_path))

                second_result = await create_default_global_avatar(
                    session, self._engine
                )
                self.assertTrue(second_result["exists"])
                self.assertEqual(second_result["file_id"], user_file.id)

    async def test_create_default_global_avatar_uses_storage_path(self):
        """The avatar file lands under TXWTF_STORAGE_PATH, where the API serves it."""
        async with get_session(self._engine) as session:
            with (
                tempfile.TemporaryDirectory() as storage,
                tempfile.TemporaryDirectory() as cwd,
                patch.dict(os.environ, {"TXWTF_STORAGE_PATH": storage}),
                patch("os.getcwd", return_value=cwd),
            ):
                result = await create_default_global_avatar(session, self._engine)
                self.assertTrue(result["created"])
                stored = os.listdir(os.path.join(storage, "global"))
                self.assertEqual(len(stored), 1)
                self.assertTrue(stored[0].startswith("default_avatar_"))
                self.assertFalse(os.path.exists(os.path.join(cwd, "uploads")))

    async def test_default_card_image(self):
        """
        Test default card image setting.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(await get_default_card_image(session), CARD_IMAGE)

    async def test_default_card_image_change(self):
        """
        Test changing card image setting.
        """
        async with get_session(self._engine) as session:
            # with
            default_card = "test.png"

            # when
            await set_setting(session, "default_card", default_card)

            # then
            self.assertEqual(await get_default_card_image(session), default_card)

    async def test_default_header_image(self):
        """
        Test default header image setting.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(await get_default_header_image(session), HEADER_IMAGE)

    async def test_default_header_image_change(self):
        """
        Test changing header image setting.
        """
        async with get_session(self._engine) as session:
            # with
            default_header = "test.png"

            # when
            await set_setting(session, "default_header", default_header)

            # then
            self.assertEqual(await get_default_header_image(session), default_header)

    async def test_password_special_symbols(self):
        """
        Test default password special symbols setting.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(
                await get_password_special_symbols(session), PASSWORD_SPECIAL_SYMBOLS
            )

    async def test_password_special_symbols_change(self):
        """
        Test changing password special symbols setting.
        """
        async with get_session(self._engine) as session:
            # with
            special_sym = "$%^&"

            # when
            await set_setting(session, "passwd_special_symbols", special_sym)

            # then
            self.assertEqual(await get_password_special_symbols(session), special_sym)

    async def test_password_min_length(self):
        """
        Test default password minimumm length.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(
                await get_password_min_length(session), PASSWORD_MINIMUM_LENGTH
            )

    async def test_password_min_length_change(self):
        """
        Test changing password minimum length setting.
        """
        async with get_session(self._engine) as session:
            # with
            min_length = 10

            # when
            await set_setting(session, "passwd_minimum_length", min_length)

            # then
            self.assertEqual(await get_password_min_length(session), min_length)

    async def test_password_max_length(self):
        """
        Test default password maximum length.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(
                await get_password_max_length(session), PASSWORD_MAXIMUM_LENGTH
            )

    async def test_password_max_length_change(self):
        """
        Test changing password maximum length setting.
        """
        async with get_session(self._engine) as session:
            # with
            max_length = 128

            # when
            await set_setting(session, "passwd_maximum_length", max_length)

            # then
            self.assertEqual(await get_password_max_length(session), max_length)

    async def test_password_special_symbols_enabled(self):
        """
        Test default password special symbols enabled flag.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(
                await get_password_special_symbols_enabled(session),
                PASSWORD_SPECIAL_SYMBOLS_ENABLED,
            )

    async def test_password_special_symbols_enabled_change(self):
        """
        Test changing password special symbols enabled flag setting.
        """
        async with get_session(self._engine) as session:
            # with
            special_symbols_enabled = 0

            # when
            await set_setting(
                session, "passwd_special_sym_enabled", special_symbols_enabled
            )

            # then
            self.assertEqual(
                await get_password_special_symbols_enabled(session),
                special_symbols_enabled,
            )

    async def test_password_min_length_enabled(self):
        """
        Test default password min length enabled flag.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(
                await get_password_min_length_enabled(session),
                PASSWORD_MINIMUM_LENGTH_ENABLED,
            )

    async def test_password_min_length_enabled_change(self):
        """
        Test changing password min length enabled flag setting.
        """
        async with get_session(self._engine) as session:
            # with
            min_length_enabled = 0

            # when
            await set_setting(session, "passwd_minimum_len_enabled", min_length_enabled)

            # then
            self.assertEqual(
                await get_password_min_length_enabled(session), min_length_enabled
            )

    async def test_password_max_length_enabled(self):
        """
        Test default password max length enabled flag.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(
                await get_password_max_length_enabled(session),
                PASSWORD_MAXIMUM_LENGTH_ENABLED,
            )

    async def test_password_max_length_enabled_change(self):
        """
        Test changing password max length enabled flag setting.
        """
        async with get_session(self._engine) as session:
            # with
            max_length_enabled = 0

            # when
            await set_setting(session, "passwd_maximum_len_enabled", max_length_enabled)

            # then
            self.assertEqual(
                await get_password_max_length_enabled(session), max_length_enabled
            )

    async def test_password_digit_enabled(self):
        """
        Test default password digit enabled flag.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(
                await get_password_digit_enabled(session), PASSWORD_DIGIT_ENABLED
            )

    async def test_password_digit_enabled_change(self):
        """
        Test changing password digit enabled flag setting.
        """
        async with get_session(self._engine) as session:
            # with
            digit_enabled = 0

            # when
            await set_setting(session, "passwd_digit_enabled", digit_enabled)

            # then
            self.assertEqual(await get_password_digit_enabled(session), digit_enabled)

    async def test_password_upper_enabled(self):
        """
        Test default password upper enabled flag.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(
                await get_password_upper_enabled(session), PASSWORD_UPPER_ENABLED
            )

    async def test_password_uppper_enabled_change(self):
        """
        Test changing password upper enabled flag setting.
        """
        async with get_session(self._engine) as session:
            # with
            upper_enabled = 0

            # when
            await set_setting(session, "passwd_upper_enabled", upper_enabled)

            # then
            self.assertEqual(await get_password_upper_enabled(session), upper_enabled)

    async def test_password_lower_enabled(self):
        """
        Test default password lower enabled flag.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(
                await get_password_lower_enabled(session), PASSWORD_LOWER_ENABLED
            )

    async def test_password_lower_enabled_change(self):
        """
        Test changing password lower enabled flag setting.
        """
        async with get_session(self._engine) as session:
            # with
            lower_enabled = 0

            # when
            await set_setting(session, "passwd_lower_enabled", lower_enabled)

            # then
            self.assertEqual(await get_password_lower_enabled(session), lower_enabled)

    async def test_email_validate_deliverability_enabled(self):
        """
        Test default email validate deliverability enabled flag.
        """
        async with get_session(self._engine) as session:
            self.assertEqual(
                await get_email_validate_deliverability_enabled(session),
                EMAIL_VALIDATE_DELIVERABILITY_ENABLED,
            )

    async def test_email_validate_deliverability_enabled_change(self):
        """
        Test email validate deliverability enabled flag setting.
        """
        async with get_session(self._engine) as session:
            # with
            enabled = 0

            # when
            await set_setting(session, "email_validate_deliv_enabled", enabled)

            # then
            self.assertEqual(
                await get_email_validate_deliverability_enabled(session), enabled
            )

    async def test_password_check(self):
        """
        Test that password checking works as expected with default flags.
        """
        async with get_session(self._engine) as session:
            # with
            password = "asDf1234#!1"

            # when
            success = True
            try:
                await password_check(session, password)
            except:
                success = False

            # then
            self.assertTrue(success)

    async def test_password_check_error_min_length(self):
        """
        Test that password checking fails on default min length.
        """
        async with get_session(self._engine) as session:
            # with
            password = "aD1#!1"

            # when
            code = None
            try:
                await password_check(session, password)
            except TXWTFError as e:
                self.assertIsInstance(e, PasswordError)
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.PasswordTooShort)

    async def test_password_check_error_max_length(self):
        """
        Test that password checking fails on default max length.
        """
        async with get_session(self._engine) as session:
            # with
            password = "asDf1234#!1"
            await set_setting(session, "passwd_maximum_length", 8)

            # when
            code = None
            try:
                await password_check(session, password)
            except TXWTFError as e:
                self.assertIsInstance(e, PasswordError)
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.PasswordTooLong)

    async def test_password_check_error_missing_digit(self):
        """
        Test that password checking fails on missing digit.
        """
        async with get_session(self._engine) as session:
            # with
            password = "asDfFDSA#!!"

            # when
            code = None
            try:
                await password_check(session, password)
            except TXWTFError as e:
                self.assertIsInstance(e, PasswordError)
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.PasswordMissingDigit)

    async def test_password_check_error_missing_upper(self):
        """
        Test that password checking fails on missing upper case character.
        """
        async with get_session(self._engine) as session:
            # with
            password = "asdf1234#!1"

            # when
            code = None
            try:
                await password_check(session, password)
            except TXWTFError as e:
                self.assertIsInstance(e, PasswordError)
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.PasswordMissingUpper)

    async def test_password_check_error_missing_lower(self):
        """
        Test that password checking fails on missing lower case character.
        """
        async with get_session(self._engine) as session:
            # with
            password = "ASDF1234#!1"

            # when
            code = None
            try:
                await password_check(session, password)
            except TXWTFError as e:
                self.assertIsInstance(e, PasswordError)
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.PasswordMissingLower)

    async def test_password_check_error_missing_symbol(self):
        """
        Test that password checking fails on missing symbol.
        """
        async with get_session(self._engine) as session:
            # with
            password = "asDf1234131"

            # when
            code = None
            try:
                await password_check(session, password)
            except TXWTFError as e:
                self.assertIsInstance(e, PasswordError)
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.PasswordMissingSymbol)

    async def test_password_check_symbol_disabled(self):
        """
        Test that password checking works with symbol flag disabled.
        """
        async with get_session(self._engine) as session:
            # with
            password = "asDf1234!1"
            await set_setting(session, "passwd_special_sym_enabled", 0)

            # when
            success = True
            try:
                await password_check(session, password)
            except:
                success = False

            # then
            self.assertTrue(success)

    async def test_password_check_symbol_disabled_when_empty(self):
        """
        Test that password checking works when no special
        symbols are specified.
        """
        async with get_session(self._engine) as session:
            # with
            password = "asDf1234!1"
            await set_setting(session, "passwd_special_symbols", "")

            # when
            success = True
            try:
                await password_check(session, password)
            except:
                success = False

            # then
            self.assertTrue(success)

    async def test_password_check_min_length_disabled(self):
        """
        Test that password checking works with min length flag disabled.
        """
        async with get_session(self._engine) as session:
            # with
            password = "Aa#4!1"
            await set_setting(session, "passwd_minimum_length", 10)
            await set_setting(session, "passwd_minimum_len_enabled", 0)

            # when
            success = True
            try:
                await password_check(session, password)
            except:
                success = False

            # then
            self.assertTrue(success)

    async def test_password_check_max_length_disabled(self):
        """
        Test that password checking works with max length flag disabled.
        """
        async with get_session(self._engine) as session:
            # with
            password = "Aa#4!1"
            await set_setting(session, "passwd_minimum_length", 1)
            await set_setting(session, "passwd_maximum_length", 4)
            await set_setting(session, "passwd_maximum_len_enabled", 0)

            # when
            success = True
            try:
                await password_check(session, password)
            except:
                success = False

            # then
            self.assertTrue(success)

    async def test_password_check_digit_disabled(self):
        """
        Test that password checking works with digit flag disabled.
        """
        async with get_session(self._engine) as session:
            # with
            password = "asDffdsa#!1"
            await set_setting(session, "passwd_digit_enabled", 0)

            # when
            success = True
            try:
                await password_check(session, password)
            except:
                success = False

            # then
            self.assertTrue(success)

    async def test_password_check_upper_disabled(self):
        """
        Test that password checking works with upper flag disabled.
        """
        async with get_session(self._engine) as session:
            # with
            password = "asdffdsa#!1"
            await set_setting(session, "passwd_upper_enabled", 0)

            # when
            success = True
            try:
                await password_check(session, password)
            except:
                success = False

            # then
            self.assertTrue(success)

    async def test_password_check_lower_disabled(self):
        """
        Test that password checking works with lower flag disabled.
        """
        async with get_session(self._engine) as session:
            # with
            password = "ASDFFDSA#!1"
            await set_setting(session, "passwd_lower_enabled", 0)

            # when
            success = True
            try:
                await password_check(session, password)
            except:
                success = False

            # then
            self.assertTrue(success)

    async def test_get_default_group(self):
        """
        Test getting the default group.
        """
        async with get_session(self._engine) as session:
            # with
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)
            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            group = await get_default_group(session, request, cur_time)

            # then
            self.assertTrue(group.name, await get_default_user_group(session))

    async def test_register_user(self):
        """
        Test registering a user.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            await register_user(
                session, username, password, password, name, email, request, cur_time
            )

            # then
            ## check user
            user = (await session.exec(select(User))).first()
            self.assertEqual(user.email, email)
            self.assertEqual(user.name, name)
            self.assertTrue(check_password_hash(user.password, password))
            self.assertTrue(datetimes_equal(user.created_time, cur_time))
            self.assertEqual(user.avatar_url, await get_default_avatar(session))
            self.assertEqual(user.card_image_url, await get_default_card_image(session))
            self.assertEqual(
                user.header_image_url, await get_default_header_image(session)
            )
            self.assertEqual(user.header_text, name)
            self.assertEqual(user.description, "{} is on the scene".format(name))
            self.assertEqual(user.email_verified, False)
            self.assertEqual(user.last_login, None)
            self.assertEqual(user.last_login_addr, None)
            self.assertEqual(user.view_count, 0)
            self.assertEqual(user.post_view_count, 0)
            self.assertEqual(user.username, username)
            self.assertEqual(user.post_count, 0)

            ## check logs
            new_change = (await session.exec(select(SystemLog))).first()
            self.assertEqual(new_change.user_id, user.id)
            self.assertEqual(new_change.event_code, SystemLogEventCode.UserCreate)
            self.assertTrue(datetimes_equal(new_change.event_time, cur_time))
            self.assertEqual(
                new_change.event_desc,
                "creating new user {} [{}]".format(user.username, user.id),
            )
            self.assertEqual(new_change.referrer, request.referrer)
            self.assertEqual(new_change.user_agent, request.user_agent)
            self.assertEqual(
                new_change.remote_addr, request.headers.get("X-Forwarded-For")
            )
            self.assertEqual(new_change.endpoint, request.endpoint)

    async def test_register_email_exists(self):
        """
        Test that there is an error if an email already exists.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            await register_user(
                session, username, password, password, name, email, request, cur_time
            )

            code = None
            try:
                await register_user(
                    session,
                    username,
                    password,
                    password,
                    name,
                    email,
                    request,
                    cur_time,
                )
            except TXWTFError as e:
                self.assertIsInstance(e, RegistrationError)
                code, _ = e.args

            self.assertEqual(code, ErrorCode.EmailExists)

    async def test_register_invalid_username(self):
        """
        Test that registration fails if a username isn't a valid identifier
        """
        async with get_session(self._engine) as session:
            # with
            username = "#asdf"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            code = None
            try:
                await register_user(
                    session,
                    username,
                    password,
                    password,
                    name,
                    email,
                    request,
                    cur_time,
                )
            except TXWTFError as e:
                self.assertIsInstance(e, RegistrationError)
                code, _ = e.args

            self.assertEqual(code, ErrorCode.InvalidIdentifier)

    async def test_register_username_exists(self):
        """
        Test that there is an error if a username already exists.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            await register_user(
                session, username, password, password, name, email, request, cur_time
            )

            code = None
            try:
                # change the email to trigger a username error instead
                email = email + ".net"
                await register_user(
                    session,
                    username,
                    password,
                    password,
                    name,
                    email,
                    request,
                    cur_time,
                )
            except TXWTFError as e:
                self.assertIsInstance(e, RegistrationError)
                code, _ = e.args

            self.assertEqual(code, ErrorCode.UsernameExists)

    async def test_register_invalid_email(self):
        """
        Test that there is an error if an unallowed test email is used
        for registration.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@localhost"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            code = None
            try:
                await register_user(
                    session,
                    username,
                    password,
                    password,
                    name,
                    email,
                    request,
                    cur_time,
                )
            except TXWTFError as e:
                self.assertIsInstance(e, RegistrationError)
                code, _ = e.args

            self.assertEqual(code, ErrorCode.InvalidEmail)

    async def test_register_invalid_email_2(self):
        """
        Test that there is an error if a malformed email is used
        for registration.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@localhost .com"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            code = None
            try:
                await register_user(
                    session,
                    username,
                    password,
                    password,
                    name,
                    email,
                    request,
                    cur_time,
                )
            except TXWTFError as e:
                self.assertIsInstance(e, RegistrationError)
                code, _ = e.args

            self.assertEqual(code, ErrorCode.InvalidEmail)

    async def test_register_password_mismatch(self):
        """
        Test that there is an error if the password and
        verify_password don't match.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            code = None
            try:
                await register_user(
                    session,
                    username,
                    password,
                    password + "foo",
                    name,
                    email,
                    request,
                    cur_time,
                )
            except TXWTFError as e:
                self.assertIsInstance(e, RegistrationError)
                code, _ = e.args

            self.assertEqual(code, ErrorCode.PasswordMismatch)

    async def test_register_password_check_fail(self):
        """
        Test that there is an error if the password fails the password
        check.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "password"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            code = None
            try:
                await register_user(
                    session,
                    username,
                    password,
                    password,
                    name,
                    email,
                    request,
                    cur_time,
                )
            except TXWTFError as e:
                self.assertIsInstance(e, PasswordError)
                code, _ = e.args

            self.assertIsNotNone(code)

    async def test_register_user_with_default_group(self):
        """
        Test registering a user after a default group is set.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            user = await register_user(
                session,
                username,
                password,
                password,
                name,
                email,
                request,
                cur_time,
                True,
            )

            # then
            group = await get_group(
                session, group_name=await get_default_user_group(session)
            )
            self.assertTrue(await is_user_in_group(session, group.id, user.id))

    async def test_execute_login(self):
        """
        Test registering then loggin in a user.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            await register_user(
                session, username, password, password, name, email, request, cur_time
            )

            request.endpoint = "/login"
            user, _ = await execute_login(
                session,
                username,
                password,
                self._jwt_secret,
                self._jwt_algorithm,
                request,
                cur_time=cur_time,
            )

            # then
            ## check logs
            user_changes = await session.exec(
                select(SystemLog).order_by(SystemLog.id.desc())
            )
            last_changes = user_changes.all()
            # At least 3 entries: register, add to group, login
            # May be more due to default group permission setup
            self.assertGreaterEqual(len(last_changes), 3)
            last_user_change = last_changes[0]
            self.assertEqual(last_user_change.user_id, user.id)
            self.assertEqual(last_user_change.event_code, SystemLogEventCode.UserLogin)
            self.assertTrue(datetimes_equal(last_user_change.event_time, cur_time))
            self.assertEqual(
                last_user_change.event_desc,
                "user {} [{}] logged in from {}".format(
                    user.username, user.id, headers["X-Forwarded-For"]
                ),
            )
            self.assertEqual(last_user_change.referrer, request.referrer)
            self.assertEqual(last_user_change.user_agent, request.user_agent)
            self.assertEqual(
                last_user_change.remote_addr, request.headers.get("X-Forwarded-For")
            )
            self.assertEqual(last_user_change.endpoint, request.endpoint)

    async def test_execute_login_user_doesnt_exist(self):
        """
        Test logging in when user doesn't exist, triggering an error.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/login"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            code = None
            try:
                await execute_login(
                    session,
                    username,
                    password,
                    self._jwt_secret,
                    self._jwt_algorithm,
                    request,
                    cur_time=cur_time,
                )
            except TXWTFError as e:
                self.assertIsInstance(e, LoginError)
                code, msg = e.args

            # then
            self.assertEqual(code, ErrorCode.InvalidCredentials)
            self.assertEqual(msg, "Access denied!")

    async def test_execute_login_password_error(self):
        """
        Test registering then logging in a user with a wrong password
        triggering an error.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            await register_user(
                session, username, password, password, name, email, request, cur_time
            )

            request.endpoint = "/login"
            code = None
            try:
                await execute_login(
                    session,
                    username,
                    password + "foo",
                    self._jwt_secret,
                    self._jwt_algorithm,
                    request,
                    cur_time=cur_time,
                )
            except TXWTFError as e:
                self.assertIsInstance(e, LoginError)
                code, msg = e.args

            self.assertEqual(code, ErrorCode.InvalidCredentials)
            self.assertEqual(msg, "Access denied!")

    async def test_execute_logout(self):
        """
        Test that calling execute_logout writes the expected
        records to database.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )
            request_login = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint="/login",
                remote_addr=remote_addr,
                headers=headers,
            )
            request_logout = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint="/logout",
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            await register_user(
                session, username, password, password, name, email, request
            )

            user, session_payload = await execute_login(
                session,
                username,
                password,
                self._jwt_secret,
                self._jwt_algorithm,
                request_login,
            )

            session_verified = True
            try:
                await authorized_session_verify(
                    session, session_payload["uuid"], self._jwt_secret
                )
            except:
                session_verified = False

            cur_time = datetime.now()
            await execute_logout(
                session,
                session_payload["uuid"],
                self._jwt_secret,
                user,
                request_logout,
                cur_time,
            )

            session_verified_post_logout = True
            try:
                await authorized_session_verify(
                    session, session_payload["uuid"], self._jwt_secret
                )
            except:
                session_verified_post_logout = False

            # then
            self.assertTrue(session_verified)
            self.assertFalse(session_verified_post_logout)

            user_changes = await session.exec(
                select(SystemLog).order_by(SystemLog.id.desc())
            )
            last_user_change = user_changes.all()[1]
            self.assertEqual(last_user_change.user_id, user.id)
            self.assertEqual(last_user_change.event_code, SystemLogEventCode.UserLogout)
            self.assertTrue(datetimes_equal(last_user_change.event_time, cur_time))
            self.assertEqual(
                last_user_change.event_desc,
                "user {} [{}] logged out from {}".format(
                    user.username, user.id, headers["X-Forwarded-For"]
                ),
            )
            self.assertEqual(last_user_change.referrer, request_logout.referrer)
            self.assertEqual(last_user_change.user_agent, request_logout.user_agent)
            self.assertEqual(
                last_user_change.remote_addr,
                request_logout.headers.get("X-Forwarded-For"),
            )
            self.assertEqual(last_user_change.endpoint, request_logout.endpoint)

    def test_auth_jwt(self):
        """
        Test signing and decoding a JWT.
        """
        # with
        secret = txwtf.core.gen_secret()
        algo = DEFAULT_JWT_ALGORITHM
        user_id = 42

        # when
        payload = sign_jwt(secret, algo, user_id)
        token = payload["token"]
        payload_decoded = decode_jwt(secret, algo, token)
        del payload["token"]

        # then
        self.assertEqual(payload, payload_decoded)

    def test_auth_jwt_new_secret(self):
        """
        Test signing and decoding a JWT fails when using a new secret.
        """
        # with
        secret = txwtf.core.gen_secret()
        algo = DEFAULT_JWT_ALGORITHM
        user_id = 42

        # when
        payload = sign_jwt(secret, algo, user_id)
        token = payload["token"]
        secret = txwtf.core.gen_secret()  # secret refresh invalidates token
        error = None
        try:
            decode_jwt(secret, algo, token)
        except TXWTFError as e:
            # then
            error = e
            self.assertIsInstance(e, AuthorizedSessionError)
        self.assertIsNotNone(error)

    def test_auth_jwt_malformed(self):
        """
        Test decoding a malformed token raises AuthorizedSessionError
        (a clean 401) rather than escaping as an uncaught jwt error
        (which would surface as a 500). Regression test for the upload
        path sending a non-JWT "Bearer null" token.
        """
        # with
        secret = txwtf.core.gen_secret()
        algo = DEFAULT_JWT_ALGORITHM

        for token in ("null", "undefined", "", "not.a.jwt", "abc"):
            # when
            error = None
            try:
                decode_jwt(secret, algo, token)
            except TXWTFError as e:
                error = e
            # then
            self.assertIsInstance(error, AuthorizedSessionError)

    async def test_authorized_sessions_default(self):
        """
        There should be no authorized sessions on startup.
        """
        async with get_session(self._engine) as session:
            # when
            sess = await authorized_sessions(session)

            # then
            self.assertEqual(len(sess), 0)

    async def test_authorized_session_launch(self):
        """
        Do a spot check of an authorized session launch
        happy path.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            expire_delta = timedelta(hours=1)
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            user = await register_user(
                session, username, password, password, name, email, request, cur_time
            )
            request.endpoint = "/login"

            session_payload = await authorized_session_launch(
                session,
                user.id,
                self._jwt_secret,
                self._jwt_algorithm,
                request,
                expire_delta,
                cur_time,
            )

            sessions = await authorized_sessions(session)

            # then
            self.assertEqual(len(sessions), 1)
            self.assertEqual(sessions[0].user_id, user.id)
            self.assertEqual(sessions[0].user_id, session_payload["user_id"])
            self.assertTrue(
                datetimes_equal(sessions[0].expires_time, cur_time + expire_delta)
            )
            self.assertEqual(sessions[0].uuid, session_payload["uuid"])
            self.assertEqual(sessions[0].hashed_secret, hash(self._jwt_secret))

            user_changes = await session.exec(
                select(SystemLog).order_by(SystemLog.id.desc())
            )
            last_user_change = user_changes.first()
            self.assertEqual(last_user_change.user_id, user.id)
            self.assertEqual(
                last_user_change.event_code, SystemLogEventCode.LaunchSession
            )
            self.assertTrue(datetimes_equal(last_user_change.event_time, cur_time))
            self.assertEqual(
                last_user_change.event_desc,
                "launching session {}".format(session_payload["uuid"]),
            )
            self.assertEqual(last_user_change.referrer, request.referrer)
            self.assertEqual(last_user_change.user_agent, request.user_agent)
            self.assertEqual(
                last_user_change.remote_addr, request.headers.get("X-Forwarded-For")
            )
            self.assertEqual(last_user_change.endpoint, request.endpoint)

    async def test_authorized_session_launch_invalid_user(self):
        """
        Try authorizing a session with an invalid user id.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            expire_delta = timedelta(hours=1)
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            code = None
            try:
                await authorized_session_launch(
                    session,
                    31337,
                    self._jwt_secret,
                    self._jwt_algorithm,
                    request,
                    expire_delta,
                    cur_time,
                )
            except TXWTFError as e:
                self.assertIsInstance(e, AuthorizedSessionError)
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.InvalidUser)

    async def test_authorized_session_launch_disabled_user(self):
        """
        Try authorizing a session with a valid user but one
        that has been disabled.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            expire_delta = timedelta(hours=1)
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            user = await register_user(
                session, username, password, password, name, email, request, cur_time
            )
            request.endpoint = "/login"

            user.enabled = False
            await session.commit()

            code = None
            try:
                await authorized_session_launch(
                    session,
                    user.id,
                    self._jwt_secret,
                    self._jwt_algorithm,
                    request,
                    expire_delta,
                    cur_time,
                )
            except TXWTFError as e:
                self.assertIsInstance(e, AuthorizedSessionError)
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.DisabledUser)

    async def test_authorized_session_verify_fail_unknown_session(self):
        """
        Try verifying a session that is unknown and failing.
        """
        async with get_session(self._engine) as session:
            # when
            code = None
            try:
                await authorized_session_verify(
                    session, str(uuid.uuid4()), self._jwt_secret
                )
            except TXWTFError as e:
                self.assertIsInstance(e, AuthorizedSessionError)
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.UknownSession)

    async def test_authorized_session_verify(self):
        """
        Do a spot check of an authorized session launch and verify
        happy path.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            expire_delta = timedelta(hours=1)
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            user = await register_user(
                session, username, password, password, name, email, request, cur_time
            )
            request.endpoint = "/login"

            session_payload = await authorized_session_launch(
                session,
                user.id,
                self._jwt_secret,
                self._jwt_algorithm,
                request,
                expire_delta,
                cur_time,
            )

            code = None
            try:
                await authorized_session_verify(
                    session, session_payload["uuid"], self._jwt_secret
                )
            except TXWTFError as e:
                code, _ = e.args

            self.assertIsNone(code)

    async def test_authorized_session_verify_expiry_fail(self):
        """
        Fail verifying an authorized session that expired.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            expire_delta = timedelta(seconds=1)
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            user = await register_user(
                session, username, password, password, name, email, request, cur_time
            )
            request.endpoint = "/login"

            session_payload = await authorized_session_launch(
                session,
                user.id,
                self._jwt_secret,
                self._jwt_algorithm,
                request,
                expire_delta,
                cur_time,
            )

            await asyncio.sleep(1)
            code = None
            try:
                await authorized_session_verify(
                    session, session_payload["uuid"], self._jwt_secret
                )
            except TXWTFError as e:
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.ExpiredSession)

    async def test_authorized_session_verify_secret_mismatch(self):
        """
        Fail verifying an authorized session generated from a
        different secret.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            expire_delta = timedelta(hours=1)
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            user = await register_user(
                session, username, password, password, name, email, request, cur_time
            )
            request.endpoint = "/login"

            session_payload = await authorized_session_launch(
                session,
                user.id,
                self._jwt_secret,
                self._jwt_algorithm,
                request,
                expire_delta,
                cur_time,
            )

            code = None
            try:
                await authorized_session_verify(
                    session, session_payload["uuid"], txwtf.core.gen_secret()
                )
            except TXWTFError as e:
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.InvalidSession)

    async def test_authorized_session_verify_disabled_user(self):
        """
        Fail verifying an authorized session generated from a
        disabled user.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            expire_delta = timedelta(hours=1)
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            user = await register_user(
                session, username, password, password, name, email, request, cur_time
            )
            request.endpoint = "/login"

            session_payload = await authorized_session_launch(
                session,
                user.id,
                self._jwt_secret,
                self._jwt_algorithm,
                request,
                expire_delta,
                cur_time,
            )

            user.enabled = False
            await session.commit()

            code = None
            try:
                await authorized_session_verify(
                    session, session_payload["uuid"], self._jwt_secret
                )
            except TXWTFError as e:
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.DisabledUser)

    async def test_authorized_session_verify_deactivated_session(self):
        """
        Fail verifying an authorized session that has been
        deactivated.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            expire_delta = timedelta(hours=1)
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            user = await register_user(
                session, username, password, password, name, email, request, cur_time
            )
            request.endpoint = "/login"

            session_payload = await authorized_session_launch(
                session,
                user.id,
                self._jwt_secret,
                self._jwt_algorithm,
                request,
                expire_delta,
                cur_time,
            )

            code = None
            try:
                await authorized_session_verify(
                    session, session_payload["uuid"], self._jwt_secret
                )
            except TXWTFError as e:
                code, _ = e.args

            # then
            self.assertIsNone(code)

            request.endpoint = "/logout"
            await authorized_session_deactivate(
                session, session_payload["uuid"], request, cur_time
            )

            code = None
            try:
                await authorized_session_verify(
                    session, session_payload["uuid"], self._jwt_secret
                )
            except TXWTFError as e:
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.DeactivatedSession)

    async def test_get_user(self):
        """
        Test returning a user given a database session and user id.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            user = await register_user(
                session, username, password, password, name, email, request, cur_time
            )
            test_user = await get_user(session, user.id)

            # then
            self.assertEqual(user, test_user)

    async def test_get_user_from_username(self):
        """
        Test returning a user given a database session and user id.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            user = await register_user(
                session, username, password, password, name, email, request, cur_time
            )

            # then
            self.assertEqual(
                await get_user(session, user_id=user.id),
                await get_user(session, username=user.username),
            )

    async def test_get_user_multiple_users(self):
        """
        Test returning a list of users if we don't provide
        user_id and username.
        """
        async with get_session(self._engine) as session:
            # with
            username = "root"
            password = "asDf1234#!1"
            name = "admin"
            email = "root@tx.wtf"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now()

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when
            user = await register_user(
                session, username, password, password, name, email, request, cur_time
            )
            username = "root2"
            email = "root2@tx.wtf"
            user2 = await register_user(
                session, username, password, password, name, email, request, cur_time
            )

            # then
            users = await get_user(session)
            self.assertIn(user, users, "missing user")
            self.assertIn(user2, users, "missing user")

    async def test_get_user_invalid(self):
        """
        Test that we throw an error if the user id is invalid.
        """
        async with get_session(self._engine) as session:
            # when
            code = None
            try:
                await get_user(session, 420)
            except TXWTFError as e:
                self.assertIsInstance(e, UserError)
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.InvalidUser)

    async def test_get_groups(self):
        """
        Test for the initial state of groups.
        """
        async with get_session(self._engine) as session:
            # when
            groups = await get_groups(session)

            # then
            self.assertEqual(0, len(groups))

    async def test_create_group(self):
        """
        Test for group creation.
        """
        async with get_session(self._engine) as session:
            # with
            group = "group1"

            # when
            await create_group(session, group)
            groups = await get_groups(session)

            # then
            self.assertTrue(await has_group(session, group_name=group))
            self.assertEqual(1, len(groups))
            self.assertIn(
                await get_group(session, group_name=group), groups, "missing group"
            )

            system_changes = await session.exec(
                select(SystemLog).order_by(SystemLog.id.asc())
            )
            last_changes = system_changes.all()
            self.assertEqual(last_changes[0].event_code, SystemLogEventCode.GroupCreate)
            self.assertEqual(
                last_changes[0].event_desc,
                "creating new group {} [{}]".format(groups[0].name, groups[0].id),
            )

    async def test_create_multiple_groups(self):
        """
        Test for group creation and that we have the correct
        number of groups.
        """
        async with get_session(self._engine) as session:
            # with
            group1 = "group1"
            group2 = "group2"

            # when
            await create_group(session, group1)
            await create_group(session, group2)
            groups = await get_groups(session)

            # then
            self.assertEqual(2, len(groups))
            self.assertIn(
                await get_group(session, group_name=group1), groups, "missing group"
            )
            self.assertIn(
                await get_group(session, group_name=group2), groups, "missing group"
            )

            system_changes = await session.exec(
                select(SystemLog).order_by(SystemLog.id.asc())
            )
            last_changes = system_changes.all()
            for i in [0, 1]:
                self.assertEqual(
                    last_changes[i].event_code, SystemLogEventCode.GroupCreate
                )
                self.assertEqual(
                    last_changes[i].event_desc,
                    "creating new group {} [{}]".format(groups[i].name, groups[i].id),
                )

    async def test_remove_group(self):
        """
        Test for group removal.
        """
        async with get_session(self._engine) as session:
            # with
            group1 = "group1"
            group2 = "group2"

            # when
            await create_group(session, group1)
            await create_group(session, group2)
            groups = await get_groups(session)

            # then
            self.assertTrue(await has_group(session, group_name=group1))
            self.assertTrue(await has_group(session, group_name=group2))

            # when
            await remove_group(session, group2)

            # then
            self.assertTrue(await has_group(session, group_name=group1))
            self.assertFalse(await has_group(session, group_name=group2))

            system_changes = await session.exec(
                select(SystemLog).order_by(SystemLog.id.asc())
            )
            last_changes = system_changes.all()
            for i in [0, 1]:
                self.assertEqual(
                    last_changes[i].event_code, SystemLogEventCode.GroupCreate
                )
                self.assertEqual(
                    last_changes[i].event_desc,
                    "creating new group {} [{}]".format(groups[i].name, groups[i].id),
                )
            self.assertEqual(last_changes[2].event_code, SystemLogEventCode.GroupDelete)
            self.assertEqual(
                last_changes[2].event_desc,
                "deleting group {} [{}]".format(groups[1].name, groups[1].id),
            )

    async def test_is_user_in_group(self):
        """
        Test that is_user_in_group throws if invalid group.
        """
        async with get_session(self._engine) as session:
            # with
            group1 = "group1"
            group_id = 31337
            user_id = 420

            # then
            try:
                await is_user_in_group(session, group_id, user_id)
            except TXWTFError as e:
                self.assertIsInstance(e, GroupError)
                code, _ = e.args
            self.assertEqual(code, ErrorCode.InvalidGroup)

            # when
            group = await create_group(session, group1)

            # then
            self.assertFalse(await is_user_in_group(session, group.id, user_id))

    async def test_add_user_to_group(self):
        """
        Test for group creation and that we have the correct
        number of groups.
        """
        async with get_session(self._engine) as session:
            # with
            group1_name = "group1"
            group2_name = "group2"
            user_id = 420

            # when
            group1 = await create_group(session, group1_name)
            group2 = await create_group(session, group2_name)
            groups = await get_groups(session)

            # then
            self.assertFalse(await is_user_in_group(session, group1.id, user_id))
            self.assertFalse(await is_user_in_group(session, group2.id, user_id))

            # when
            await add_user_to_group(session, group1.id, user_id)

            # then
            self.assertTrue(await is_user_in_group(session, group1.id, user_id))
            self.assertFalse(await is_user_in_group(session, group2.id, user_id))

            system_changes = await session.exec(
                select(SystemLog).order_by(SystemLog.id.asc())
            )
            last_changes = system_changes.all()
            for i in [0, 1]:
                self.assertEqual(
                    last_changes[i].event_code, SystemLogEventCode.GroupCreate
                )
                self.assertEqual(
                    last_changes[i].event_desc,
                    "creating new group {} [{}]".format(groups[i].name, groups[i].id),
                )
            self.assertEqual(
                last_changes[2].event_code, SystemLogEventCode.GroupAddUser
            )
            self.assertEqual(
                last_changes[2].event_desc,
                "added user {} to group {}".format(user_id, groups[0].id),
            )

    async def test_remove_user_from_group_failure(self):
        """
        Test that is_user_in_group throws if invalid group.
        """
        async with get_session(self._engine) as session:
            # with
            group1 = "group1"
            user_id = 420

            # when
            group = await create_group(session, group1)

            # then
            try:
                await remove_user_from_group(session, group.id, user_id)
            except TXWTFError as e:
                self.assertIsInstance(e, GroupError)
                code, _ = e.args
            self.assertEqual(code, ErrorCode.GroupMissingUser)

            # then
            self.assertFalse(await is_user_in_group(session, group.id, user_id))

    async def test_remove_user_from_group(self):
        """
        Test that we can add then remove a user from a group.
        """
        async with get_session(self._engine) as session:
            # with
            group1 = "group1"
            user_id = 420

            # when
            group = await create_group(session, group1)
            await add_user_to_group(session, group.id, user_id)

            # then
            self.assertTrue(await is_user_in_group(session, group.id, user_id))

            # when
            await remove_user_from_group(session, group.id, user_id)

            # then
            self.assertFalse(await is_user_in_group(session, group.id, user_id))

    async def test_remove_user_from_group_when_group_delete(self):
        """
        Test that a user is removed properly when a group is deleted.
        """
        async with get_session(self._engine) as session:
            # with
            group1_name = "group1"
            group2_name = "group2"
            user_id = 420

            # when
            group1 = await create_group(session, group1_name)
            group2 = await create_group(session, group2_name)
            groups = await get_groups(session)

            await add_user_to_group(session, group1.id, user_id)
            await add_user_to_group(session, group2.id, user_id)

            # then
            self.assertEqual([group1, group2], await get_users_groups(session, user_id))

            # when
            await remove_group(session, group2_name)

            # then
            self.assertEqual([group1], await get_users_groups(session, user_id))

    async def test_authorize_database_session_root(self):
        """
        Test that root doesn't raise an error.
        """
        async with get_session(self._engine) as session:
            # with
            group1_name = "group1"
            user_id = 0

            # when there are no groups yet, all users are root
            # as soon as there is a group, only root can pass
            # without specific permissions set.
            await create_group(session, group1_name)

            code = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupsRead
                    )
            except TXWTFError as e:
                code, _ = e.args

            # then
            self.assertIsNone(code)

    async def test_add_remove_group_permission(self):
        """
        Test that we can add then remove a group permission.
        """
        async with get_session(self._engine) as session:
            # with
            group1_name = "group1"
            user_id = 420

            # when
            group1 = await create_group(session, group1_name)

            # then
            code = None
            ex = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupsRead
                    )
            except TXWTFError as e:
                ex = e
                code, _ = e.args
            self.assertIsInstance(ex, PermissionError)
            self.assertEqual(code, ErrorCode.AccessDenied)

            # when
            await add_group_permission(session, group1.id, [PermissionCode.GroupsRead])
            await add_user_to_group(
                session,
                group1.id,
                user_id,
            )

            # then
            code = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupsRead
                    )
            except TXWTFError as e:
                code, _ = e.args
            self.assertIsNone(code)

            # when
            await remove_group_permission(
                session, group1.id, [PermissionCode.GroupsRead]
            )

            # then
            code = None
            ex = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupsRead
                    )
            except TXWTFError as e:
                ex = e
                code, _ = e.args
            self.assertIsInstance(ex, PermissionError)
            self.assertEqual(code, ErrorCode.AccessDenied)

    async def test_add_remove_group_permission_multi(self):
        """
        Test that we can add then remove a list of permissions.
        """
        async with get_session(self._engine) as session:
            # with
            group1_name = "group1"
            user_id = 420

            # when
            group1 = await create_group(session, group1_name)

            # then
            code = None
            ex = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupsRead
                    )
            except TXWTFError as e:
                ex = e
                code, _ = e.args
            self.assertIsInstance(ex, PermissionError)
            self.assertEqual(code, ErrorCode.AccessDenied)

            # when
            await add_group_permission(
                session,
                group1.id,
                [
                    PermissionCode.GroupsRead,
                    PermissionCode.GroupCreate,
                    PermissionCode.GroupRemove,
                ],
            )
            await add_user_to_group(
                session,
                group1.id,
                user_id,
            )

            # then
            code = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupsRead
                    )
            except TXWTFError as e:
                code, _ = e.args
            self.assertIsNone(code)

            # when
            await remove_group_permission(
                session,
                group1.id,
                [PermissionCode.GroupsRead, PermissionCode.GroupCreate],
            )

            # then
            code = None
            ex = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupsRead
                    )
            except TXWTFError as e:
                ex = e
                code, _ = e.args
            self.assertIsInstance(ex, PermissionError)
            self.assertEqual(code, ErrorCode.AccessDenied)

            code = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupRemove
                    )
            except TXWTFError as e:
                code, _ = e.args
            self.assertIsNone(code)

    async def test_remove_permission_when_group_delete(self):
        """
        Test that user can lose permissions if a group he's in is deleted.
        """
        async with get_session(self._engine) as session:
            # with
            group1_name = "group1"
            group2_name = "group2"
            user_id = 420

            # when
            group1 = await create_group(session, group1_name)
            group2 = await create_group(session, group2_name)
            groups = await get_groups(session)

            await add_user_to_group(session, group1.id, user_id)
            await add_user_to_group(session, group2.id, user_id)
            await add_group_permission(session, group1.id, [PermissionCode.GroupsRead])
            await add_group_permission(session, group2.id, [PermissionCode.GroupCreate])

            # then
            code = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupsRead
                    )
            except TXWTFError as e:
                code, _ = e.args
            self.assertIsNone(code)

            code = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupCreate
                    )
            except TXWTFError as e:
                code, _ = e.args
            self.assertIsNone(code)

            # when
            await remove_group(session, group1_name)

            # then
            code = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupsRead
                    )
            except TXWTFError as e:
                code, _ = e.args
            self.assertEqual(code, ErrorCode.AccessDenied)

            code = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await authorize_database_session(
                        session2, PermissionCode.GroupCreate
                    )
            except TXWTFError as e:
                code, _ = e.args
            self.assertIsNone(code)

    async def test_get_groups_users(self):
        """
        Test that we return a group's users correctly.
        """
        async with get_session(self._engine) as session:
            # with
            group1_name = "group1"
            group2_name = "group2"
            user_ids = [69, 420, 1337]

            # when
            group1 = await create_group(session, group1_name)
            group2 = await create_group(session, group2_name)

            for user_id in user_ids:
                await add_user_to_group(session, group1.id, user_id)
                await add_user_to_group(session, group2.id, user_id)

            # then
            self.assertEqual(user_ids, await get_groups_users(session, group1.id))

            # when
            await remove_user_from_group(session, group1.id, user_ids[2])

            # then
            self.assertEqual(user_ids[:-1], await get_groups_users(session, group1.id))

    async def test_get_permission_codes(self):
        """
        Tracks the set of permission codes.
        """
        # with
        code_names = PermissionCodeNames
        target_codes = {value: index + 1 for index, value in enumerate(code_names)}

        # when
        codes = get_permission_codes()

        # then
        self.assertEqual(target_codes, codes)

    async def test_get_group_description(self):
        """
        Test that we can get group descriptions set during
        creation.
        """
        async with get_session(self._engine) as session:
            # with
            group1_name = "group1"
            group1_desc = "test description"
            group2_name = "group2"
            group2_desc = "foo bar"

            # when
            group1 = await create_group(session, group1_name, group1_desc)
            group2 = await create_group(session, group2_name, group2_desc)

            # then
            self.assertEqual(
                group1_desc, await get_group_description(session, group1_name)
            )
            self.assertEqual(
                group2_desc, await get_group_description(session, group2_name)
            )

    async def test_set_group_description(self):
        """
        Test that we can set group descriptions after creation.
        """
        async with get_session(self._engine) as session:
            # with
            group1_name = "group1"
            group1_desc = "test description"
            group2_name = "group2"
            group2_desc = "foo bar"
            target_changes = [
                SystemLogEventCode.GroupCreate,
                SystemLogEventCode.GroupCreate,
                SystemLogEventCode.GroupUpdateDescription,
                SystemLogEventCode.GroupUpdateDescription,
            ]

            # when
            await create_group(session, group1_name)
            await create_group(session, group2_name)
            await set_group_description(session, group1_name, group1_desc)
            await set_group_description(session, group2_name, group2_desc)

            # then
            self.assertEqual(
                group1_desc, await get_group_description(session, group1_name)
            )
            self.assertEqual(
                group2_desc, await get_group_description(session, group2_name)
            )

            system_changes = await session.exec(
                select(SystemLog).order_by(SystemLog.id.asc())
            )
            changes = []
            for change in system_changes.all():
                changes.append(change.event_code)
            self.assertEqual(changes, target_changes)

    async def test_create_group_with_permissions(self):
        """
        Test that we can create a group with permissions in
        a single operation, then test modifying the group permissions
        for more access.
        """
        async with get_session(self._engine) as session:
            # with
            group1_name = "group1"
            user_id = 420
            group1 = None

            # when
            code = None
            code2 = None
            has_grp = False
            try:
                async with get_session(self._engine, user_id) as session2:
                    group1 = await create_group(
                        session2,
                        group1_name,
                        permissions=[
                            PermissionCode.GroupHas,
                        ],
                        add_creator_to_group=True,
                    )
            except TXWTFError as e:
                code, _ = e.args
            self.assertIsNone(code)

            try:
                async with get_session(self._engine, user_id) as session2:
                    has_grp = await has_group(session2, group_id=group1.id)
            except TXWTFError as e:
                code2, _ = e.args

            # then
            self.assertIsNone(code2)
            self.assertTrue(has_grp)

            # when
            code = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    await get_groups(session2)
            except TXWTFError as e:
                code, _ = e.args

            # then
            self.assertEqual(code, ErrorCode.AccessDenied)

            # when
            await add_group_permission(session, group1.id, [PermissionCode.GroupsRead])
            code = None
            try:
                async with get_session(self._engine, user_id) as session2:
                    groups = await get_groups(session2)
            except TXWTFError as e:
                code, _ = e.args

            # then
            self.assertIsNone(code)
            self.assertEqual(1, len(groups))
            self.assertEqual(group1_name, groups[0].name)

    async def test_multiple_group_permissions(self):
        """
        Test that we can add a user to two different groups and inheret access
        from both, then show when the user is removed from the second group then
        access is denied again.
        """
        async with get_session(self._engine) as session:
            # with
            group1_name = "group1"
            group2_name = "group2"
            user_id = 420

            # when
            code = None
            code2 = None
            code3 = None

            try:
                async with get_session(self._engine, user_id) as session2:
                    await create_group(
                        session2,
                        group1_name,
                        permissions=[
                            PermissionCode.GroupHas,
                            PermissionCode.GroupCreate,
                            PermissionCode.GroupRemoveUser,
                            PermissionCode.GroupHasUser,
                        ],
                        add_creator_to_group=True,
                    )
            except TXWTFError as e:
                code, _ = e.args
            self.assertIsNone(code)

            try:
                async with get_session(self._engine, user_id) as session2:
                    group2 = await create_group(
                        session2,
                        group2_name,
                        permissions=[
                            PermissionCode.GroupsRead,
                        ],
                        add_creator_to_group=True,
                    )
            except TXWTFError as e:
                code2, _ = e.args
            self.assertIsNone(code2)

            try:
                async with get_session(self._engine, user_id) as session2:
                    groups = await get_groups(session2)
            except TXWTFError as e:
                code3, _ = e.args

            # then
            self.assertIsNone(code3)
            self.assertEqual(2, len(groups))
            self.assertEqual({group1_name, group2_name}, {g.name for g in groups})

            # when
            try:
                async with get_session(self._engine, user_id) as session2:
                    await remove_user_from_group(session2, group2.id, user_id)
            except TXWTFError as e:
                code2, _ = e.args
            self.assertIsNone(code2)

            try:
                async with get_session(self._engine, user_id) as session2:
                    groups = await get_groups(session2)
            except TXWTFError as e:
                code3, _ = e.args

            # then
            self.assertEqual(code3, ErrorCode.AccessDenied)

    async def test_default_group_has_all_user_permissions(self):
        """
        Test that the default user group is created with all expected
        permissions from PermissionGroups.user when the first user registers.
        """
        async with get_session(self._engine) as session:
            # with
            username = "first_user"
            password = "asDf1234$!"
            name = "First User"
            email = "first@example.com"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when - register first user, which triggers default group creation
            await register_user(
                session, username, password, password, name, email, request, cur_time
            )

            # then - get the default group and verify permissions
            default_group = await get_default_group(session, request, cur_time)
            group_permissions = await get_group_permissions(session, default_group.id)

            # Check that all expected user permissions are present
            expected_permissions = set(PermissionGroups.user)
            actual_permissions = set(group_permissions)

            missing_permissions = expected_permissions - actual_permissions
            self.assertEqual(
                missing_permissions,
                set(),
                f"Missing permissions in default group: {[PermissionCodeNames[p] if p < len(PermissionCodeNames) else p for p in missing_permissions]}",
            )

    async def test_new_user_has_bank_balance_permission(self):
        """
        Test that a newly registered user has the BankAccountBalanceAsUser
        permission via the default user group.
        """
        async with get_session(self._engine) as session:
            # with
            username = "bank_user"
            password = "asDf1234$!"
            name = "Bank User"
            email = "bankuser@example.com"
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when - register user
            user = await register_user(
                session, username, password, password, name, email, request, cur_time
            )

            # then - verify user has BankAccountBalanceAsUser permission
            user_permissions = await get_users_permissions(session, user.id)

            self.assertIn(
                PermissionCode.BankAccountBalanceAsUser,
                user_permissions,
                "New user should have BankAccountBalanceAsUser permission",
            )

            # Also verify other key user permissions
            self.assertIn(
                PermissionCode.BankAccountTransferAsUser,
                user_permissions,
                "New user should have BankAccountTransferAsUser permission",
            )
            self.assertIn(
                PermissionCode.BankAccountsAsUser,
                user_permissions,
                "New user should have BankAccountsAsUser permission",
            )
            self.assertIn(
                PermissionCode.UserReadSelf,
                user_permissions,
                "New user should have UserReadSelf permission",
            )

    async def test_default_group_permissions_idempotent(self):
        """
        Test that getting the default group multiple times doesn't
        add duplicate permissions.
        """
        async with get_session(self._engine) as session:
            # with
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # when - get default group twice
            group1 = await get_default_group(session, request, cur_time)
            perms1 = await get_group_permissions(session, group1.id)

            group2 = await get_default_group(session, request, cur_time)
            perms2 = await get_group_permissions(session, group2.id)

            # then - permissions should be the same (no duplicates)
            self.assertEqual(group1.id, group2.id)
            self.assertEqual(len(perms1), len(perms2))
            self.assertEqual(set(perms1), set(perms2))

    async def test_set_user_admin_promote(self):
        """
        Test promoting a user to admin.
        """
        async with get_session(self._engine) as session:
            # with - create an admin user and a regular user
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            admin_user = txwtf.core.gen_user()
            admin = await txwtf.core.register_user(
                session,
                admin_user.username,
                admin_user.password,
                admin_user.password,
                admin_user.name,
                admin_user.email,
                request,
                cur_time,
            )
            # Make the admin user an actual admin
            admin.is_admin = True
            session.add(admin)
            await session.commit()

            regular_user = txwtf.core.gen_user()
            target = await txwtf.core.register_user(
                session,
                regular_user.username,
                regular_user.password,
                regular_user.password,
                regular_user.name,
                regular_user.email,
                request,
                cur_time,
            )
            self.assertFalse(target.is_admin)

            # when - promote user to admin
            txwtf.core.set_session_user(session, admin.id)
            updated_user = await txwtf.core.set_user_admin(
                session, target.id, True, request, cur_time
            )

            # then
            self.assertTrue(updated_user.is_admin)

    async def test_set_user_admin_demote(self):
        """
        Test demoting an admin user.
        """
        async with get_session(self._engine) as session:
            # with - create an admin user and another admin to demote
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            admin_user = txwtf.core.gen_user()
            admin = await txwtf.core.register_user(
                session,
                admin_user.username,
                admin_user.password,
                admin_user.password,
                admin_user.name,
                admin_user.email,
                request,
                cur_time,
            )
            admin.is_admin = True
            session.add(admin)
            await session.commit()

            target_user = txwtf.core.gen_user()
            target = await txwtf.core.register_user(
                session,
                target_user.username,
                target_user.password,
                target_user.password,
                target_user.name,
                target_user.email,
                request,
                cur_time,
            )
            target.is_admin = True
            session.add(target)
            await session.commit()
            self.assertTrue(target.is_admin)

            # when - demote user from admin
            txwtf.core.set_session_user(session, admin.id)
            updated_user = await txwtf.core.set_user_admin(
                session, target.id, False, request, cur_time
            )

            # then
            self.assertFalse(updated_user.is_admin)

    async def test_set_user_admin_requires_admin(self):
        """
        Test that only admins can change admin status.
        """
        async with get_session(self._engine) as session:
            # with - create two regular users
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            # The genuine first user (id == 1) is bootstrapped as the instance
            # super-admin (is_admin=True). Register a throwaway bootstrap admin
            # first so that user1 and user2 below are genuinely NON-admin and
            # actually exercise the requires-admin path.
            bootstrap_data = txwtf.core.gen_user()
            await txwtf.core.register_user(
                session,
                bootstrap_data.username,
                bootstrap_data.password,
                bootstrap_data.password,
                bootstrap_data.name,
                bootstrap_data.email,
                request,
                cur_time,
            )

            user1_data = txwtf.core.gen_user()
            user1 = await txwtf.core.register_user(
                session,
                user1_data.username,
                user1_data.password,
                user1_data.password,
                user1_data.name,
                user1_data.email,
                request,
                cur_time,
            )

            user2_data = txwtf.core.gen_user()
            user2 = await txwtf.core.register_user(
                session,
                user2_data.username,
                user2_data.password,
                user2_data.password,
                user2_data.name,
                user2_data.email,
                request,
                cur_time,
            )

            # when/then - non-admin cannot promote
            txwtf.core.set_session_user(session, user1.id)
            with self.assertRaises(PermissionError):
                await txwtf.core.set_user_admin(
                    session, user2.id, True, request, cur_time
                )

    async def test_set_user_password(self):
        """
        Test admin setting a user's password.
        """
        async with get_session(self._engine) as session:
            # with - create an admin user and a regular user
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            admin_user = txwtf.core.gen_user()
            admin = await txwtf.core.register_user(
                session,
                admin_user.username,
                admin_user.password,
                admin_user.password,
                admin_user.name,
                admin_user.email,
                request,
                cur_time,
            )
            admin.is_admin = True
            session.add(admin)
            await session.commit()

            target_user = txwtf.core.gen_user()
            target = await txwtf.core.register_user(
                session,
                target_user.username,
                target_user.password,
                target_user.password,
                target_user.name,
                target_user.email,
                request,
                cur_time,
            )

            new_password = "NewSecureP@ss123"

            # when - admin sets user password
            txwtf.core.set_session_user(session, admin.id)
            updated_user = await txwtf.core.set_user_password(
                session, target.id, new_password, False, request, cur_time
            )

            # then - password should be changed
            self.assertTrue(check_password_hash(updated_user.password, new_password))
            self.assertFalse(updated_user.force_password_change)

    async def test_set_user_password_with_force_change(self):
        """
        Test admin setting a user's password with force change flag.
        """
        async with get_session(self._engine) as session:
            # with
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            admin_user = txwtf.core.gen_user()
            admin = await txwtf.core.register_user(
                session,
                admin_user.username,
                admin_user.password,
                admin_user.password,
                admin_user.name,
                admin_user.email,
                request,
                cur_time,
            )
            admin.is_admin = True
            session.add(admin)
            await session.commit()

            target_user = txwtf.core.gen_user()
            target = await txwtf.core.register_user(
                session,
                target_user.username,
                target_user.password,
                target_user.password,
                target_user.name,
                target_user.email,
                request,
                cur_time,
            )

            new_password = "TempP@ssword456"

            # when - admin sets user password with force change
            txwtf.core.set_session_user(session, admin.id)
            updated_user = await txwtf.core.set_user_password(
                session,
                target.id,
                new_password,
                True,  # force_change_on_login
                request,
                cur_time,
            )

            # then
            self.assertTrue(check_password_hash(updated_user.password, new_password))
            self.assertTrue(updated_user.force_password_change)

    async def test_change_own_password(self):
        """
        Test user changing their own password.
        """
        async with get_session(self._engine) as session:
            # with
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            user_data = txwtf.core.gen_user()
            original_password = user_data.password
            user = await txwtf.core.register_user(
                session,
                user_data.username,
                original_password,
                original_password,
                user_data.name,
                user_data.email,
                request,
                cur_time,
            )
            # Set force_password_change to True
            user.force_password_change = True
            session.add(user)
            await session.commit()

            new_password = "MyNewP@ssword789"

            # when - user changes their own password
            txwtf.core.set_session_user(session, user.id)
            updated_user = await txwtf.core.change_own_password(
                session, original_password, new_password, request, cur_time
            )

            # then
            self.assertTrue(check_password_hash(updated_user.password, new_password))
            self.assertFalse(updated_user.force_password_change)

    async def test_change_own_password_wrong_current(self):
        """
        Test that changing own password fails with wrong current password.
        """
        async with get_session(self._engine) as session:
            # with
            referrer = "localhost"
            user_agent = "mozkilla 420.69"
            endpoint = "/register"
            remote_addr = "127.0.0.1"
            headers = {"X-Forwarded-For": "203.0.113.1"}
            cur_time = datetime.now(timezone.utc)

            request = FakeRequest(
                referrer=referrer,
                user_agent=user_agent,
                endpoint=endpoint,
                remote_addr=remote_addr,
                headers=headers,
            )

            user_data = txwtf.core.gen_user()
            user = await txwtf.core.register_user(
                session,
                user_data.username,
                user_data.password,
                user_data.password,
                user_data.name,
                user_data.email,
                request,
                cur_time,
            )

            # when/then - wrong current password should fail
            txwtf.core.set_session_user(session, user.id)
            with self.assertRaises(UserError):
                await txwtf.core.change_own_password(
                    session, "WrongP@ssword123", "NewP@ssword456", request, cur_time
                )

    async def test_site_logo_file_id(self):
        """
        Test getting site logo file ID (initially None).
        """
        async with get_session(self._engine) as session:
            # with - initially should be None
            initial = await txwtf.core.get_site_logo_file_id(session)
            self.assertIsNone(initial)

    async def test_site_logo_small_file_id(self):
        """
        Test getting small site logo file ID (initially None).
        """
        async with get_session(self._engine) as session:
            # with - initially should be None
            initial = await txwtf.core.get_site_logo_small_file_id(session)
            self.assertIsNone(initial)

    async def test_site_logo_file_id_clear(self):
        """
        Test setting and clearing site logo file ID using the settings directly.
        """
        async with get_session(self._engine) as session:
            # Bypass the file validation by using set_setting directly
            await txwtf.core.set_setting(session, "site_logo_file_id", "789")
            self.assertEqual(await txwtf.core.get_site_logo_file_id(session), 789)

            # when - clear file ID by setting to None
            await txwtf.core.set_setting(session, "site_logo_file_id", "None")

            # then - should return None
            result = await txwtf.core.get_site_logo_file_id(session)
            self.assertIsNone(result)

    async def test_login_hero_file_id(self):
        """
        Test getting login hero file ID (initially None).
        """
        async with get_session(self._engine) as session:
            # with - initially should be None
            initial = await txwtf.core.get_login_hero_file_id(session)
            self.assertIsNone(initial)

    async def test_login_hero_file_id_clear(self):
        """
        Test setting and clearing login hero file ID using the settings directly.
        """
        async with get_session(self._engine) as session:
            # Bypass the file validation by using set_setting directly
            await txwtf.core.set_setting(session, "login_hero_file_id", "789")
            self.assertEqual(await txwtf.core.get_login_hero_file_id(session), 789)

            # when - clear file ID by setting to None
            await txwtf.core.set_setting(session, "login_hero_file_id", "None")

            # then - should return None
            result = await txwtf.core.get_login_hero_file_id(session)
            self.assertIsNone(result)

    async def test_login_hero_url(self):
        """Test getting, setting, and clearing the login hero URL string."""
        async with get_session(self._engine) as session:
            # initially None
            self.assertIsNone(await txwtf.core.get_login_hero_url(session))

            # set via settings directly (bypass the permission gate, mirroring
            # the file-id test above)
            await txwtf.core.set_setting(
                session, "login_hero_url", "https://example.com/hero.jpg"
            )
            self.assertEqual(
                await txwtf.core.get_login_hero_url(session),
                "https://example.com/hero.jpg",
            )

            # clear
            await txwtf.core.set_setting(session, "login_hero_url", None)
            self.assertIsNone(await txwtf.core.get_login_hero_url(session))

    async def test_filter_password_does_not_persist_empty_password(self):
        """Regression test: get_user(filter_password=True) must not persist
        the blanked password to the database.

        The original bug: ``get_user()`` set ``user.password = ""`` on
        ORM-tracked objects.  If anything later in the same session called
        ``session.commit()`` (e.g. ``get_setting_record`` materializing a
        lazy default), SQLAlchemy's flush would persist the empty password
        to the DB, locking the user out.

        This test verifies the password in the database remains a valid
        bcrypt hash after ``get_user(filter_password=True)`` followed by
        a settings access that triggers a commit.
        """
        from werkzeug.security import check_password_hash

        password = "asDf1234#!1"

        async with get_session(self._engine) as session:
            user = await register_user(
                session,
                "pwtest_user",
                password,
                password,
                "PW Test",
                "pwtest@tx.wtf",
            )
            user_id = user.id

        # Fetch with filter_password=True, then trigger a commit via settings
        async with get_session(self._engine) as session:
            fetched = await get_user(session, user_id, filter_password=True)
            self.assertEqual(fetched.password, "")  # blanked for caller

            # Trigger a setting access that commits (lazy default materialisation)
            await get_default_avatar(session)

        # Verify the actual DB row still has the real hash
        async with get_session(self._engine) as session:
            from sqlmodel import select

            result = await session.exec(select(User).where(User.id == user_id))
            db_user = result.one()
            self.assertNotEqual(
                db_user.password,
                "",
                "Password in database was zeroed after get_user with filter_password",
            )
            self.assertTrue(
                check_password_hash(db_user.password, password),
                "Password hash in database no longer matches the original password",
            )

    async def test_get_users_paginated_does_not_persist_empty_password(self):
        """Regression test: get_users_paginated(filter_password=True) must
        not persist the blanked password to the database.

        Same root cause as the get_user variant — this was the most
        destructive trigger because it blanks ALL listed users at once.
        """
        from werkzeug.security import check_password_hash

        password_a = "asDf1234#!A"
        password_b = "asDf1234#!B"

        async with get_session(self._engine) as session:
            user_a = await register_user(
                session,
                "pagtest_a",
                password_a,
                password_a,
                "Pag A",
                "paga@tx.wtf",
            )
            user_b = await register_user(
                session,
                "pagtest_b",
                password_b,
                password_b,
                "Pag B",
                "pagb@tx.wtf",
            )
            id_a, id_b = user_a.id, user_b.id

        # Fetch paginated with filter_password=True, then trigger a commit
        async with get_session(self._engine, user_id=id_a) as session:
            from txwtf.core import get_users_paginated

            users, count = await get_users_paginated(session, filter_password=True)
            for u in users:
                self.assertEqual(u.password, "")

            await get_default_avatar(session)

        # Verify both passwords survived
        async with get_session(self._engine) as session:
            from sqlmodel import select

            for uid, pw in ((id_a, password_a), (id_b, password_b)):
                result = await session.exec(select(User).where(User.id == uid))
                db_user = result.one()
                self.assertNotEqual(
                    db_user.password,
                    "",
                    f"Password for user {uid} was zeroed after paginated listing",
                )
                self.assertTrue(
                    check_password_hash(db_user.password, pw),
                    f"Password hash for user {uid} no longer matches original",
                )


if __name__ == "__main__":
    unittest.main()
