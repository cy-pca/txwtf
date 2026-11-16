"""
Tests for the OIDC command-line entry points.

The interesting case is the one an operator actually hits: running a command
against a database that has no txwtf schema, because the default --db-file is
a relative path and it is easy to be in the wrong directory. That used to
surface as several screens of SQLAlchemy internals with the one useful fact
buried at the bottom.
"""

import os
import tempfile
import unittest

from click.testing import CliRunner

from txwtf.core.db import is_missing_schema
from txwtf.__main__ import root, _redact_db_url


class TestMissingSchemaDetection(unittest.TestCase):
    def test_recognises_each_backend_phrasing(self):
        from sqlalchemy.exc import OperationalError, ProgrammingError

        cases = [
            OperationalError("SELECT 1", {}, Exception("no such table: oidcclient")),
            OperationalError(
                "SELECT 1",
                {},
                Exception("(1146, \"Table 'txwtf.oidcclient' doesn't exist\")"),
            ),
            ProgrammingError(
                "SELECT 1", {}, Exception('relation "oidcclient" does not exist')
            ),
        ]
        for exc in cases:
            with self.subTest(exc=str(exc)[:40]):
                self.assertTrue(is_missing_schema(exc))

    def test_ignores_non_sqlalchemy_errors(self):
        # "does not exist" is common enough in unrelated messages that
        # matching on text alone would swallow real failures.
        self.assertFalse(is_missing_schema(ValueError("that user does not exist")))
        self.assertFalse(is_missing_schema(RuntimeError("no such table: anywhere")))

    def test_ignores_other_database_errors(self):
        from sqlalchemy.exc import IntegrityError

        self.assertFalse(
            is_missing_schema(
                IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed"))
            )
        )


class TestRedactDbUrl(unittest.TestCase):
    def test_password_is_not_echoed(self):
        # The URL goes into an error message, and for a networked database it
        # carries credentials.
        rendered = _redact_db_url("mysql+aiomysql://admin:hunter2@db.example/txwtf")
        self.assertNotIn("hunter2", rendered)
        self.assertIn("admin", rendered)
        self.assertIn("db.example", rendered)

    def test_passwordless_url_survives(self):
        url = "sqlite+aiosqlite:///txwtf.db"
        self.assertEqual(_redact_db_url(url), url)

    def test_unparseable_url_is_returned_as_is(self):
        self.assertEqual(_redact_db_url("not a url at all"), "not a url at all")


class TestOIDCCLIAgainstEmptyDatabase(unittest.TestCase):
    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._dir.name, "empty.db")
        self.addCleanup(self._dir.cleanup)

    def _invoke(self, *args):
        return CliRunner().invoke(root, list(args))

    def test_register_reports_the_missing_schema_plainly(self):
        result = self._invoke(
            "register-oidc-client",
            "--db-file",
            self.db_path,
            "--name",
            "probe",
            "--redirect-uri",
            "https://example.test/cb",
        )
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("No txwtf schema", result.output)
        self.assertIn("init-db", result.output)
        # The point of the change: no traceback in the operator's face.
        self.assertNotIn("Traceback", result.output)
        self.assertNotIn("sqlalchemy.exc", result.output)

    def test_rotate_key_reports_the_missing_schema_plainly(self):
        result = self._invoke("rotate-oidc-key", "--db-file", self.db_path)
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("No txwtf schema", result.output)
        self.assertNotIn("Traceback", result.output)

    def test_no_secret_is_printed_when_registration_fails(self):
        # A half-failed registration must not leave a usable-looking secret in
        # the operator's scrollback.
        result = self._invoke(
            "register-oidc-client",
            "--db-file",
            self.db_path,
            "--name",
            "probe",
            "--redirect-uri",
            "https://example.test/cb",
        )
        self.assertNotIn("client_secret:", result.output)
        self.assertNotIn("client_id:", result.output)


class TestOIDCCLIHappyPath(unittest.TestCase):
    """The commands still work against a real, initialised database."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._dir.name, "txwtf.db")
        self.addCleanup(self._dir.cleanup)
        # init-db seeds a default avatar into "<cwd>/uploads/global" -- a
        # literal getcwd(), not anything derived from --db-file or the storage
        # settings. Run from the temp directory so the test does not drop a
        # JPEG into the repo's tracked uploads/ on every invocation.
        cwd = os.getcwd()
        self.addCleanup(os.chdir, cwd)
        os.chdir(self._dir.name)
        result = CliRunner().invoke(
            root, ["init-db", "--db-file", self.db_path, "--skip-root-user"]
        )
        self.assertTrue(
            os.path.exists(self.db_path),
            f"init-db did not create a database: {result.output}",
        )

    def test_confidential_client_registration_prints_a_secret_once(self):
        result = CliRunner().invoke(
            root,
            [
                "register-oidc-client",
                "--db-file",
                self.db_path,
                "--name",
                "pkg.tx.wtf",
                "--redirect-uri",
                "https://pkg.tx.wtf/oauth/callback",
            ],
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("client_id:", result.output)
        self.assertIn("client_secret:", result.output)
        self.assertIn("shown once", result.output)

    def test_public_client_registration_says_there_is_no_secret(self):
        result = CliRunner().invoke(
            root,
            [
                "register-oidc-client",
                "--db-file",
                self.db_path,
                "--name",
                "mobile",
                "--redirect-uri",
                "app.txwtf:/callback",
                "--public",
            ],
        )
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("client_id:", result.output)
        self.assertIn("PKCE", result.output)


if __name__ == "__main__":
    unittest.main()
