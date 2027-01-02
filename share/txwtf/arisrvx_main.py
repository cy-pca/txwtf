"""arisrvx's entry point for TX.WTF (docs/roadmap/LIBCVC_INTEGRATION.md, section 1):

    arisrvx --python share/txwtf/arisrvx_main.py --doc share/txwtf/server.ari [relay flags]

arisrvx runs a script by path (``--python`` takes no ``-m``) and passes it no
arguments, so this stub only finds the txwtf package and runs
``txwtf.arisrvx.main()``. Installed, txwtf is in the prefix's site-packages,
which arisrvx's interpreter already has; in a source checkout it is two
directories up from here.
"""

import os
import sys

_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if (
    os.path.isfile(os.path.join(_root, "txwtf", "__init__.py"))
    and _root not in sys.path
):
    sys.path.insert(0, _root)

from txwtf.arisrvx import main  # noqa: E402

# A non-zero status stops the program with it. On success the program just ends:
# arisrvx then reports its own status (a SystemExit would skip `arisrvx check`'s report).
status = main()
if status:
    raise SystemExit(status)
