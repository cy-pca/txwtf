"""Tests for the EmailAPI client sub-class (client.email.*)."""

import unittest
from unittest.mock import AsyncMock, patch

from asgi_lifespan import LifespanManager
import httpx
from sqlmodel import SQLModel

from txwtf.api import create_app
from txwtf.core import (
    add_user_to_group,
    gen_user,
    get_or_create_admin_group,
    register_user,
)
from txwtf.core.db import get_session, reset_db
from txwtf.core.email import EmailConfig, save_email_config_to_settings
from txwtf.core.errors import GroupError
from txwtf.client import TxwtfClient


async def _make_admin(engine, user_id):
    async with get_session(engine) as session:
        g = await get_or_create_admin_group(session)
        try:
            await add_user_to_group(session, g.id, user_id, do_commit=False)
            await session.commit()
        except GroupError:
            pass


class TestEmailClient(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            # Use reset_db (not raw metadata.drop_all) so MySQL's FK-cycle
            # tables can be dropped with FOREIGN_KEY_CHECKS=0.
            await reset_db(self._app._engine)
            await self._app._engine.dispose()

    async def _setup_admin_client(self, manager):
        """Register a user, make them admin, login, return authenticated client."""
        client = TxwtfClient("http://test")
        client.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=manager.app), base_url="http://test"
        )
        fake = gen_user()
        user_resp = await client.user.register(
            username=fake.username,
            password=fake.password,
            verify_password=fake.password,
            name=fake.name,
            email=fake.email,
            add_user_to_default_group=True,
        )
        await _make_admin(self._app._engine, user_resp["id"])
        login_resp = await client.user.login(
            username=fake.username, password=fake.password
        )
        client.set_token(login_resp["token"])
        return client

    # -- GET /email/settings --------------------------------------------------

    async def test_get_settings_returns_defaults(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._setup_admin_client(manager)
            try:
                settings = await client.email.get_settings()
                self.assertFalse(settings["email_enabled"])
                self.assertEqual(settings["smtp_host"], "")
                self.assertEqual(settings["smtp_port"], 587)
                self.assertTrue(settings["smtp_use_tls"])
                self.assertFalse(settings["smtp_use_ssl"])
            finally:
                await client.close()

    # -- PUT /email/settings --------------------------------------------------

    async def test_update_settings_partial(self):
        """Only provided fields should change; others stay at defaults."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._setup_admin_client(manager)
            try:
                updated = await client.email.update_settings(
                    email_enabled=True,
                    smtp_host="mail.example.com",
                    smtp_port=465,
                    smtp_use_ssl=True,
                )
                self.assertTrue(updated["email_enabled"])
                self.assertEqual(updated["smtp_host"], "mail.example.com")
                self.assertEqual(updated["smtp_port"], 465)
                self.assertTrue(updated["smtp_use_ssl"])
                # Fields not sent should remain at defaults
                self.assertEqual(updated["smtp_username"], "")
                self.assertEqual(updated["smtp_from_address"], "")
            finally:
                await client.close()

    async def test_update_settings_roundtrip(self):
        """Values persisted via update should be returned by get."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._setup_admin_client(manager)
            try:
                await client.email.update_settings(
                    email_enabled=True,
                    smtp_host="smtp.tx.wtf",
                    smtp_port=587,
                    smtp_use_tls=True,
                    smtp_from_address="noreply@tx.wtf",
                    smtp_from_name="tx.wtf mailer",
                    imap_host="imap.tx.wtf",
                    imap_port=993,
                    imap_use_ssl=True,
                )
                settings = await client.email.get_settings()
                self.assertTrue(settings["email_enabled"])
                self.assertEqual(settings["smtp_host"], "smtp.tx.wtf")
                self.assertEqual(settings["smtp_port"], 587)
                self.assertTrue(settings["smtp_use_tls"])
                self.assertEqual(settings["smtp_from_address"], "noreply@tx.wtf")
                self.assertEqual(settings["smtp_from_name"], "tx.wtf mailer")
                self.assertEqual(settings["imap_host"], "imap.tx.wtf")
                self.assertEqual(settings["imap_port"], 993)
                self.assertTrue(settings["imap_use_ssl"])
            finally:
                await client.close()

    async def test_update_email_enabled_toggle(self):
        """email_enabled can be toggled on and off."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._setup_admin_client(manager)
            try:
                # Enable
                resp = await client.email.update_settings(email_enabled=True)
                self.assertTrue(resp["email_enabled"])

                # Disable
                resp = await client.email.update_settings(email_enabled=False)
                self.assertFalse(resp["email_enabled"])

                # Verify persistence
                settings = await client.email.get_settings()
                self.assertFalse(settings["email_enabled"])
            finally:
                await client.close()

    # -- POST /email/test/smtp ------------------------------------------------

    async def test_test_smtp_not_configured(self):
        """test_smtp should report failure when SMTP is not configured."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._setup_admin_client(manager)
            try:
                result = await client.email.test_smtp()
                self.assertFalse(result["success"])
            finally:
                await client.close()

    @patch("txwtf.core.email.check_smtp_connection", new_callable=AsyncMock)
    async def test_test_smtp_success(self, mock_check):
        """test_smtp should report success when connection check passes."""
        mock_check.return_value = {"success": True, "message": "SMTP OK"}
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._setup_admin_client(manager)
            try:
                async with get_session(self._app._engine) as session:
                    await save_email_config_to_settings(
                        session,
                        EmailConfig(
                            smtp_host="smtp.example.com",
                            smtp_port=587,
                            smtp_from_address="noreply@example.com",
                        ),
                    )
                result = await client.email.test_smtp()
                self.assertTrue(result["success"])
                mock_check.assert_awaited_once()
            finally:
                await client.close()

    # -- POST /email/test/imap ------------------------------------------------

    async def test_test_imap_not_configured(self):
        """test_imap should report failure when IMAP is not configured."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._setup_admin_client(manager)
            try:
                result = await client.email.test_imap()
                self.assertFalse(result["success"])
            finally:
                await client.close()

    @patch("txwtf.core.email.check_imap_connection", new_callable=AsyncMock)
    async def test_test_imap_success(self, mock_check):
        """test_imap should report success when connection check passes."""
        mock_check.return_value = {"success": True, "message": "IMAP OK"}
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._setup_admin_client(manager)
            try:
                async with get_session(self._app._engine) as session:
                    await save_email_config_to_settings(
                        session,
                        EmailConfig(
                            imap_host="imap.example.com",
                            imap_port=993,
                            imap_use_ssl=True,
                        ),
                    )
                result = await client.email.test_imap()
                self.assertTrue(result["success"])
                mock_check.assert_awaited_once()
            finally:
                await client.close()

    # -- POST /email/test/send ------------------------------------------------

    @patch("txwtf.core.email.send_email", new_callable=AsyncMock)
    async def test_send_test_email_success(self, mock_send):
        """send_test_email should call send_email and return success."""
        mock_send.return_value = True
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._setup_admin_client(manager)
            try:
                async with get_session(self._app._engine) as session:
                    await save_email_config_to_settings(
                        session,
                        EmailConfig(
                            smtp_host="smtp.example.com",
                            smtp_port=587,
                            smtp_from_address="noreply@example.com",
                            email_enabled=True,
                        ),
                    )
                result = await client.email.send_test_email("admin@example.com")
                self.assertTrue(result["success"])
                self.assertIn("admin@example.com", result["message"])
                mock_send.assert_awaited_once()
            finally:
                await client.close()

    @patch("txwtf.core.email.send_email", new_callable=AsyncMock)
    async def test_send_test_email_smtp_not_configured(self, mock_send):
        """send_test_email should fail gracefully when SMTP not configured."""
        mock_send.return_value = True
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = await self._setup_admin_client(manager)
            try:
                result = await client.email.send_test_email("admin@example.com")
                self.assertFalse(result["success"])
                self.assertIn("SMTP", result["message"])
                mock_send.assert_not_awaited()
            finally:
                await client.close()

    # -- Access control -------------------------------------------------------

    async def test_non_admin_cannot_get_settings(self):
        """Regular users should be denied access to email settings."""
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            client = TxwtfClient("http://test")
            client.client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=manager.app),
                base_url="http://test",
            )
            try:
                # First user becomes admin automatically, so register two
                first_fake = gen_user()
                await client.user.register(
                    username=first_fake.username,
                    password=first_fake.password,
                    verify_password=first_fake.password,
                    name=first_fake.name,
                    email=first_fake.email,
                    add_user_to_default_group=True,
                )
                # Second user is a regular user
                fake = gen_user()
                await client.user.register(
                    username=fake.username,
                    password=fake.password,
                    verify_password=fake.password,
                    name=fake.name,
                    email=fake.email,
                    add_user_to_default_group=True,
                )
                login_resp = await client.user.login(
                    username=fake.username, password=fake.password
                )
                client.set_token(login_resp["token"])
                with self.assertRaises(httpx.HTTPStatusError) as ctx:
                    await client.email.get_settings()
                self.assertIn(ctx.exception.response.status_code, (401, 403))
            finally:
                await client.close()
