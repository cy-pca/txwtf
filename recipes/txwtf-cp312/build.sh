#!/usr/bin/env bash
# recipes/txwtf-cp312/build.sh -- build txwtf from this repository.
#
# The same steps as cvcpkg's generated from-source Python columns
# (cy-pca/cvcpkg tools/gen_python_recipes.py): build the wheel with the
# prefix's own CPython 3.12, with no build isolation, no index and no
# dependencies, then install it into the empty staging prefix with --no-deps,
# so the bundle holds only txwtf; every dependency is its own cvcpkg package
# (recipe.yaml depends.runtime). Self-contained instead of sourcing
# ../_common/python-wheel.sh, because this recipe lives in the txwtf
# repository, outside cvcpkg's recipe tree. Also ships alembic.ini and the
# migrations under share/txwtf/. test.sh smoke-tests the result.
set -euo pipefail

# The prefix interpreter would search the builder account's user site ahead
# of its own site-packages; keep it out so only the declared closure imports.
export PYTHONNOUSERSITE=1

NAME="${CVC_COMPONENT:-txwtf-cp312}"
PY="${CVC_DEPS_PREFIX:?}/bin/python3.12"
[ -x "${PY}" ] || { echo "${NAME}: interpreter not found: ${PY}" >&2; exit 1; }
SRC="${CVC_SOURCE_DIR:?}"
echo "${NAME}: building ${SRC} with ${PY}"

# The PEP-517 backend (poetry-core) is a depends.build edge, staged into
# CVC_BUILD_PREFIX; --no-build-isolation cannot fetch it, so bridge it in.
if [ -n "${CVC_BUILD_PREFIX:-}" ]; then
    export PYTHONPATH="${CVC_BUILD_PREFIX}/lib/python3.12/site-packages${PYTHONPATH:+:${PYTHONPATH}}"
fi

# Never write into the vendored source tree (it is the live checkout).
WHEELHOUSE="${CVC_BUILD_DIR:-$(mktemp -d)}/wheelhouse"
rm -rf "${WHEELHOUSE}"
mkdir -p "${WHEELHOUSE}"
"${PY}" -m pip wheel --no-build-isolation --no-deps --no-index --no-cache-dir \
    --wheel-dir "${WHEELHOUSE}" "${SRC}"

WHEEL=""
for WHEEL in "${WHEELHOUSE}"/txwtf-*.whl; do [ -e "${WHEEL}" ] && break; WHEEL=""; done
[ -n "${WHEEL}" ] || { echo "${NAME}: no txwtf wheel under ${WHEELHOUSE}" >&2; exit 1; }
# The bundle is published as <upstream_version>+cvc.N; refuse a wheel whose
# version (pyproject.toml) disagrees with recipe.yaml.
case "$(basename "${WHEEL}")" in
    txwtf-"${CVC_VERSION:?}"-*) echo "${NAME}: built $(basename "${WHEEL}")" ;;
    *) echo "${NAME}: built $(basename "${WHEEL}"), but recipe.yaml says ${CVC_VERSION}" >&2; exit 1 ;;
esac

"${PY}" -m pip install --no-index --no-deps --no-compile --ignore-installed \
    --prefix "${CVC_INSTALL_DIR:?}" "${WHEEL}"

# Migrations: alembic.ini finds them through %(here)s, so the pair works from
# anywhere: python -m alembic -c <prefix>/share/txwtf/alembic.ini upgrade head
SHARE="${CVC_INSTALL_DIR}/share/txwtf"
mkdir -p "${SHARE}"
cp "${SRC}/alembic.ini" "${SHARE}/alembic.ini"
grep -q '^script_location = %(here)s/migrations$' "${SHARE}/alembic.ini" \
    || { echo "${NAME}: alembic.ini script_location is not %(here)s/migrations" >&2; exit 1; }
tar -C "${SRC}" --exclude='__pycache__' --exclude='*.pyc' -cf - migrations | tar -C "${SHARE}" -xf -

# The systemd deployment (deploy/systemd/README.md): unit templates and the
# scripts that render them, so a host is set up from this bundle alone.
# arisrvx's entry point and the server document (hosted mode, txwtf.arisrvx).
cp "${SRC}/share/txwtf/arisrvx_main.py" "${SRC}/share/txwtf/server.ari" "${SHARE}/"
mkdir -p "${SHARE}/deploy"
cp "${SRC}"/deploy/systemd/*.service.in "${SRC}"/deploy/systemd/*.timer.in \
    "${SRC}"/deploy/systemd/*.sh "${SRC}/deploy/systemd/README.md" "${SHARE}/deploy/"
chmod 0755 "${SHARE}"/deploy/*.sh
for f in txwtf-backend.service.in txwtf-postgres.service.in txwtf-valkey.service.in \
         txwtf-backup.service.in txwtf-backup.timer.in \
         deploy.sh install-services.sh backup.sh; do
    [ -f "${SHARE}/deploy/${f}" ] || { echo "${NAME}: deploy/systemd/${f} is missing" >&2; exit 1; }
done

SITE="${CVC_INSTALL_DIR}/lib/python3.12/site-packages"
[ -d "${SITE}/txwtf" ] || { echo "${NAME}: txwtf is not under ${SITE}" >&2; exit 1; }
[ -f "${CVC_INSTALL_DIR}/bin/txwtf" ] || { echo "${NAME}: bin/txwtf was not installed" >&2; exit 1; }
echo "${NAME}: staged $(find "${CVC_INSTALL_DIR}" -type f | wc -l) files"
