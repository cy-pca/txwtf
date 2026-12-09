"""
TX.WTF in arisrvx: the backend served on the relay's loop (hosted mode;
docs/roadmap/LIBCVC_INTEGRATION.md, sections 1 and 5).

arisrvx is libcvc's relay with CPython inside. It runs a Python program beside the
relay, on one asyncio loop, through the stub this package installs::

    arisrvx --python share/txwtf/arisrvx_main.py --doc share/txwtf/server.ari \\
        [relay flags: --state-listen, --ws-listen, ...]

``main()`` adopts the relay's ``pycvc.ariadne.Host`` and attaches it to
``txwtf.cvc``, so the mode is hosted and ``txwtf.cvc.tree()`` is the relay's tree.
Then it runs ``txwtf backend`` as usual, configured by the same ``TXWTF_*``
variables (``txwtf backend --help`` names each one): arisrvx passes its program
no arguments, so everything comes from the environment. Hosted, the backend
serves its app with ``pycvc.ariadne.serve_asgi`` on the Host's loop instead of
``uvicorn.run``, and runs the Host until SIGTERM. The relay's tree gets
``txwtf.version``, which ``server.ari`` publishes.

Under plain python, ``python -m txwtf.arisrvx`` does the same on a standalone Host:
pycvc's own tree and loop, with no relay.

There is one process and one loop. A handler that blocks the loop stalls the
relay too, so CPU work goes through ``asyncio.to_thread`` (``txwtf.cvc.run_dsl``
does), and arisrvx's ``--script-slow-ms`` logs a handler that held it.
"""

import sys
from typing import Optional, Sequence

import click

import txwtf.cvc
from txwtf.version import version


def adopt_host():
    """The program's Host: arisrvx's, or under plain python a standalone one."""
    from pycvc.ariadne import Host, current_host

    return current_host() or Host()


def serve(app, host: str, port: int) -> int:
    """Serve ``app`` at ``host``:``port`` on the attached Host's loop until the Host
    stops (SIGTERM, SIGINT, ``host.stop()``); returns its exit status."""
    from pycvc.ariadne import serve_asgi

    relay = txwtf.cvc.relay()
    if relay is None:
        raise RuntimeError("txwtf.arisrvx.serve: no Host attached (txwtf.cvc.attach)")
    serve_asgi(app, host=host, port=port)
    return relay.run()


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Run ``txwtf backend`` hosted on this program's Host; returns the exit status.
    ``argv`` is more ``backend`` options (none under arisrvx)."""
    relay = adopt_host()
    txwtf.cvc.attach(relay)
    txwtf.cvc.tree().set("txwtf.version", version)

    from txwtf.__main__ import root

    try:
        status = root.main(
            args=["backend", *(argv or [])],
            prog_name="txwtf",
            standalone_mode=False,
        )
    except click.ClickException as e:
        e.show()
        return e.exit_code
    except click.exceptions.Exit as e:  # --help
        return e.exit_code
    return status or 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
