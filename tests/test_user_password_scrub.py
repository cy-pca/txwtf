"""The stored password hash is never sent to a client and never overwritten.

Two bugs, one cause: handlers set ``user.password = ""`` to keep the hash out
of a response.

* The profile handlers (``GET /user/``, ``GET /user/profile/{id}``,
  ``PUT /user/update``) did it on the LIVE row and then called helpers that
  can commit -- for example one that lazily creates a default setting -- so
  the flush stored the empty hash and the account could never sign in with
  its password again. Viewing someone's profile could lock THEM out.
* The login and registration responses serialize the ``User`` table model and
  did not blank it at all, so every login returned the stored scrypt hash.

These run the real user router on a bare app over a fresh, unseeded SQLite
file. The missing seed is the point: it is what makes the helpers commit, as
they would the first time a deployment reads a setting nothing has written.
"""

import os
import tempfile
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlmodel import select
from werkzeug.security import generate_password_hash

import txwtf.core
from txwtf.api import get_user_router
from txwtf.core.db import ensure_system_user, get_engine, get_session, init_db
from txwtf.core.defaults import DEFAULT_JWT_ALGORITHM
from txwtf.core.events import MemoryBackend, init_event_bus, is_event_bus_initialized
from txwtf.core.model import GroupAssociation, User

JWT_SECRET = "password-scrub-test-secret-0123456789abcdef"
PASSWORD = "Sup3rSecret$"

_DB_DIR = tempfile.mkdtemp(prefix="txwtf_pw_scrub_")


@asynccontextmanager
async def _client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost"
    ) as ac:
        yield ac


class PasswordScrubTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        path = os.path.join(_DB_DIR, f"{self.id().rsplit('.', 1)[-1]}.db")
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except FileNotFoundError:
                pass
        self.engine = get_engine(f"sqlite+aiosqlite:///{path}", use_null_pool=True)
        await init_db(self.engine)
        await ensure_system_user(self.engine)
        if not is_event_bus_initialized():
            # A login emits a USER_LOGIN event.
            await init_event_bus(backend=MemoryBackend())
        async with get_session(self.engine) as s:
            # authorize_database_session fails OPEN while there are no groups
            # and no users; seed the groups, and nothing else.
            await txwtf.core.get_default_group(s)
            await txwtf.core.get_or_create_admin_group(s)
            # Registration would otherwise do live DNS/MX lookups.
            await txwtf.core.set_setting(s, "email_validate_deliv_enabled", 0)

        app = FastAPI()
        app.include_router(
            get_user_router(self.engine, JWT_SECRET, DEFAULT_JWT_ALGORITHM),
            prefix="/user",
        )
        self.app = app

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def _user(self, username, **fields) -> int:
        async with get_session(self.engine) as s:
            user = User(
                username=username,
                password=generate_password_hash(PASSWORD),
                name=username.title(),
                email=f"{username}@example.com",
                email_verified=True,
                **fields,
            )
            s.add(user)
            await s.commit()
            await s.refresh(user)
            group = await txwtf.core.get_default_group(s)
            s.add(GroupAssociation(group_id=group.id, user_id=user.id))
            await s.commit()
            return user.id

    async def _stored_hash(self, username) -> str:
        async with get_session(self.engine) as s:
            return (
                (await s.exec(select(User).where(User.username == username)))
                .one()
                .password
            )

    async def _login(self, ac, username):
        return await ac.post(
            "/user/login", json={"username": username, "password": PASSWORD}
        )

    async def _bearer(self, ac, username) -> dict:
        resp = await self._login(ac, username)
        self.assertEqual(resp.status_code, 200, resp.text)
        return {"Authorization": f"Bearer {resp.json()['token']}"}

    async def _assert_password_still_works(self, ac, username, before):
        self.assertEqual(await self._stored_hash(username), before)
        resp = await self._login(ac, username)
        self.assertEqual(resp.status_code, 200, resp.text)

    async def test_viewing_your_own_profile_keeps_your_password(self):
        await self._user("alice")
        before = await self._stored_hash("alice")
        async with _client(self.app) as ac:
            api = await self._bearer(ac, "alice")
            resp = await ac.get("/user/", headers=api)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertNotIn("scrypt", resp.text)
            await self._assert_password_still_works(ac, "alice", before)

    async def test_viewing_someone_elses_profile_keeps_their_password(self):
        await self._user("alice")
        bob_id = await self._user("bob")
        before = await self._stored_hash("bob")
        async with _client(self.app) as ac:
            api = await self._bearer(ac, "alice")
            resp = await ac.get(f"/user/profile/{bob_id}", headers=api)
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertNotIn("scrypt", resp.text)
            await self._assert_password_still_works(ac, "bob", before)

    async def test_updating_your_profile_keeps_your_password(self):
        alice_id = await self._user("alice")
        before = await self._stored_hash("alice")
        async with _client(self.app) as ac:
            api = await self._bearer(ac, "alice")
            resp = await ac.put(
                "/user/update",
                headers=api,
                json={"user_id": alice_id, "name": "Alice Renamed"},
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()["name"], "Alice Renamed")
            self.assertNotIn("scrypt", resp.text)
            await self._assert_password_still_works(ac, "alice", before)

    async def test_login_response_carries_no_hash(self):
        await self._user("alice")
        before = await self._stored_hash("alice")
        async with _client(self.app) as ac:
            resp = await self._login(ac, "alice")
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()["user"]["password"], "")
            self.assertNotIn("scrypt", resp.text)
            await self._assert_password_still_works(ac, "alice", before)

    async def test_two_factor_login_response_carries_no_hash(self):
        await self._user("alice", login_2fa_email_enabled=True)
        before = await self._stored_hash("alice")
        captured = {}
        cfg = AsyncMock()
        cfg.smtp_configured = True

        async def _cfg(session):
            return cfg

        async def _send(cfg, to_address, username, code, **_kw):
            captured["code"] = code
            return True

        with patch.multiple(
            "txwtf.core.email",
            get_email_config_from_settings=_cfg,
            send_login_2fa_email=_send,
        ):
            async with _client(self.app) as ac:
                challenge = (await self._login(ac, "alice")).json()["challenge"]
                resp = await ac.post(
                    "/user/login/2fa",
                    json={"challenge": challenge, "code": captured["code"]},
                )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.json()["user"]["password"], "")
        self.assertNotIn("scrypt", resp.text)
        self.assertEqual(await self._stored_hash("alice"), before)

    async def test_registration_response_carries_no_hash(self):
        async with _client(self.app) as ac:
            resp = await ac.post(
                "/user/register",
                json={
                    "username": "carol",
                    "password": PASSWORD,
                    "verify_password": PASSWORD,
                    "name": "Carol",
                    "email": "carol@example.com",
                    "add_user_to_default_group": True,
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(resp.json()["password"], "")
            self.assertNotIn("scrypt", resp.text)
            self.assertTrue((await self._stored_hash("carol")).startswith("scrypt:"))
            resp = await self._login(ac, "carol")
            self.assertEqual(resp.status_code, 200, resp.text)
