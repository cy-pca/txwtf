"""HTTP-level tests for ``POST /email/test/send`` — the admin
'Send Test Email' button that fires an end-to-end SMTP delivery."""

import unittest
from unittest.mock import AsyncMock, patch

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient

from txwtf.api import create_app
from txwtf.core import (
    add_user_to_group,
    gen_user,
    get_or_create_admin_group,
    register_user,
)
from txwtf.core.db import get_session
from txwtf.core.email import EmailConfig, save_email_config_to_settings
from txwtf.core.errors import GroupError


async def _make_admin(session, user_id):
    g = await get_or_create_admin_group(session)
    try:
        await add_user_to_group(session, g.id, user_id, do_commit=False)
        await session.commit()
    except GroupError:
        pass


def _configured_smtp() -> EmailConfig:
    return EmailConfig(
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_username="user",
        smtp_password="pw",
        smtp_use_tls=True,
        smtp_from_address="noreply@example.com",
        smtp_from_name="tx.wtf",
    )


class TestSendTestEmailEndpoint(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, ac, *, admin: bool = False):
        fake = gen_user()
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                fake.username,
                fake.password,
                fake.password,
                fake.name,
                fake.email,
                add_user_to_default_group=True,
            )
            if admin:
                await _make_admin(session, user.id)
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user, resp.json()["token"]

    async def test_send_test_email_success(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac, admin=True)
                async with get_session(self._app._engine) as session:
                    await save_email_config_to_settings(session, _configured_smtp())
                with patch(
                    "txwtf.core.email.send_email",
                    new=AsyncMock(return_value=True),
                ) as mock_send:
                    resp = await ac.post(
                        "/email/test/send",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"to_address": "ops@example.com"},
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertTrue(body["success"])
                self.assertIn("ops@example.com", body["message"])
                mock_send.assert_awaited_once()
                args, _ = mock_send.call_args
                # send_email(config, to_address, subject, body_text, body_html)
                self.assertEqual(args[1], "ops@example.com")
                self.assertIn("test email", args[2].lower())

    async def test_send_test_email_smtp_not_configured(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac, admin=True)
                # Persist a blank EmailConfig so the test is deterministic
                async with get_session(self._app._engine) as session:
                    await save_email_config_to_settings(session, EmailConfig())
                with patch(
                    "txwtf.core.email.send_email",
                    new=AsyncMock(return_value=True),
                ) as mock_send:
                    resp = await ac.post(
                        "/email/test/send",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"to_address": "ops@example.com"},
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertFalse(body["success"])
                self.assertIn("SMTP", body["message"])
                mock_send.assert_not_awaited()

    async def test_send_test_email_blank_address(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac, admin=True)
                async with get_session(self._app._engine) as session:
                    await save_email_config_to_settings(session, _configured_smtp())
                with patch(
                    "txwtf.core.email.send_email",
                    new=AsyncMock(return_value=True),
                ) as mock_send:
                    resp = await ac.post(
                        "/email/test/send",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"to_address": "   "},
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertFalse(body["success"])
                self.assertIn("required", body["message"].lower())
                mock_send.assert_not_awaited()

    async def test_send_test_email_send_failure(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                _user, token = await self._register_and_login(ac, admin=True)
                async with get_session(self._app._engine) as session:
                    await save_email_config_to_settings(session, _configured_smtp())
                with patch(
                    "txwtf.core.email.send_email",
                    new=AsyncMock(return_value=False),
                ):
                    resp = await ac.post(
                        "/email/test/send",
                        headers={"Authorization": f"Bearer {token}"},
                        json={"to_address": "ops@example.com"},
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertFalse(body["success"])
