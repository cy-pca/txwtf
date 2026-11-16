#!/usr/bin/env bash
# recipes/txwtf-client-cpNNN/build.sh -- build txwtf-client from clients/python.
#
# The same steps as cvcpkg's generated from-source Python columns
# (cy-pca/cvcpkg tools/gen_python_recipes.py): build the wheel with the
# prefix's own CPython, with no build isolation, no index and no dependencies,
# then install it into the empty staging prefix with --no-deps, so the bundle
# holds only txwtf-client (httpx, websockets, ... are their own cvcpkg
# packages). Self-contained instead of sourcing ../_common/python-wheel.sh,
# because these recipes live in the txwtf repository, outside cvcpkg's recipe
# tree. recipe.yaml's python: block sets CVC_PYTHON_ABI, so the cp311, cp312
# and cp313 columns share this script.
set -euo pipefail

# The prefix interpreter would search the builder account's user site ahead
# of its own site-packages; keep it out so only the declared closure imports.
export PYTHONNOUSERSITE=1

NAME="${CVC_COMPONENT:-txwtf-client}"
ABI="${CVC_PYTHON_ABI:?recipe.yaml python.abi sets CVC_PYTHON_ABI}"
_D="${ABI#cp}"
PYMM="${_D:0:1}.${_D:1}"                       # cp312 -> 3.12
PY="${CVC_DEPS_PREFIX:?}/bin/python${PYMM}"
[ -x "${PY}" ] || { echo "${NAME}: interpreter not found: ${PY}" >&2; exit 1; }
echo "${NAME}: building ${CVC_SOURCE_DIR} with ${PY}"

# The PEP-517 backend (poetry-core) is a depends.build edge, staged into
# CVC_BUILD_PREFIX; --no-build-isolation cannot fetch it, so bridge it in.
if [ -n "${CVC_BUILD_PREFIX:-}" ]; then
    export PYTHONPATH="${CVC_BUILD_PREFIX}/lib/python${PYMM}/site-packages${PYTHONPATH:+:${PYTHONPATH}}"
fi

# Never write into the vendored source tree (it is the live checkout).
WHEELHOUSE="${CVC_BUILD_DIR:-$(mktemp -d)}/wheelhouse"
rm -rf "${WHEELHOUSE}"
mkdir -p "${WHEELHOUSE}"
"${PY}" -m pip wheel --no-build-isolation --no-deps --no-index --no-cache-dir \
    --wheel-dir "${WHEELHOUSE}" "${CVC_SOURCE_DIR}"

WHEEL=""
for WHEEL in "${WHEELHOUSE}"/*.whl; do [ -e "${WHEEL}" ] && break; WHEEL=""; done
[ -n "${WHEEL}" ] || { echo "${NAME}: no wheel under ${WHEELHOUSE}" >&2; exit 1; }
# The bundle is published as <upstream_version>+cvc.N; refuse a wheel whose
# version (clients/python/pyproject.toml) disagrees with recipe.yaml.
case "$(basename "${WHEEL}")" in
    txwtf_client-"${CVC_VERSION:?}"-*) echo "${NAME}: built $(basename "${WHEEL}")" ;;
    *) echo "${NAME}: built $(basename "${WHEEL}"), but recipe.yaml says ${CVC_VERSION}" >&2; exit 1 ;;
esac

"${PY}" -m pip install --no-index --no-deps --no-compile --ignore-installed \
    --prefix "${CVC_INSTALL_DIR:?}" "${WHEEL}"

# Import what was staged, against the runtime closure only (no build backend).
SITE="${CVC_INSTALL_DIR}/lib/python${PYMM}/site-packages"
[ -d "${SITE}/txwtf_client" ] || { echo "${NAME}: txwtf_client is not under ${SITE}" >&2; exit 1; }
PYTHONPATH="${SITE}" "${PY}" -c "
import txwtf_client
assert txwtf_client.__version__ == '${CVC_VERSION}', txwtf_client.__version__
assert txwtf_client.HAS_WEBSOCKETS, 'websockets (the ws extra) is not importable'
txwtf_client.TxwtfClient('http://localhost')
print('${NAME}: import OK, txwtf_client', txwtf_client.__version__, 'with websockets')
"
