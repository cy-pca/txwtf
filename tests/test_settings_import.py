"""LC2's migration over a realistic copy of an instance's settings.

docs/roadmap/LIBCVC_INTEGRATION.md section 3: ``state_node`` is filled from
``globalsettings`` and ``userpreference`` (txwtf.core.settings_import). This
runs it over tests/settings_fixture.py's rows and checks the types, the
secrets, the ``_fed_*`` merge and the per-user moves, and that no secret
reaches an exception or a log. It runs on SQLite, and on PostgreSQL and MySQL
where one is configured: the integration lanes' ``TXWTF_API_DB_URL``, or
``TXWTF_TEST_POSTGRES_URL`` and ``TXWTF_TEST_MYSQL_URL`` locally.

``TestDefaultAccess`` checks ``state_acl``'s first rows against who may read
and write each setting today, for each kind of caller.
"""

import asyncio
import json
import logging
import os
import tempfile
import traceback
import unittest
from pathlib import Path

import sqlalchemy as sa
import sqlalchemy.ext.asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlmodel import SQLModel

from tests import settings_fixture as fx
from tests.utils import reset_test_database
from txwtf.core import settings_import, settings_schema
from txwtf.core.db import get_engine, reset_db
from txwtf.core.model import User

ROOT = Path(__file__).resolve().parent.parent
VERSIONS = ROOT / "migrations" / "versions"


def _server_url(scheme: str, var: str) -> str:
    """The integration lane's database of this kind (tests/conftest.py gives each
    xdist worker its own), else the local ``var``."""
    url = os.environ.get("TXWTF_API_DB_URL", "")
    if url.startswith(scheme):
        return url
    return os.environ.get(var, "")


def _postgres_url():
    return _server_url("postgresql", "TXWTF_TEST_POSTGRES_URL")


def _mysql_url():
    return _server_url("mysql", "TXWTF_TEST_MYSQL_URL")


async def _worker_url(url: str) -> str:
    """``url``, made a database of this xdist worker's own when it's a local one
    (each test resets the database it uses)."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    if url == os.environ.get("TXWTF_API_DB_URL") or not worker:
        return url
    base = sa.engine.make_url(url)
    name = f"{base.database}_lc2_{worker}"
    admin = sa.ext.asyncio.create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            if base.get_backend_name() == "postgresql":
                exists = await conn.scalar(
                    sa.text("SELECT 1 FROM pg_database WHERE datname = :n"),
                    {"n": name},
                )
                if not exists:
                    await conn.execute(sa.text(f'CREATE DATABASE "{name}"'))
            else:
                await conn.execute(sa.text(f"CREATE DATABASE IF NOT EXISTS `{name}`"))
    finally:
        await admin.dispose()
    return base.set(database=name).render_as_string(hide_password=False)


async def _worker_postgres_url():
    return await _worker_url(_postgres_url())


def reset_shared_after(case, url: str) -> None:
    """When ``url`` is the database the rest of the suite shares (the lane's
    ``TXWTF_API_DB_URL``), reset it after ``case``'s test, as
    reset_test_database leaves it.

    For a test that rebuilds that database and seeds the fixture there. Tests
    that register users without resetting first take whatever the last test
    left. The fixture's users have fixed ids (2 and 3), which PostgreSQL's id
    sequence doesn't move past, so those registrations collided on them
    (user_pkey); and the next app start tried the fixture's placeholder signing
    key."""
    if url == os.environ.get("TXWTF_API_DB_URL"):
        case.addAsyncCleanup(reset_test_database)


def _load_migration(name):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, VERSIONS / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rows(conn):
    t = settings_import.STATE_NODE
    return {
        r.path: r
        for r in conn.execute(
            sa.select(
                t.c.path,
                t.c.value,
                t.c.type,
                t.c.secret,
                t.c.owner_id,
                t.c.rev,
                t.c.modified_time,
            )
        ).all()
    }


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


class _SecretSpy(logging.Handler):
    """Every log record's text, to search for secrets."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.text = []

    def emit(self, record):
        self.text.append(self.format(record))


def _assert_no_secret(case, text, where):
    for path, value in fx.SECRETS.items():
        lines = [ln for ln in value.splitlines() if "SECRET" in ln] or [value]
        for piece in lines:
            case.assertNotIn(piece, text, f"{path}'s value in {where}")


class _FailingConn:
    """A connection whose state_node insert fails, as a duplicate key does: the
    driver's error, and SQLAlchemy's around it, quote the parameters."""

    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def execute(self, stmt, *args, **kw):
        table = getattr(stmt, "table", None)
        if getattr(table, "name", None) == "state_node" and args:
            raise sa.exc.IntegrityError(str(stmt), args[0], Exception("duplicate key"))
        return self._conn.execute(stmt, *args, **kw)


class _ImportCase:
    """The checks, run on one database (``make_engine``)."""

    concurrent = True  # two runs at once can be tried here
    serialized = False  # and the second waits for the first (PostgreSQL)

    async def make_engine(self):
        raise NotImplementedError

    async def server_engine(self, url: str):
        """An engine on the server database ``url``, emptied, and reset again
        after the test if the rest of the suite shares it (reset_shared_after)."""
        reset_shared_after(self, url)
        engine = get_engine(url, use_null_pool=True)
        await reset_db(engine)
        return engine

    async def asyncSetUp(self):
        self.engine = await self.make_engine()
        async with self.engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
            await conn.run_sync(_users)
            self.ids = await conn.run_sync(fx.seed)

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def _import(self, **kw):
        async with self.engine.begin() as conn:
            self.report = await conn.run_sync(
                lambda c: settings_import.import_legacy(c, **kw)
            )
            self.rows = await conn.run_sync(_rows)

    async def test_values_are_typed(self):
        await self._import()
        r = self.rows
        # Booleans, from both spellings, become true/false.
        self.assertEqual(
            (r["email.enabled"].type, r["email.enabled"].value), ("bool", "false")
        )
        self.assertEqual(r["miab.verify_ssl"].value, "true")
        self.assertEqual(r["passwd_upper_enabled"].value, "false")
        self.assertEqual(r["registration.invite_only"].value, "false")
        self.assertEqual(r["square.enabled"].value, "true")
        self.assertEqual(r["traffic.backfill.done"].value, "true")
        self.assertEqual(r["federation.enabled"].value, "true")  # a flat row
        # Comma-separated lists become JSON lists of their items.
        self.assertEqual(r["miab.managed_domains"].type, "json")
        self.assertEqual(
            json.loads(r["miab.managed_domains"].value), ["example.com", "tx.wtf"]
        )
        self.assertEqual(
            json.loads(r["background.videos.ids"].value), ["11", "12", "13"]
        )
        self.assertEqual(
            json.loads(r["federation.auth_default_groups"].value),
            ["user", "federated-users"],
        )
        # JSON, decimals and datetimes keep their text, now typed.
        country = dict(fx.TREE)["traffic.country_policy"]
        self.assertEqual(
            (r["traffic.country_policy"].type, r["traffic.country_policy"].value),
            ("json", country),
        )
        self.assertEqual(
            (
                r["monetization.platform_unlock_fee_percent"].type,
                r["monetization.platform_unlock_fee_percent"].value,
            ),
            ("decimal", "0.10"),
        )
        self.assertEqual(r["mail_alias_create_scrip_price"].value, "500.00")
        self.assertEqual(r["mail_alias_create_scrip_price.tx-wtf"].type, "decimal")
        self.assertEqual(r["traffic.rollup.tier_1m"].type, "datetime")
        self.assertEqual(r["federation.search_fanout_timeout_seconds"].type, "float")
        self.assertEqual(
            (r["email.smtp.port"].type, r["email.smtp.port"].value), ("int", "587")
        )
        # A cleared id ("None", "") is no value.
        self.assertEqual(
            (r["site_logo_file_id"].type, r["site_logo_file_id"].value), ("int", None)
        )
        self.assertIsNone(r["background.attachment.id"].value)
        # A setting the code doesn't know is text, and so is one that doesn't parse.
        self.assertEqual(
            (r["ui.feed_page_size"].type, r["ui.feed_page_size"].value), ("str", "40")
        )
        self.assertEqual(
            (
                r["media_store.max_grants_per_object"].type,
                r["media_store.max_grants_per_object"].value,
            ),
            ("str", "lots"),
        )
        self.assertEqual(self.report.untyped, ["media_store.max_grants_per_object"])
        # Every value decodes as its type.
        for path, row in r.items():
            settings_schema.decode(row.type, row.value)

    async def test_parents_without_values_are_implicit(self):
        await self._import()
        for parent in (
            "email",
            "email.smtp",
            "retention",
            "mail_quota_upgrade_scrip_per_gb",
        ):
            self.assertNotIn(parent, self.rows)
        self.assertEqual(
            self.rows["mail_quota_upgrade_scrip_per_gb.tx-wtf"].value, "50"
        )
        # A parent that has a value of its own is a node with children.
        self.assertEqual(self.rows["mail_alias_create_scrip_price"].value, "500.00")

    async def test_secrets_are_flagged(self):
        await self._import()
        secret = {p for p, row in self.rows.items() if row.secret}
        self.assertEqual(secret, set(fx.SECRETS))
        self.assertEqual(sorted(self.report.secrets), sorted(fx.SECRETS))
        for path, value in fx.SECRETS.items():
            self.assertEqual(self.rows[path].value, value, path)  # kept in the table
        self.assertEqual(secret, set(settings_schema.SECRET_PATHS))

    async def test_flat_rows_fold_into_the_tree(self):
        await self._import()
        for var, _ in fx.FLAT:
            self.assertIn(var, self.rows)
        self.assertEqual(sorted(self.report.flat_merged), sorted(v for v, _ in fx.FLAT))
        self.assertEqual(self.report.flat_collisions, [])
        self.assertEqual(self.rows["federation.local_domain"].value, "tx.wtf")
        self.assertEqual(self.rows["oidc.subject_format"].value, "uuid")
        # The federation tree's settings are still there beside them.
        self.assertEqual(self.rows["federation.reserve_max"].value, "100000")

    async def test_a_flat_row_wins_over_a_tree_row_of_the_same_path(self):
        async with self.engine.begin() as conn:
            fed = (
                await conn.execute(
                    sa.select(fx.GS.c.id).where(
                        fx.GS.c.var == "federation", fx.GS.c.parent_id.is_(None)
                    )
                )
            ).scalar_one()
            await conn.execute(
                fx.GS.insert().values(
                    id=5000, var="enabled", val="0", parent_id=fed, created_time=fx.NOW
                )
            )
        await self._import()
        self.assertEqual(self.report.flat_collisions, ["federation.enabled"])
        self.assertEqual(self.rows["federation.enabled"].value, "true")

    async def test_per_user_data_moves_under_users(self):
        await self._import()
        r = self.rows
        self.assertFalse([p for p in r if p.startswith("retention.content.private")])
        p = "users.2.retention.content.private.post_days"
        self.assertEqual((r[p].type, r[p].value, r[p].owner_id), ("int", "7", None))
        self.assertEqual(r["users.3.retention.content.private.post_days"].value, "14")
        self.assertEqual(len(self.report.moved_private_retention), 3)
        prefs = {p: row for p, row in r.items() if ".prefs." in p}
        self.assertEqual(len(prefs), len(fx.PREFS))
        for uid, key, value in fx.PREFS:
            path = settings_schema.pref_path(uid, key)
            self.assertEqual((prefs[path].value, prefs[path].owner_id), (value, uid))
            self.assertEqual(settings_schema.pref_key(path.split(".")[-1]), key)
        self.assertIn("users.2.prefs.feed%2Elayout", r)
        self.assertIn("users.3.prefs.50%25", r)

    async def test_duplicates_orphans_and_owners(self):
        await self._import()
        self.assertIn("retention", self.report.duplicates)
        # The second root's child was never read, and the first root's
        # request_logs only parents days and enabled.
        self.assertNotIn("retention.request_logs", self.rows)
        self.assertIn(self.ids["orphan"], self.report.orphans)
        self.assertNotIn("lost", self.rows)
        self.assertEqual(self.rows["alice_note"].owner_id, fx.ALICE)
        self.assertIsNone(self.rows["site_title"].owner_id)

    async def test_revs_times_and_counts(self):
        await self._import()
        self.assertEqual({row.rev for row in self.rows.values()}, {1})
        for row in self.rows.values():
            t = row.modified_time
            self.assertEqual(t.replace(tzinfo=None), fx.NOW.replace(tzinfo=None))
        self.assertEqual(self.report.nodes, len(self.rows))
        self.assertEqual(self.report.preferences, len(fx.PREFS))

    async def test_state_acl_gets_its_first_rows(self):
        await self._import()
        async with self.engine.connect() as conn:
            acl = (await conn.execute(sa.select(settings_import.STATE_ACL))).all()
        self.assertEqual(
            sorted(tuple(a) for a in acl), sorted(settings_schema.default_acl())
        )

    async def test_it_runs_once(self):
        await self._import()
        before = self.rows
        await self._import()
        self.assertTrue(self.report.skipped)
        self.assertEqual(self.rows, before)

    async def test_lc2a_makes_the_tables_once(self):
        async with self.engine.begin() as conn:
            await conn.execute(sa.text("DROP TABLE state_acl"))
            await conn.execute(sa.text("DROP TABLE state_node"))

        def upgrade(conn):
            mod = _load_migration("lc2a_state_node")
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mod.upgrade()
                mod.upgrade()  # guarded: a second run changes nothing
            return set(sa.inspect(conn).get_table_names())

        async with self.engine.begin() as conn:
            tables = await conn.run_sync(upgrade)
        self.assertTrue({"state_node", "state_acl"} <= tables)
        await self._import()
        self.assertGreater(len(self.rows), 150)

    async def _rewrite(self, path, val):
        """Give the old row at tree ``path`` the text ``val``."""
        async with self.engine.begin() as conn:
            await conn.execute(
                fx.GS.update().where(fx.GS.c.id == self.ids[path]).values(val=val)
            )

    async def test_booleans_keep_their_meaning(self):
        # Each is a spelling its reader takes differently from what a generous
        # parse would: email.enabled's compares with "1", invite_only's with
        # "true", the retention sweep's knows no "on", backfill's compares with "1".
        odd = {
            "email.enabled": "true",
            "registration.invite_only": "1",
            "retention.request_logs.enabled": "on",
            "traffic.backfill.done": "2",
        }
        for path, val in odd.items():
            await self._rewrite(path, val)
        await self._import()
        for path, val in odd.items():
            row = self.rows[path]
            self.assertEqual((row.type, row.value), ("str", val), path)
            self.assertIn(path, self.report.untyped)
        # The spellings they do take are booleans.
        self.assertEqual(self.rows["email.smtp.use_tls"].value, "true")
        self.assertEqual(self.rows["registration.invite_only"].type, "str")

    async def test_a_segment_named_like_a_secret_makes_one(self):
        async with self.engine.begin() as conn:
            for i, (var, val, parent) in enumerate(
                [
                    ("plugins", None, None),
                    ("api_key", "SECRET-plugin-key", "plugins"),
                    ("client_secret", None, "oidc"),
                    ("value", "SECRET-client-secret", "oidc.client_secret"),
                    ("oidc_refresh_tokens", None, "retention"),
                    ("days", "30", "retention.oidc_refresh_tokens"),
                ],
                start=6000,
            ):
                if var == "client_secret":
                    pid = (
                        await conn.execute(
                            sa.select(fx.GS.c.id).where(
                                fx.GS.c.var == "oidc", fx.GS.c.parent_id.is_(None)
                            )
                        )
                    ).scalar()
                    if pid is None:
                        pid = 5999
                        await conn.execute(
                            fx.GS.insert().values(
                                id=pid, var="oidc", created_time=fx.NOW
                            )
                        )
                else:
                    pid = self.ids.get(parent) if parent else None
                self.ids[f"{parent}.{var}" if parent else var] = i
                await conn.execute(
                    fx.GS.insert().values(
                        id=i, var=var, val=val, parent_id=pid, created_time=fx.NOW
                    )
                )
            await conn.execute(
                fx.PREF.insert().values(
                    id=900, user_id=fx.ALICE, key="openai_api_key", value="SECRET-pref"
                )
            )
        await self._import()
        for path in (
            "plugins.api_key",
            "oidc.client_secret.value",
            "retention.oidc_refresh_tokens.days",
            "users.2.prefs.openai_api_key",
        ):
            self.assertTrue(self.rows[path].secret, path)
        self.assertFalse(self.rows["retention.request_logs.days"].secret)

    async def test_cycles_flat_duplicates_and_dotted_vars(self):
        async with self.engine.begin() as conn:
            # Two rows that are each other's parent, a second flat
            # federation.local_domain made after the first, and a dotted var
            # below the root, which no code could name.
            await conn.execute(
                fx.GS.insert().values(
                    id=7000, var="loop_a", parent_id=7001, created_time=fx.NOW
                )
            )
            await conn.execute(
                fx.GS.insert().values(
                    id=7001, var="loop_b", parent_id=7000, created_time=fx.NOW
                )
            )
            await conn.execute(
                fx.GS.insert().values(
                    id=7002,
                    var="federation.local_domain",
                    val="other.example",
                    created_time=fx.NOW,
                )
            )
            await conn.execute(
                fx.GS.insert().values(
                    id=7003,
                    var="smtp.host",
                    val="shadow.example",
                    parent_id=self.ids["email"],
                    created_time=fx.NOW,
                )
            )
        await self._import()
        self.assertIn(7000, self.report.orphans)
        self.assertIn(7001, self.report.orphans)
        self.assertFalse([p for p in self.rows if "loop_" in p])
        self.assertEqual(self.rows["federation.local_domain"].value, "tx.wtf")
        self.assertIn("federation.local_domain", self.report.duplicates)
        self.assertIn("email.smtp.host", self.report.invalid)
        self.assertEqual(self.rows["email.smtp.host"].value, "smtp.example.com")

    async def test_no_secret_reaches_a_log_or_an_exception(self):
        spy = _SecretSpy()
        log = logging.getLogger("txwtf")
        log.addHandler(spy)
        old_level = log.level
        log.setLevel(logging.DEBUG)
        try:
            await self._import()

            def failing(conn):
                settings_import.import_legacy(_FailingConn(conn), force=True)

            with self.assertRaises(settings_import.ImportFailed) as ctx:
                async with self.engine.begin() as conn:
                    await conn.run_sync(failing)
        finally:
            log.removeHandler(spy)
            log.setLevel(old_level)
        _assert_no_secret(self, "\n".join(spy.text), "the import's log")
        exc = ctx.exception
        self.assertIsNone(exc.__cause__)
        self.assertIsNone(exc.__context__)
        shown = "".join(traceback.format_exception(exc)) + repr(exc)
        _assert_no_secret(self, shown, "the exception")
        self.assertIn("IntegrityError", str(exc))

    async def test_two_imports_at_once_import_once(self):
        if not self.concurrent:
            self.skipTest("SQLite serializes writers by locking the file")

        async def one():
            async with self.engine.begin() as conn:
                return await conn.run_sync(settings_import.import_legacy)

        reports = await asyncio.gather(one(), one())
        if self.serialized:
            # PostgreSQL: the second waits for the first's lock and finds rows.
            self.assertEqual(sorted(r.skipped for r in reports), [False, True])
        async with self.engine.connect() as conn:
            rows = await conn.run_sync(_rows)
        # Elsewhere both insert, and the second's rows are the first's, skipped.
        self.assertEqual(len(rows), max(r.nodes for r in reports))

    async def test_lc2a_downgrades_and_upgrades_again(self):
        def roundtrip(conn):
            mod = _load_migration("lc2a_state_node")
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                mod.downgrade()
                gone = set(sa.inspect(conn).get_table_names())
                mod.upgrade()
            return gone, set(sa.inspect(conn).get_table_names())

        async with self.engine.begin() as conn:
            gone, back = await conn.run_sync(roundtrip)
        self.assertFalse({"state_node", "state_acl"} & gone)
        self.assertTrue({"state_node", "state_acl"} <= back)
        await self._import()
        self.assertGreater(len(self.rows), 150)


class TestImportSQLite(_ImportCase, unittest.IsolatedAsyncioTestCase):
    concurrent = False

    async def make_engine(self):
        self._dir = tempfile.TemporaryDirectory()
        return get_engine(f"sqlite+aiosqlite:///{self._dir.name}/import.db")

    async def asyncTearDown(self):
        await super().asyncTearDown()
        self._dir.cleanup()


@unittest.skipUnless(_postgres_url(), "no PostgreSQL configured")
class TestImportPostgres(_ImportCase, unittest.IsolatedAsyncioTestCase):
    serialized = True

    async def make_engine(self):
        return await self.server_engine(await _worker_postgres_url())


@unittest.skipUnless(_mysql_url(), "no MySQL configured")
class TestImportMySQL(_ImportCase, unittest.IsolatedAsyncioTestCase):
    async def make_engine(self):
        return await self.server_engine(await _worker_url(_mysql_url()))


def _shared_server_case():
    """The import case on the lane's shared server database, if it has one."""
    url = os.environ.get("TXWTF_API_DB_URL", "")
    if url.startswith("postgresql"):
        return TestImportPostgres
    if url.startswith(("mysql", "mariadb")):
        return TestImportMySQL
    return None


class LeftFresh:
    """Each of ``cases()`` (test cases on the database the rest of the suite
    shares) leaves it as reset_test_database does, so the next test can register
    users there."""

    def cases(self):
        raise NotImplementedError

    def test_left_fresh(self):
        for case in self.cases():
            with self.subTest(case.id()):
                result = unittest.TestResult()
                case.run(result)
                self.assertEqual(result.errors + result.failures, [])
                self.assertEqual(result.testsRun, 1)
                asyncio.run(self._check())

    async def _check(self):
        engine = get_engine(os.environ["TXWTF_API_DB_URL"], use_null_pool=True)
        try:
            async with engine.connect() as conn:
                ids = (await conn.execute(sa.select(User.__table__.c.id))).scalars()
                self.assertEqual(sorted(ids), [0])  # the system user alone
                for table in ("globalsettings", "state_node"):
                    n = await conn.scalar(sa.text(f"SELECT COUNT(*) FROM {table}"))
                    self.assertEqual(n, 0, table)
                # A registration's insert takes the next id, and doesn't collide.
                # Rolled back: the database stays as the next test expects it.
                for i in range(4):
                    await conn.execute(
                        sa.insert(User.__table__).values(
                            username=f"fresh{i}",
                            email=f"fresh{i}@example.invalid",
                            password="x",
                            name=f"Fresh {i}",
                        )
                    )
                await conn.rollback()
        finally:
            await engine.dispose()


@unittest.skipUnless(_shared_server_case(), "no shared server database")
class TestSharedDatabaseLeftFresh(LeftFresh, unittest.TestCase):
    def cases(self):
        return [_shared_server_case()("test_values_are_typed")]


# Who may read or write each setting today, for each kind of caller, through
# anything that reads the tree on their behalf. No route lets a user, a guest,
# a group admin or anyone signed out read or write a setting (the admin routes
# require admin codes, /site/setting SiteSettingGet and SettingRead); each
# reads their own preferences and private retention policy. Admins read and
# write every setting but a user's own (they may set another's preferences, not
# read them) and the two signing keys, which no route reaches.
_ME, _OTHER = 41, 42
_ROLES = {
    # name: (user_id, codes held; None is every code)
    "system": (0, None),
    "is_admin": (1, None),
    "admin_group": (1, ["SettingRead", "SettingSet", "SettingList", "SiteSettingGet"]),
    "user": (
        _ME,
        [
            "SettingReadAsOwner",
            "SettingHasAsOwner",
            "SettingListAsOwner",
            "SettingsSetAsOwner",
        ],
    ),
    "group_admin": (
        _ME,
        ["SettingReadAsGroup", "SettingsSetAsGroup", "SettingReadAsOwner"],
    ),
    "guest": (_ME, ["SettingReadAsOwner", "SettingHasAsOwner"]),
    "signed_out": (None, []),
}


def _today(role, path, op):
    uid, codes = _ROLES[role]
    if uid == 0:
        return True
    admin = codes is None or "SettingRead" in codes
    if path in settings_schema.SERVICE_ONLY:
        return False
    owner = settings_schema.user_of(path)
    if owner is not None:
        if op == "write":
            return admin  # SettingSet, as set_user_preference allows
        return uid is not None and owner == uid
    return admin


class TestDefaultAccess(unittest.TestCase):
    def test_every_known_setting_for_every_kind_of_caller(self):
        rows = settings_schema.default_acl()
        paths = list(settings_schema.known_paths()) + [
            f"users.{_ME}.prefs.theme",
            f"users.{_OTHER}.prefs.theme",
            f"users.{_ME}.retention.content.private.post_days",
            f"users.{_OTHER}.retention.content.private.post_days",
            "something.nobody.knows",
            "site.public.title",
        ]
        wrong = []
        for role, (uid, codes) in _ROLES.items():
            for path in paths:
                for op in ("read", "has", "list", "write"):
                    got = settings_schema.acl_allows(
                        rows, path, op, user_id=uid, codes=codes
                    )
                    if got != _today(role, path, op):
                        wrong.append((role, op, path, got))
        self.assertEqual(wrong, [])

    def test_the_rule(self):
        rows = [("", "SettingRead", ""), ("email", "*", ""), ("emails", "", "")]
        allows = settings_schema.acl_allows
        self.assertTrue(allows(rows, "email.smtp.host", "read", user_id=9, codes=[]))
        # A segment boundary: "emails" isn't under "email".
        self.assertFalse(
            allows(rows, "emails.x", "read", user_id=9, codes=["SettingRead"])
        )
        # Every code isn't a way past an empty column.
        self.assertFalse(allows(rows, "emails.x", "read", user_id=1, codes=None))
        self.assertTrue(allows(rows, "emails.x", "read", user_id=0, codes=[]))
        # No row: nobody.
        self.assertFalse(
            allows([("email", "*", "*")], "other", "read", user_id=9, codes=None)
        )
