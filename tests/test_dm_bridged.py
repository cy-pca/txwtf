"""
Bridged conversations (txwtf.core.dm_bridge, docs/ENCRYPTED_MESSAGING.md):
a direct-message conversation that reaches a Direct Connect hub, whose users
read it in plaintext, can't be end-to-end encrypted. It's bridged when a
participant marked it (POST .../bridged), or when an active participant is a
hub guest (POST /guest/login/hub). Encrypting one is refused with a 409
(E2EEConversationBridged), both by the encrypt route and by a first
encrypted send; one encrypted before it was bridged stays encrypted.
"""

import base64
import os
import tempfile
import unittest

import sqlalchemy as sa
import sqlalchemy.ext.asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from asgi_lifespan import LifespanManager

from tests.test_e2ee_devices import _load_migration
from tests.test_guests import GuestAppCase, _bearer, get_client


def _blob(tag):
    return base64.b64encode(f"{tag}-{os.urandom(4).hex()}".encode()).decode()


class BridgedCase(GuestAppCase):
    async def _conversation(self, ac, token, other):
        resp = await ac.post(
            "/social/dm/conversations",
            params={"other_user_id": other},
            headers=_bearer(token),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    async def _hub_guest(self, ac, hub_token, client_id):
        resp = await ac.post(
            "/guest/login/hub",
            json={"client_id": client_id},
            headers=_bearer(hub_token),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["user"]["id"], resp.json()["token"]

    async def _listed(self, ac, token, conv):
        resp = await ac.get("/social/dm/conversations", headers=_bearer(token))
        self.assertEqual(resp.status_code, 200, resp.text)
        (row,) = [c for c in resp.json() if c["id"] == conv]
        return row

    async def _encrypt(self, ac, token, conv):
        return await ac.post(
            f"/e2ee/dm/conversations/{conv}/encrypt", headers=_bearer(token)
        )

    async def _encrypted_send(self, ac, token, conv, recipient):
        return await ac.post(
            f"/e2ee/dm/conversations/{conv}/messages",
            json={
                "ciphertext": _blob("body"),
                "recipient_keys": [
                    {
                        "recipient": recipient,
                        "wrapped_key": _blob("wrapped"),
                        "header": _blob("header"),
                    }
                ],
            },
            headers=_bearer(token),
        )

    def _refused_as_bridged(self, resp):
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertIn("E2EEConversationBridged", resp.json()["detail"])
        self.assertIn("Direct Connect hub", resp.json()["detail"])


class TestHubGuests(BridgedCase):
    async def test_a_hub_guests_conversation_cant_be_encrypted(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, _, _, hub = await self._register(ac, admin=True)
                a_id, _, _, a = await self._register(ac)
                g_id, g = await self._hub_guest(ac, hub, "nmdc-zed.0001")
                started = await self._conversation(ac, g, a_id)
                conv = started["id"]
                self.assertTrue(started["bridged"])

                self._refused_as_bridged(await self._encrypt(ac, a, conv))
                self._refused_as_bridged(await self._encrypted_send(ac, a, conv, g_id))
                row = await self._listed(ac, a, conv)
                self.assertTrue(row["bridged"])
                self.assertFalse(row["is_encrypted"])

    async def test_an_active_hub_guest_in_a_group_bridges_it(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, _, _, hub = await self._register(ac, admin=True)
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, _ = await self._register(ac)
                g_id, _ = await self._hub_guest(ac, hub, "nmdc-zed.0002")
                group = await ac.post(
                    "/social/dm/conversations/group",
                    json={"participant_ids": [b_id, g_id], "name": "with zed"},
                    headers=_bearer(a),
                )
                self.assertEqual(group.status_code, 200, group.text)
                self.assertTrue(group.json()["bridged"])
                self._refused_as_bridged(await self._encrypt(ac, a, group.json()["id"]))

    async def test_a_device_key_guest_doesnt_bridge_it(self):
        # It can't be encrypted either, for its guest
        # (tests/test_dm_encrypted_refusal.py), but not as bridged.
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                _, _, signed = await self._sign_in(ac)
                self.assertEqual(signed.status_code, 200, signed.text)
                started = await self._conversation(ac, signed.json()["token"], a_id)
                self.assertFalse(started["bridged"])
                resp = await self._encrypt(ac, a, started["id"])
                self.assertEqual(resp.status_code, 409, resp.text)
                self.assertIn("E2EEConversationHasGuest", resp.json()["detail"])


class TestTheMark(BridgedCase):
    async def test_a_participants_mark_bridges_it_once(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                conv = (await self._conversation(ac, a, b_id))["id"]
                self.assertFalse((await self._listed(ac, b, conv))["bridged"])

                first = await ac.post(
                    f"/social/dm/conversations/{conv}/bridged", headers=_bearer(a)
                )
                self.assertEqual(first.status_code, 200, first.text)
                self.assertTrue(first.json()["bridged"])
                again = await ac.post(
                    f"/social/dm/conversations/{conv}/bridged", headers=_bearer(b)
                )
                self.assertEqual(again.status_code, 200, again.text)
                self.assertEqual(again.json()["bridged_at"], first.json()["bridged_at"])

                self.assertTrue((await self._listed(ac, b, conv))["bridged"])
                self._refused_as_bridged(await self._encrypt(ac, b, conv))
                self._refused_as_bridged(await self._encrypted_send(ac, b, conv, a_id))

    async def test_only_a_participant_may_mark(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, _ = await self._register(ac)
                _, _, _, outsider = await self._register(ac)
                conv = (await self._conversation(ac, a, b_id))["id"]
                # as the other conversation routes answer a non-participant
                refused = await ac.post(
                    f"/social/dm/conversations/{conv}/bridged",
                    headers=_bearer(outsider),
                )
                self.assertEqual(refused.status_code, 403, refused.text)
                self.assertIn("ConversationAccessDenied", refused.json()["detail"])
                missing = await ac.post(
                    "/social/dm/conversations/999999/bridged", headers=_bearer(a)
                )
                self.assertEqual(missing.status_code, 403, missing.text)
                self.assertFalse((await self._listed(ac, a, conv))["bridged"])

    async def test_a_mark_works_for_a_group(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                c_id, _, _, _ = await self._register(ac)
                group = await ac.post(
                    "/social/dm/conversations/group",
                    json={"participant_ids": [b_id, c_id], "name": "three"},
                    headers=_bearer(a),
                )
                gid = group.json()["id"]
                self.assertFalse(group.json()["bridged"])
                mark = await ac.post(
                    f"/social/dm/conversations/{gid}/bridged", headers=_bearer(b)
                )
                self.assertEqual(mark.status_code, 200, mark.text)
                self._refused_as_bridged(await self._encrypt(ac, a, gid))

    async def test_encrypted_before_it_was_bridged_stays_encrypted(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                a_id, _, _, a = await self._register(ac)
                b_id, _, _, b = await self._register(ac)
                conv = (await self._conversation(ac, a, b_id))["id"]
                first = await self._encrypt(ac, a, conv)
                self.assertEqual(first.status_code, 200, first.text)
                mark = await ac.post(
                    f"/social/dm/conversations/{conv}/bridged", headers=_bearer(b)
                )
                self.assertEqual(mark.status_code, 200, mark.text)
                # idempotent as before: still encrypted, not refused
                again = await self._encrypt(ac, a, conv)
                self.assertEqual(again.status_code, 200, again.text)
                row = await self._listed(ac, a, conv)
                self.assertTrue(row["is_encrypted"])
                self.assertTrue(row["bridged"])


class TestBridgedMigration(unittest.TestCase):
    """dm3c4a on a SQLite database whose conversation table predates it."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.engine = sa.create_engine(
            f"sqlite:///{os.path.join(self._dir.name, 'pre_dm3c4a.db')}"
        )
        with self.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "CREATE TABLE conversation (id INTEGER PRIMARY KEY, "
                    "is_encrypted BOOLEAN NOT NULL DEFAULT 0)"
                )
            )
            conn.execute(sa.text("INSERT INTO conversation (id) VALUES (7)"))
        self.m = _load_migration("dm3c4a_conversation_bridged_at.py")

    def tearDown(self):
        self.engine.dispose()
        self._dir.cleanup()

    def _run(self, fn):
        with self.engine.begin() as conn:
            with Operations.context(MigrationContext.configure(conn)):
                fn()

    def _columns(self):
        return {c["name"] for c in sa.inspect(self.engine).get_columns("conversation")}

    def test_up_twice_then_down(self):
        self.assertEqual(self.m.down_revision, "lc2b")
        self._run(self.m.upgrade)
        self._run(self.m.upgrade)  # guarded: a second run changes nothing
        self.assertIn("bridged_at", self._columns())
        with self.engine.begin() as conn:
            (value,) = conn.execute(
                sa.text("SELECT bridged_at FROM conversation WHERE id = 7")
            ).one()
        self.assertIsNone(value)  # existing conversations aren't bridged
        self._run(self.m.downgrade)
        self.assertNotIn("bridged_at", self._columns())


def _server_urls():
    """The PostgreSQL and MySQL databases configured here: the integration lane's
    ``TXWTF_API_DB_URL``, else ``TXWTF_TEST_POSTGRES_URL`` and ``TXWTF_TEST_MYSQL_URL``
    (as tests/test_settings_import.py reads them)."""
    lane = os.environ.get("TXWTF_API_DB_URL", "")
    urls = []
    for scheme, var in (
        ("postgresql", "TXWTF_TEST_POSTGRES_URL"),
        ("mysql", "TXWTF_TEST_MYSQL_URL"),
    ):
        url = lane if lane.startswith(scheme) else os.environ.get(var, "")
        if url:
            urls.append(url)
    return urls


class TestBridgedMigrationOnServers(unittest.IsolatedAsyncioTestCase):
    """dm3c4a on PostgreSQL and MySQL, where one is configured: in a database of its
    own, made and dropped here, whose conversation table predates it."""

    async def test_up_twice_then_down(self):
        urls = _server_urls()
        if not urls:
            self.skipTest("no PostgreSQL or MySQL configured")
        m = _load_migration("dm3c4a_conversation_bridged_at.py")
        for url in urls:
            with self.subTest(backend=sa.engine.make_url(url).get_backend_name()):
                await self._on(url, m)

    async def _on(self, url, m):
        base = sa.engine.make_url(url)
        pg = base.get_backend_name() == "postgresql"
        name = f"{base.database}_dm3c4a_{os.urandom(4).hex()}"
        quoted = f'"{name}"' if pg else f"`{name}`"
        admin = sa.ext.asyncio.create_async_engine(url, isolation_level="AUTOCOMMIT")
        async with admin.connect() as conn:
            await conn.execute(sa.text(f"CREATE DATABASE {quoted}"))
        engine = sa.ext.asyncio.create_async_engine(base.set(database=name))
        try:
            async with engine.begin() as conn:
                await conn.execute(
                    sa.text(
                        "CREATE TABLE conversation (id INTEGER PRIMARY KEY, "
                        "is_encrypted BOOLEAN NOT NULL DEFAULT false)"
                    )
                )
                await conn.execute(sa.text("INSERT INTO conversation (id) VALUES (7)"))

            async def run(fn):
                def go(sync_conn):
                    with Operations.context(MigrationContext.configure(sync_conn)):
                        fn()

                async with engine.begin() as conn:
                    await conn.run_sync(go)

            async def columns():
                async with engine.connect() as conn:
                    return await conn.run_sync(
                        lambda c: {
                            x["name"] for x in sa.inspect(c).get_columns("conversation")
                        }
                    )

            await run(m.upgrade)
            await run(m.upgrade)  # guarded: a second run changes nothing
            self.assertIn("bridged_at", await columns())
            async with engine.connect() as conn:
                value = await conn.scalar(
                    sa.text("SELECT bridged_at FROM conversation WHERE id = 7")
                )
            self.assertIsNone(value)
            await run(m.downgrade)
            self.assertNotIn("bridged_at", await columns())
        finally:
            await engine.dispose()
            async with admin.connect() as conn:
                await conn.execute(sa.text(f"DROP DATABASE IF EXISTS {quoted}"))
            await admin.dispose()
