"""
Dump every thread's stack once a test has run too long, without failing it.

This replaces pytest's ``faulthandler_timeout``, which the unit lane used to
run with (``-o faulthandler_timeout=240``) and which crashed it. faulthandler
writes that dump from its own C watchdog thread, and the watchdog walks every
thread's frames and thread states WITHOUT holding the GIL while those threads
keep running. This suite always has threads coming and going -- aiosqlite runs
each connection on its own thread, and the NullPool engines the tests use open
a fresh connection per session -- and under that churn the walk takes the
process down: sometimes inside the dump itself, sometimes in another thread
shortly after it.

That is what killed the xdist worker in both attempts of CI run 37659914760.
Each time, a federation mesh test had crossed 240s on a loaded runner, the dump
fired, and the worker died with "Fatal Python error: Segmentation fault"
("node down: Not properly terminated"): in attempt 1 in the middle of the
dump's own output, in attempt 2 in the main thread 34s after it. pytest
reported that as a failure of whichever test the worker was running
(test_federation_failover's test_dm_reaches_d_via_c_after_b_down, then
test_federation_multihop's test_encrypted_dm_relayed_a_to_c_via_b). Measured
on the lane's Python 3.10 with the locked greenlet/SQLAlchemy/aiosqlite, on a
busy 8-core box:

    workload                          faulthandler dumps       this dumper
    SQLAlchemy async on aiosqlite     fatal error within ~10s  2539 dumps, no crash
      (dumps every 5ms)               in 3 of 3 runs
    plain aiosqlite thread churn      fatal error in 3 of 3    2585 dumps, no crash
      (dumps every 5ms)               runs
    SQLAlchemy async, one dump/sec    segfault after ~98s      --
    either workload, no dumps         no crash                 --

One crash per ~100 dumps in that once-a-second run; the lane makes several
dumps per run, and in CI two of the six it made took a worker with them.

The dump below does the same job from an ordinary Python thread:
sys._current_frames() hands back strong references to each thread's current
frame, and traceback.format_stack() then reads them while holding the GIL, so
nothing it reads can be freed underneath it. The test keeps running; the dump
is diagnostic only, as faulthandler_timeout's was.

Enable it with the ini option ``stack_dump_timeout`` (seconds; 0, the default,
disables it), e.g. ``pytest -o stack_dump_timeout=240``. The hooks that wire it
up live in tests/conftest.py.
"""

import datetime
import os
import sys
import threading
import traceback
from typing import Optional

import pytest

INI_NAME = "stack_dump_timeout"

_STDERR_FD = pytest.StashKey[int]()


def addini(parser: pytest.Parser) -> None:
    parser.addini(
        INI_NAME,
        "Write every thread's stack to stderr once a test has run this many "
        "seconds, without failing it (0 disables). A GIL-safe stand-in for "
        "faulthandler_timeout, which segfaults this suite: see "
        "tests/stack_dump.py.",
        default="0",
    )


def timeout(config: pytest.Config) -> float:
    return float(config.getini(INI_NAME) or 0)


def _stderr_fileno() -> int:
    # The same lookup pytest's own faulthandler plugin uses: xdist replaces
    # sys.stderr in its workers with an object that has no real descriptor.
    try:
        fileno = sys.stderr.fileno()
        if fileno == -1:
            raise AttributeError()
        return fileno
    except (AttributeError, ValueError):
        assert sys.__stderr__ is not None
        return sys.__stderr__.fileno()


def configure(config: pytest.Config) -> None:
    if float(config.getini("faulthandler_timeout") or 0) > 0:
        config.issue_config_time_warning(
            pytest.PytestConfigWarning(
                "faulthandler_timeout dumps stacks from a thread that does not "
                "hold the GIL, which segfaults this suite's workers; use "
                f"{INI_NAME} instead (see tests/stack_dump.py)"
            ),
            stacklevel=2,
        )
    if timeout(config) > 0:
        # A private copy of the real stderr, so the dump bypasses output
        # capture and still reaches the log if the worker dies afterwards.
        config.stash[_STDERR_FD] = os.dup(_stderr_fileno())


def unconfigure(config: pytest.Config) -> None:
    fd = config.stash.get(_STDERR_FD, None)
    if fd is not None:
        os.close(fd)
        del config.stash[_STDERR_FD]


def format_all_stacks(skip_ident: Optional[int] = None) -> str:
    """Every thread's stack, oldest call first, read under the GIL."""
    names = {t.ident: t.name for t in threading.enumerate()}
    parts = []
    for ident, frame in sys._current_frames().items():
        if ident == skip_ident:
            continue
        parts.append(
            f"\nThread 0x{ident:016x} ({names.get(ident, 'not a threading thread')}),"
            " most recent call last:\n"
        )
        parts.extend(traceback.format_stack(frame))
    return "".join(parts)


def dump_after(seconds: float, done: threading.Event, fd: int, label: str) -> None:
    """Unless ``done`` is set within ``seconds``, write every other thread's
    stack to ``fd``."""
    if done.wait(seconds):
        return
    text = (
        f"\nStill running after {datetime.timedelta(seconds=round(seconds))}: "
        f"{label}\n" + format_all_stacks(skip_ident=threading.get_ident())
    )
    data = text.encode("utf-8", "replace")
    try:
        while data:
            data = data[os.write(fd, data) :]
    except OSError:
        pass


def arm(item: pytest.Item) -> Optional[threading.Event]:
    """Start the dump timer for ``item``; set the returned event to disarm it.
    None when the option is off."""
    seconds = timeout(item.config)
    if seconds <= 0:
        return None
    done = threading.Event()
    threading.Thread(
        target=dump_after,
        args=(seconds, done, item.config.stash[_STDERR_FD], item.nodeid),
        name="txwtf-stack-dump",
        daemon=True,
    ).start()
    return done
