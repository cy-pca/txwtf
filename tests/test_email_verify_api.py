"""HTTP-level tests for the email verification endpoints.

``POST /email/verify/send`` must only claim success when the verification
email actually went out. The code is generated and stored regardless, but the
response is:

- 200 when ``send_verification_email`` reported success
- 503 when email is not configured, or not enabled, on this server
  (delivery was never attempted)
- 502 when the SMTP send was attempted and failed

``POST /email/verify`` accepts the emailed code and rejects a wrong, expired
or missing one.
"""

import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import gen_user, register_user
from txwtf.core.codes import SystemLogEventCode
from txwtf.core.db import get_session
from txwtf.core.email import EmailConfig, save_email_config_to_settings
from txwtf.core.model import SystemLog, User

# generate_email_verification_code imports this name from txwtf.core.email at
# call time, so patching it there intercepts the real send.
SEND_TARGET = "txwtf.core.email.send_verification_email"


def _configured_smtp(enabled: bool = True) -> EmailConfig:
    return EmailConfig(
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_username="user",
        smtp_password="pw",
        smtp_use_tls=True,
        smtp_from_address="noreply@example.com",
        smtp_from_name="tx.wtf",
        email_enabled=enabled,
    )


class TestEmailVerificationEndpoints(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    # ------------------------------------------------------------------ helpers

    @asynccontextmanager
    async def _client(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                yield ac

    async def _register_and_login(self, ac):
        """Register a default-group user and log in.

        Returns ``({"id", "username", "email"}, token)``. Registration itself
        tries to email a verification code; with no SMTP configured at that
        point it is stored but not sent.
        """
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
            info = {"id": user.id, "username": user.username, "email": user.email}
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return info, resp.json()["token"]

    async def _save_email_config(self, config: EmailConfig):
        async with get_session(self._app._engine) as session:
            await save_email_config_to_settings(session, config)

    async def _load_user(self, user_id: int) -> User:
        async with get_session(self._app._engine) as session:
            result = await session.exec(select(User).where(User.id == user_id))
            return result.one()

    async def _set_code_state(self, user_id: int, **fields):
        async with get_session(self._app._engine) as session:
            result = await session.exec(select(User).where(User.id == user_id))
            row = result.one()
            for name, value in fields.items():
                setattr(row, name, value)
            session.add(row)
            await session.commit()

    async def _count_log(self, event_code, user_id: int) -> int:
        async with get_session(self._app._engine) as session:
            stmt = select(SystemLog).where(
                SystemLog.event_code == event_code, SystemLog.user_id == user_id
            )
            result = await session.exec(stmt)
            return len(result.all())

    async def _send(self, ac, token, **mock_kwargs):
        """POST /email/verify/send with ``send_verification_email`` patched.

        Returns ``(response, mock, emailed_code)``; the code is None when the
        send was never attempted.
        """
        with patch(SEND_TARGET, new=AsyncMock(**mock_kwargs)) as mock_send:
            resp = await ac.post(
                "/email/verify/send",
                headers={"Authorization": f"Bearer {token}"},
            )
        code = None
        if mock_send.await_count:
            # send_verification_email(config, to_address, username, code, ...)
            code = mock_send.call_args.args[3]
        return resp, mock_send, code

    async def _verify(self, ac, token, code):
        return await ac.post(
            "/email/verify",
            headers={"Authorization": f"Bearer {token}"},
            json={"code": code},
        )

    async def _assert_stored_but_not_sent(self, user):
        """The code must be stored even though nothing was delivered, and the
        system log must say so instead of claiming a send."""
        row = await self._load_user(user["id"])
        self.assertTrue(row.email_verification_code)
        self.assertIsNotNone(row.email_verification_code_expires)
        self.assertFalse(row.email_verified)
        self.assertEqual(
            await self._count_log(SystemLogEventCode.EmailVerificationSent, user["id"]),
            0,
        )
        self.assertGreaterEqual(
            await self._count_log(
                SystemLogEventCode.EmailVerificationSendFailed, user["id"]
            ),
            1,
        )

    # ------------------------------------------------------- /email/verify/send

    async def test_send_success_then_verify(self):
        async with self._client() as ac:
            user, token = await self._register_and_login(ac)
            await self._save_email_config(_configured_smtp())

            resp, mock_send, code = await self._send(ac, token, return_value=True)
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertTrue(body["success"])
            self.assertIn("sent", body["message"].lower())

            mock_send.assert_awaited_once()
            args, _kwargs = mock_send.call_args
            self.assertEqual(args[1], user["email"])
            self.assertEqual(args[2], user["username"])
            self.assertEqual(len(code), 6)
            self.assertTrue(code.isdigit())
            self.assertEqual(
                await self._count_log(
                    SystemLogEventCode.EmailVerificationSent, user["id"]
                ),
                1,
            )

            # The emailed code verifies the address.
            resp = await self._verify(ac, token, code)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertTrue(resp.json()["success"])
            row = await self._load_user(user["id"])
            self.assertTrue(row.email_verified)
            self.assertIsNone(row.email_verification_code)
            self.assertEqual(
                await self._count_log(SystemLogEventCode.EmailVerified, user["id"]),
                1,
            )

    async def test_send_smtp_not_configured_returns_503(self):
        async with self._client() as ac:
            user, token = await self._register_and_login(ac)
            # Persist a blank config so SMTP is definitely unset.
            await self._save_email_config(EmailConfig())

            resp, mock_send, _code = await self._send(ac, token, return_value=True)
            self.assertEqual(resp.status_code, 503, resp.text)
            detail = resp.json()["detail"]
            self.assertIn("not configured", detail)
            self.assertIn("EmailNotEnabled", detail)
            mock_send.assert_not_awaited()
            await self._assert_stored_but_not_sent(user)

    async def test_send_email_disabled_returns_503(self):
        async with self._client() as ac:
            user, token = await self._register_and_login(ac)
            await self._save_email_config(_configured_smtp(enabled=False))

            resp, mock_send, _code = await self._send(ac, token, return_value=True)
            self.assertEqual(resp.status_code, 503, resp.text)
            detail = resp.json()["detail"]
            self.assertIn("disabled", detail)
            self.assertIn("EmailNotEnabled", detail)
            mock_send.assert_not_awaited()
            await self._assert_stored_but_not_sent(user)

    async def test_send_delivery_failure_returns_502(self):
        async with self._client() as ac:
            user, token = await self._register_and_login(ac)
            await self._save_email_config(_configured_smtp())

            resp, mock_send, code = await self._send(ac, token, return_value=False)
            self.assertEqual(resp.status_code, 502, resp.text)
            detail = resp.json()["detail"]
            self.assertIn("could not be sent", detail)
            self.assertIn("EmailSendFailed", detail)
            mock_send.assert_awaited_once()
            self.assertEqual(len(code), 6)
            await self._assert_stored_but_not_sent(user)

    async def test_send_delivery_exception_returns_502(self):
        async with self._client() as ac:
            user, token = await self._register_and_login(ac)
            await self._save_email_config(_configured_smtp())

            resp, mock_send, _code = await self._send(
                ac, token, side_effect=RuntimeError("smtp exploded")
            )
            self.assertEqual(resp.status_code, 502, resp.text)
            self.assertIn("EmailSendFailed", resp.json()["detail"])
            mock_send.assert_awaited_once()
            await self._assert_stored_but_not_sent(user)

    async def test_send_after_failure_can_still_be_verified(self):
        """A 503 must not lose the stored code: once an admin fixes email, a
        resend delivers a fresh code that verifies normally."""
        async with self._client() as ac:
            user, token = await self._register_and_login(ac)
            await self._save_email_config(EmailConfig())
            resp, _mock, _code = await self._send(ac, token, return_value=True)
            self.assertEqual(resp.status_code, 503, resp.text)

            await self._save_email_config(_configured_smtp())
            resp, _mock, code = await self._send(ac, token, return_value=True)
            self.assertEqual(resp.status_code, 200, resp.text)

            resp = await self._verify(ac, token, code)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertTrue((await self._load_user(user["id"])).email_verified)

    # ------------------------------------------------------------ /email/verify

    async def test_verify_wrong_code_rejected(self):
        async with self._client() as ac:
            user, token = await self._register_and_login(ac)
            await self._save_email_config(_configured_smtp())
            resp, _mock, code = await self._send(ac, token, return_value=True)
            self.assertEqual(resp.status_code, 200, resp.text)

            wrong = "000000" if code != "000000" else "111111"
            resp = await self._verify(ac, token, wrong)
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertIn("Invalid verification code", resp.json()["detail"])

            # Still unverified and the real code is still pending.
            row = await self._load_user(user["id"])
            self.assertFalse(row.email_verified)
            self.assertTrue(row.email_verification_code)
            self.assertEqual(
                await self._count_log(SystemLogEventCode.EmailVerified, user["id"]),
                0,
            )

    async def test_verify_expired_code_rejected(self):
        async with self._client() as ac:
            user, token = await self._register_and_login(ac)
            await self._save_email_config(_configured_smtp())
            resp, _mock, code = await self._send(ac, token, return_value=True)
            self.assertEqual(resp.status_code, 200, resp.text)

            await self._set_code_state(
                user["id"],
                email_verification_code_expires=datetime.now(timezone.utc)
                - timedelta(hours=1),
            )
            resp = await self._verify(ac, token, code)
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertIn("expired", resp.json()["detail"].lower())
            self.assertFalse((await self._load_user(user["id"])).email_verified)

    async def test_verify_without_pending_code_rejected(self):
        async with self._client() as ac:
            user, token = await self._register_and_login(ac)
            # Registration stored a code; clear it to simulate none pending.
            await self._set_code_state(
                user["id"],
                email_verification_code=None,
                email_verification_code_expires=None,
            )
            resp = await self._verify(ac, token, "123456")
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertIn("No verification code pending", resp.json()["detail"])

    async def test_verify_blank_code_rejected(self):
        async with self._client() as ac:
            user, token = await self._register_and_login(ac)
            resp = await self._verify(ac, token, "")
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertFalse((await self._load_user(user["id"])).email_verified)


if __name__ == "__main__":
    unittest.main()
