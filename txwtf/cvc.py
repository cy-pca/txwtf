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
The import below is deliberately unconditional: pycvc is how TX.WTF reaches
libcvc, so an interpreter without it can't run TX.WTF.
"""

import asyncio
import inspect
import math
import threading
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, Mapping, Optional

import pycvc

PLAIN = "plain"
HOSTED = "hosted"

_lock = threading.Lock()
_host = None  # the Host txwtf.arisrvx attached (hosted mode), else None
_plain: Optional["PlainTree"] = None  # plain mode's tree, made on first use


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
        self.app = app if app is not None else pycvc.make_app()

    def set(self, key: str, value) -> None:
        """Write ``value`` at ``key``: a scalar as its text, a dict or list as a subtree."""
        if isinstance(value, (dict, list, tuple)):
            self.set_tree(key, value)
            return
        pycvc.state_set(self.app, _path(key), _text(value))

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
        app = self.app
        if not pycvc.state_has(app, path) or pycvc.state_get(app, path) != text:
            pycvc.state_set(app, path, text)
        names = {name for name, _ in kids}
        for old in list(pycvc.state_children(app, path)):
            if old not in names:
                pycvc.state_remove(app, f"{path}.{old}")
        for name, child in kids:
            self._write(f"{path}.{name}", child, depth + 1)

    def get(self, key: str, default: Optional[str] = None) -> Optional[str]:
        """The text at ``key``, or ``default`` when there is no such node."""
        path = _path(key)
        if not pycvc.state_has(self.app, path):
            return default
        return pycvc.state_get(self.app, path)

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
        if not pycvc.state_has(self.app, path):
            return None
        kids = list(pycvc.state_children(self.app, path))
        if not kids:
            return pycvc.state_get(self.app, path)
        if all(k.isdigit() for k in kids) and sorted(int(k) for k in kids) == list(
            range(len(kids))
        ):
            return [self._read(f"{path}.{i}") for i in range(len(kids))]
        return {k: self._read(f"{path}.{k}") for k in kids}


# -- state_exec -----------------------------------------------------------------------


@dataclass(frozen=True)
class DslPolicy:
    """What one state_exec program may use. Each limit kills the program when it is
    passed, and ``run_dsl`` raises ``DslLimitError`` naming it.

    - ``max_steps``: evaluator steps (about 2 million a second);
    - ``max_time``: seconds while it runs (not while it waits on a native);
    - ``max_memory``: bytes of its heap (its lists, dicts and strings);
    - ``idle_timeout``: seconds it may wait with nothing pending before it is killed;
    - ``native_timeout``: seconds one call of a native may take.
    """

    max_steps: int = 10_000_000
    max_time: float = 10.0
    max_memory: int = 64 * 1024 * 1024
    idle_timeout: float = 30.0
    native_timeout: float = 30.0

    def __post_init__(self):
        if self.max_steps <= 0 or self.max_time <= 0 or self.max_memory <= 0:
            raise ValueError("DslPolicy: every limit must be positive")


DEFAULT_POLICY = DslPolicy()

# The exit errors state_exec gives a program its limits stopped.
LIMIT_ERRORS = ("max_steps_exceeded", "time_limit_exceeded", "memory_limit_exceeded")

# The one native every program calls first: it puts the policy's limits on the
# program's own process. pycvc's Exec.run takes no limits of its own yet.
_LIMITS_NATIVE = "__txwtf_limits__"


class DslError(Exception):
    """A state_exec program failed: a syntax error, a DSL error it didn't catch, or a
    limit (``DslLimitError``). A native's own exception, uncaught by the program,
    is raised as itself instead."""


class DslLimitError(DslError):
    """The program passed one of its policy's limits; ``limit`` names which."""

    def __init__(self, limit: str):
        super().__init__(limit)
        self.limit = limit


Native = Callable[..., Awaitable[Any]]


def _bridge(fn: Native, loop: asyncio.AbstractEventLoop, timeout: float):
    """``fn`` as a coroutine for the Exec's own loop: each call runs ``fn`` on
    ``loop`` (where TX.WTF's database engine and sessions live) and waits for it."""

    async def call(*args):
        fut = asyncio.run_coroutine_threadsafe(fn(*args), loop)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), timeout)
        finally:
            fut.cancel()  # a call that timed out stops on the main loop too

    return call


def _run(src: str, policy: DslPolicy, natives, loop) -> str:
    """One program on a fresh Exec over a fresh app: its tree is its own (the chroot;
    it sees nothing of TX.WTF's), and nothing carries over from one run to the next."""
    app = pycvc.make_app()
    ex = pycvc.Exec(app, idle_timeout=policy.idle_timeout)
    applied = []

    def limits():
        if applied:  # only the program's first call; a later one changes nothing
            return None
        sched = ex.scheduler()
        pid = sched.current_pid()
        sched.set_max_steps(pid, policy.max_steps)
        sched.set_max_time(pid, policy.max_time)
        sched.set_max_memory(pid, policy.max_memory)
        applied.append(pid)
        return None

    ex.register_fn(_LIMITS_NATIVE, limits)
    for name, fn in (natives or {}).items():
        ex.register_async_coro(name, _bridge(fn, loop, policy.native_timeout))
    # The limits go on first, inside the program's own process. The source follows
    # on the same line, so a syntax error's line number is the program's own, and a
    # closing paren of the program's can't end it before the limits are set.
    wrapped = f"(begin ({_LIMITS_NATIVE}) {src}\n)"
    try:
        return ex.run(wrapped)
    except pycvc.parse_error as e:
        raise DslError(f"syntax error: {e}") from e
    except pycvc.dsl_error as e:
        raise DslError(str(e)) from e
    except RuntimeError as e:
        if str(e) in LIMIT_ERRORS:
            raise DslLimitError(str(e)) from e
        raise DslError(str(e)) from e


async def run_dsl(
    src: str,
    policy: Optional[DslPolicy] = None,
    natives: Optional[Dict[str, Native]] = None,
) -> str:
    """Run the state_exec program ``src`` under ``policy`` and return its result as
    the DSL prints it (a string as itself, nil as ``""``).

    It runs on a worker thread (``asyncio.to_thread``), so the event loop, and in
    hosted mode the relay, never waits on it. ``natives`` maps DSL function names to
    ``async def`` functions: a program's ``(name args...)`` calls one on this event
    loop and waits for it, so natives use TX.WTF's database as the API does. A
    native's exception is a ``PythonError`` the program can catch; uncaught, it is
    raised here as itself.
    """
    if not isinstance(src, str):
        raise TypeError("run_dsl: src must be a str")
    for name, fn in (natives or {}).items():
        if not inspect.iscoroutinefunction(fn):
            raise TypeError(f"run_dsl: native {name!r} must be an async function")
    loop = asyncio.get_running_loop()
    return await asyncio.to_thread(
        _run, src, policy or DEFAULT_POLICY, dict(natives or {}), loop
    )
