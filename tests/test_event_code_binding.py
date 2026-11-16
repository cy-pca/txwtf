"""
Tests for the EventCode column type.

Event codes are IntEnum members. Models declared with table=True skip
pydantic validation, so a member reaches the database driver unconverted
unless the column coerces it. PyMySQL escapes unknown types with str(), and
on Python < 3.11 str() of an IntEnum is its *name* rather than its value, so
MySQL coerces the resulting non-numeric string to 0: writes silently store 0
and comparisons silently match nothing.

That is why the MySQL integration lane failed while every other lane passed --
it is the only lane whose interpreter is older than 3.11. These tests pin the
coercion so the fix cannot regress on a newer interpreter that happens to hide
the bug.
"""

import unittest

from pymysql.converters import escape_item
from sqlalchemy import select
from sqlalchemy.dialects import mysql, sqlite
from sqlalchemy.schema import CreateTable

from txwtf.core.codes import SystemLogEventCode
from txwtf.core.model import EventCode, SystemLog


class TestEventCodeBinding(unittest.TestCase):
    def test_bind_processor_coerces_enum_to_plain_int(self):
        """An IntEnum must reach the driver as a plain int, not a subclass."""
        for dialect in (mysql.dialect(), sqlite.dialect()):
            with self.subTest(dialect=dialect.name):
                proc = EventCode().bind_processor(dialect)
                value = proc(SystemLogEventCode.StatsJobCompleted)

                self.assertEqual(value, int(SystemLogEventCode.StatsJobCompleted))
                # type() not isinstance(): IntEnum *is* an int subclass, and
                # it is precisely the subclass that PyMySQL mis-escapes.
                self.assertIs(type(value), int)

    def test_bind_processor_passes_none_through(self):
        """Nullable event codes must not be coerced into 0."""
        proc = EventCode().bind_processor(mysql.dialect())
        self.assertIsNone(proc(None))

    def test_pymysql_escapes_processed_value_as_a_number(self):
        """The processed value must escape to a bare number, not a string.

        This is the actual failure mode. An unprocessed IntEnum escapes to a
        quoted literal, which MySQL coerces to 0 whenever str() of the member
        is not numeric -- i.e. on every Python before 3.11.
        """
        member = SystemLogEventCode.StatsJobCompleted
        processed = EventCode().bind_processor(mysql.dialect())(member)

        self.assertEqual(escape_item(processed, "utf8mb4"), str(int(member)))
        self.assertNotIn("'", escape_item(processed, "utf8mb4"))
        self.assertNotIn("SystemLogEventCode", escape_item(processed, "utf8mb4"))

    def test_column_ddl_is_still_a_plain_integer(self):
        """The type is bind-time only; it must not alter the schema.

        If this fails the column needs a migration, which it currently
        does not.
        """
        for dialect in (mysql.dialect(), sqlite.dialect()):
            with self.subTest(dialect=dialect.name):
                ddl = str(CreateTable(SystemLog.__table__).compile(dialect=dialect))
                line = next(l for l in ddl.splitlines() if "event_code" in l)
                self.assertIn("INTEGER", line)

    def test_where_clause_binds_an_int(self):
        """Comparisons written with a bare member must still match rows."""
        stmt = select(SystemLog).where(
            SystemLog.event_code == SystemLogEventCode.StatsJobCompleted
        )
        compiled = stmt.compile(dialect=mysql.dialect())

        (key,) = [k for k in compiled.params if k.startswith("event_code")]
        processed = compiled.binds[key].type.bind_processor(mysql.dialect())(
            compiled.params[key]
        )
        self.assertIs(type(processed), int)


if __name__ == "__main__":
    unittest.main()
