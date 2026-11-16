"""Tests for the per-account bot memory API (txwtf/api/memory.py + core/memory.py).

Covers: remember/recall/forget, per-account isolation (an account never sees
another's memory), audience scoping (a DM-scoped memory never surfaces under a
public audience), upsert-by-slot, salience/recency + embedding-cosine ranking,
kind filtering, TTL expiry, and auth gating.
"""

import unittest
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import uuid4

from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlmodel import select

from txwtf.api import create_app
from txwtf.client import TxwtfClient
from txwtf.core import gen_user, register_user
from txwtf.core.db import get_session
from txwtf.core.model import Memory


@asynccontextmanager
async def get_client(app: FastAPI, headers={}):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestBotMemory(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, manager):
        fakeuser = gen_user()
        username = f"{fakeuser.username[:16]}_{uuid4().hex[:8]}"
        email = f"{uuid4().hex[:8]}_{fakeuser.email}"
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                username,
                fakeuser.password,
                fakeuser.password,
                fakeuser.name,
                email,
                add_user_to_default_group=True,
            )
            user_id = user.id
        async with get_client(manager.app) as ac:
            resp = await ac.post(
                "/user/login",
                json={"username": username, "password": fakeuser.password},
            )
            assert resp.status_code == 200, f"login failed: {resp.text}"
            token = resp.json()["token"]
        return token, user_id

    def _mk_client(self, manager, token) -> TxwtfClient:
        c = TxwtfClient("http://localhost", token=token)
        c.client = AsyncClient(
            transport=ASGITransport(app=manager.app), base_url="http://localhost"
        )
        return c

    async def _two_users(self, manager):
        # The very first registered user (id==1) is auto-promoted to admin;
        # burn it, then register the two normal accounts under test.
        await self._register_and_login(manager)
        ta, ida = await self._register_and_login(manager)
        tb, idb = await self._register_and_login(manager)
        return (self._mk_client(manager, ta), ida), (self._mk_client(manager, tb), idb)

    # -- core behavior --------------------------------------------------

    async def test_remember_and_recall_public(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            (a, _), _ = await self._two_users(manager)
            await a.memory.remember(
                subject_type="user",
                subject_id="42",
                slot="fact:likes",
                kind="fact",
                content="prefers rust",
                audience="public",
            )
            hits = await a.memory.recall(
                subject_type="user", subject_id="42", audiences=["public"]
            )
            self.assertEqual([h["content"] for h in hits], ["prefers rust"])
            await a.close()

    async def test_audience_isolation_dm_not_public(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            (a, _), _ = await self._two_users(manager)
            await a.memory.remember(
                subject_type="user",
                subject_id="7",
                slot="fact:secret",
                kind="fact",
                content="told me privately",
                audience="user:7",
            )
            # a public reply context must NOT see the DM-scoped memory
            pub = await a.memory.recall(
                subject_type="user", subject_id="7", audiences=["public"]
            )
            self.assertEqual(pub, [])
            # inside the DM it is visible
            dm = await a.memory.recall(
                subject_type="user", subject_id="7", audiences=["public", "user:7"]
            )
            self.assertEqual([h["content"] for h in dm], ["told me privately"])
            await a.close()

    async def test_per_account_isolation(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            (a, _), (b, _) = await self._two_users(manager)
            await a.memory.remember(
                subject_type="user",
                subject_id="99",
                slot="fact:x",
                kind="fact",
                content="a's memory",
                audience="public",
            )
            # account B must never see account A's memory for the same subject
            b_hits = await b.memory.recall(
                subject_type="user", subject_id="99", audiences=["public"]
            )
            self.assertEqual(b_hits, [])
            a_hits = await a.memory.recall(
                subject_type="user", subject_id="99", audiences=["public"]
            )
            self.assertEqual([h["content"] for h in a_hits], ["a's memory"])
            await a.close()
            await b.close()

    async def test_summary_upsert_replaces(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            (a, uid), _ = await self._two_users(manager)
            for content in ("first", "second"):
                await a.memory.remember(
                    subject_type="thread",
                    subject_id="100",
                    slot="summary",
                    kind="summary",
                    content=content,
                    audience="public",
                )
            hits = await a.memory.recall(
                subject_type="thread",
                subject_id="100",
                audiences=["public"],
                kinds=["summary"],
            )
            self.assertEqual([h["content"] for h in hits], ["second"])
            # exactly one row (upsert, not append)
            async with get_session(self._app._engine) as session:
                rows = (
                    await session.exec(
                        select(Memory).where(
                            Memory.user_id == uid, Memory.slot == "summary"
                        )
                    )
                ).all()
            self.assertEqual(len(list(rows)), 1)
            await a.close()

    async def test_salience_order_and_limit(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            (a, _), _ = await self._two_users(manager)
            for slot, content, sal in (
                ("fact:lo", "low", 0.1),
                ("fact:hi", "high", 0.9),
                ("fact:mid", "mid", 0.5),
            ):
                await a.memory.remember(
                    subject_type="user",
                    subject_id="5",
                    slot=slot,
                    kind="fact",
                    content=content,
                    audience="public",
                    salience=sal,
                )
            hits = await a.memory.recall(
                subject_type="user", subject_id="5", audiences=["public"], limit=2
            )
            self.assertEqual([h["content"] for h in hits], ["high", "mid"])
            await a.close()

    async def test_kinds_filter(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            (a, _), _ = await self._two_users(manager)
            await a.memory.remember(
                subject_type="user",
                subject_id="3",
                slot="fact:a",
                kind="fact",
                content="a fact",
                audience="public",
            )
            hits = await a.memory.recall(
                subject_type="user",
                subject_id="3",
                audiences=["public"],
                kinds=["summary"],
            )
            self.assertEqual(hits, [])
            await a.close()

    async def test_cosine_ranking_with_query_embedding(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            (a, _), _ = await self._two_users(manager)
            # low-salience "cats" is the better semantic match than "dogs"
            await a.memory.remember(
                subject_type="user",
                subject_id="8",
                slot="fact:cats",
                kind="fact",
                content="about cats",
                audience="public",
                salience=0.1,
                embedding=[1.0, 0.0],
            )
            await a.memory.remember(
                subject_type="user",
                subject_id="8",
                slot="fact:dogs",
                kind="fact",
                content="about dogs",
                audience="public",
                salience=0.9,
                embedding=[0.0, 1.0],
            )
            hits = await a.memory.recall(
                subject_type="user",
                subject_id="8",
                audiences=["public"],
                query_embedding=[0.9, 0.1],
            )
            self.assertEqual(hits[0]["content"], "about cats")  # similarity wins
            # without a query embedding salience wins instead
            hits2 = await a.memory.recall(
                subject_type="user", subject_id="8", audiences=["public"]
            )
            self.assertEqual(hits2[0]["content"], "about dogs")
            await a.close()

    async def test_expired_not_recalled(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            (a, uid), _ = await self._two_users(manager)
            await a.memory.remember(
                subject_type="user",
                subject_id="4",
                slot="fact:stale",
                kind="fact",
                content="stale",
                audience="public",
                ttl=3600,
            )
            # force the row's expiry into the past
            async with get_session(self._app._engine) as session:
                row = (
                    await session.exec(
                        select(Memory).where(
                            Memory.user_id == uid, Memory.subject_id == "4"
                        )
                    )
                ).one()
                row.expires_at = datetime(2000, 1, 1, tzinfo=timezone.utc)
                session.add(row)
                await session.commit()
            hits = await a.memory.recall(
                subject_type="user", subject_id="4", audiences=["public"]
            )
            self.assertEqual(hits, [])
            await a.close()

    async def test_forget_removes_subject(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            (a, _), _ = await self._two_users(manager)
            for slot in ("fact:one", "fact:two"):
                await a.memory.remember(
                    subject_type="user",
                    subject_id="6",
                    slot=slot,
                    kind="fact",
                    content=slot,
                    audience="public",
                )
            deleted = await a.memory.forget(subject_type="user", subject_id="6")
            self.assertEqual(deleted, 2)
            hits = await a.memory.recall(
                subject_type="user", subject_id="6", audiences=["public"]
            )
            self.assertEqual(hits, [])
            await a.close()

    async def test_unauthenticated_rejected(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with get_client(manager.app) as ac:
                resp = await ac.post(
                    "/memory/remember",
                    json={
                        "subject_type": "user",
                        "subject_id": "1",
                        "slot": "fact:x",
                        "kind": "fact",
                        "content": "x",
                        "audience": "public",
                    },
                )
                self.assertIn(resp.status_code, (401, 403), resp.text)
