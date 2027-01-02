#!/usr/bin/env bash
# Install pycvc (libcvc's Python bindings) from cvcpkg.org and give it to a
# Python 3.12, so `import pycvc` works there (docs/roadmap/LIBCVC_INTEGRATION.md,
# LC0). pycvc is not on PyPI: it ships in a cvcpkg prefix with libcvc, numpy,
# CPython 3.12 itself and the rest of its closure.
#
#   scripts/cvcpkg-pycvc.sh PREFIX [VENV | PYTHON]
#
# PREFIX   where to install (created; an existing install is reused).
# VENV     a virtualenv directory: made from PREFIX/bin/python3.12 when it
#          doesn't exist yet. This is the way on a host whose own Python links
#          an older OpenSSL than cvcpkg's (Ubuntu 24.04's 3.0): there, pycvc's
#          libcurl can't load once `ssl` is imported, since both are libssl.so.3.
# PYTHON   an existing interpreter instead (a container's /usr/local/bin/python),
#          when its OpenSSL is 3.2 or later. The import check below says if not.
#          It may be PREFIX/bin/python3.12 itself, as in CI's host lanes, which
#          install their whole test environment into PREFIX.
#
# Either way a .pth file in its site-packages appends PREFIX's site-packages to
# sys.path, after its own: its packages win, and pycvc and numpy come from
# PREFIX (PREFIX's own interpreter needs none). The versions are
# deploy/libcvc.pins'. ARISRVX=1 installs arisrvx too (PREFIX/bin/arisrvx), and
# ari (PREFIX/bin/ari), the client that runs share/txwtf/server.ari's tests
# against it (tests/test_arisrvx.py). Needs the cvcpkg CLI at $CVCPKG (default:
# cvcpkg on PATH).
set -euo pipefail

[ $# -ge 1 ] && [ $# -le 2 ] || { echo "usage: $0 PREFIX [VENV | PYTHON]" >&2; exit 2; }
here="$(cd "$(dirname "$0")/.." && pwd)"
CVCPKG="${CVCPKG:-cvcpkg}"
mkdir -p "$1"
prefix="$(cd "$1" && pwd)"

pins=()
while read -r line; do
  line="${line%%#*}"
  line="${line//[[:space:]]/}"
  [ -n "$line" ] || continue
  case "$line" in
    arisrvx==* | ari==*) [ "${ARISRVX:-}" = 1 ] && pins+=("$line") ;;
    *) pins+=("$line") ;;
  esac
done < "$here/deploy/libcvc.pins"

"$CVCPKG" install "${pins[@]}" --prefix "$prefix" \
  --config release --link shared --no-fallback-to-source >&2

site="$prefix/lib/python3.12/site-packages"
[ -f "$site/_pycvc.so" ] || { echo "error: no _pycvc.so in $site" >&2; exit 1; }
if ldd "$site/_pycvc.so" | grep 'not found'; then
  echo "error: pycvc cannot find a shared library" >&2
  exit 1
fi
if [ "${ARISRVX:-}" = 1 ]; then
  for exe in arisrvx ari; do
    if ldd "$prefix/bin/$exe" | grep 'not found'; then
      echo "error: $exe cannot find a shared library" >&2
      exit 1
    fi
  done
fi

target="${2:-}"
[ -n "$target" ] || exit 0
if [ -x "$target" ] && [ ! -d "$target" ]; then
  python="$target"
else
  [ -x "$target/bin/python" ] || "$prefix/bin/python3.12" -m venv "$target"
  python="$target/bin/python"
fi

purelib="$("$python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
[ "$purelib" -ef "$site" ] || printf '%s\n' "$site" > "$purelib/cvcpkg-pycvc.pth"
# ssl first, as pytest's plugins and the app import it, so a host whose OpenSSL
# is too old for pycvc fails here rather than at the app's first import.
"$python" -c '
import ssl, sqlite3, sys
import numpy, pycvc, pycvc.ariadne
from pycvc.ariadne.testing import ServerHarness
assert pycvc.Exec(pycvc.make_app()).run("(+ 1 2)") == "3"
print(f"pycvc for {sys.executable} (Python {sys.version.split()[0]}, {ssl.OPENSSL_VERSION}), "
      f"numpy {numpy.__version__}: {pycvc.__file__}")
'
