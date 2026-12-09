"""Every database session in the txwtf package names its principal.

``get_session``'s ``user_id`` defaults to the root principal. A request
handler that forgets to pass the caller's id therefore runs as root, which
authorization then allows everything. So no call in the package may rely on
the default: it passes the authenticated user's id, or ``SYSTEM_USER_ID``
where root is intended. This test fails on any call that leaves it out, and on
any call that names an account (as the session or as the viewer) by a literal
id other than the system principal's.
"""

import ast
import unittest
from pathlib import Path

import txwtf
from txwtf.core import authorize_database_session
from txwtf.core.codes import PermissionCode
from txwtf.core.db import SYSTEM_USER_ID, get_engine, get_session, init_db
from txwtf.core.errors import PermissionError

_PACKAGE = Path(txwtf.__file__).resolve().parent


def _missing_lines(source: str, filename: str = "<string>"):
    """Line numbers of get_session() calls that do not pass a user_id."""
    lines = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name != "get_session":
            continue
        if not node.args and not node.keywords:
            continue  # aiobotocore's get_session(), not ours
        if len(node.args) >= 2:
            continue  # user_id passed positionally
        if any(k.arg in ("user_id", None) for k in node.keywords):
            continue
        lines.append(node.lineno)
    return lines


def _account_id_lines(source: str, filename: str = "<string>"):
    """Line numbers of calls that name an account by a literal id.

    A session opened as ``user_id=1`` runs as whichever account registered
    first (an admin), and ``viewer_user_id=1`` reads as that account. Only the
    system principal (0) may be named by number.
    """
    lines = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        values = [k.value for k in node.keywords if k.arg == "viewer_user_id"]
        if name in ("get_session", "get_read_session"):
            values += [k.value for k in node.keywords if k.arg == "user_id"]
            values += node.args[1:2]
        for value in values:
            if (
                isinstance(value, ast.Constant)
                and type(value.value) is int
                and value.value != SYSTEM_USER_ID
            ):
                lines.append(node.lineno)
    return lines


def _scan(find):
    found = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        for lineno in find(path.read_text(), str(path)):
            found.append(f"{path.relative_to(_PACKAGE.parent)}:{lineno}")
    return found


def _calls_without_principal():
    return _scan(_missing_lines)


class TestSessionPrincipal(unittest.IsolatedAsyncioTestCase):
    def test_no_call_relies_on_the_default_principal(self):
        missing = _calls_without_principal()
        self.assertEqual(
            missing,
            [],
            "get_session() without user_id runs as root; pass the caller's id, "
            "or user_id=SYSTEM_USER_ID where root is intended",
        )

    def test_no_call_names_an_account_by_number(self):
        self.assertEqual(
            _scan(_account_id_lines),
            [],
            "a session or viewer named by a literal account id runs as that "
            "account; pass the caller's id, None for an anonymous viewer, or "
            "SYSTEM_USER_ID",
        )

    def test_the_scan_sees_an_account_named_by_number(self):
        self.assertEqual(_account_id_lines("get_session(engine, user_id=1)"), [1])
        self.assertEqual(_account_id_lines("get_session(engine, 7)"), [1])
        self.assertEqual(_account_id_lines("x\nf(s, viewer_user_id=1)"), [2])
        self.assertEqual(_account_id_lines("get_session(engine, user_id=0)"), [])
        self.assertEqual(
            _account_id_lines("get_session(engine, user_id=SYSTEM_USER_ID)"), []
        )
        self.assertEqual(_account_id_lines("get_session(engine, user_id=None)"), [])
        self.assertEqual(_account_id_lines("f(s, viewer_user_id=None)"), [])
        self.assertEqual(_account_id_lines("store(data, user_id=1)"), [])

    def test_the_scan_sees_a_missing_principal(self):
        self.assertEqual(_missing_lines("get_session(engine)\n"), [1])
        self.assertEqual(_missing_lines("x\ndb.get_session(engine=e)\n"), [2])
        self.assertEqual(_missing_lines("get_session(engine, user_id=uid)"), [])
        self.assertEqual(_missing_lines("get_session(engine, uid)"), [])
        self.assertEqual(_missing_lines("get_session()"), [])

    async def test_system_user_id_is_root_and_users_are_not(self):
        self.assertEqual(SYSTEM_USER_ID, 0)
        engine = get_engine("sqlite+aiosqlite://")
        await init_db(engine)
        try:
            async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
                await authorize_database_session(session, PermissionCode.SettingRead)
            async with get_session(engine, user_id=None) as session:
                with self.assertRaises(PermissionError):
                    await authorize_database_session(
                        session, PermissionCode.SettingRead
                    )
        finally:
            await engine.dispose()
