"""POST /user/login answers the same way for every credential failure.

An unknown username, a known username with the wrong password, and a shadow
account (whose credentials live on a peer instance) all get the same status
and the same detail, so the response does not say which usernames exist.
"""

import unittest

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.api import create_app
from txwtf.core import gen_user, register_user
from txwtf.core.db import get_session
from txwtf.core.model import User


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost")


class TestLoginGenericError(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _make_user(self, home_domain=None):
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
        if home_domain:
            async with get_session(self._app._engine) as session:
                u = (await session.exec(select(User).where(User.id == uid))).first()
                u.home_domain = home_domain
                session.add(u)
                await session.commit()
        return fake

    async def test_failures_are_indistinguishable(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as m:
            known = await self._make_user()
            shadow = await self._make_user(home_domain="peer.example")
            unknown = gen_user()

            async with _client(m.app) as ac:
                responses = {
                    "unknown username": await ac.post(
                        "/user/login",
                        json={
                            "username": unknown.username,
                            "password": unknown.password,
                        },
                    ),
                    "wrong password": await ac.post(
                        "/user/login",
                        json={
                            "username": known.username,
                            "password": known.password + "x",
                        },
                    ),
                    "shadow account": await ac.post(
                        "/user/login",
                        json={
                            "username": shadow.username,
                            "password": shadow.password,
                        },
                    ),
                }
                ok = await ac.post(
                    "/user/login",
                    json={"username": known.username, "password": known.password},
                )

        self.assertEqual(ok.status_code, 200, ok.text)
        seen = {(r.status_code, r.json().get("detail")) for r in responses.values()}
        self.assertEqual(len(seen), 1, {k: r.text for k, r in responses.items()})
        status, detail = seen.pop()
        self.assertEqual(status, 400)
        self.assertNotIn("UserDoesNotExist", detail)
        self.assertNotIn("UserPasswordIncorrect", detail)
