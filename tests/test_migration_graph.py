"""The Alembic migration graph loads whole, with unique ids and one head.

Alembic keeps only one of two scripts that share a revision id (it warns and
drops the other), so a collision silently loses a migration. A second head
makes ``alembic upgrade head`` fail. Both have to be caught here, before a
deploy runs the graph.
"""

import ast
import unittest
import warnings
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parent.parent
VERSIONS = ROOT / "migrations" / "versions"


def _declared_revisions():
    """``{revision: [file, ...]}`` read from each script's source."""
    found = {}
    for path in sorted(VERSIONS.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in tree.body:
            target = getattr(node, "target", None)
            targets = [target] if target is not None else getattr(node, "targets", [])
            if any(getattr(t, "id", None) == "revision" for t in targets):
                found.setdefault(ast.literal_eval(node.value), []).append(path.name)
    return found


def _script_directory():
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    return ScriptDirectory.from_config(cfg)


class TestMigrationGraph(unittest.TestCase):
    def test_every_script_declares_a_unique_revision(self):
        declared = _declared_revisions()
        scripts = sorted(VERSIONS.glob("*.py"))
        self.assertEqual(
            sum(len(files) for files in declared.values()),
            len(scripts),
            "a script under migrations/versions declares no revision",
        )
        duplicates = {rev: files for rev, files in declared.items() if len(files) > 1}
        self.assertEqual(duplicates, {}, "revision ids used by more than one script")

    def test_graph_loads_every_script_with_one_head(self):
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            script = _script_directory()
            revisions = list(script.walk_revisions())
            heads = script.get_heads()
        # Alembic's only sign of a dropped duplicate is this warning.
        self.assertEqual(
            [str(w.message) for w in caught if "more than once" in str(w.message)],
            [],
        )
        self.assertEqual(
            sorted(r.revision for r in revisions), sorted(_declared_revisions())
        )
        self.assertEqual(len(heads), 1, f"more than one head: {heads}")

    def test_every_revision_reaches_the_single_base(self):
        script = _script_directory()
        bases = script.get_bases()
        self.assertEqual(len(bases), 1, f"more than one base: {bases}")
        (head,) = script.get_heads()
        ancestors = {r.revision for r in script.iterate_revisions(head, "base")}
        self.assertEqual(ancestors, set(_declared_revisions()))

    def test_the_old_repositorys_prod_stamp_upgrades_through_every_change(self):
        # tx.wtf's database ran atx-crypto-club/txwtf's emoji m6n7o8 (on
        # k4l5m6) and never l5m6n7, so alembic_version there reads m6n7o8.
        # That id must keep its old meaning here, and `upgrade head` from it
        # must run every migration the old prod branch didn't have.
        script = _script_directory()
        stamp = script.get_revision("m6n7o8")
        self.assertTrue(stamp.path.endswith("m6n7o8_emoji_local_image_copy.py"))
        self.assertEqual(stamp.down_revision, "k4l5m6")
        (head,) = script.get_heads()

        def ancestors(rev):
            return {r.revision for r in script.iterate_revisions(rev, "base")}

        applied = ancestors("m6n7o8")
        to_run = ancestors(head) - applied  # what `upgrade head` runs
        self.assertTrue(
            {"l5m6n7", "n7o8p9", "c1a0e7", "c1a0e8", "c1a0e9"} <= to_run, to_run
        )
        self.assertNotIn("l5m6n7", applied)
