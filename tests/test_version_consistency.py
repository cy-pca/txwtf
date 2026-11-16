"""The release version is written in several places; keep them in step.

poetry-core cannot read the version from txwtf/version.py, so pyproject.toml
carries its own copy, and the frontend test harness has package.json; the
txwtf-client distribution (clients/python) is released in step with txwtf,
and so are the cvcpkg recipes (recipes/*/recipe.yaml upstream_version).
Release tags are cut from these (v<version>), so a mismatch means a
mislabelled build.
"""

import json
import re
from pathlib import Path

import yaml

from txwtf.version import version

ROOT = Path(__file__).resolve().parent.parent


def _pyproject_version(path: Path) -> str:
    # The first top-level `version = "..."` in the file is [project]'s.
    match = re.search(r'^version\s*=\s*"([^"]+)"', path.read_text(), re.MULTILINE)
    assert match, f"no version in {path}"
    return match.group(1)


def test_pyproject_matches_version_py():
    assert _pyproject_version(ROOT / "pyproject.toml") == version


def test_package_json_matches_version_py():
    package = json.loads((ROOT / "package.json").read_text())
    assert package["version"] == version


def test_txwtf_client_matches_version_py():
    import txwtf_client

    assert _pyproject_version(ROOT / "clients" / "python" / "pyproject.toml") == version
    assert txwtf_client.__version__ == version


def test_cvcpkg_recipes_match_version_py():
    # cvcpkg publishes <upstream_version>+cvc.N; the publish workflow also
    # checks the release tag against these.
    recipes = sorted((ROOT / "recipes").glob("*/recipe.yaml"))
    assert recipes, "no cvcpkg recipes under recipes/"
    for path in recipes:
        recipe = yaml.safe_load(path.read_text())["recipe"]
        assert recipe["upstream_version"] == version, path
