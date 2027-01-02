#!/usr/bin/env python3
"""Keep poetry.lock and the cvcpkg recipe on the versions cvcpkg ships.

cvcpkg (https://cvcpkg.org) packages each Python dependency as a
``<name>-cp312`` recipe at exactly one version, and this project's own cvcpkg
package (``recipes/``) installs on top of those packages with
``pip --no-deps``. So the versions the lock (and therefore CI and the Docker
images) uses must be the versions cvcpkg ships, and the recipe must depend
on every package the lock installs.

The optional Poetry group ``cvcpkg`` in pyproject.toml pins every package of
the runtime closure to its cvcpkg version, for the interpreters cvcpkg ships
(CPython 3.11 and later). Nothing installs that group; it only steers
``poetry lock``. Wheel metadata keeps the ordinary ranges from the main
dependencies.

usage:
  python scripts/cvcpkg_pins.py --recipes-dir DIR [--recipes-dir DIR ...] check
  python scripts/cvcpkg_pins.py --recipes-dir DIR [--recipes-dir DIR ...] write
  python scripts/cvcpkg_pins.py --extras E1,E2 --recipe recipes/X/recipe.yaml recipe-check
  python scripts/cvcpkg_pins.py --extras E1,E2 --recipe recipes/X/recipe.yaml recipe-write
  python scripts/cvcpkg_pins.py --extras E1,E2 --with dev --skip P1,P2 \
      --recipe .github/cvcpkg-test-requirements.yaml recipe-check
  python3.12 scripts/cvcpkg_pins.py --extras E1,E2 --with dev --skip P1,P2 installed-check

``--recipes-dir`` takes cvcpkg recipe trees in overlay order, later wins (the
same rule as ``cvcpkg --recipes-dir``): a cy-pca/cvcpkg checkout's
``recipes/`` first, then directories holding only the recipes that open
cvcpkg PRs add or change.

``check`` lists the runtime closure from poetry.lock (the main group plus the
``--extras``, default all, for CPython 3.12 on linux-x86_64 and win-amd64)
and exits 1 when a package has no ``<name>-cp312`` recipe or is locked at
another version. ``write`` rewrites ``[tool.poetry.group.cvcpkg.dependencies]``
with one exact pin per closure package; then run ``poetry lock`` and
``check`` (and ``write`` + ``poetry lock`` again if the closure changed).

``recipe-check`` compares a recipe's ``depends.runtime`` with the linux
closure for ``--extras`` (``python312`` plus ``<name>-cp312`` for every
package, this project's own path/git packages included), allowing the
cvcpkg-only ``CVCPKG_ONLY`` besides; ``recipe-write``
rewrites the list between the ``# >>> poetry.lock`` and ``# <<< poetry.lock``
marker comments.

``--with`` adds Poetry groups to the closure (``--with dev`` for the test
lanes), and ``--skip`` leaves named packages out (dev tools the lanes never
run); a kept package that depends on a skipped one is an error. ``--recipe``
may also name a cvc-requirements.yaml (``cvcpkg install --from``): its
``components`` list is checked and written like ``depends.runtime``, without
this project's own packages, which the lanes import from the checkout.

``installed-check`` compares the closure with what the running interpreter
has installed (``importlib.metadata``) and exits 1 when a package is missing
or at another version than the lock's: run it with the cvcpkg prefix's
python3.12 after ``cvcpkg install``.

Versions are compared under PEP 440 and taken from the recipe's pinned
sdist/wheel filename when there is one: cvcpkg displays python-dateutil
2.9.0.post0 as "2.9.0", and python-bitcoinrpc 1.0 as "1.0.0".
"""

import argparse
import re
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib

import yaml
from packaging.markers import Marker
from packaging.version import InvalidVersion, Version

ABI = "cp312"
INTERPRETER = "python312"
# cvcpkg ships CPython 3.11-3.13 columns and no 3.10 one, and some cvcpkg
# versions need 3.11 (websockets 17), so the pins only apply from 3.11 on;
# on 3.10 the lock resolves freely.
PIN_PYTHON = ">=3.11"
GROUP_HEADER = "[tool.poetry.group.cvcpkg.dependencies]"
# Runtime dependencies that aren't Python packages on PyPI, so poetry.lock can't
# name them: pycvc and the libcvc it is built against, pinned in the recipe to
# deploy/libcvc.pins' version (docs/roadmap/LIBCVC_INTEGRATION.md, LC0).
CVCPKG_ONLY = {"pycvc-cp312", "libcvc"}
BEGIN, END = "# >>> poetry.lock", "# <<< poetry.lock"
ENVS = {
    "linux": {
        "sys_platform": "linux",
        "platform_system": "Linux",
        "os_name": "posix",
        "platform_machine": "x86_64",
    },
    "win32": {
        "sys_platform": "win32",
        "platform_system": "Windows",
        "os_name": "nt",
        "platform_machine": "AMD64",
    },
}
PY = {
    "python_version": "3.12",
    "python_full_version": "3.12.10",
    "implementation_name": "cpython",
    "platform_python_implementation": "CPython",
}


def norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def same_version(a, b):
    try:
        return Version(a) == Version(b)
    except InvalidVersion:
        return a == b


def recipe_versions(dirs):
    """{dist name: version} from <name>-cp312 recipes; later dirs win."""
    found = {}
    for d in dirs:
        for rfile in sorted(Path(d).glob(f"*-{ABI}/recipe.yaml")):
            y = yaml.safe_load(rfile.read_text())
            base = rfile.parent.name[: -len(ABI) - 1]
            version = str(y["recipe"]["upstream_version"])
            src = y.get("source") or {}
            if src.get("type") == "package" and src.get("package"):
                # Built from a shared source package (cvcpkg#375): its recipe pins the tarball.
                for sd in reversed(dirs):
                    sfile = Path(sd) / src["package"] / "recipe.yaml"
                    if sfile.is_file():
                        src = yaml.safe_load(sfile.read_text()).get("source") or {}
                        break
            urls = [src.get("url") or ""]
            for art in (src.get("artifacts") or {}).values():
                urls.append(art.get("url", "") if isinstance(art, dict) else str(art))
            # <dist>-<version>.tar.gz or <dist>-<version>-<tags>.whl
            dist = re.sub(r"[-_.]", "[-_.]", base)
            pat = re.compile(rf"(?i){dist}-(\d[^-]*?)(?:\.tar\.gz|\.zip|-.+\.whl)$")
            for url in urls:
                m = pat.match(url.rsplit("/", 1)[-1])
                if m:
                    version = m.group(1)
                    break
            found[base] = version
    return found


def runtime_closure(lock_path, extras, groups=("main",), skip=()):
    """{name: (version, marker or None, own)} for ``groups`` plus extras.

    Evaluated for CPython 3.12 on linux-x86_64 and win-amd64; ``marker`` is
    set for a package only one of them installs, ``own`` for path/git
    packages (this project's, not cvcpkg recipes). ``skip`` names packages
    to leave out.
    """
    lock = tomllib.loads(Path(lock_path).read_text())
    if extras == ["all"]:
        extras = sorted(lock.get("extras", {}))
    skip = {norm(n) for n in skip}
    hits, own, needs = {}, set(), {}
    for pkg in lock["package"]:
        name = norm(pkg["name"])
        markers = pkg.get("markers")
        for group in set(pkg.get("groups", ["main"])) & set(groups):
            marker = markers.get(group) if isinstance(markers, dict) else markers
            if marker == "<empty>":  # Poetry's "never"
                continue
            for plat, env in ENVS.items():
                if marker is None or any(
                    Marker(marker).evaluate({**PY, **env, "extra": e})
                    for e in extras + [""]
                ):
                    hits.setdefault(name, {})[plat] = pkg["version"]
        if name in hits:
            needs[name] = {norm(d) for d in pkg.get("dependencies", {})}
        if (pkg.get("source") or {}).get("type") in ("directory", "git", "file", "url"):
            own.add(name)
    for name in sorted(set(hits) - skip):
        dropped = sorted(needs.get(name, set()) & skip & set(hits))
        if dropped:
            sys.exit(f"{name} depends on {', '.join(dropped)}, which --skip leaves out")
    hits = {n: p for n, p in hits.items() if n not in skip}
    closure = {}
    for name, plats in sorted(hits.items()):
        if len(set(plats.values())) > 1:
            sys.exit(f"{name}: different versions per platform {plats}; pin it by hand")
        version = next(iter(plats.values()))
        if set(plats) == set(ENVS):
            marker = None
        elif "win32" in plats:
            marker = "sys_platform == 'win32'"
        else:
            marker = "sys_platform != 'win32'"
        closure[name] = (version, marker, name in own)
    return closure


def check(closure, cvc):
    pkgs = {n: v for n, v in closure.items() if not v[2]}
    bad = 0
    for name, (version, marker, _) in pkgs.items():
        where = f" ({marker})" if marker else ""
        if name not in cvc:
            print(f"MISSING   {name} {version}{where}: no {name}-{ABI} recipe")
            bad += 1
        elif not same_version(version, cvc[name]):
            print(f"MISMATCH  {name}: lock {version}, cvcpkg {cvc[name]}{where}")
            bad += 1
    print(
        f"{len(pkgs)} runtime packages: {len(pkgs) - bad} at the cvcpkg version, {bad} not"
    )
    return 1 if bad else 0


def write(pyproject, closure, cvc):
    text = Path(pyproject).read_text()
    lines = [
        GROUP_HEADER,
        "# Generated by scripts/cvcpkg_pins.py: the cvcpkg version of every runtime",
        "# package. Never installed; it only steers `poetry lock`.",
    ]
    missing = []
    for name, (_, marker, own) in closure.items():
        if own:
            continue
        if name not in cvc:
            missing.append(name)
            continue
        pin = f'version = "=={cvc[name]}", python = "{PIN_PYTHON}"'
        if marker:
            pin += f', markers = "{marker}"'
        lines.append(f"{name} = {{ {pin} }}")
    start = text.find(GROUP_HEADER)
    if start < 0:
        sys.exit(f"{pyproject} has no {GROUP_HEADER} table to rewrite")
    nxt = re.search(r"^\[", text[start + len(GROUP_HEADER) :], re.M)
    end = start + len(GROUP_HEADER) + nxt.start() if nxt else len(text)
    block = "\n".join(lines) + "\n\n"
    Path(pyproject).write_text(text[:start] + block + text[end:].lstrip("\n"))
    print(f"wrote {len(lines) - 3} pins to {pyproject}")
    for name in missing:
        print(f"MISSING   {name}: no {name}-{ABI} recipe, not pinned")
    return 1 if missing else 0


def recipe_deps(closure, own=True):
    """depends.runtime names for the linux (POSIX) bundle."""
    names = [
        f"{n}-{ABI}"
        for n, (_, marker, is_own) in closure.items()
        if marker != "sys_platform == 'win32'" and (own or not is_own)
    ]
    return [INTERPRETER] + sorted(names)


def deps_list(raw):
    """(entries, own): a recipe's depends.runtime, or a requirements file's
    components, which leave out this project's own packages."""
    if "components" in raw:
        return raw["components"], False
    return raw["depends"]["runtime"], True


def recipe_check(path, closure):
    raw = yaml.safe_load(Path(path).read_text())
    entries, own = deps_list(raw)
    have = [d["name"] if isinstance(d, dict) else d for d in entries]
    want = recipe_deps(closure, own)
    extra = sorted(set(have) - set(want) - CVCPKG_ONLY)
    missing = sorted(set(want) - set(have))
    for n in missing:
        print(f"MISSING   {n}: in the lock closure, not in {path}")
    for n in extra:
        print(f"EXTRA     {n}: in {path}, not in the lock closure")
    print(
        f"{path}: {len(want)} runtime dependencies expected, {len(missing) + len(extra)} off"
    )
    return 1 if missing or extra else 0


def recipe_write(path, closure):
    text = Path(path).read_text()
    _, own = deps_list(yaml.safe_load(text))
    m = re.search(
        rf"^( *){re.escape(BEGIN)}[^\n]*\n.*?^ *{re.escape(END)}[^\n]*\n",
        text,
        re.M | re.S,
    )
    if not m:
        sys.exit(f"{path}: no '{BEGIN}' ... '{END}' block")
    ind = m.group(1)
    head, tail = m.group(0).splitlines(True)[0], m.group(0).splitlines(True)[-1]
    body = "".join(
        f"{ind}- name: {n}\n" for n in recipe_deps(closure, own) if n != INTERPRETER
    )
    Path(path).write_text(text[: m.start()] + head + body + tail + text[m.end() :])
    print(f"wrote {body.count('- name:')} runtime dependencies to {path}")
    return 0


def installed_check(closure):
    """The running interpreter has every closure package at the lock's version."""
    from importlib.metadata import distributions

    have = {norm(d.metadata["Name"]): d.version for d in distributions()}
    pkgs = {
        n: v
        for n, (v, marker, own) in closure.items()
        if not own and marker != "sys_platform == 'win32'"
    }
    bad = 0
    for name, version in pkgs.items():
        if name not in have:
            print(f"MISSING   {name} {version}: not installed")
            bad += 1
        elif not same_version(version, have[name]):
            print(f"MISMATCH  {name}: lock {version}, installed {have[name]}")
            bad += 1
    print(f"{len(pkgs)} packages: {len(pkgs) - bad} installed at the lock's version, {bad} not")
    return 1 if bad else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--recipes-dir", action="append", default=[])
    ap.add_argument("--lock", default="poetry.lock")
    ap.add_argument("--pyproject", default="pyproject.toml")
    ap.add_argument("--extras", default="all", help="'all', 'none' or a comma list")
    ap.add_argument(
        "--recipe",
        help="recipe.yaml or cvc-requirements.yaml for recipe-check / recipe-write",
    )
    ap.add_argument(
        "--with", dest="groups", default="", help="Poetry groups beyond main, comma list"
    )
    ap.add_argument("--skip", default="", help="packages to leave out, comma list")
    ap.add_argument(
        "command",
        choices=["check", "write", "recipe-check", "recipe-write", "installed-check"],
    )
    args = ap.parse_args()
    extras = [] if args.extras == "none" else args.extras.split(",")
    groups = ["main"] + [g for g in args.groups.split(",") if g]
    skip = [s for s in args.skip.split(",") if s]
    closure = runtime_closure(args.lock, extras, groups, skip)
    if args.command == "installed-check":
        return installed_check(closure)
    if args.command.startswith("recipe-"):
        if not args.recipe:
            ap.error(f"{args.command} needs --recipe")
        fn = recipe_check if args.command == "recipe-check" else recipe_write
        return fn(args.recipe, closure)
    if not args.recipes_dir:
        ap.error(f"{args.command} needs at least one --recipes-dir")
    cvc = recipe_versions(args.recipes_dir)
    if args.command == "check":
        return check(closure, cvc)
    return write(args.pyproject, closure, cvc)


if __name__ == "__main__":
    sys.exit(main())
