"""
Tests for the opt-in email second factor at login (#16).

Covers the setting (owner-only, verified email required), the challenge
returned by POST /user/login, the second step at POST /user/login/2fa
(single use, 5-minute expiry, 5-attempt burn, generic failures), the
rate-limit tier of the new routes, and the OIDC login page's code step.
"""

import re
import secrets
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from tests.test_api import make_user_admin
from txwtf.api import create_app
from txwtf.api.ratelimit import resolve_tier
from txwtf.core import federation as fed
from txwtf.core import gen_user, oidc_flow, register_user
from txwtf.core.codes import SystemLogEventCode
from txwtf.core.db import get_session
from txwtf.core.model import (
    EmailVerification,
    EmailVerificationPurpose,
    SystemLog,
    User,
)


def _client(app, headers=None):
    return AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://localhost",
        headers=headers or {},
    )


class TestLoginEmailTwoFactor(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    # ------------------------------------------------------------ helpers

    async def _make_user(self, *, email_verified=True, two_factor=False, admin=False):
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
            uid = user.id
            if admin:
                await make_user_admin(session, uid)
        async with get_session(self._app._engine) as session:
            u = (await session.exec(select(User).where(User.id == uid))).first()
            u.email_verified = email_verified
            u.login_2fa_email_enabled = two_factor
            session.add(u)
            await session.commit()
        return uid, fake

    def _capture_email(self, sent=True):
        """Patch the email layer like tests/test_password_reset.py does: the
        plaintext code is only ever stored hashed, so the test obtains it the
        way production delivers it -- from the send call's arguments."""
        captured = {"count": 0}
        fake_cfg = AsyncMock()
        fake_cfg.smtp_configured = True

        async def _fake_get_cfg(session):
            return fake_cfg

        async def _fake_send(
            cfg, to_address, username, code, site_name="tx.wtf", expires_minutes=5
        ):
            captured["code"] = code
            captured["to"] = to_address
            captured["count"] += 1
            return sent

        patch_ctx = patch.multiple(
            "txwtf.core.email",
            get_email_config_from_settings=_fake_get_cfg,
            send_login_2fa_email=_fake_send,
        )
        return patch_ctx, captured

    async def _password_step(self, ac, fake, captured=None):
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body.get("two_factor_required"), body)
        code = captured.get("code") if captured is not None else None
        return body["challenge"], code

    async def _open_challenges(self, uid):
        async with get_session(self._app._engine) as session:
            rows = (
                await session.exec(
                    select(EmailVerification)
                    .where(EmailVerification.user_id == uid)
                    .where(
                        EmailVerification.purpose == EmailVerificationPurpose.LOGIN_2FA
                    )
                    .where(EmailVerification.verified == False)  # noqa: E712
                )
            ).all()
            return [
                (r.code, r.code_hash, r.attempts, r.max_attempts, r.related_id)
                for r in rows
            ]

    async def _login_token(self, ac, fake):
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("token", resp.json())
        return resp.json()["token"]

    # ------------------------------------------------------------ setting

    async def test_enable_requires_verified_email(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(email_verified=False)
            async with _client(m.app) as ac:
                token = await self._login_token(ac, fake)
            headers = {"Authorization": f"Bearer {token}"}
            async with _client(m.app, headers) as ac:
                resp = await ac.put(
                    "/user/update",
                    json={"user_id": uid, "login_2fa_email_enabled": True},
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertIn("Verify your email", resp.json()["detail"])

                # Verify the email, then enabling works and is reported back.
                async with get_session(self._app._engine) as session:
                    u = (await session.exec(select(User).where(User.id == uid))).first()
                    u.email_verified = True
                    session.add(u)
                    await session.commit()

                resp = await ac.put(
                    "/user/update",
                    json={"user_id": uid, "login_2fa_email_enabled": True},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertTrue(resp.json()["login_2fa_email_enabled"])

                resp = await ac.get("/user/")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertTrue(resp.json()["login_2fa_email_enabled"])

    async def test_admin_cannot_enable_for_others_but_can_disable(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            _admin_id, admin = await self._make_user(admin=True)
            target_id, _target = await self._make_user(two_factor=False)
            async with _client(m.app) as ac:
                token = await self._login_token(ac, admin)
            headers = {"Authorization": f"Bearer {token}"}
            async with _client(m.app, headers) as ac:
                resp = await ac.put(
                    "/user/update",
                    json={"user_id": target_id, "login_2fa_email_enabled": True},
                )
                self.assertEqual(resp.status_code, 401, resp.text)
                self.assertIn("account owner", resp.json()["detail"])

                # Still off.
                async with get_session(self._app._engine) as session:
                    u = (
                        await session.exec(select(User).where(User.id == target_id))
                    ).first()
                    self.assertFalse(u.login_2fa_email_enabled)
                    u.login_2fa_email_enabled = True
                    session.add(u)
                    await session.commit()

                # Turning it OFF for a locked-out user is an admin recovery.
                resp = await ac.put(
                    "/user/update",
                    json={"user_id": target_id, "login_2fa_email_enabled": False},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertFalse(resp.json()["login_2fa_email_enabled"])

    # ------------------------------------------------------------ challenge

    async def test_login_returns_challenge_and_no_token(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(two_factor=True)
            patch_ctx, captured = self._capture_email()
            async with _client(m.app) as ac:
                with patch_ctx:
                    resp = await ac.post(
                        "/user/login",
                        json={"username": fake.username, "password": fake.password},
                    )
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertEqual(
                body,
                {
                    "two_factor_required": True,
                    "method": "email",
                    "challenge": body["challenge"],
                    "expires_in": 300,
                },
            )
            self.assertNotIn("token", body)
            self.assertNotIn("user", body)
            self.assertGreaterEqual(len(body["challenge"]), 24)

            self.assertEqual(captured["to"], fake.email)
            self.assertRegex(captured["code"], r"^\d{6}$")

            rows = await self._open_challenges(uid)
            self.assertEqual(len(rows), 1)
            code_col, code_hash, attempts, max_attempts, related_id = rows[0]
            self.assertEqual(code_col, body["challenge"])
            # Plaintext code is never at rest: only the keyed hash.
            self.assertNotIn(captured["code"], code_hash)
            self.assertEqual((attempts, max_attempts), (0, 5))
            self.assertEqual(related_id, 3600)

            async with get_session(self._app._engine) as session:
                logs = (
                    await session.exec(
                        select(SystemLog)
                        .where(SystemLog.user_id == uid)
                        .where(
                            SystemLog.event_code
                            == int(SystemLogEventCode.LoginTwoFactorChallenged)
                        )
                    )
                ).all()
                self.assertEqual(len(logs), 1)
                self.assertEqual(logs[0].user_id, uid)

    async def test_correct_code_returns_working_token_and_is_single_use(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(two_factor=True)
            patch_ctx, captured = self._capture_email()
            async with _client(m.app) as ac:
                with patch_ctx:
                    challenge, code = await self._password_step(ac, fake, captured)

                resp = await ac.post(
                    "/user/login/2fa", json={"challenge": challenge, "code": code}
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertIn("token", body)
                self.assertIn("session_uuid", body)
                self.assertEqual(body["user"]["username"], fake.username)
                self.assertFalse(body["force_password_change"])

                # The token works like any login token.
                me = await ac.get(
                    "/user/", headers={"Authorization": f"Bearer {body['token']}"}
                )
                self.assertEqual(me.status_code, 200, me.text)
                self.assertEqual(me.json()["id"], uid)

                # Single use: the same challenge + code cannot be replayed.
                again = await ac.post(
                    "/user/login/2fa", json={"challenge": challenge, "code": code}
                )
                self.assertEqual(again.status_code, 400, again.text)

            self.assertEqual(await self._open_challenges(uid), [])

            async with get_session(self._app._engine) as session:
                logins = (
                    await session.exec(
                        select(SystemLog)
                        .where(SystemLog.user_id == uid)
                        .where(
                            SystemLog.event_code == int(SystemLogEventCode.UserLogin)
                        )
                    )
                ).all()
                self.assertEqual(len(logins), 1)

    async def test_wrong_code_five_times_burns_the_challenge(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(two_factor=True)
            patch_ctx, captured = self._capture_email()
            async with _client(m.app) as ac:
                with patch_ctx:
                    challenge, code = await self._password_step(ac, fake, captured)
                wrong = "000000" if code != "000000" else "111111"
                messages = set()
                for _ in range(5):
                    resp = await ac.post(
                        "/user/login/2fa",
                        json={"challenge": challenge, "code": wrong},
                    )
                    self.assertEqual(resp.status_code, 400, resp.text)
                    messages.add(resp.json()["detail"])

                # Burned: even the right code is now refused, with the very
                # same message a wrong code gets.
                resp = await ac.post(
                    "/user/login/2fa", json={"challenge": challenge, "code": code}
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                messages.add(resp.json()["detail"])
                self.assertEqual(len(messages), 1, messages)

            self.assertEqual(await self._open_challenges(uid), [])

            async with get_session(self._app._engine) as session:
                fails = (
                    await session.exec(
                        select(SystemLog)
                        .where(SystemLog.user_id == uid)
                        .where(
                            SystemLog.event_code
                            == int(SystemLogEventCode.LoginTwoFactorFailed)
                        )
                    )
                ).all()
                # Five wrong guesses are logged against the user; the sixth
                # attempt finds no open challenge (it was burned) and takes
                # the same anonymous "unknown challenge" path as any stranger.
                self.assertEqual(len(fails), 5)

    async def test_expired_challenge_is_rejected(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(two_factor=True)
            patch_ctx, captured = self._capture_email()
            async with _client(m.app) as ac:
                with patch_ctx:
                    challenge, code = await self._password_step(ac, fake, captured)

                async with get_session(self._app._engine) as session:
                    row = (
                        await session.exec(
                            select(EmailVerification).where(
                                EmailVerification.code == challenge
                            )
                        )
                    ).first()
                    # Sanity: the TTL is five minutes, not the reset flow's hour.
                    expires_at = row.expires_at
                    if expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=timezone.utc)
                    self.assertLess(
                        expires_at - datetime.now(timezone.utc),
                        timedelta(minutes=6),
                    )
                    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
                    session.add(row)
                    await session.commit()

                resp = await ac.post(
                    "/user/login/2fa", json={"challenge": challenge, "code": code}
                )
                self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(await self._open_challenges(uid), [])

    async def test_new_challenge_invalidates_the_previous_one(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(two_factor=True)
            patch_ctx, captured = self._capture_email()
            async with _client(m.app) as ac:
                with patch_ctx:
                    c1, code1 = await self._password_step(ac, fake, captured)
                    c2, code2 = await self._password_step(ac, fake, captured)
                self.assertNotEqual(c1, c2)
                self.assertEqual(captured["count"], 2)
                self.assertEqual(len(await self._open_challenges(uid)), 1)

                resp = await ac.post(
                    "/user/login/2fa", json={"challenge": c1, "code": code1}
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                resp = await ac.post(
                    "/user/login/2fa", json={"challenge": c2, "code": code2}
                )
                self.assertEqual(resp.status_code, 200, resp.text)

    async def test_user_without_the_flag_logs_in_as_before(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(email_verified=True, two_factor=False)
            patch_ctx, captured = self._capture_email()
            async with _client(m.app) as ac:
                with patch_ctx:
                    resp = await ac.post(
                        "/user/login",
                        json={"username": fake.username, "password": fake.password},
                    )
            self.assertEqual(resp.status_code, 200, resp.text)
            body = resp.json()
            self.assertIn("token", body)
            self.assertNotIn("two_factor_required", body)
            self.assertFalse(body["user"]["login_2fa_email_enabled"])
            self.assertEqual(captured["count"], 0)
            self.assertEqual(await self._open_challenges(uid), [])

    async def test_flag_is_not_honoured_without_a_verified_email(self):
        # An unverified address cannot receive the code, so the flag would
        # only lock the owner out. It is ignored until the email is verified.
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            _uid, fake = await self._make_user(email_verified=False, two_factor=True)
            async with _client(m.app) as ac:
                await self._login_token(ac, fake)

    async def test_changing_the_email_turns_the_second_factor_off(self):
        # The flag is only enforced against a verified address, and changing
        # the address resets verification. Leaving the flag set would make
        # the account silently fall back to password-only login while the
        # setting still read "on"; update_user switches it off explicitly,
        # says so in the log, and the owner re-enables it once the new
        # address is verified.
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(email_verified=True, two_factor=False)
            async with _client(m.app) as ac:
                token = await self._login_token(ac, fake)
            headers = {"Authorization": f"Bearer {token}"}
            async with _client(m.app, headers) as ac:
                resp = await ac.put(
                    "/user/update",
                    json={"user_id": uid, "login_2fa_email_enabled": True},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertTrue(resp.json()["login_2fa_email_enabled"])

                new_email = gen_user().email
                resp = await ac.put(
                    "/user/update", json={"user_id": uid, "email": new_email}
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                body = resp.json()
                self.assertEqual(body["email"], new_email)
                self.assertFalse(body["email_verified"])
                self.assertFalse(body["login_2fa_email_enabled"])

                resp = await ac.get("/user/")
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertFalse(resp.json()["login_2fa_email_enabled"])

                # Turning it back on with the new, unverified address is
                # refused like any other unverified enable.
                resp = await ac.put(
                    "/user/update",
                    json={"user_id": uid, "login_2fa_email_enabled": True},
                )
                self.assertEqual(resp.status_code, 400, resp.text)

            async with get_session(self._app._engine) as session:
                u = (await session.exec(select(User).where(User.id == uid))).first()
                self.assertFalse(u.login_2fa_email_enabled)
                self.assertFalse(u.email_verified)
                entries = (
                    await session.exec(
                        select(SystemLog)
                        .where(SystemLog.user_id == uid)
                        .where(
                            SystemLog.event_code == int(SystemLogEventCode.UserUpdate)
                        )
                        .order_by(SystemLog.id.desc())
                    )
                ).all()
                self.assertTrue(entries)
                self.assertIn("email", entries[0].event_desc)
                self.assertIn(
                    "login_2fa_email_enabled=false (email changed)",
                    entries[0].event_desc,
                )

            # The password alone now signs in because the flag is OFF and the
            # user was told so -- not because a still-on flag was ignored. No
            # code is emailed to either address.
            patch_ctx, captured = self._capture_email()
            with patch_ctx:
                async with _client(m.app) as ac:
                    resp = await ac.post(
                        "/user/login",
                        json={"username": fake.username, "password": fake.password},
                    )
                    self.assertEqual(resp.status_code, 200, resp.text)
                    self.assertIn("token", resp.json())
                    self.assertFalse(resp.json().get("two_factor_required"))
            self.assertEqual(captured["count"], 0)

    async def test_admin_changing_the_email_also_turns_the_second_factor_off(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            _admin_id, admin = await self._make_user(admin=True)
            target_id, target = await self._make_user(two_factor=True)
            async with _client(m.app) as ac:
                token = await self._login_token(ac, admin)
            headers = {"Authorization": f"Bearer {token}"}
            async with _client(m.app, headers) as ac:
                resp = await ac.put(
                    "/user/update",
                    json={"user_id": target_id, "email": gen_user().email},
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertFalse(resp.json()["email_verified"])
                self.assertFalse(resp.json()["login_2fa_email_enabled"])

            async with get_session(self._app._engine) as session:
                u = (
                    await session.exec(select(User).where(User.id == target_id))
                ).first()
                self.assertFalse(u.login_2fa_email_enabled)

            patch_ctx, captured = self._capture_email()
            with patch_ctx:
                async with _client(m.app) as ac:
                    await self._login_token(ac, target)
            self.assertEqual(captured["count"], 0)

    async def test_disabled_account_is_not_challenged_or_emailed(self):
        # The enabled check used to live only in the session launch, which
        # the two-step flow reaches after the code has been emailed and
        # logged. A disabled account is rejected at the password step like
        # it always was, and no code goes out.
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(email_verified=True, two_factor=True)
            async with get_session(self._app._engine) as session:
                u = (await session.exec(select(User).where(User.id == uid))).first()
                u.enabled = False
                session.add(u)
                await session.commit()

            patch_ctx, captured = self._capture_email()
            with patch_ctx:
                async with _client(m.app) as ac:
                    resp = await ac.post(
                        "/user/login",
                        json={"username": fake.username, "password": fake.password},
                    )
            self.assertNotEqual(resp.status_code, 200, resp.text)
            self.assertNotIn("token", resp.text)
            self.assertNotIn("challenge", resp.text)
            self.assertEqual(captured["count"], 0)
            self.assertEqual(await self._open_challenges(uid), [])

    async def test_send_failure_still_leaves_an_audit_entry(self):
        # An SMTP outage must not hide password-verified attempts from the
        # system log: the challenge entry is written either way and says the
        # send failed.
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(email_verified=True, two_factor=True)
            patch_ctx, captured = self._capture_email(sent=False)
            with patch_ctx:
                async with _client(m.app) as ac:
                    resp = await ac.post(
                        "/user/login",
                        json={"username": fake.username, "password": fake.password},
                    )
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(captured["count"], 1)
            async with get_session(self._app._engine) as session:
                entries = (
                    await session.exec(
                        select(SystemLog)
                        .where(SystemLog.user_id == uid)
                        .where(
                            SystemLog.event_code
                            == int(SystemLogEventCode.LoginTwoFactorChallenged)
                        )
                    )
                ).all()
                self.assertEqual(len(entries), 1)
                self.assertIn("could not be sent", entries[0].event_desc)

    async def test_wrong_password_still_fails_before_any_challenge(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(two_factor=True)
            patch_ctx, captured = self._capture_email()
            async with _client(m.app) as ac:
                with patch_ctx:
                    resp = await ac.post(
                        "/user/login",
                        json={"username": fake.username, "password": "bollocks"},
                    )
            self.assertEqual(resp.status_code, 400, resp.text)
            self.assertEqual(captured["count"], 0)
            self.assertEqual(await self._open_challenges(uid), [])

    async def test_email_send_failure_is_an_error_not_a_challenge(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            uid, fake = await self._make_user(two_factor=True)
            async with _client(m.app) as ac:
                # SMTP send reports failure.
                patch_ctx, _captured = self._capture_email(sent=False)
                with patch_ctx:
                    resp = await ac.post(
                        "/user/login",
                        json={"username": fake.username, "password": fake.password},
                    )
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertIn("Could not send", resp.json()["detail"])
                self.assertNotIn("challenge", resp.json())

                # SMTP not configured at all (the default test configuration).
                resp = await ac.post(
                    "/user/login",
                    json={"username": fake.username, "password": fake.password},
                )
                self.assertEqual(resp.status_code, 400, resp.text)
                self.assertNotIn("token", resp.json())
            self.assertEqual(await self._open_challenges(uid), [])

    async def test_unknown_or_malformed_challenge_gets_the_generic_message(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            async with _client(m.app) as ac:
                unknown = await ac.post(
                    "/user/login/2fa",
                    json={"challenge": secrets.token_urlsafe(24), "code": "123456"},
                )
                self.assertEqual(unknown.status_code, 400, unknown.text)
                self.assertIn(
                    "Invalid or expired sign-in code", unknown.json()["detail"]
                )

                too_long = await ac.post(
                    "/user/login/2fa",
                    json={"challenge": "x" * 65, "code": "123456"},
                )
                self.assertEqual(too_long.status_code, 422, too_long.text)

    # ------------------------------------------------------------ rate limit

    def test_second_step_routes_are_on_the_credential_budget(self):
        self.assertEqual(resolve_tier("POST", "/user/login/2fa"), "auth_strict")
        self.assertEqual(resolve_tier("POST", "/oauth/authorize/2fa"), "auth_strict")

    # ------------------------------------------------------------ OIDC page

    async def test_oidc_login_page_asks_for_the_code_before_consent(self):
        redirect_uri = "https://rp.example/callback"
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            async with get_session(self._app._engine) as session:
                await fed.set_local_domain(session, "idp.example")
                client_id, _secret = await oidc_flow.register_oidc_client(
                    session, "Example RP", [redirect_uri], scopes="openid profile"
                )
            _uid, fake = await self._make_user(two_factor=True)
            params = {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": "openid profile",
                "state": secrets.token_urlsafe(8),
                "nonce": secrets.token_urlsafe(8),
                "code_challenge": oidc_flow.s256_challenge(secrets.token_urlsafe(48)),
                "code_challenge_method": "S256",
            }
            patch_ctx, captured = self._capture_email()
            async with _client(m.app) as ac:
                landing = await ac.get(
                    "/oauth/authorize", params=params, follow_redirects=False
                )
                self.assertEqual(landing.status_code, 200, landing.text)
                csrf = re.search(r'name="csrf_token" value="([^"]+)"', landing.text)
                with patch_ctx:
                    step = await ac.post(
                        "/oauth/authorize/login",
                        data={
                            **params,
                            "username": fake.username,
                            "password": fake.password,
                            "csrf_token": csrf.group(1),
                        },
                        follow_redirects=False,
                    )
                self.assertEqual(step.status_code, 200, step.text)
                self.assertIn("Enter your sign-in code", step.text)
                self.assertNotIn("Authorize", step.text)
                challenge = re.search(
                    r'name="challenge" value="([^"]+)"', step.text
                ).group(1)
                csrf = re.search(r'name="csrf_token" value="([^"]+)"', step.text)

                bad = await ac.post(
                    "/oauth/authorize/2fa",
                    data={
                        **params,
                        "challenge": challenge,
                        "code": "000000" if captured["code"] != "000000" else "1",
                        "csrf_token": csrf.group(1),
                    },
                    follow_redirects=False,
                )
                self.assertEqual(bad.status_code, 200, bad.text)
                self.assertIn("Invalid or expired sign-in code", bad.text)
                csrf = re.search(r'name="csrf_token" value="([^"]+)"', bad.text)

                consent = await ac.post(
                    "/oauth/authorize/2fa",
                    data={
                        **params,
                        "challenge": challenge,
                        "code": captured["code"],
                        "csrf_token": csrf.group(1),
                    },
                    follow_redirects=False,
                )
                self.assertEqual(consent.status_code, 200, consent.text)
                self.assertIn("Authorize", consent.text)
                self.assertIn(fake.username, consent.text)
