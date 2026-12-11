"""Who may read and write each setting is what it was before LC2, or narrower.

docs/roadmap/LIBCVC_INTEGRATION.md section 3: nobody may read or write a
setting they couldn't before. This asks the old functions
(tests/legacy_settings.py, over ``globalsettings`` and ``userpreference``) and
the new shims (over ``state_node``, imported from the same rows) the same
questions, for every setting in tests/settings_fixture.py:

- every path the code knows that a live database holds, a user-owned one, and
  one that doesn't parse;
- the folded ``_fed_*`` settings (the old functions never reached them);
- known settings no row holds yet;
- preferences, through the preference functions.

It asks for each kind of caller:

- root;
- an admin, and a non-admin holding SettingRead and SettingSet;
- two users (the owner tier) and a group admin (the group tier);
- a caller with only the read tiers, and a real guest;
- one with no settings codes, and one signed out.

The questions: reading a setting (value or error), whether it exists, listing
its parent, writing it back, and making new ones. The answers must agree,
except where LC2 means them to differ (``_intended``). Of those, only the
service, root, now reads more: the folded settings, through get_setting too.
"""

import asyncio
import tempfile
import unittest
from datetime import datetime, timezone

import sqlalchemy as sa
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from sqlmodel import SQLModel

from tests import legacy_settings as old
from tests import settings_fixture as fx
from txwtf.core import (
    add_group_permission,
    add_user_to_group,
    create_group,
    delete_user_preference,
    gen_user,
    get_setting_record,
    get_user_preference,
    has_setting,
    list_setting,
    register_user,
    set_setting,
    set_user_preference,
    settings,
    settings_schema,
)
from txwtf.core import guests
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

CALLERS = (
    "root",
    "admin",
    "setter",
    "alice",
    "bob",
    "gadmin",
    "reader",
    "guest",
    "nocodes",
    "signed_out",
)
# Callers whose codes write any setting (SettingSet), and the owner and group
# tiers (SettingsSetAsOwner / AsGroup).
FULL_WRITERS = ("root", "admin", "setter")
TIERS = ("alice", "bob", "gadmin")
FLAT = {var for var, _ in fx.FLAT}
# Known settings no fixture row holds: on a fresh install, or until first set.
ABSENT_KNOWN = sorted(
    p
    for p in settings_schema.known_paths()
    if p not in {q for q, _ in fx.TREE + fx.UNTYPED}
    and p not in FLAT
    and not settings_schema.spec_for(p).secret
)[:20]


def _private_owner(path):
    if path.startswith("retention.content.private.u"):
        return int(path.split(".")[3][1:])
    return None


def _intended(caller, op, path, who):
    """Where LC2 means the answers to differ. Each is a narrowing, but root's
    read of the folded settings."""
    if op == "list" and path in ("federation", "oidc"):
        # The folded settings' names are in the federation tree now. (Their
        # values aren't readable through get_setting, but by the service.)
        return True
    if path in FLAT:
        # Through get_setting, the folded settings' values are the service's
        # alone, as the old functions never reached them; writing them needs
        # SettingSet, and the signing key is the service's.
        if op in ("read", "has"):
            return True
        return caller in TIERS or path in settings_schema.SERVICE_ONLY
    if op == "write":
        if path == "media_store.max_grants_per_object":
            return caller in FULL_WRITERS  # "lots" isn't an int: refused
        if caller in TIERS and (path.endswith(".password") or path in ABSENT_KNOWN):
            return True  # the tiers make no secret-named or known setting
        return False
    owner = _private_owner(path)
    if owner is not None or path == settings_schema.PRIVATE_RETENTION:
        # A user's private retention policy is theirs (and the service's) alone.
        return caller != "root" and (owner is None or who[caller] != owner)
    return False


def _widening_allowed(caller, op, path):
    """Where the new answer may show more: root (the service) reads the folded
    settings through get_setting too, and a listing of federation or oidc names
    them (their values stay the service's; the old listing had a tree row there
    only if something had written one beside them)."""
    if op == "list" and path in ("federation", "oidc"):
        return True
    return caller == "root" and path in FLAT and op in ("read", "has")


def _value_for(path):
    """A value of the right type for a known setting."""
    spec = settings_schema.spec_for(path)
    if spec.type == "bool":
        return sorted(spec.words.true)[0]
    return {"int": "30", "float": "1.5", "decimal": "1", "json": "[]"}.get(
        spec.type, "v"
    )


def _typed_null(path, val):
    """The old text of a nullable setting with no value ("None", "") reads as None."""
    spec = settings_schema.spec_for(path)
    if spec.nullable and val in ("None", ""):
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
        self.who = {"root": SYSTEM_USER_ID, "signed_out": None}
        async with get_session(self.engine) as s:
            for name in (
                "admin",
                "alice",
                "bob",
                "gadmin",
                "reader",
                "nocodes",
                "setter",
            ):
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
            for gname, member, codes in (
                (
                    "readers",
                    "reader",
                    [
                        PermissionCode.SettingReadAsOwner,
                        PermissionCode.SettingHasAsOwner,
                    ],
                ),
                (
                    "setters",
                    "setter",
                    [
                        PermissionCode.SettingRead,
                        PermissionCode.SettingHas,
                        PermissionCode.SettingList,
                        PermissionCode.SettingSet,
                    ],
                ),
            ):
                g = await create_group(s, gname)
                await add_group_permission(s, g.id, codes)
                await add_user_to_group(s, g.id, self.who[member])
            key = Ed25519PrivateKey.generate().public_key()
            raw = key.public_bytes(Encoding.Raw, PublicFormat.Raw)
            guest = await guests.create_guest(s, guests.b64url_encode(raw))
            self.who["guest"] = guest.id
            # Making the guest made the guests group and wrote its id; the old
            # table gets the same, so both sides hold the same settings.
            group_id = await get_setting_record(
                s, "guests", "group_id", check_ownership=False
            )
        async with self.engine.begin() as conn:
            await conn.execute(
                fx.GS.update().where(fx.GS.c.var == "group_id").values(val=group_id.val)
            )

    async def asyncTearDown(self):
        await self.engine.dispose()
        self._dir.cleanup()

    def _paths(self):
        paths = [p for p, _ in fx.TREE + fx.UNTYPED]
        paths += [".".join(segs) for segs, _, _ in fx.OWNED]
        return paths + sorted(FLAT)

    def _session(self, uid):
        return get_session(self.engine, user_id=uid)

    def _add(self, diffs, name, op, path, a, b):
        if a != b:
            diffs.add((name, op, path, str(a), str(b), _wider(op, a, b)))

    async def _compare(self, name, uid, diffs):
        paths = self._paths()
        parents = sorted({p.rpartition(".")[0] for p in paths if "." in p})
        async with self._session(uid) as s:
            for path in paths:
                segs = path.split(".")
                a = await _outcome(old.get_setting_record, s, *segs)
                b = await _outcome(get_setting_record, s, *segs)
                if a[0] == "ok":
                    a = ("ok", _typed_null(path, a[1].val))
                if b[0] == "ok":
                    b = ("ok", b[1].val)
                self._add(diffs, name, "read", path, a, b)
                a = await _outcome(old.has_setting, s, *segs)
                b = await _outcome(has_setting, s, *segs)
                self._add(diffs, name, "has", path, a, b)
            for parent in parents:
                segs = parent.split(".")
                a = await _outcome(old.list_setting, s, *segs)
                b = await _outcome(list_setting, s, *segs)
                a = (a[0], sorted(a[1])) if a[0] == "ok" else a
                b = (b[0], sorted(b[1])) if b[0] == "ok" else b
                self._add(diffs, name, "list", parent, a, b)
            for uid_, key, _ in fx.PREFS:
                a = await _outcome(old.get_user_preference, s, uid_, key)
                b = await _outcome(get_user_preference, s, uid_, key)
                self._add(diffs, name, "read", f"pref:{uid_}:{key}", a, b)

    async def _compare_writes(self, name, uid, diffs):
        """Write each setting back unchanged, and make new ones beside it. The old
        functions commit; the new writes are rolled back."""
        paths = self._paths()
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as root:
            current = {}
            for path in paths:
                if path in FLAT:
                    current[path] = dict(fx.FLAT)[path]
                    continue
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
        values = {p: _value_for(p) for p in ABSENT_KNOWN}
        for path in paths + new_paths + ABSENT_KNOWN:
            segs = path.split(".")
            value = current.get(path, values.get(path, "v"))
            # (For a folded setting, the old set_setting made a tree row beside it.)
            async with self._session(uid) as s:
                a = await _outcome(old.set_setting, s, *segs, value)
            async with self._session(uid) as t:
                b = await _outcome(set_setting, t, *segs, value, do_commit=False)
                await t.rollback()
            a = ("ok", None) if a[0] == "ok" else a
            b = ("ok", None) if b[0] == "ok" else b
            self._add(diffs, name, "write", path, a, b)
        for uid_, key, value in fx.PREFS:
            for fn_old, fn_new, op, args in (
                (old.set_user_preference, set_user_preference, "write", (value,)),
                (old.delete_user_preference, delete_user_preference, "delete", ()),
            ):
                async with self._session(uid) as s:
                    a = await _outcome(fn_old, s, uid_, key, *args, do_commit=False)
                    await s.rollback()
                async with self._session(uid) as t:
                    b = await _outcome(fn_new, t, uid_, key, *args, do_commit=False)
                    await t.rollback()
                a = ("ok", None) if a[0] == "ok" else a
                b = ("ok", None) if b[0] == "ok" else b
                self._add(diffs, name, op, f"pref:{uid_}:{key}", a, b)

    async def _check(self, name, writes):
        diffs = set()
        if writes:
            await self._compare_writes(name, self.who[name], diffs)
        else:
            await self._compare(name, self.who[name], diffs)
        widened = {d[:5] for d in diffs if d[5] and not _widening_allowed(*d[:3])}
        self.assertEqual(widened, set(), "readable or writable where it wasn't")
        unexpected = {d[:5] for d in diffs if not _intended(*d[:3], self.who)}
        self.assertEqual(unexpected, set())

    async def test_the_owner_tier_reads_no_secret(self):
        # The flat signing keys too, now that they're in the tree.
        async with self._session(self.who["alice"]) as s:
            for path in fx.SECRETS:
                with self.assertRaises(TXWTFError, msg=path):
                    await get_setting_record(s, *path.split("."))
                self.assertFalse(await has_setting(s, *path.split(".")), path)

    async def test_the_owner_tier_cant_make_a_known_secret_setting(self):
        """An owner-tier caller could make a known secret setting that didn't exist
        yet (it became theirs, and the code read it unchecked). Only SettingSet
        may write one now."""
        async with self.engine.begin() as conn:
            await conn.execute(
                sa.text("DELETE FROM state_node WHERE path = 'square.access_token'")
            )
            await conn.execute(
                sa.text("DELETE FROM globalsettings WHERE var = 'access_token'")
            )
        settings.forget(self.engine)
        async with self._session(self.who["alice"]) as s:
            await old.set_setting(s, "square", "access_token", "mine")
            with self.assertRaises(PermissionError):
                await set_setting(s, "square", "access_token", "mine", do_commit=False)
        async with self._session(self.who["admin"]) as s:
            await set_setting(s, "square", "access_token", "admins", do_commit=False)

    async def test_the_tiers_cant_make_a_setting_tx_wtf_knows(self):
        """With no row yet, a known setting was the tiers' to make (and the code
        then read it as the system's): an owner-tier caller could set who new
        sign-ups' group is. Now only SettingSet makes one."""
        for path in ("groups.default_group", "federation.auth_default_groups"):
            async with self.engine.begin() as conn:
                await conn.execute(
                    sa.text("DELETE FROM state_node WHERE path = :p"), {"p": path}
                )
            settings.forget(self.engine)
            async with self._session(self.who["alice"]) as s:
                with self.assertRaises(PermissionError, msg=path):
                    await set_setting(s, *path.split("."), "admin", do_commit=False)
            async with self._session(self.who["setter"]) as s:
                await set_setting(s, *path.split("."), "user", do_commit=False)
        # An unknown setting is still the tiers' to make, and theirs.
        async with self._session(self.who["alice"]) as s:
            rec = await set_setting(s, "ui", "feed_density", "compact")
        self.assertEqual(rec.user_id, self.who["alice"])


async def _two_tiers_making_one_setting_at_once(self):
    """Two owner-tier users make the same new setting at once: one makes it
    (theirs); the other's write is refused, not taken as a change to the
    first's."""

    async def make(name):
        async with self._session(self.who[name]) as s:
            return name, await _outcome(set_setting, s, "ui", "race", name)

    results = await asyncio.gather(make("alice"), make("bob"))
    made = [name for name, r in results if r[0] == "ok"]
    self.assertEqual(len(made), 1, results)
    async with self.engine.connect() as conn:
        owner, value = (
            await conn.execute(
                sa.text("SELECT owner_id, value FROM state_node WHERE path = 'ui.race'")
            )
        ).one()
    self.assertEqual((value, owner), (made[0], self.who[made[0]]))


TestSettingsAccess.test_two_tiers_making_one_setting_at_once = (
    _two_tiers_making_one_setting_at_once
)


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
