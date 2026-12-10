"""Who may read and write each setting is what it was before LC2.

docs/roadmap/LIBCVC_INTEGRATION.md section 3: settings are permitted by path
prefix through ``state_acl``, mapped onto the settings permission codes, and
nobody may read or write a setting they couldn't before. This asks the old
functions (tests/legacy_settings.py, over ``globalsettings``) and the new
shims (over ``state_node``, imported from the same rows) the same questions,
for every setting in tests/settings_fixture.py (every path the code knows, a
user-owned one, one that doesn't parse) and for each kind of caller: root, an
admin, two users (the owner tier), a group admin (the group tier), a caller
with only the read tiers (as a guest has), and one with no settings codes.

For each: reading it (value or error), whether it exists, listing its parent,
writing it back, and making a new setting beside it. They must agree, except
where LC2 means them to differ (``EXPECTED``).
"""

import tempfile
import unittest
from datetime import datetime, timezone

import sqlalchemy as sa
from sqlmodel import SQLModel

from tests import legacy_settings as old
from tests import settings_fixture as fx
from txwtf.core import (
    add_group_permission,
    add_user_to_group,
    create_group,
    gen_user,
    get_setting_record,
    has_setting,
    list_setting,
    register_user,
    set_setting,
    settings,
    settings_schema,
)
from txwtf.core.codes import PermissionCode, PermissionGroups
from txwtf.core.db import (
    SYSTEM_USER_ID,
    ensure_system_user,
    get_engine,
    get_session,
    init_db,
)
from txwtf.core.errors import PermissionError, TXWTFError

NOW = datetime.now(timezone.utc)

# Where LC2 means the old and new answers to differ. Every other difference is
# a failure, and every one of these is a narrowing: nothing becomes readable or
# writable by anyone who couldn't read or write it before.
EXPECTED = {
    # The flat _fed_* rows are in the federation tree now, so a listing of it
    # names them too. (Nobody but the service sees the signing key.)
    *((c, "list", "federation") for c in ("root", "admin", "alice", "bob", "gadmin")),
    # Writes are validated: this one's text ("lots") isn't the int it should be.
    *((c, "write", "media_store.max_grants_per_object") for c in ("root", "admin")),
    # The owner and group tiers no longer make a secret-named setting.
    *((c, "write", f"lc2new_{c}.password") for c in ("alice", "bob", "gadmin")),
}


def _narrowed(caller, op, path, who):
    """A user's private retention policy (moved under users.<id>) is now theirs
    alone, as state_acl's users row says: other callers who could read it as an
    unowned setting no longer can. (Root still reads it; the sweep runs as root.)"""
    owner = None
    segs = path.split(".")
    if path.startswith("retention.content.private.u"):
        owner = int(segs[3][1:])
    if owner is None or op == "write" or caller == "root":
        return False
    return who[caller] != owner or path == "retention.content.private"


def _typed_null(path, val):
    """The old text of a typed setting with no value ("None", "") reads as None."""
    spec = settings_schema.spec_for(path)
    if spec.type != "str" and val in ("None", ""):
        return None
    return val


def _wider(op, a, b):
    """Whether the new outcome ``b`` lets a caller do or see more than ``a``."""
    if a == b or b[0] == "err":
        return False
    if a[0] == "err":
        return True
    if op == "has":
        return b[1] is True and a[1] is not True
    if op == "list":
        return bool(set(b[1]) - set(a[1]))
    return False


async def _outcome(fn, *args, **kw):
    try:
        return ("ok", await fn(*args, **kw))
    except TXWTFError as e:
        return ("err", e.args[0])


class TestSettingsAccess(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.engine = get_engine(f"sqlite+aiosqlite:///{self._dir.name}/access.db")
        async with self.engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
            await conn.run_sync(fx.seed)
        await init_db(self.engine)  # imports the rows into state_node
        await ensure_system_user(self.engine)
        self.who = {"root": SYSTEM_USER_ID}
        async with get_session(self.engine) as s:
            for name in ("admin", "alice", "bob", "gadmin", "reader", "nocodes"):
                fake = gen_user()
                user = await register_user(
                    s,
                    f"{name}_{fake.username[:12]}",
                    fake.password,
                    fake.password,
                    fake.name,
                    f"{name}_{fake.email}",
                    cur_time=NOW,
                    add_user_to_default_group=name in ("alice", "bob", "gadmin"),
                )
                self.who[name] = user.id
            self.assertEqual((self.who["alice"], self.who["bob"]), (fx.ALICE, fx.BOB))
            group = await create_group(
                s, "gadmins", permissions=list(PermissionGroups.group_admin)
            )
            await add_user_to_group(
                s, group.id, self.who["gadmin"], is_group_admin=True
            )
            await add_user_to_group(s, group.id, self.who["alice"])
            readers = await create_group(s, "readers")
            await add_group_permission(
                s,
                readers.id,
                [PermissionCode.SettingReadAsOwner, PermissionCode.SettingHasAsOwner],
            )
            await add_user_to_group(s, readers.id, self.who["reader"])

    async def asyncTearDown(self):
        await self.engine.dispose()
        self._dir.cleanup()

    def _paths(self):
        paths = [p for p, _ in fx.TREE + fx.UNTYPED]
        paths += [".".join(segs) for segs, _, _ in fx.OWNED]
        return paths

    async def _compare(self, name, uid, diffs):
        paths = self._paths()
        parents = sorted({p.rpartition(".")[0] for p in paths if "." in p})
        async with get_session(self.engine, user_id=uid) as s:
            for path in paths:
                segs = path.split(".")
                a = await _outcome(old.get_setting_record, s, *segs)
                b = await _outcome(get_setting_record, s, *segs)
                if a[0] == "ok":
                    a = ("ok", _typed_null(path, a[1].val))
                if b[0] == "ok":
                    b = ("ok", b[1].val)
                if a != b:
                    diffs.add(
                        (name, "read", path, str(a), str(b), _wider("read", a, b))
                    )
                a = await _outcome(old.has_setting, s, *segs)
                b = await _outcome(has_setting, s, *segs)
                if a != b:
                    diffs.add((name, "has", path, str(a), str(b), _wider("has", a, b)))
            for parent in parents:
                segs = parent.split(".")
                a = await _outcome(old.list_setting, s, *segs)
                b = await _outcome(list_setting, s, *segs)
                a = (a[0], sorted(a[1])) if a[0] == "ok" else a
                b = (b[0], sorted(b[1])) if b[0] == "ok" else b
                if a != b:
                    wider = _wider("list", a, b)
                    diffs.add((name, "list", parent, str(a), str(b), wider))

    async def _compare_writes(self, name, uid, diffs):
        """Write each setting back unchanged, and make new ones beside it. The old
        functions commit; the new writes are rolled back."""
        paths = self._paths()
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as root:
            current = {}
            for path in paths:
                rec = await old.get_setting_record(
                    root, *path.split("."), check_ownership=False
                )
                current[path] = rec.val
        new_paths = [
            f"lc2new_{name}.leaf",  # a new tree
            f"email.smtp.lc2_{name}",  # beside unowned settings
            f"alice_note.lc2_{name}",  # under a user's own setting
            f"lc2new_{name}.password",  # named like a secret
        ]
        async with get_session(self.engine, user_id=uid) as s:
            for path in paths + new_paths:
                segs = path.split(".")
                value = current.get(path, "v")
                a = await _outcome(old.set_setting, s, *segs, value)
                async with get_session(self.engine, user_id=uid) as t:
                    b = await _outcome(set_setting, t, *segs, value, do_commit=False)
                    await t.rollback()
                a = ("ok", None) if a[0] == "ok" else a
                b = ("ok", None) if b[0] == "ok" else b
                if a != b:
                    diffs.add(
                        (name, "write", path, str(a), str(b), _wider("write", a, b))
                    )

    async def _check(self, name, writes):
        diffs = set()
        if writes:
            await self._compare_writes(name, self.who[name], diffs)
        else:
            await self._compare(name, self.who[name], diffs)
        # Nothing is readable or writable where it wasn't, but the federation
        # listing's flat names (whose values _fed_get reads unchecked).
        widened = {d[:5] for d in diffs if d[5] and d[:3] not in EXPECTED}
        self.assertEqual(widened, set(), "readable or writable where it wasn't")
        got = {d[:3] for d in diffs if not _narrowed(*d[:3], self.who)}
        expected = {e for e in EXPECTED if e[0] == name}
        if writes:
            expected = {e for e in expected if e[1] == "write"}
        else:
            expected = {e for e in expected if e[1] != "write"}
        self.assertEqual(got, expected, "\n".join(str(d[:5]) for d in sorted(diffs)))

    async def test_the_owner_tier_reads_no_secret(self):
        # The flat signing keys too, now that they're in the tree.
        async with get_session(self.engine, user_id=self.who["alice"]) as s:
            for path in fx.SECRETS:
                with self.assertRaises(TXWTFError, msg=path):
                    await get_setting_record(s, *path.split("."))
                self.assertFalse(await has_setting(s, *path.split(".")), path)

    async def test_the_owner_tier_cant_make_a_known_secret_setting(self):
        """Where LC2 narrows access: an owner-tier caller could make a known secret
        setting that didn't exist yet (it became theirs, and the code read it
        unchecked). Only SettingSet may write one now."""
        async with self.engine.begin() as conn:
            await conn.execute(
                sa.text("DELETE FROM state_node WHERE path = 'square.access_token'")
            )
            await conn.execute(
                sa.text("DELETE FROM globalsettings WHERE var = 'access_token'")
            )
        settings.forget(self.engine)
        async with get_session(self.engine, user_id=self.who["alice"]) as s:
            await old.set_setting(s, "square", "access_token", "mine")
            with self.assertRaises(PermissionError):
                await set_setting(s, "square", "access_token", "mine", do_commit=False)
        async with get_session(self.engine, user_id=self.who["admin"]) as s:
            await set_setting(s, "square", "access_token", "admins", do_commit=False)


CALLERS = ("root", "admin", "alice", "bob", "gadmin", "reader", "nocodes")


def _make(name, writes):
    async def test(self):
        await self._check(name, writes)

    test.__name__ = f"test_{name}_{'writes' if writes else 'reads'}_as_before"
    test.__doc__ = f"{name}: {'writing' if writes else 'reading, has and list'}"
    return test


for _name in CALLERS:
    for _writes in (False, True):
        _t = _make(_name, _writes)
        setattr(TestSettingsAccess, _t.__name__, _t)
