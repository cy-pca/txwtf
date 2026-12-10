"""The settings service (LC2): reads from memory, writes through, the bus.

docs/roadmap/LIBCVC_INTEGRATION.md section 3. Over tests/settings_fixture.py's
settings, imported as the backend's start imports an empty ``state_node``:

- reads (the shims and the typed getters) run no SQL and never commit;
- a write is in the caller's transaction: its session sees it, nobody else
  does until it commits, and a rollback drops it;
- a second worker on the same database sees a change through the bus, reloads
  a subtree when it missed a rev, and catches up by reconciling without one;
- no secret's value is in any dump of the tree: the store, its dump, the
  libcvc tree it mirrors into, or ``GET /settings/tree``.
"""

import asyncio
import json
import tempfile
import unittest
from unittest.mock import patch

import sqlalchemy as sa
from asgi_lifespan import LifespanManager
from sqlalchemy import event
from sqlmodel import SQLModel

from tests import settings_fixture as fx
from tests.test_guests import GuestAppCase, _bearer, get_client
from tests.test_settings_import import (
    _mysql_url,
    _postgres_url,
    _worker_postgres_url,
    _worker_url,
)
from txwtf.core import (
    content_retention,
    delete_user_preference,
    get_all_user_preferences,
    get_effective_setting,
    get_setting,
    get_setting_record,
    get_user_preference,
    has_setting,
    list_setting,
    set_setting,
    set_user_preference,
    settings,
    settings_schema,
)
from txwtf.core.codes import ErrorCode
from txwtf.core.db import (
    reset_db,
    SYSTEM_USER_ID,
    ensure_system_user,
    get_engine,
    get_session,
    init_db,
)
from txwtf.core.email import get_email_config_from_settings
from txwtf.core.errors import SettingsError
from txwtf.core.events import EventBus, MemoryBackend
from txwtf.core.federation import _fed_get, _fed_set, is_federation_enabled
from txwtf.core.model import User


def _users(conn):
    for uid in (fx.ALICE, fx.BOB):
        conn.execute(
            sa.insert(User.__table__).values(
                id=uid,
                username=f"user{uid}",
                email=f"user{uid}@example.invalid",
                password="x",
                name=f"User {uid}",
            )
        )


class _Statements:
    """Counts the SQL an engine runs and the commits it makes."""

    def __init__(self, engine):
        self.sql = []
        self.commits = 0
        self._engine = engine.sync_engine
        event.listen(self._engine, "before_cursor_execute", self._on_sql)
        event.listen(self._engine, "commit", self._on_commit)

    def _on_sql(self, conn, cursor, statement, *args):
        self.sql.append(statement)

    def _on_commit(self, conn):
        self.commits += 1

    def close(self):
        event.remove(self._engine, "before_cursor_execute", self._on_sql)
        event.remove(self._engine, "commit", self._on_commit)


class SettingsCase(unittest.IsolatedAsyncioTestCase):
    """A database holding the fixture's settings, imported at init_db: a SQLite
    file, or PostgreSQL in the ``...Postgres`` cases."""

    async def _database_url(self):
        return f"sqlite+aiosqlite:///{self._dir.name}/settings.db"

    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.url = await self._database_url()
        self.engine = get_engine(self.url, use_null_pool=True)
        async with self.engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
            await conn.run_sync(_users)
            await conn.run_sync(fx.seed)
            # What init_db does at the backend's start: state_node is empty and the
            # old tables aren't, so it imports them (TestReads checks init_db itself).
            await conn.run_sync(settings.prepare)
        await ensure_system_user(self.engine)
        self.store = await settings.loaded(self.engine)

    async def asyncTearDown(self):
        await settings.stop(self.engine)
        await self.engine.dispose()
        self._dir.cleanup()


class TestReads(SettingsCase):
    async def test_the_start_imported_the_old_tables(self):
        # init_db on a database whose state_node was emptied imports it again.
        async with self.engine.begin() as conn:
            await conn.execute(sa.text("DELETE FROM state_node"))
        settings.forget(self.engine)
        await init_db(self.engine)
        self.store = await settings.loaded(self.engine)
        self.assertGreater(len(self.store.nodes), 150)
        self.assertEqual(self.store.get_str("site_title"), "tx.wtf")
        self.assertEqual(self.store.get("email.enabled"), False)
        self.assertEqual(self.store.get("miab.verify_ssl"), True)
        self.assertEqual(
            self.store.get("miab.managed_domains"), ["example.com", "tx.wtf"]
        )

    async def test_reads_run_no_sql_and_never_commit(self):
        seen = _Statements(self.engine)
        try:
            async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
                for path, _ in fx.TREE:
                    if path in fx.SECRETS:
                        continue
                    await get_setting(session, *path.split("."))
                    await get_setting(session, *path.split("."), check_ownership=False)
                await get_setting(session, "not_set", default="x")
                await get_setting(session, "email")  # a parent: None
                await get_setting_record(session, "email", "smtp", "host")
                self.assertTrue(await has_setting(session, "email", "smtp", "host"))
                self.assertIn("smtp", await list_setting(session, "email"))
                self.assertEqual(
                    await _fed_get(session, "federation.local_domain"), "tx.wtf"
                )
                self.assertTrue(await is_federation_enabled(session))
                self.assertEqual(
                    await get_user_preference(session, fx.ALICE, "theme"), "dark"
                )
                self.assertEqual(
                    await get_all_user_preferences(session, fx.ALICE),
                    {
                        "theme": "dark",
                        "post-truncation-length": "300",
                        "feed.layout": "grid",
                    },
                )
                self.assertEqual(
                    await get_effective_setting(session, fx.BOB, "site_title"), "tx.wtf"
                )
                self.assertEqual(
                    await settings.get_bool(session, "miab.verify_ssl"), True
                )
                self.assertEqual(
                    await settings.get_int(session, "email.smtp.port"), 587
                )
                self.assertFalse(session.in_transaction())
        finally:
            seen.close()
        self.assertEqual(seen.sql, [])
        self.assertEqual(seen.commits, 0)

    async def test_the_shims_return_each_settings_old_spelling(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            self.assertEqual(await get_setting(session, "email", "enabled"), "0")
            self.assertEqual(await get_setting(session, "miab", "verify_ssl"), "1")
            self.assertEqual(await get_setting(session, "passwd_upper_enabled"), "0")
            self.assertEqual(
                await get_setting(session, "registration", "invite_only"), "false"
            )
            self.assertEqual(
                await get_setting(session, "miab", "managed_domains"),
                "example.com,tx.wtf",
            )
            self.assertEqual(
                await get_setting(session, "background", "videos", "ids"), "11,12,13"
            )
            self.assertEqual(
                await _fed_get(session, "federation.auth_default_groups"),
                "user,federated-users",
            )
            self.assertIsNone(
                await get_setting(session, "site_logo_file_id")
            )  # was "None"
            self.assertEqual(
                await get_setting(
                    session, "monetization", "platform_unlock_fee_percent"
                ),
                "0.10",
            )
            self.assertIsNone(
                await get_setting(session, "mail_quota_upgrade_scrip_per_gb")
            )
            config = await get_email_config_from_settings(session)
            self.assertTrue(config.smtp_use_tls)
            self.assertFalse(config.email_enabled)
            self.assertEqual(config.smtp_password, fx.SECRETS["email.smtp.password"])
            # A default is returned, not stored.
            self.assertEqual(await get_setting(session, "site_url_x", default=5), "5")
            self.assertFalse(await has_setting(session, "site_url_x"))

    async def test_a_missing_setting_raises_as_before(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            with self.assertRaises(SettingsError) as ctx:
                await get_setting(session, "nothing", "here")
            self.assertEqual(ctx.exception.args[0], ErrorCode.SettingDoesntExist)
            with self.assertRaises(SettingsError) as ctx:
                await get_setting(session, "bad.segment")
            self.assertEqual(ctx.exception.args[0], ErrorCode.InvalidIdentifier)


class TestWrites(SettingsCase):
    async def test_a_write_is_in_the_callers_transaction(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as a:
            rec = await set_setting(a, "site_title", "new title", do_commit=False)
            self.assertEqual(rec.rev, 2)
            self.assertEqual(await get_setting(a, "site_title"), "new title")
            self.assertEqual(self.store.get_str("site_title"), "tx.wtf")
            async with get_session(self.engine, user_id=SYSTEM_USER_ID) as b:
                self.assertEqual(await get_setting(b, "site_title"), "tx.wtf")
            await a.rollback()
            self.assertEqual(await get_setting(a, "site_title"), "tx.wtf")
        self.assertEqual(self.store.get_str("site_title"), "tx.wtf")

        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as a:
            await set_setting(a, "site_title", "committed", do_commit=False)
            await set_setting(a, "brand", "new", "thing", "x", do_commit=False)
            self.assertTrue(await has_setting(a, "brand", "new"))
            self.assertIn("new", await list_setting(a, "brand"))
            await a.commit()
        self.assertEqual(self.store.get_str("site_title"), "committed")
        self.assertEqual(self.store.node("site_title").rev, 2)
        self.assertEqual(self.store.get_str("brand.new.thing"), "x")
        async with self.engine.connect() as conn:
            row = (
                await conn.execute(
                    sa.text(
                        "SELECT value, rev, modified_by FROM state_node WHERE path = 'site_title'"
                    )
                )
            ).one()
        self.assertEqual(tuple(row), ("committed", 2, SYSTEM_USER_ID))

    async def test_writes_are_validated_and_booleans_normalized(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            with self.assertRaises(SettingsError) as ctx:
                await set_setting(s, "passwd_minimum_length", "eight")
            self.assertEqual(ctx.exception.args[0], ErrorCode.InvalidInput)
            # A boolean takes the spellings its readers understand, and no other:
            # email.enabled's compares with "1", so "true" there would mean off.
            for path, bad in (
                (("email", "enabled"), "true"),
                (("registration", "invite_only"), "1"),
                (("retention", "request_logs", "enabled"), "on"),
                (("passwd_digit_enabled",), True),  # str(True), as the old code stored
            ):
                with self.assertRaises(SettingsError, msg=bad) as ctx:
                    await set_setting(s, *path, bad)
                self.assertEqual(ctx.exception.args[0], ErrorCode.InvalidInput)
                self.assertNotIn(repr(str(bad)), str(ctx.exception))
            await set_setting(s, "email", "enabled", "1")
            await set_setting(s, "registration", "invite_only", "True")
            await set_setting(s, "passwd_digit_enabled", 0)
            await set_setting(s, "calls", "enabled", " Off ")
            self.assertEqual(await get_setting(s, "email", "enabled"), "1")
            self.assertEqual(
                await get_setting(s, "registration", "invite_only"), "true"
            )
            self.assertEqual(await get_setting(s, "passwd_digit_enabled"), "0")
            self.assertEqual(await get_setting(s, "calls", "enabled"), "false")
            # A file id clears with "None", as its setter writes it.
            await set_setting(s, "site_logo_file_id", None)
            self.assertIsNone(await get_setting(s, "site_logo_file_id"))
        self.assertEqual(self.store.node("email.enabled").value, "true")
        self.assertEqual(self.store.node("passwd_digit_enabled").value, "false")

    async def test_an_unchanged_write_writes_nothing(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            await set_setting(s, "site_title", "tx.wtf")
        self.assertEqual(self.store.node("site_title").rev, 1)

    async def test_flat_and_tree_settings_are_one(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            await set_setting(s, "federation", "enabled", "0")
            self.assertFalse(await is_federation_enabled(s))
            await _fed_set(s, "federation.enabled", "1")
            self.assertEqual(await get_setting(s, "federation", "enabled"), "1")

    async def test_preferences(self):
        async with get_session(self.engine, user_id=fx.ALICE) as s:
            await set_user_preference(s, fx.ALICE, "a.b c%", "v")
            self.assertEqual(await get_user_preference(s, fx.ALICE, "a.b c%"), "v")
            self.assertTrue(await delete_user_preference(s, fx.ALICE, "theme"))
            self.assertFalse(await delete_user_preference(s, fx.ALICE, "theme"))
            self.assertEqual(
                await get_user_preference(s, fx.ALICE, "theme", "none"), "none"
            )
            prefs = await get_all_user_preferences(s, fx.ALICE)
            self.assertEqual(prefs["a.b c%"], "v")
            self.assertNotIn("theme", prefs)
        node = self.store.node(settings_schema.pref_path(fx.ALICE, "a.b c%"))
        self.assertEqual(node.owner_id, fx.ALICE)
        self.assertIsNone(self.store.node("users.2.prefs.theme"))

    async def test_private_retention_reads_and_writes_its_new_place(self):
        async with get_session(self.engine, user_id=fx.ALICE) as s:
            self.assertEqual(
                await content_retention.get_private_policy(s, fx.ALICE),
                {"post_days": 7, "media_days": 0},
            )
            await content_retention.set_private_policy(s, fx.BOB, media_days=3)
            names = [
                r.var
                for r in await content_retention._child_nodes(s, "content", "private")
            ]
            self.assertEqual(sorted(names), ["u2", "u3"])
        self.assertEqual(
            self.store.get("users.3.retention.content.private.media_days"), 3
        )
        self.assertFalse(
            [p for p in self.store.nodes if p.startswith("retention.content.private")]
        )


class TestWorkers(SettingsCase):
    """Two workers on one database, as two engines whose stores only hear of
    each other's changes through the bus."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.engine_b = get_engine(self.url, use_null_pool=True)
        self.bus = EventBus(MemoryBackend())
        await self.bus.start()
        # Not in-process: a change must come through the bus.
        p = patch.object(settings, "_peers", lambda s: [])
        p.start()
        self.addCleanup(p.stop)
        b = patch("txwtf.core.events.get_event_bus", lambda: self.bus)
        b.start()
        self.addCleanup(b.stop)
        self.b = await settings.start(
            self.engine_b, bus=self.bus, tree=None, reconcile=False
        )

    async def asyncTearDown(self):
        await settings.stop(self.engine_b)
        await self.bus.stop()
        await self.engine_b.dispose()
        await super().asyncTearDown()

    async def _until(self, check, timeout=5.0):
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while not check():
            if loop.time() > end:
                self.fail("the second worker didn't see the change")
            await asyncio.sleep(0.02)

    async def test_a_change_reaches_the_second_worker_through_the_bus(self):
        self.assertEqual(self.b.get_str("site_title"), "tx.wtf")
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            await set_setting(s, "site_title", "seen elsewhere")
            await set_user_preference(s, fx.BOB, "theme", "solarized")
        await self._until(lambda: self.b.get_str("site_title") == "seen elsewhere")
        self.assertEqual(self.b.node("site_title").rev, 2)
        await self._until(lambda: self.b.get_str("users.3.prefs.theme") == "solarized")
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            await delete_user_preference(s, fx.BOB, "theme")
        await self._until(lambda: self.b.node("users.3.prefs.theme") is None)

    async def test_a_missed_rev_reloads_the_subtree(self):
        with patch.object(settings, "_announce", lambda events: None):
            async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
                await set_setting(s, "email", "smtp", "host", "a.example")
                await set_setting(s, "email", "smtp", "host", "b.example")
                await set_setting(s, "email", "smtp", "port", "2525")
        self.assertEqual(self.b.get_str("email.smtp.host"), "smtp.example.com")
        # The event for the second write arrives; the first never did.
        await self.b.on_changed("email.smtp.host", 3)
        self.assertEqual(self.b.get_str("email.smtp.host"), "b.example")
        # A gap on a parent reloads everything under it.
        await self.b.on_changed("email.smtp", 2)
        self.assertEqual(self.b.get("email.smtp.port"), 2525)
        # An event it has already seen changes nothing.
        await self.b.on_changed("email.smtp.host", 3)

    async def test_reconciling_catches_a_change_the_bus_lost(self):
        with patch.object(settings, "_announce", lambda events: None):
            async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
                await set_setting(s, "site_description", "lost")
        self.assertFalse(await self.b.checksum_matches())
        await self.b.load()
        self.assertTrue(await self.b.checksum_matches())
        self.assertEqual(self.b.get_str("site_description"), "lost")


class TestSecrets(SettingsCase):
    def _assert_no_secret(self, text, where):
        for path, value in fx.SECRETS.items():
            self.assertNotIn(value, text, f"{path} in {where}")
            self.assertNotIn(
                value.strip().splitlines()[-2 if "\n" in value else 0], text
            )

    async def test_secrets_are_in_no_dump_of_the_tree(self):
        from txwtf.cvc import PlainTree

        mirror = PlainTree()
        s = await settings.start(
            self.engine, tree=mirror, reconcile=False, listen_bus=False
        )
        self._assert_no_secret(repr(s.nodes), "the store")
        self._assert_no_secret(json.dumps(s.dump(""), default=str), "the dump")
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            self._assert_no_secret(
                json.dumps(await settings.tree_dump(session), default=str), "tree_dump"
            )
        roots = {p.split(".")[0] for p in s.nodes}
        self._assert_no_secret(
            json.dumps({r: mirror.get_tree(r) for r in roots}), "the libcvc tree"
        )
        from txwtf.api.settings_tree import node_out

        self._assert_no_secret(
            json.dumps([node_out(n) for n in s.subtree("")]), "GET /settings/tree"
        )
        # The tree says each secret is set, and holds every other value.
        self.assertEqual(
            s.dump("email.smtp")["email"]["smtp"]["password"], {"set": True}
        )
        for path in fx.SECRETS:
            self.assertEqual(mirror.get(path + ".set"), "true", path)
            self.assertIn(mirror.get(path), ("", None))
            self.assertIsNone(s.node(path).value)
        self.assertEqual(mirror.get("email.smtp.host"), "smtp.example.com")
        self.assertEqual(mirror.get("email.enabled"), "false")

    async def test_a_secret_is_read_only_through_the_service(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            self.assertIsNone(await settings.get(session, "email.smtp.password"))
            self.assertEqual(
                await settings.get_secret(session, "email.smtp.password"),
                fx.SECRETS["email.smtp.password"],
            )
            await set_setting(session, "email", "smtp", "password", "SECRET-new-one")
        self.assertIsNone(self.store.node("email.smtp.password").value)
        self.assertTrue(self.store.node("email.smtp.password").secret_set)
        self._assert_no_secret(repr(self.store.nodes), "the store")
        self.assertNotIn("SECRET-new-one", repr(self.store.nodes))

    async def test_a_new_secret_set_through_the_shim_is_flagged(self):
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as session:
            await set_setting(session, "plugins", "api_key", "SECRET-plugin")
        node = self.store.node("plugins.api_key")
        self.assertTrue(node.secret)
        self.assertNotIn("SECRET-plugin", json.dumps(self.store.dump(""), default=str))


class _OnPostgres:
    async def _database_url(self):
        url = await _worker_postgres_url()
        engine = get_engine(url, use_null_pool=True)
        await reset_db(engine)
        await engine.dispose()
        return url


_PG = unittest.skipUnless(_postgres_url(), "no PostgreSQL configured")


@_PG
class TestReadsPostgres(_OnPostgres, TestReads):
    pass


@_PG
class TestWritesPostgres(_OnPostgres, TestWrites):
    pass


@_PG
class TestWorkersPostgres(_OnPostgres, TestWorkers):
    pass


@_PG
class TestSecretsPostgres(_OnPostgres, TestSecrets):
    pass


class _OnMySQL:
    async def _database_url(self):
        url = await _worker_url(_mysql_url())
        engine = get_engine(url, use_null_pool=True)
        await reset_db(engine)
        await engine.dispose()
        return url


_MY = unittest.skipUnless(_mysql_url(), "no MySQL configured")


@_MY
class TestReadsMySQL(_OnMySQL, TestReads):
    pass


@_MY
class TestWritesMySQL(_OnMySQL, TestWrites):
    pass


@_MY
class TestWorkersMySQL(_OnMySQL, TestWorkers):
    pass


@_MY
class TestSecretsMySQL(_OnMySQL, TestSecrets):
    pass


class TestTreeRoute(GuestAppCase):
    async def test_admins_list_a_subtree_without_secrets(self):
        async with LifespanManager(self._app, startup_timeout=60) as manager:
            async with get_client(manager.app) as ac:
                _, _, _, admin = await self._register(ac, admin=True)
                _, _, _, user = await self._register(ac)
                async with get_session(self._app._engine, user_id=SYSTEM_USER_ID) as s:
                    await set_setting(s, "email", "smtp", "host", "smtp.example.com")
                    await set_setting(s, "email", "smtp", "password", "SECRET-route")
                resp = await ac.get(
                    "/settings/tree?prefix=email", headers=_bearer(admin)
                )
                self.assertEqual(resp.status_code, 200, resp.text)
                self.assertNotIn("SECRET-route", resp.text)
                nodes = {n["path"]: n for n in resp.json()["nodes"]}
                self.assertEqual(nodes["email.smtp.host"]["value"], "smtp.example.com")
                self.assertEqual(
                    (
                        nodes["email.smtp.password"]["secret"],
                        nodes["email.smtp.password"]["set"],
                    ),
                    (True, True),
                )
                self.assertIsNone(nodes["email.smtp.password"]["value"])
                self.assertTrue(all(p.startswith("email.") for p in nodes))
                # Without SettingRead and SettingList: refused, as map_txwtf_errors
                # maps AccessDenied for every route that requires codes.
                resp = await ac.get("/settings/tree", headers=_bearer(user))
                self.assertEqual(resp.status_code, 401, resp.text)
                resp = await ac.get(
                    "/settings/tree?prefix=a..b", headers=_bearer(admin)
                )
                self.assertEqual(resp.status_code, 400, resp.text)
