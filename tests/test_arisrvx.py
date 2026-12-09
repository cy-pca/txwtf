"""
TX.WTF hosted (txwtf.arisrvx; docs/roadmap/LIBCVC_INTEGRATION.md, LC0): the backend
on a pycvc.ariadne Host, tested in-process under pycvc.ariadne.testing.ServerHarness
(arisrvx's side of a program, with no arisrvx), then end to end in a subprocess:
the stub under plain python, and under arisrvx itself when one is at hand.

    TXWTF_TEST_ARISRVX=PATH     the arisrvx to run (default: arisrvx on PATH)
    TXWTF_REQUIRE_ARISRVX=1     fail instead of skipping when there is none
"""

import asyncio
import os
import shutil
import signal
import socket
import subprocess
import sys
import sysconfig
import time
from pathlib import Path

import httpx
import pytest

import txwtf.arisrvx
import txwtf.cvc
from txwtf.version import version

ROOT = Path(__file__).resolve().parents[1]
STUB = ROOT / "share" / "txwtf" / "arisrvx_main.py"
DOC = ROOT / "share" / "txwtf" / "server.ari"


@pytest.fixture(scope="module")
def hosted():
    """``txwtf.arisrvx.main()`` on this process's one Host, as arisrvx runs it, with
    the serving step recorded instead of run (it would run the loop until SIGTERM).
    Yields (host, harness, served) where served is the backend's (app, host, port)."""
    from pycvc.ariadne.testing import ServerHarness

    served = {}

    def fake_serve(app, host, port):
        served.update(app=app, host=host, port=port)
        return 0

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(txwtf.arisrvx, "serve", fake_serve)
        mp.setenv("TXWTF_BACKEND_HOSTNAME", "127.0.0.1")
        mp.setenv("TXWTF_BACKEND_PORT", "18086")
        mp.setenv("LOG_FILE", "")  # no second stdout handler on the root logger
        assert txwtf.arisrvx.main() == 0
    host = txwtf.cvc.relay()
    harness = ServerHarness(host, publish=["txwtf"])
    try:
        yield host, harness, served
    finally:
        harness.close()
        txwtf.cvc.attach(None)
        asyncio.set_event_loop(None)  # the Host's, which it set as this thread's


def test_main_attaches_the_host(hosted):
    host, _, _ = hosted
    assert txwtf.cvc.mode() == "hosted"
    assert txwtf.cvc.relay() is host
    assert txwtf.cvc.tree() is host


def test_main_runs_the_backend_on_its_configured_address(hosted):
    _, _, served = hosted
    assert type(served["app"]).__name__ == "FastAPI"
    assert (served["host"], served["port"]) == ("127.0.0.1", 18086)


def test_health_reports_hosted(hosted):
    host, _, served = hosted

    async def get():
        transport = httpx.ASGITransport(app=served["app"])
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.get("/health")

    resp = host.loop.run_until_complete(get())  # on the Host's loop, as hosted
    assert resp.status_code == 200
    assert resp.json() == {"status": "healthy", "mode": "hosted"}


def test_clients_read_the_published_txwtf_namespace(hosted):
    host, harness, _ = hosted
    alice = harness.connect()
    # main() wrote txwtf.version through txwtf.cvc.tree(), which is the Host.
    assert alice.get("txwtf.version") == version
    txwtf.cvc.tree().set("txwtf.status", "up")
    assert alice.get("txwtf.status") == "up"
    # The server document publishes txwtf, and only txwtf.
    host.set("elsewhere.secret", "x")
    assert host.get("elsewhere.secret") == "x"
    assert alice.get("elsewhere.secret") is None


def test_serve_needs_an_attached_host():
    relay = txwtf.cvc.relay()
    txwtf.cvc.attach(None)
    try:
        with pytest.raises(RuntimeError, match="no Host attached"):
            txwtf.arisrvx.serve(object(), "127.0.0.1", 1)
    finally:
        txwtf.cvc.attach(relay)


# -- end to end ------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _env(tmp_path, port: int) -> dict:
    env = dict(os.environ)
    paths = [
        str(ROOT),
        str(ROOT / "clients" / "python"),
        sysconfig.get_paths()["purelib"],
    ]
    env.update(
        PYTHONPATH=os.pathsep.join(paths + [env.get("PYTHONPATH", "")]),
        TXWTF_BACKEND_HOSTNAME="127.0.0.1",
        TXWTF_BACKEND_PORT=str(port),
        TXWTF_DB_URL=f"sqlite+aiosqlite:///{tmp_path / 'txwtf.db'}",
        TXWTF_API_DB_URL=f"sqlite+aiosqlite:///{tmp_path / 'txwtf.db'}",
        TXWTF_STORAGE_PATH=str(tmp_path / "uploads"),
    )
    return env


def _serve_then_stop(cmd, env, port, log: Path) -> dict:
    """Start ``cmd``, wait for /health, SIGTERM it; its /health answer. It must stop
    with status 0 within 60 s."""
    with open(log, "wb") as out:
        proc = subprocess.Popen(cmd, env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        body = None
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and proc.poll() is None:
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=2)
                if r.status_code == 200:
                    body = r.json()
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.5)
        assert body is not None, f"no /health from {cmd[0]}:\n{log.read_text()[-4000:]}"
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=60) == 0, log.read_text()[-4000:]
        assert "Traceback" not in log.read_text(), log.read_text()[-4000:]
        return body
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


@pytest.mark.timeout(240)
def test_the_stub_serves_hosted_under_plain_python(tmp_path):
    """No arisrvx: the stub's Host is a standalone one (pycvc's tree and loop)."""
    port = _free_port()
    body = _serve_then_stop(
        [sys.executable, str(STUB)], _env(tmp_path, port), port, tmp_path / "log"
    )
    assert body == {"status": "healthy", "mode": "hosted"}


def _arisrvx():
    path = os.environ.get("TXWTF_TEST_ARISRVX") or shutil.which("arisrvx")
    if not path:
        if os.environ.get("TXWTF_REQUIRE_ARISRVX") == "1":
            pytest.fail("no arisrvx (TXWTF_TEST_ARISRVX, or arisrvx on PATH)")
        pytest.skip("no arisrvx (TXWTF_TEST_ARISRVX, or arisrvx on PATH)")
    return path


@pytest.mark.timeout(240)
def test_arisrvx_runs_txwtf(tmp_path):
    """The deploy's command: arisrvx runs the stub beside the relay, which publishes
    the txwtf namespace."""
    arisrvx = _arisrvx()
    port = _free_port()
    relay = [_free_port() for _ in range(3)]
    log = tmp_path / "log"
    cmd = [
        arisrvx,
        "--python",
        str(STUB),
        "--doc",
        str(DOC),
        "--state-listen",
        f"127.0.0.1:{relay[0]}",
        "--media-listen",
        f"127.0.0.1:{relay[1]}",
        "--ws-listen",
        f"127.0.0.1:{relay[2]}",
        "--shutdown-timeout",
        "5",
    ]
    body = _serve_then_stop(cmd, _env(tmp_path, port), port, log)
    assert body == {"status": "healthy", "mode": "hosted"}
    assert "publishes txwtf" in log.read_text()
