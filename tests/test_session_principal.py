"""Every database session in the txwtf package names its principal.

``get_session``'s ``user_id`` defaults to the root principal. A request
handler that forgets to pass the caller's id therefore runs as root, which
authorization then allows everything. So no call in the package may rely on
the default: it passes the authenticated user's id, or ``SYSTEM_USER_ID``
where root is intended. This test fails on any call that leaves it out.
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


def _calls_without_principal():
    found = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        for lineno in _missing_lines(path.read_text(), str(path)):
            found.append(f"{path.relative_to(_PACKAGE.parent)}:{lineno}")
    return found


class TestSessionPrincipal(unittest.IsolatedAsyncioTestCase):
    def test_no_call_relies_on_the_default_principal(self):
        missing = _calls_without_principal()
        self.assertEqual(
            missing,
            [],
            "get_session() without user_id runs as root; pass the caller's id, "
            "or user_id=SYSTEM_USER_ID where root is intended",
        )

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
