"""Tests for the ``txwtf group`` command family.

Group names are the authorization signal every OIDC relying party consumes:
the ``groups`` scope emits the member's group NAMES and each RP maps those
onto its own roles. Until these commands existed they could only be managed
over the HTTP API with a JWT, while the client that consumes them is
registered with a CLI that needs none -- so standing up a relying party meant
switching credentials halfway through, and provisioning a fresh deployment
(where nobody has a usable login yet) meant hand-written scripts.

These commands run against the database as the reserved system principal, the
same way ``register-oidc-client`` does.
"""

import os
import tempfile
import unittest

from click.testing import CliRunner

from txwtf.__main__ import root

# init-db enforces the password policy, so a compliant throwaway is required.
_ROOT_PW = "TestPw@NotReal123"


class TestGroupCLIAgainstEmptyDatabase(unittest.TestCase):
    """A command pointed at an uninitialised database must say so plainly."""

    def setUp(self):
        self._dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._dir.name, "empty.db")
        self.addCleanup(self._dir.cleanup)

    def _invoke(self, *args):
        return CliRunner().invoke(root, list(args) + ["--db-file", self.db_path])

    def test_list_reports_the_missing_schema_plainly(self):
        result = self._invoke("group", "list")
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("No txwtf schema", result.output)
        self.assertIn("init-db", result.output)
        self.assertNotIn("Traceback", result.output)
        self.assertNotIn("sqlalchemy.exc", result.output)

    def test_create_reports_the_missing_schema_plainly(self):
        result = self._invoke("group", "create", "some-group")
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("No txwtf schema", result.output)
        self.assertNotIn("Traceback", result.output)


class TestGroupCLI(unittest.TestCase):
    """End-to-end against a real initialised database."""

    @classmethod
    def setUpClass(cls):
        cls._dir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls._dir.name, "groups.db")
        result = CliRunner().invoke(
            root, ["init-db", "--db-file", cls.db_path, "--root-password", _ROOT_PW]
        )
        assert result.exit_code == 0, result.output

    @classmethod
    def tearDownClass(cls):
        cls._dir.cleanup()

    def _invoke(self, *args):
        return CliRunner().invoke(root, list(args) + ["--db-file", self.db_path])

    def _unique(self, stem):
        """A per-test group name, since the database is shared by the class."""
        return f"{stem}-{self.id().rsplit('.', 1)[-1]}"

    # ── create ──────────────────────────────────────────────

    def test_create_then_list_shows_the_group(self):
        name = self._unique("cvcpkg-admin")
        result = self._invoke("group", "create", name, "--desc", "administrators")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(f"created group '{name}'", result.output)

        listing = self._invoke("group", "list")
        self.assertEqual(listing.exit_code, 0, listing.output)
        self.assertIn(name, listing.output)
        self.assertIn("administrators", listing.output)

    def test_duplicate_create_is_refused_not_silently_reused(self):
        """A typo must not quietly attach members to the wrong group."""
        name = self._unique("dup")
        self.assertEqual(self._invoke("group", "create", name).exit_code, 0)
        again = self._invoke("group", "create", name)
        self.assertNotEqual(again.exit_code, 0)
        self.assertIn("already exists", again.output)
        self.assertNotIn("Traceback", again.output)

    # ── membership ──────────────────────────────────────────

    def test_add_user_then_members_lists_them(self):
        name = self._unique("members")
        self._invoke("group", "create", name)
        added = self._invoke("group", "add-user", name, "root")
        self.assertEqual(added.exit_code, 0, added.output)
        self.assertIn("added 'root'", added.output)

        listing = self._invoke("group", "members", name)
        self.assertEqual(listing.exit_code, 0, listing.output)
        self.assertIn("root", listing.output)

    def test_add_user_is_idempotent(self):
        """Safe to re-run from a provisioning script."""
        name = self._unique("idem")
        self._invoke("group", "create", name)
        self._invoke("group", "add-user", name, "root")
        again = self._invoke("group", "add-user", name, "root")
        self.assertEqual(again.exit_code, 0, again.output)
        self.assertIn("already a member", again.output)

    def test_remove_user_is_idempotent(self):
        name = self._unique("rm")
        self._invoke("group", "create", name)
        self._invoke("group", "add-user", name, "root")
        removed = self._invoke("group", "remove-user", name, "root")
        self.assertEqual(removed.exit_code, 0, removed.output)
        self.assertIn("removed 'root'", removed.output)
        again = self._invoke("group", "remove-user", name, "root")
        self.assertEqual(again.exit_code, 0, again.output)
        self.assertIn("is not a member", again.output)

    def test_add_user_as_group_admin(self):
        name = self._unique("gadmin")
        self._invoke("group", "create", name)
        result = self._invoke("group", "add-user", name, "root", "--group-admin")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("as group admin", result.output)

    def test_user_groups_reports_what_the_claim_will_carry(self):
        name = self._unique("claim")
        self._invoke("group", "create", name)
        self._invoke("group", "add-user", name, "root")
        result = self._invoke("group", "user-groups", "root")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(name, result.output)

    def test_empty_group_says_so_rather_than_printing_nothing(self):
        name = self._unique("empty")
        self._invoke("group", "create", name)
        result = self._invoke("group", "members", name)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("no members", result.output)

    # ── error paths ─────────────────────────────────────────

    def test_unknown_group_is_a_clean_error(self):
        result = self._invoke("group", "members", "no-such-group")
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("no such group", result.output)
        self.assertIn("txwtf group list", result.output)
        self.assertNotIn("Traceback", result.output)

    def test_unknown_user_is_a_clean_error(self):
        """get_user RAISES for an unknown name; that must not reach the operator."""
        name = self._unique("unknown-user")
        self._invoke("group", "create", name)
        result = self._invoke("group", "add-user", name, "definitely-not-a-user")
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("no such user", result.output)
        self.assertNotIn("Traceback", result.output)
        self.assertNotIn("ErrorCode", result.output)

    def test_unknown_user_in_user_groups_is_a_clean_error(self):
        result = self._invoke("group", "user-groups", "definitely-not-a-user")
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("no such user", result.output)
        self.assertNotIn("Traceback", result.output)

    # ── delete ──────────────────────────────────────────────

    def test_delete_requires_confirmation_and_declining_keeps_the_group(self):
        """Deleting a group silently revokes a role on every RP that maps it."""
        name = self._unique("confirm")
        self._invoke("group", "create", name)
        result = CliRunner().invoke(
            root, ["group", "delete", name, "--db-file", self.db_path], input="n\n"
        )
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn(name, self._invoke("group", "list").output)

    def test_delete_confirmation_names_the_member_count(self):
        name = self._unique("count")
        self._invoke("group", "create", name)
        self._invoke("group", "add-user", name, "root")
        result = CliRunner().invoke(
            root, ["group", "delete", name, "--db-file", self.db_path], input="n\n"
        )
        self.assertIn("1 member(s)", result.output)

    def test_delete_with_yes_skips_the_prompt(self):
        name = self._unique("yes")
        self._invoke("group", "create", name)
        result = self._invoke("group", "delete", name, "--yes")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn(f"deleted group '{name}'", result.output)
        self.assertNotIn(name, self._invoke("group", "list").output)

    def test_delete_unknown_group_is_a_clean_error(self):
        result = self._invoke("group", "delete", "no-such-group", "--yes")
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("no such group", result.output)
        self.assertNotIn("Traceback", result.output)


if __name__ == "__main__":
    unittest.main()
