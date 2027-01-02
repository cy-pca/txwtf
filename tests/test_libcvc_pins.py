"""libcvc, pycvc and arisrvx move together (docs/roadmap/LIBCVC_INTEGRATION.md,
"Packaging"), with ari, which runs server.ari's tests: deploy/libcvc.pins names
one upstream version for all four, and recipes/txwtf-cp312 pins pycvc-cp312 and
libcvc to the same builds."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _pins() -> dict:
    pins = {}
    for line in (ROOT / "deploy" / "libcvc.pins").read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            name, _, version = line.partition("==")
            assert re.fullmatch(r"\d+\.\d+\.\d+\+cvc\.\d+", version), line
            pins[name] = version
    return pins


def test_the_four_are_pinned_to_one_upstream_version():
    pins = _pins()
    assert set(pins) == {"libcvc", "pycvc-cp312", "arisrvx", "ari"}
    assert len({v.split("+")[0] for v in pins.values()}) == 1, pins


def test_the_recipe_pins_pycvc_and_libcvc_to_the_same_builds():
    pins = _pins()
    raw = yaml.safe_load((ROOT / "recipes" / "txwtf-cp312" / "recipe.yaml").read_text())
    runtime = {
        d["name"]: d.get("version")
        for d in raw["depends"]["runtime"]
        if isinstance(d, dict)
    }
    assert runtime["pycvc-cp312"] == f"=={pins['pycvc-cp312']}"
    assert runtime["libcvc"] == f"=={pins['libcvc']}"
