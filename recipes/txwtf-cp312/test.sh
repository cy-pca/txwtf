#!/usr/bin/env bash
# recipes/txwtf-cp312/test.sh -- smoke-test the staged txwtf before it is packed.
#
# Runs on the builder after build.sh, with CVC_INSTALL_DIR = this package's
# staging tree and CVC_DEPS_PREFIX = the prefix holding python312 and every
# runtime dependency. Non-zero exit means the bundle must not ship.
set -euo pipefail

: "${CVC_INSTALL_DIR:?}" "${CVC_DEPS_PREFIX:?}"
# The test environment has no CVC_VERSION; read it from this recipe.
CVC_VERSION="$(sed -n 's/^  upstream_version: "\(.*\)"$/\1/p' "$(dirname "$0")/recipe.yaml")"
[ -n "${CVC_VERSION}" ] || { echo "FAIL: no upstream_version in recipe.yaml"; exit 1; }
PY="${CVC_DEPS_PREFIX}/bin/python3.12"
export PYTHONNOUSERSITE=1
export PYTHONPATH="${CVC_INSTALL_DIR}/lib/python3.12/site-packages"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT
cd "${WORK}"
export TXWTF_STORAGE_PATH="${WORK}/uploads"
export TXWTF_API_DB_URL="sqlite+aiosqlite:///${WORK}/txwtf.db"
export TXWTF_API_DATABASE_URL="${TXWTF_API_DB_URL}"

echo "-- txwtf-cp312 smoke test --"

# 1. The console script (run through the prefix interpreter: its shebang is
#    rewritten at pack time) reports the recipe's version.
got="$("${PY}" "${CVC_INSTALL_DIR}/bin/txwtf" version)"
[ "${got}" = "${CVC_VERSION}" ] || { echo "FAIL: txwtf version says '${got}', recipe says ${CVC_VERSION}"; exit 1; }
echo "ok: txwtf version -> ${got}"

# 2. The app builds, its packaged assets are there, and the production
#    features and the client import from the dependency closure.
"${PY}" - <<'PY'
import importlib
from importlib.resources import files

import txwtf.api

app = txwtf.api.create_app()
assert type(app).__name__ == "FastAPI", type(app)
pkg = files("txwtf")
for asset in ("assets/js/embed.js", "assets/js/backgrounds/earth.js",
              "assets/img/atxcf_logo_small.jpg"):
    assert (pkg / asset).is_file(), asset
# The web app is txwtf-spa's; this package must not carry a copy.
assert not (pkg / "static").exists(), "txwtf/static is in the bundle"
lua = [p.name for p in (pkg / "core" / "registry" / "lua").iterdir()]
assert lua, "no registry Lua scripts"
# postgres, s3, mail, geo, perf, and txwtf-client with websockets.
for mod in ("asyncpg", "psycopg2", "aiobotocore", "aioimaplib", "geoip2",
            "uvloop", "httptools", "txwtf_client", "websockets"):
    importlib.import_module(mod)
import txwtf.client
import txwtf_client

assert txwtf.client.TxwtfClient is txwtf_client.TxwtfClient
assert txwtf_client.HAS_WEBSOCKETS
print("ok: create_app(), backend assets (no web app),", len(lua), "Lua entries, production extras and txwtf-client")
PY

# 3. The shipped migrations load from share/txwtf (script_location is
#    %(here)s-relative), and every revision file chains to one head.
"${PY}" -m alembic -c "${CVC_INSTALL_DIR}/share/txwtf/alembic.ini" heads > heads.txt
"${PY}" -m alembic -c "${CVC_INSTALL_DIR}/share/txwtf/alembic.ini" history > history.txt
heads="$(grep -c '(head)' heads.txt || true)"
revs="$(grep -c ' -> ' history.txt || true)"
files="$(find "${CVC_INSTALL_DIR}/share/txwtf/migrations/versions" -name '*.py' | wc -l)"
[ "${heads}" = 1 ] || { echo "FAIL: alembic reports ${heads} heads"; cat heads.txt; exit 1; }
# history prints one "<down> -> <rev>" line per revision ("<base> -> ..." first).
[ "${revs}" = "${files}" ] || { echo "FAIL: ${files} revision files, history lists ${revs}"; exit 1; }
echo "ok: alembic -c share/txwtf/alembic.ini: ${files} revisions, head $(awk '{print $1}' heads.txt)"

# 4. libcvc through pycvc (docs/roadmap/LIBCVC_INTEGRATION.md, LC0): the adapter
#    imports in plain mode and runs a state_exec program, and arisrvx's entry
#    point and server document ship.
"${PY}" - <<'PY'
import asyncio

import txwtf.cvc

assert txwtf.cvc.mode() == "plain", txwtf.cvc.mode()
assert asyncio.run(txwtf.cvc.run_dsl("(+ 1 2)")) == "3"
print("ok: txwtf.cvc in plain mode runs state_exec")
PY
for f in arisrvx_main.py server.ari; do
  [ -f "${CVC_INSTALL_DIR}/share/txwtf/${f}" ] || { echo "FAIL: share/txwtf/${f} is not staged"; exit 1; }
done
echo "ok: share/txwtf/arisrvx_main.py and server.ari"
