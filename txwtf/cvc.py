"""
TX.WTF's way into libcvc: pycvc (docs/roadmap/LIBCVC_INTEGRATION.md, section 1, LC0).

TX.WTF runs in one of two modes, and this module hides which:

- **plain** (``python -m txwtf backend``, the tests): pycvc in this interpreter gives
  a private, in-process state tree and state_exec. There is no relay, so nothing is
  live for Ariadne clients.
- **hosted** (``arisrvx --python share/txwtf/arisrvx_main.py``): ``txwtf.arisrvx``
  serves the app on arisrvx's loop and attaches the relay's ``pycvc.ariadne.Host``
  here, so the tree is the relay's and writes go through the Host's queue.

What the rest of TX.WTF uses:

- ``mode()``: ``"plain"`` or ``"hosted"`` (``/health`` reports it);
- ``tree()``: the state tree. Plain, a ``PlainTree`` over a pycvc app of this
  process's own; hosted, the Host. Both read and write the same way (``get``,
  ``set``, ``set_tree``, ``get_tree``, ...), with the same text for each value;
- ``relay()``: the Host, or None in plain mode;
- ``run_dsl(src, policy, natives)``: a state_exec program, run off the event loop.

pycvc is not on PyPI: it ships in a cvcpkg prefix (``pycvc-cp312``), which
``scripts/cvcpkg-pycvc.sh`` installs beside a virtualenv (docs/DEVELOPMENT.md).
It is required, not optional: ``txwtf backend`` and the arisrvx entry point call
``require()`` at startup, so neither starts without it. This module imports it on
first use rather than at import, because loading it (numpy, OpenBLAS, libcvc)
costs about 50 MB a process, and the API's workers and tests that never run a
program shouldn't pay that.
"""

import asyncio
import inspect
import math
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Mapping, Optional

PLAIN = "plain"
HOSTED = "hosted"

_lock = threading.Lock()
_host = None  # the Host txwtf.arisrvx attached (hosted mode), else None
_plain: Optional["PlainTree"] = None  # plain mode's tree, made on first use


def require():
    """pycvc, imported: raises ImportError (naming the package) without it."""
    try:
        import pycvc
    except ImportError as e:
        raise ImportError(
            f"TX.WTF needs pycvc, libcvc's Python bindings ({e}). It ships in a cvcpkg "
            "prefix: see scripts/cvcpkg-pycvc.sh and docs/DEVELOPMENT.md"
        ) from e
    return pycvc


def attach(host) -> None:
    """Make ``host`` (a ``pycvc.ariadne.Host``) TX.WTF's relay: from now on the mode
    is hosted and ``tree()`` is the Host. ``txwtf.arisrvx`` calls this before it makes
    the app. ``attach(None)`` goes back to plain mode (tests)."""
    global _host
    with _lock:
        _host = host


def mode() -> str:
    """``"hosted"`` once a Host is attached, else ``"plain"``."""
    return HOSTED if _host is not None else PLAIN


def relay():
    """The attached ``pycvc.ariadne.Host``, or None in plain mode."""
    return _host


def tree():
    """The state tree: the Host when hosted, else this process's ``PlainTree``."""
    global _plain
    host = _host
    if host is not None:
        return host
    with _lock:
        if _plain is None:
            _plain = PlainTree()
        return _plain


# -- the plain tree -------------------------------------------------------------------


def _text(value) -> str:
    """The text a scalar is kept as, as ``pycvc.ariadne.Host.set`` writes it."""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value) if math.isfinite(value) else str(value)
    if value is None:
        return ""
    raise TypeError(f"txwtf.cvc: a {type(value).__name__} is not a state value")


def _path(key: str) -> str:
    path = key[1:] if isinstance(key, str) and key.startswith("/") else key
    if not isinstance(path, str) or not path.strip("."):
        raise ValueError(f"txwtf.cvc: {key!r} is not a state path")
    return path


def _node_name(key) -> str:
    k = str(key)
    if not k or "." in k or k != k.strip():
        raise ValueError(f"txwtf.cvc: the key {k!r} can't name a node")
    return k


class PlainTree:
    """A pycvc app's state tree, read and written as ``pycvc.ariadne.Host``'s is, so
    code that takes ``tree()`` works the same in either mode. pycvc's tree helpers
    may be called from any thread."""

    def __init__(self, app=None):
        self._p = require()
        self.app = app if app is not None else self._p.make_app()

    def set(self, key: str, value) -> None:
        """Write ``value`` at ``key``: a scalar as its text, a dict or list as a subtree."""
        if isinstance(value, (dict, list, tuple)):
            self.set_tree(key, value)
            return
        self._p.state_set(self.app, _path(key), _text(value))

    def __setitem__(self, key: str, value) -> None:
        self.set(key, value)

    def set_many(self, values: Mapping[str, Any], prefix: str = "") -> None:
        for k, v in values.items():
            self.set(f"{prefix}.{k}" if prefix else k, v)

    def set_tree(self, key: str, value) -> None:
        """Replace the subtree at ``key`` with ``value``: a dict's keys and a list's
        indices name child nodes, a list's node holds its length, and children that
        ``value`` doesn't name are removed."""
        self._write(_path(key), value, 0)

    def _write(self, path: str, value, depth: int) -> None:
        if depth > 64:
            raise ValueError("txwtf.cvc: a tree nested deeper than 64")
        if isinstance(value, dict):
            text, kids = "", [(_node_name(k), v) for k, v in value.items()]
        elif isinstance(value, (list, tuple)):
            text, kids = str(len(value)), [(str(i), v) for i, v in enumerate(value)]
        else:
            text, kids = _text(value), []
        app, p = self.app, self._p
        if not p.state_has(app, path) or p.state_get(app, path) != text:
            p.state_set(app, path, text)
        names = {name for name, _ in kids}
        for old in list(p.state_children(app, path)):
            if old not in names:
                p.state_remove(app, f"{path}.{old}")
        for name, child in kids:
            self._write(f"{path}.{name}", child, depth + 1)

    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """The text at ``key``, or ``default`` when there is no such node."""
        path = _path(key)
        if not self._p.state_has(self.app, path):
            return default
        return self._p.state_get(self.app, path)

    def __getitem__(self, key: str) -> str:
        v = self.get(key)
        if v is None:
            raise KeyError(key)
        return v

    def __contains__(self, key: str) -> bool:
        return self.get(key) is not None

    def get_int(self, key: str, default: int = 0) -> int:
        v = self.get(key)
        try:
            return int(float(v)) if v not in (None, "") else default
        except ValueError:
            return default

    def get_float(self, key: str, default: float = math.nan) -> float:
        v = self.get(key)
        try:
            return float(v) if v not in (None, "") else default
        except ValueError:
            return default

    def get_bool(self, key: str, default: bool = False) -> bool:
        v = (self.get(key) or "").strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off"):
            return False
        return default

    def get_tree(self, key: str):
        """The subtree at ``key`` as Python data, the inverse of ``set_tree``: a node
        whose children are 0..n-1 is a list, other parents are dicts, leaves are their
        text, and a missing node is None."""
        return self._read(_path(key))

    def _read(self, path: str):
        if not self._p.state_has(self.app, path):
            return None
        kids = list(self._p.state_children(self.app, path))
        if not kids:
            return self._p.state_get(self.app, path)
        if all(k.isdigit() for k in kids) and sorted(int(k) for k in kids) == list(
            range(len(kids))
        ):
            return [self._read(f"{path}.{i}") for i in range(len(kids))]
        return {k: self._read(f"{path}.{k}") for k in kids}


# -- state_exec -----------------------------------------------------------------------


@dataclass(frozen=True)
class DslPolicy:
    """What one state_exec program may use. Passing a limit ends the program, and
    ``run_dsl`` raises ``DslLimitError`` naming it.

    - ``max_steps``: evaluator steps (about 2 million a second);
    - ``max_time``: seconds of evaluation, not counting waits on natives or sleeps;
    - ``max_memory``: bytes of the program's heap (its lists, dicts and strings);
    - ``max_wall_time``: seconds from start to finish, waits included. Every native
      and ``sleep`` checks it; pure evaluation is bounded by the three above;
    - ``idle_timeout``: seconds it may wait with nothing pending;
    - ``native_timeout``: seconds one call of a native may take;
    - ``native_concurrency``: calls of the program's natives running at once (the
      ``name-async`` forms can start many);
    - ``max_output``: bytes ``print`` may write;
    - ``max_source``: bytes of program text.

    The limits hold for the whole program because it is one process: every
    intrinsic that starts or reaches another (``spawn``, ``spawn-isolated``,
    ``fork``, ``msg-send``, ``kill``, ...) is refused, as are tree writes and
    locks (``RUN_INTRINSICS`` lists what a program keeps).
    """

    max_steps: int = 10_000_000
    max_time: float = 10.0
    max_memory: int = 64 * 1024 * 1024
    max_wall_time: float = 60.0
    idle_timeout: float = 30.0
    native_timeout: float = 30.0
    native_concurrency: int = 4
    max_output: int = 64 * 1024
    max_source: int = 64 * 1024

    def __post_init__(self):
        if min(self.max_steps, self.max_memory, self.native_concurrency) < 1:
            raise ValueError("DslPolicy: every limit must be positive")
        if min(self.max_time, self.max_wall_time, self.idle_timeout) <= 0:
            raise ValueError("DslPolicy: every limit must be positive")
        if min(self.native_timeout, self.max_output, self.max_source) <= 0:
            raise ValueError("DslPolicy: every limit must be positive")


DEFAULT_POLICY = DslPolicy()

# The exit errors state_exec gives a program its limits stopped, and run_dsl's own.
LIMIT_ERRORS = ("max_steps_exceeded", "time_limit_exceeded", "memory_limit_exceeded")
WALL_TIME_EXCEEDED = "wall_time_exceeded"
OUTPUT_LIMIT_EXCEEDED = "output_limit_exceeded"

# The intrinsics a program keeps: waiting on its own natives' futures, reading its
# own accounting, and reading its private tree. Every other intrinsic, today's and
# any a later libcvc adds, is refused, and so are run_dsl's sleep and print
# replacements' originals. Refused: starting, forking, signalling or listing
# processes; messages; locks; tree writes and watches; scheduler state.
RUN_INTRINSICS = frozenset(
    {
        "await",
        "await-all",
        "budget-usage",
        "memory-limit",
        "memory-usage",
        "message-bytes",
        "message-bytes-limit",
        "message-count",
        "message-limit",
        "self-pid",
        "state-children",
        "state-data-get",
        "state-exists",
        "state-get",
        "state-has-expiry",
        "state-is-expired",
        "state-json",
        "state-root-path",
        "step-count",
        "time-elapsed",
        "time-limit",
        "time-now",
    }
)

# At most this many programs run at once in a process, on threads of their own
# (not the default executor, which the app and, hosted, the relay share). More
# wait their turn; a program's wall time starts when it starts.
MAX_CONCURRENT_RUNS = 4

# The native every program calls first: it puts the policy's limits on the
# program's own process. pycvc's Exec.run takes no limits of its own yet.
_LIMITS_NATIVE = "__txwtf_limits__"

_executor: Optional[ThreadPoolExecutor] = None
_refused: Optional[List[str]] = None


class DslError(Exception):
    """A state_exec program failed: a syntax error, a DSL error it didn't catch, or a
    limit (``DslLimitError``). A native's own exception, uncaught by the program,
    is raised as itself instead (a refused intrinsic's is a ``PermissionError``)."""


class DslLimitError(DslError):
    """The program passed one of its policy's limits; ``limit`` names which."""

    def __init__(self, limit: str):
        super().__init__(limit)
        self.limit = limit


Native = Callable[..., Awaitable[Any]]


def refused_intrinsics() -> List[str]:
    """Every intrinsic a program is refused: all of state_exec's but RUN_INTRINSICS."""
    global _refused
    if _refused is None:
        p = require()
        env = p.builtins.make_default_environment()
        builtins = set(env.bindings)
        ctx = p.intrinsics_context()
        ctx.sched = p.async_scheduler()
        ctx.root = p.State.instance(p.make_app())
        p.register_intrinsics(env, ctx)
        names = set(env.bindings) - builtins
        _refused = sorted(
            n for n in names if "__cls_dict__" not in n and n not in RUN_INTRINSICS
        )
    return _refused


def _runs() -> ThreadPoolExecutor:
    global _executor
    with _lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=MAX_CONCURRENT_RUNS, thread_name_prefix="txwtf-dsl"
            )
        return _executor


def _refuse(name: str):
    def refused(*_args):
        raise PermissionError(f"{name} is not available to TX.WTF programs")

    return refused


class _Run:
    """One program's run: its deadline, its output, and its natives' gate."""

    def __init__(self, policy: DslPolicy, output: Optional[list], gate, loop):
        self.policy = policy
        self.output = output
        self.gate = gate  # an asyncio.Semaphore of the caller's loop
        self.loop = loop  # the caller's loop, where natives run
        self.deadline = 0.0
        self.written = 0
        self.ex = None  # its Exec, and its process once the limits are on
        self.pid = None
        self.stopped: Optional[str] = None  # the limit stop() ended it for

    def stop(self, limit: str):
        """End the program for ``limit``: its next step passes a max_steps of 1, so
        a program that catches the error below can't carry on regardless. Called
        on the pump thread (a native or a coroutine native), where that's allowed."""
        self.stopped = limit
        if self.ex is not None and self.pid is not None:
            self.ex.scheduler().set_max_steps(self.pid, 1)
        raise DslLimitError(limit)

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def check_deadline(self) -> float:
        left = self.remaining()
        if left <= 0:
            self.stop(WALL_TIME_EXCEEDED)
        return left

    def bridge(self, fn: Native):
        """``fn`` as a coroutine for the Exec's own loop: each call waits for a place
        at the gate, then runs ``fn`` on the caller's loop (where TX.WTF's database
        engine and sessions live), within the native timeout and the deadline."""

        async def gated(*args):
            async with self.gate:
                return await fn(*args)

        async def call(*args):
            left = self.check_deadline()
            timeout = min(self.policy.native_timeout, left)
            fut = asyncio.run_coroutine_threadsafe(gated(*args), self.loop)
            try:
                return await asyncio.wait_for(asyncio.wrap_future(fut), timeout)
            except asyncio.TimeoutError:
                if self.remaining() <= 0:
                    self.stop(WALL_TIME_EXCEEDED)
                raise
            finally:
                fut.cancel()  # a call that timed out stops on the caller's loop too

        return call

    async def sleep(self, seconds=0):
        """``(sleep seconds)``, within the deadline."""
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise TypeError("sleep takes a number of seconds")
        left = self.check_deadline()
        if seconds > left:
            await asyncio.sleep(left)
            self.stop(WALL_TIME_EXCEEDED)
        await asyncio.sleep(max(0.0, seconds))
        return None

    def print(self, *args):
        """``(print ...)``: into ``output``, within ``max_output`` bytes."""
        p = require()
        line = " ".join(a if isinstance(a, str) else p.to_string(a) for a in args)
        self.written += len(line.encode()) + 1
        if self.written > self.policy.max_output:
            self.stop(OUTPUT_LIMIT_EXCEEDED)
        if self.output is not None:
            self.output.append(line)
        return None


def _run(src: str, run: _Run, natives) -> str:
    """One program on a fresh Exec over a fresh, private app tree: it has no access
    to server state, and nothing carries over from one run to the next."""
    p = require()
    policy = run.policy
    run.deadline = time.monotonic() + policy.max_wall_time
    app = p.make_app()
    ex = run.ex = p.Exec(app, idle_timeout=policy.idle_timeout)

    def limits():
        if run.pid is not None:  # only the program's first call changes anything
            return None
        sched = ex.scheduler()
        pid = sched.current_pid()
        sched.set_max_steps(pid, policy.max_steps)
        sched.set_max_time(pid, policy.max_time)
        sched.set_max_memory(pid, policy.max_memory)
        run.pid = pid
        return None

    ex.register_fn(_LIMITS_NATIVE, limits)
    for name in refused_intrinsics():
        ex.register_fn(name, _refuse(name))
    ex.register_async_coro("sleep", run.sleep)
    ex.register_fn("print", run.print)
    for name, fn in natives.items():
        ex.register_async_coro(name, run.bridge(fn))
    # The limits go on first, inside the program's own process. The source follows
    # on the same line, so a syntax error's line number is the program's own, and a
    # closing paren of the program's can't end it before the limits are set.
    wrapped = f"(begin ({_LIMITS_NATIVE}) {src}\n)"
    try:
        return ex.run(wrapped)
    except p.parse_error as e:
        raise DslError(f"syntax error: {e}") from e
    except p.dsl_error as e:
        raise DslError(str(e)) from e
    except DslError:
        raise
    except RuntimeError as e:
        if run.stopped is not None:  # stop() set the max_steps that ended it
            raise DslLimitError(run.stopped) from e
        if str(e) in LIMIT_ERRORS:
            raise DslLimitError(str(e)) from e
        raise DslError(str(e)) from e


async def run_dsl(
    src: str,
    policy: Optional[DslPolicy] = None,
    natives: Optional[Dict[str, Native]] = None,
    output: Optional[list] = None,
) -> str:
    """Run the state_exec program ``src`` under ``policy`` and return its result as
    the DSL prints it (a string as itself, nil as ``""``).

    - It runs on one of ``MAX_CONCURRENT_RUNS`` threads of its own, so the event
      loop, and in hosted mode the relay, never waits on it.
    - ``natives`` maps DSL function names to ``async def`` functions. A program's
      ``(name args...)`` calls one on this event loop and waits for it, so natives
      use TX.WTF's database as the API does; ``(name-async args...)`` returns a
      future for ``await``. A native's exception is a ``PythonError`` the program
      can catch; uncaught, it is raised here as itself.
    - ``(print ...)`` appends a line to ``output``, if given.
    - It can't be cancelled from outside once started (pycvc's Exec has no cancel
      yet), so every wait it can make is bounded: natives and ``sleep`` by
      ``max_wall_time``, waiting with nothing pending by ``idle_timeout``.
    """
    if not isinstance(src, str):
        raise TypeError("run_dsl: src must be a str")
    policy = policy or DEFAULT_POLICY
    if len(src.encode()) > policy.max_source:
        raise DslError(f"the program is longer than {policy.max_source} bytes")
    natives = dict(natives or {})
    for name, fn in natives.items():
        if not inspect.iscoroutinefunction(fn):
            raise TypeError(f"run_dsl: native {name!r} must be an async function")
    loop = asyncio.get_running_loop()
    run = _Run(policy, output, asyncio.Semaphore(policy.native_concurrency), loop)
    return await loop.run_in_executor(_runs(), _run, src, run, natives)
