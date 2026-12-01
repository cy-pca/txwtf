"""
Tests for app passwords (``txwtf.core.app_passwords`` and its routes).

An app password lets a vanilla NMDC client log in to a sublevels hub with the
TX.WTF username (cy-pca/sublevels docs/IDENTITY.md 3.3, T2). The properties
pinned here:

- the secret is returned once and never again, and only its hash is stored;
- a user sees, renames and revokes only their own;
- the check refuses every failure alike (unknown user, wrong password, wrong
  scope, revoked, disabled account) and pays exactly one hash each time, so
  neither the answer nor the time tells a caller which usernames exist;
- revoking a password, or disabling its account, reaches the listeners an
  embedded hub registers;
- the external check route needs a confidential client and is rate-limited
  per client.
"""

import os
import string
import unittest
from unittest import mock

import httpx
from asgi_lifespan import LifespanManager
from sqlmodel import select

from tests.utils import reset_test_database
from txwtf.api import create_app
from txwtf.core import app_passwords as ap
from txwtf.core import gen_user, oidc_flow, update_user
from txwtf.core import ratelimit as rl
from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import AppPassword, User
from txwtf.core.ratelimit import RatePolicy

_ROUTES = "/user/app-passwords"
_CHECK = "/oauth/app-passwords/check"


class _Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()
        self._lifespan = LifespanManager(self._app, startup_timeout=30)
        await self._lifespan.__aenter__()
        self.engine = self._app._engine
        self.revocations = []
        self._remove_listener = ap.add_revocation_listener(self.revocations.append)

    async def asyncTearDown(self):
        self._remove_listener()
        await self._lifespan.__aexit__(None, None, None)

    def _client(self, headers=None):
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self._lifespan.app),
            base_url="http://test",
            headers=headers or {},
        )

    async def _register_user(self):
        """Register and log in a throwaway user; returns (user, token)."""
        fake = gen_user()
        async with self._client() as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": fake.username,
                    "password": fake.password,
                    "verify_password": fake.password,
                    "name": fake.name,
                    "email": fake.email,
                    "add_user_to_default_group": True,
                },
            )
            self.assertEqual(reg.status_code, 200, reg.text)
            login = await ac.post(
                "/user/login",
                json={"username": fake.username, "password": fake.password},
            )
            self.assertEqual(login.status_code, 200, login.text)
            token = login.json()["token"]
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            user = (
                await session.exec(select(User).where(User.username == fake.username))
            ).first()
        return user, token

    async def _create(self, user_id, name="laptop DC++", scope="nmdc"):
        async with get_session(self.engine, user_id=user_id) as session:
            row, secret = await ap.create_app_password(session, user_id, name, scope)
            return row.id, secret

    async def _check(self, username, password, scope="nmdc"):
        return await ap.check_app_password(
            username, password, scope, engine=self.engine
        )


class TestCore(_Base):
    async def test_secret_shape_and_only_a_hash_is_stored(self):
        user, _ = await self._register_user()
        pw_id, secret = await self._create(user.id)

        self.assertEqual(len(secret), ap.PASSWORD_LENGTH)
        self.assertTrue(set(secret) <= set(string.ascii_letters + string.digits))
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            row = await session.get(AppPassword, pw_id)
        self.assertEqual(row.public_id, secret[: ap.PUBLIC_ID_LENGTH])
        self.assertNotIn(secret, row.secret_hash)
        self.assertNotEqual(row.secret_hash, secret)

    async def test_check_returns_the_account_and_records_last_used(self):
        user, _ = await self._register_user()
        pw_id, secret = await self._create(user.id)

        account = await self._check(user.username, secret)
        self.assertIsNotNone(account)
        self.assertEqual(account.user_id, user.id)
        self.assertEqual(account.username, user.username)
        self.assertEqual(account.app_password_id, pw_id)
        self.assertEqual(account.scope, "nmdc")
        self.assertIsInstance(account.groups, tuple)
        self.assertTrue(account.groups, "a registered user is in the default group")

        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            row = await session.get(AppPassword, pw_id)
        self.assertIsNotNone(row.last_used_time)

    async def test_check_uses_the_engine_create_app_bound(self):
        user, _ = await self._register_user()
        _, secret = await self._create(user.id)
        account = await ap.check_app_password(user.username, secret)
        self.assertIsNotNone(account)

    async def test_every_failure_is_none(self):
        user, _ = await self._register_user()
        other, _ = await self._register_user()
        _, secret = await self._create(user.id)

        cases = {
            "unknown user": ("nobody-here", secret, "nmdc"),
            "another user's name": (other.username, secret, "nmdc"),
            "wrong password": (
                user.username,
                secret[:-1] + ("A" if secret[-1] != "A" else "B"),
                "nmdc",
            ),
            "unknown public id": (user.username, "Z" * ap.PASSWORD_LENGTH, "nmdc"),
            "wrong length": (user.username, secret + "x", "nmdc"),
            "empty": (user.username, "", "nmdc"),
            "unknown scope": (user.username, secret, "irc"),
        }
        for label, (username, password, scope) in cases.items():
            with self.subTest(label):
                self.assertIsNone(await self._check(username, password, scope))

    async def test_failures_pay_exactly_one_hash(self):
        """Unknown user and wrong password cost the same: one hash each."""
        user, _ = await self._register_user()
        _, secret = await self._create(user.id)
        real_check = ap.check_password_hash

        for username, password in (
            ("nobody-here", "Z" * ap.PASSWORD_LENGTH),
            (user.username, "Z" * ap.PASSWORD_LENGTH),
            (user.username, secret[:-1] + ("A" if secret[-1] != "A" else "B")),
            ("nobody-here", secret),
            (user.username, secret),
        ):
            with self.subTest(username=username, password=password[:4]):
                with mock.patch.object(
                    ap, "check_password_hash", side_effect=real_check
                ) as spy:
                    await self._check(username, password)
                self.assertEqual(spy.call_count, 1)

    async def test_revoked_password_stops_working_and_listeners_hear(self):
        user, _ = await self._register_user()
        pw_id, secret = await self._create(user.id)
        async with get_session(self.engine, user_id=user.id) as session:
            await ap.revoke_app_password(session, user.id, pw_id)

        self.assertIsNone(await self._check(user.username, secret))
        self.assertEqual(len(self.revocations), 1)
        rev = self.revocations[0]
        self.assertEqual(rev.reason, "revoked")
        self.assertEqual(rev.user_id, user.id)
        self.assertEqual(rev.username, user.username)
        self.assertEqual(rev.app_password_ids, (pw_id,))
        self.assertEqual(rev.scopes, ("nmdc",))

    async def test_disabled_account_fails_and_listeners_hear(self):
        user, _ = await self._register_user()
        pw_ids = [(await self._create(user.id, f"client {i}"))[0] for i in range(2)]
        third_id, secret = await self._create(user.id, "third")
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            await update_user(session, user.id, enabled=False)

        self.assertIsNone(await self._check(user.username, secret))
        self.assertEqual(len(self.revocations), 1)
        rev = self.revocations[0]
        self.assertEqual(rev.reason, "account_disabled")
        self.assertEqual(set(rev.app_password_ids), {*pw_ids, third_id})
        self.assertEqual(rev.username, user.username)

        # Not revoked: re-enabling the account brings the passwords back.
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            await update_user(session, user.id, enabled=True)
        self.assertIsNotNone(await self._check(user.username, secret))

    async def test_async_listener_and_failing_listener(self):
        user, _ = await self._register_user()
        pw_id, _ = await self._create(user.id)
        seen = []

        async def async_listener(rev):
            seen.append(rev.app_password_ids)

        def broken_listener(rev):
            raise RuntimeError("boom")

        remove_a = ap.add_revocation_listener(async_listener)
        remove_b = ap.add_revocation_listener(broken_listener)
        try:
            async with get_session(self.engine, user_id=user.id) as session:
                await ap.revoke_app_password(session, user.id, pw_id)
        finally:
            remove_a()
            remove_b()
        self.assertEqual(seen, [(pw_id,)])
        self.assertEqual(len(self.revocations), 1, "a failing listener stops no one")

    async def test_names_scopes_and_the_cap(self):
        user, _ = await self._register_user()
        async with get_session(self.engine, user_id=user.id) as session:
            for bad in ("", "   ", "x" * (ap.NAME_MAX_LENGTH + 1)):
                with self.subTest(name=bad[:8]):
                    with self.assertRaises(ap.AppPasswordError):
                        await ap.create_app_password(session, user.id, bad)
            with self.assertRaises(ap.AppPasswordError):
                await ap.create_app_password(session, user.id, "ok", scope="irc")

        with mock.patch.object(ap, "MAX_PER_USER", 2):
            await self._create(user.id, "one")
            await self._create(user.id, "two")
            with self.assertRaises(ap.AppPasswordError):
                await self._create(user.id, "three")


class TestUserRoutes(_Base):
    async def test_create_shows_the_secret_once(self):
        user, token = await self._register_user()
        async with self._client({"Authorization": f"Bearer {token}"}) as ac:
            created = await ac.post(_ROUTES, json={"name": "laptop DC++"})
            self.assertEqual(created.status_code, 201, created.text)
            body = created.json()
            self.assertEqual(body["name"], "laptop DC++")
            self.assertEqual(body["scope"], "nmdc")
            self.assertEqual(len(body["password"]), ap.PASSWORD_LENGTH)
            self.assertEqual(created.headers.get("cache-control"), "no-store")

            listed = await ac.get(_ROUTES)
            self.assertEqual(listed.status_code, 200, listed.text)
            rows = listed.json()
            self.assertEqual([r["id"] for r in rows], [body["id"]])
            self.assertNotIn("password", rows[0])
            self.assertNotIn(body["password"], listed.text)

        self.assertIsNotNone(await self._check(user.username, body["password"]))

    async def test_rename_and_revoke(self):
        user, token = await self._register_user()
        async with self._client({"Authorization": f"Bearer {token}"}) as ac:
            body = (await ac.post(_ROUTES, json={"name": "old"})).json()
            renamed = await ac.put(f"{_ROUTES}/{body['id']}", json={"name": "new"})
            self.assertEqual(renamed.status_code, 200, renamed.text)
            self.assertEqual(renamed.json()["name"], "new")

            revoked = await ac.delete(f"{_ROUTES}/{body['id']}")
            self.assertEqual(revoked.status_code, 200, revoked.text)
            self.assertEqual((await ac.get(_ROUTES)).json(), [])
            again = await ac.delete(f"{_ROUTES}/{body['id']}")
            self.assertEqual(again.status_code, 404)

        self.assertIsNone(await self._check(user.username, body["password"]))
        self.assertEqual([r.reason for r in self.revocations], ["revoked"])

    async def test_someone_elses_password_reads_as_missing(self):
        owner, owner_token = await self._register_user()
        _, other_token = await self._register_user()
        async with self._client({"Authorization": f"Bearer {owner_token}"}) as ac:
            body = (await ac.post(_ROUTES, json={"name": "mine"})).json()
        async with self._client({"Authorization": f"Bearer {other_token}"}) as ac:
            self.assertEqual((await ac.get(_ROUTES)).json(), [])
            self.assertEqual(
                (
                    await ac.put(f"{_ROUTES}/{body['id']}", json={"name": "x"})
                ).status_code,
                404,
            )
            self.assertEqual(
                (await ac.delete(f"{_ROUTES}/{body['id']}")).status_code, 404
            )
        self.assertIsNotNone(await self._check(owner.username, body["password"]))

    async def test_needs_a_signed_in_user(self):
        async with self._client() as ac:
            self.assertIn((await ac.get(_ROUTES)).status_code, (401, 403))
            self.assertIn(
                (await ac.post(_ROUTES, json={"name": "x"})).status_code, (401, 403)
            )

    async def test_bad_input_is_400(self):
        _, token = await self._register_user()
        async with self._client({"Authorization": f"Bearer {token}"}) as ac:
            self.assertEqual(
                (await ac.post(_ROUTES, json={"name": " "})).status_code, 400
            )
            self.assertEqual(
                (
                    await ac.post(_ROUTES, json={"name": "x", "scope": "irc"})
                ).status_code,
                400,
            )


class TestCheckRoute(_Base):
    async def _hub(self, confidential=True):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            return await oidc_flow.register_oidc_client(
                session,
                "sublevels hub",
                ["https://hub.example/cb"],
                is_confidential=confidential,
            )

    async def test_confidential_client_checks_a_password(self):
        user, _ = await self._register_user()
        pw_id, secret = await self._create(user.id)
        client_id, client_secret = await self._hub()
        async with self._client() as ac:
            ok = await ac.post(
                _CHECK,
                data={"username": user.username, "password": secret},
                auth=(client_id, client_secret),
            )
        self.assertEqual(ok.status_code, 200, ok.text)
        body = ok.json()
        self.assertEqual(body["active"], True)
        self.assertEqual(body["user_id"], user.id)
        self.assertEqual(body["username"], user.username)
        self.assertEqual(body["scope"], "nmdc")
        self.assertEqual(body["app_password_id"], pw_id)
        self.assertIsInstance(body["groups"], list)
        self.assertEqual(ok.headers.get("cache-control"), "no-store")

    async def test_unknown_user_and_wrong_password_look_the_same(self):
        user, _ = await self._register_user()
        _, secret = await self._create(user.id)
        client_id, client_secret = await self._hub()
        wrong = secret[:-1] + ("A" if secret[-1] != "A" else "B")
        async with self._client() as ac:
            answers = [
                await ac.post(
                    _CHECK,
                    data={"username": username, "password": password},
                    auth=(client_id, client_secret),
                )
                for username, password in (
                    ("nobody-here", secret),
                    (user.username, wrong),
                    (user.username, "Z" * ap.PASSWORD_LENGTH),
                )
            ]
        for answer in answers:
            self.assertEqual(answer.status_code, 401)
            self.assertEqual(answer.json(), {"active": False})

    async def test_needs_client_authentication(self):
        user, _ = await self._register_user()
        _, secret = await self._create(user.id)
        client_id, _ = await self._hub()
        async with self._client() as ac:
            none = await ac.post(
                _CHECK, data={"username": user.username, "password": secret}
            )
            bad = await ac.post(
                _CHECK,
                data={"username": user.username, "password": secret},
                auth=(client_id, "wrong-secret"),
            )
        self.assertEqual(none.status_code, 401)
        self.assertEqual(bad.status_code, 401)
        self.assertNotIn("active", none.json())

    async def test_public_client_is_refused(self):
        user, _ = await self._register_user()
        _, secret = await self._create(user.id)
        client_id, _ = await self._hub(confidential=False)
        async with self._client() as ac:
            answer = await ac.post(
                _CHECK,
                data={
                    "username": user.username,
                    "password": secret,
                    "client_id": client_id,
                },
            )
        self.assertEqual(answer.status_code, 401)
        self.assertEqual(answer.json().get("error"), "unauthorized_client")


class TestCheckRouteRateLimit(_Base):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        rl.reset_state()
        os.environ["TXWTF_RATE_LIMIT_ENABLED"] = "1"
        rl.configure_policies(
            {
                "app_password_check": RatePolicy(
                    "app_password_check", limit=3, window_seconds=60
                ),
            }
        )

    async def asyncTearDown(self):
        rl.reset_policies()
        rl.reset_state()
        os.environ.pop("TXWTF_RATE_LIMIT_ENABLED", None)
        await super().asyncTearDown()

    async def test_limited_per_client(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            client_id, client_secret = await oidc_flow.register_oidc_client(
                session, "hub", ["https://hub.example/cb"]
            )
        async with self._client() as ac:
            codes = [
                (
                    await ac.post(
                        _CHECK,
                        data={"username": f"user{i}", "password": "x"},
                        auth=(client_id, client_secret),
                    )
                ).status_code
                for i in range(5)
            ]
        self.assertIn(429, codes)


if __name__ == "__main__":
    unittest.main()
