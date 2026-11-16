"""Credential settings are hidden from the owner/group settings tiers.

Every credential the code stores in globalsettings (SMTP and IMAP passwords,
the Square access token and webhook signature key, the Mail-in-a-Box admin
password and the mailbox encryption key) is a secret setting: a user holding
only the AsOwner read/has/list permissions cannot read it, see that it exists,
or list it, while non-secret siblings stay readable. Internal reads that pass
``check_ownership=False`` still get the value.
"""

import unittest
from datetime import datetime, timezone

from sqlmodel import SQLModel

from txwtf.core import (
    _SECRET_SETTING_PATHS,
    _is_secret_setting_var,
    add_group_permission,
    add_user_to_group,
    create_group,
    gen_user,
    get_setting_record,
    has_setting,
    list_setting,
    register_user,
    set_setting,
)
from txwtf.core import mail_crypto
from txwtf.core.codes import ErrorCode, PermissionCode
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.email import EmailConfig, save_email_config_to_settings
from txwtf.core.errors import PermissionError
from txwtf.core.mailinabox import MailInABoxConfig, save_miab_config_to_settings
from txwtf.core.square import SquareConfig, save_square_config_to_settings

# (secret path, a non-secret sibling that must stay readable)
_CASES = [
    (("email", "smtp", "password"), ("email", "smtp", "host")),
    (("email", "imap", "password"), ("email", "imap", "host")),
    (("square", "access_token"), ("square", "location_id")),
    (("square", "webhook_signature_key"), ("square", "location_id")),
    (("miab", "admin_password"), ("miab", "api_url")),
    (("miab", "encryption_key"), ("miab", "api_url")),
]


class TestSecretSettingClassification(unittest.TestCase):
    def test_stored_credentials_are_secret(self):
        for path, _sibling in _CASES:
            self.assertTrue(_is_secret_setting_var(path[-1], path[:-1]), ".".join(path))
            self.assertIn(".".join(path), _SECRET_SETTING_PATHS)

    def test_ordinary_settings_are_not_secret(self):
        for path in (
            ("email", "smtp", "host"),
            ("email", "smtp", "username"),
            ("square", "location_id"),
            ("miab", "api_url"),
            ("passwd_minimum_length",),
            ("passwd_special_symbols",),
            ("site_title",),
            ("federation", "enabled"),
        ):
            self.assertFalse(
                _is_secret_setting_var(path[-1], path[:-1]), ".".join(path)
            )


class TestSecretSettingTiers(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._engine = get_engine("sqlite+aiosqlite://")
        await init_db(self._engine)

    async def asyncTearDown(self):
        async with self._engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.drop_all)
        await self._engine.dispose()

    async def _register(self, session):
        fake = gen_user()
        return await register_user(
            session,
            fake.username,
            fake.password,
            fake.password,
            fake.name,
            fake.email,
            cur_time=datetime.now(timezone.utc),
        )

    async def _seed(self):
        """Store the real configs as root, and make an owner-tier user."""
        async with get_session(self._engine) as session:
            await self._register(session)  # bootstrap admin
            owner = await self._register(session)
            self.assertFalse(owner.is_admin)

            await save_email_config_to_settings(
                session,
                EmailConfig(
                    smtp_host="smtp.example.com",
                    smtp_password="smtp-pw",
                    imap_host="imap.example.com",
                    imap_password="imap-pw",
                ),
            )
            await save_square_config_to_settings(
                session,
                SquareConfig(
                    access_token="sq-token",
                    location_id="loc",
                    webhook_signature_key="sq-whk",
                ),
            )
            await save_miab_config_to_settings(
                session,
                MailInABoxConfig(
                    api_url="https://box.example.com", admin_password="miab-pw"
                ),
            )
            await mail_crypto.get_or_create_key(session)
            # A non-secret top-level system setting.
            await set_setting(session, "passwd_minimum_length", "12")

            group = await create_group(session, "settings-owner")
            await add_user_to_group(session, group.id, owner.id)
            await add_group_permission(
                session,
                group.id,
                [
                    PermissionCode.SettingReadAsOwner,
                    PermissionCode.SettingHasAsOwner,
                    PermissionCode.SettingListAsOwner,
                ],
            )
        return owner

    async def test_owner_tier_cannot_read_has_or_list_credentials(self):
        owner = await self._seed()
        async with get_session(self._engine, owner.id) as osession:
            for path, sibling in _CASES:
                name = ".".join(path)
                with self.assertRaises(PermissionError, msg=name) as ctx:
                    await get_setting_record(osession, *path)
                self.assertEqual(ctx.exception.args[0], ErrorCode.AccessDenied)
                self.assertFalse(await has_setting(osession, *path), name)
                self.assertNotIn(
                    path[-1], await list_setting(osession, *path[:-1]), name
                )

                # The non-secret sibling is still readable and listed.
                rec = await get_setting_record(osession, *sibling)
                self.assertIsNotNone(rec, ".".join(sibling))
                self.assertIn(sibling[-1], await list_setting(osession, *sibling[:-1]))

            rec = await get_setting_record(osession, "passwd_minimum_length")
            self.assertEqual(rec.val, "12")

    async def test_internal_reads_still_get_credentials(self):
        owner = await self._seed()
        async with get_session(self._engine, owner.id) as osession:
            rec = await get_setting_record(
                osession, "email", "smtp", "password", check_ownership=False
            )
            self.assertEqual(rec.val, "smtp-pw")
            # The mailbox routes encrypt and decrypt under the owner's session.
            blob = await mail_crypto.encrypt_password(osession, "mailbox-pw")
            self.assertEqual(
                await mail_crypto.decrypt_password(osession, blob), "mailbox-pw"
            )
