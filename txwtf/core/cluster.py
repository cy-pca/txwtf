"""
Cluster coordination primitives for intra-domain (Part I) scaling.

This module provides the building blocks that let a *cluster* of identical,
stateless TX.WTF app nodes cooperate safely:

- **Node identity** — a stable per-process ``node_id``.
- **Distributed locks** — Redis ``SET key token NX PX ttl`` mutual exclusion
  for critical sections, with compare-and-set renew/release.
- **Leader election** — a ``LeaderLease`` so exactly one node at a time owns a
  named responsibility (running the singleton background jobs, reconciliation
  sweeps, GC, etc.).
- **``singleton_task``** — a small async context manager that acquires a lease,
  keeps it renewed in the background, and releases it on exit.

Everything **degrades gracefully to single-node behavior.** When clustering is
not enabled (no Redis client wired), a :class:`LeaderLease` always reports
itself as leader so a standalone deployment keeps running every background job,
and :class:`DistributedLock` falls back to an in-process ``asyncio.Lock`` keyed
by name (which is all a single node needs).

Cluster mode is opt-in via ``TXWTF_CLUSTER_MODE=1`` (or by passing
``enabled=True`` to :func:`init_cluster`); the default is disabled so existing
single-node deployments and the test-suite behave exactly as before.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from contextlib import asynccontextmanager
from typing import Dict, Optional

logger = logging.getLogger(__name__)


def _env_float(name: str, default: float) -> float:
    """Read a float from the environment, falling back on empty/invalid input."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        logger.warning("Invalid %s=%r; using default %s", name, raw, default)
        return default


# =============================================================================
# Node identity
# =============================================================================

_NODE_ID: Optional[str] = None


def get_node_id() -> str:
    """Return this process's stable node id.

    Honors ``TXWTF_NODE_ID`` when set (useful for pinning a name in a
    deployment); otherwise derives a stable-per-process id from the hostname,
    pid, and a short random suffix.
    """
    global _NODE_ID
    if _NODE_ID is None:
        env = os.environ.get("TXWTF_NODE_ID", "").strip()
        if env:
            _NODE_ID = env
        else:
            host = socket.gethostname() or "node"
            _NODE_ID = f"{host}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    return _NODE_ID


# =============================================================================
# Lua: compare-and-set release / extend (safe unlock)
# =============================================================================

# Only delete the key if we still own it (token matches). Prevents a slow
# holder from releasing a lock another node has since acquired.
_RELEASE_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
else
    return 0
end
"""

# Only extend the TTL if we still own it.
_EXTEND_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('pexpire', KEYS[1], ARGV[2])
else
    return 0
end
"""


# =============================================================================
# In-process lock fallback (single-node / no Redis)
# =============================================================================

_LOCAL_LOCKS: Dict[str, asyncio.Lock] = {}


def _local_lock(name: str) -> asyncio.Lock:
    lock = _LOCAL_LOCKS.get(name)
    if lock is None:
        lock = asyncio.Lock()
        _LOCAL_LOCKS[name] = lock
    return lock


# =============================================================================
# Cluster coordinator (singleton) — owns the shared Redis client
# =============================================================================


class ClusterCoordinator:
    """Holds cluster-wide state: node id and (when enabled) a Redis client.

    When ``enabled`` is False, or no usable Redis client could be created, the
    coordinator operates in **single-node mode**: ``redis`` is ``None`` and all
    consumers fall back to local/always-leader behavior.
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        redis_url: Optional[str] = None,
        node_id: Optional[str] = None,
    ) -> None:
        self._enabled = bool(enabled)
        self._redis_url = redis_url
        self._node_id = node_id or get_node_id()
        self._redis = None  # redis.asyncio.Redis when connected

    @property
    def enabled(self) -> bool:
        """True only when cluster mode is on AND Redis is connected."""
        return self._enabled and self._redis is not None

    @property
    def node_id(self) -> str:
        return self._node_id

    @property
    def redis(self):
        """The shared Redis client, or ``None`` in single-node mode."""
        return self._redis

    async def connect(self) -> None:
        if not self._enabled:
            logger.info("Cluster mode disabled; running single-node")
            return
        if self._redis is not None:
            return
        url = self._redis_url or "redis://localhost:6379"
        # Bound how long a startup can block on an unreachable Redis. Without
        # these, aioredis.from_url() uses no connect timeout and ping() no read
        # timeout, so a black-holed host (packets dropped, not refused) hangs
        # app startup for the OS connect timeout -- minutes -- despite the
        # "fail fast" intent below. Env-tunable for deployments with slow links.
        connect_timeout = _env_float("TXWTF_REDIS_CONNECT_TIMEOUT", 5.0)
        socket_timeout = _env_float("TXWTF_REDIS_SOCKET_TIMEOUT", 5.0)
        client = None
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=connect_timeout,
                socket_timeout=socket_timeout,
            )
            # Fail fast if Redis is not reachable so we degrade to single-node
            # rather than blocking every lock/lease call. The socket timeouts
            # above bound connect + read; wait_for is an outer ceiling that also
            # covers a hang in name resolution (getaddrinfo), which the socket
            # timeouts do not cover.
            await asyncio.wait_for(
                client.ping(), timeout=connect_timeout + socket_timeout
            )
            self._redis = client
            logger.info("Cluster mode enabled: node=%s redis=%s", self._node_id, url)
        except Exception as exc:  # pragma: no cover - env dependent
            logger.warning(
                "Cluster mode requested but Redis unavailable (%s); "
                "falling back to single-node behavior",
                exc,
            )
            self._redis = None
            # A client that never became usable still holds a connection pool;
            # close it so a flapping Redis does not leak a pool per attempt.
            if client is not None:
                try:
                    aclose = getattr(client, "aclose", None)
                    if aclose is not None:
                        await aclose()
                    else:  # pragma: no cover - older redis
                        await client.close()
                except Exception:  # pragma: no cover
                    pass

    async def close(self) -> None:
        if self._redis is not None:
            try:
                aclose = getattr(self._redis, "aclose", None)
                if aclose is not None:
                    await aclose()
                else:  # pragma: no cover - older redis
                    await self._redis.close()
            except Exception:  # pragma: no cover
                pass
            self._redis = None


_coordinator: Optional[ClusterCoordinator] = None


async def init_cluster(
    *,
    redis_url: Optional[str] = None,
    enabled: Optional[bool] = None,
) -> ClusterCoordinator:
    """Initialize the process-global cluster coordinator.

    ``enabled`` defaults to the ``TXWTF_CLUSTER_MODE`` env var (``1``/``true``).
    """
    global _coordinator
    if enabled is None:
        enabled = os.environ.get("TXWTF_CLUSTER_MODE", "").strip().lower() in (
            "1",
            "true",
            "yes",
            "on",
        )
    _coordinator = ClusterCoordinator(
        enabled=enabled, redis_url=redis_url, node_id=get_node_id()
    )
    await _coordinator.connect()
    return _coordinator


async def shutdown_cluster() -> None:
    """Tear down the process-global coordinator."""
    global _coordinator
    if _coordinator is not None:
        await _coordinator.close()
        _coordinator = None


def get_cluster() -> ClusterCoordinator:
    """Return the current coordinator, or a disabled default if uninitialized."""
    global _coordinator
    if _coordinator is None:
        _coordinator = ClusterCoordinator(enabled=False)
    return _coordinator


# =============================================================================
# Distributed lock
# =============================================================================


class DistributedLock:
    """A best-effort distributed mutex backed by Redis ``SET NX PX``.

    Falls back to an in-process ``asyncio.Lock`` (keyed by name) when no Redis
    client is available — correct for a single node, and a harmless no-op mutual
    exclusion within one process for tests.
    """

    KEY_PREFIX = "txwtf:lock:"

    def __init__(
        self,
        name: str,
        *,
        ttl_seconds: float = 30.0,
        redis_client=None,
        token: Optional[str] = None,
    ) -> None:
        self.name = name
        self.ttl_ms = int(ttl_seconds * 1000)
        self._redis = redis_client
        self._token = token or f"{get_node_id()}:{uuid.uuid4().hex}"
        self._key = f"{self.KEY_PREFIX}{name}"
        self._held = False
        self._local_held = False

    @property
    def locked(self) -> bool:
        return self._held

    @property
    def token(self) -> str:
        return self._token

    async def acquire(
        self, *, blocking: bool = False, timeout: Optional[float] = None
    ) -> bool:
        """Try to acquire the lock. Returns True on success.

        With ``blocking=True`` retries until acquired or ``timeout`` elapses.
        """
        if self._redis is None:
            # Single-process fallback.
            lock = _local_lock(self.name)
            if blocking:
                try:
                    await asyncio.wait_for(lock.acquire(), timeout=timeout)
                except asyncio.TimeoutError:
                    return False
                self._local_held = True
                self._held = True
                return True
            if lock.locked():
                return False
            await lock.acquire()
            self._local_held = True
            self._held = True
            return True

        deadline = None
        if blocking and timeout is not None:
            loop = asyncio.get_event_loop()
            deadline = loop.time() + timeout
        while True:
            ok = await self._redis.set(self._key, self._token, nx=True, px=self.ttl_ms)
            if ok:
                self._held = True
                return True
            if not blocking:
                return False
            if deadline is not None and asyncio.get_event_loop().time() >= deadline:
                return False
            await asyncio.sleep(0.1)

    async def renew(self) -> bool:
        """Extend the TTL iff we still own the lock."""
        if not self._held:
            return False
        if self._redis is None:
            return self._local_held
        res = await self._redis.eval(
            _EXTEND_LUA, 1, self._key, self._token, str(self.ttl_ms)
        )
        held = bool(res)
        self._held = held
        return held

    async def release(self) -> bool:
        """Release the lock iff we still own it."""
        if not self._held:
            return False
        if self._redis is None:
            if self._local_held:
                _local_lock(self.name).release()
                self._local_held = False
            self._held = False
            return True
        res = await self._redis.eval(_RELEASE_LUA, 1, self._key, self._token)
        self._held = False
        return bool(res)

    async def __aenter__(self) -> "DistributedLock":
        await self.acquire(blocking=True)
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.release()


# =============================================================================
# Leader election
# =============================================================================


class LeaderLease:
    """At-most-one leader per ``name`` across the cluster.

    A background renewal loop keeps the lease alive with a short TTL so a dead
    leader is superseded within ~``ttl_seconds`` regardless of how infrequently
    the guarded work runs. Consumers check the cheap :attr:`is_leader` flag.

    In single-node mode (no Redis) the lease reports itself leader immediately
    and forever, so every background job keeps running on a standalone node.
    """

    KEY_PREFIX = "txwtf:leader:"

    def __init__(
        self,
        name: str,
        *,
        ttl_seconds: float = 15.0,
        renew_interval: Optional[float] = None,
        redis_client=None,
        node_id: Optional[str] = None,
    ) -> None:
        self.name = name
        self.ttl_ms = int(ttl_seconds * 1000)
        self.renew_interval = renew_interval or max(ttl_seconds / 3.0, 1.0)
        self._redis = redis_client
        self._node_id = node_id or get_node_id()
        self._key = f"{self.KEY_PREFIX}{name}"
        # Single-node (no Redis) => always leader.
        self._is_leader = self._redis is None
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    @property
    def is_leader(self) -> bool:
        return self._is_leader

    @property
    def node_id(self) -> str:
        return self._node_id

    async def _tick(self) -> bool:
        """One acquire-or-renew attempt. Updates and returns leadership."""
        if self._redis is None:
            self._is_leader = True
            return True
        try:
            if self._is_leader:
                # Extend our existing lease; if we lost it, re-acquire.
                extended = await self._redis.eval(
                    _EXTEND_LUA, 1, self._key, self._node_id, str(self.ttl_ms)
                )
                if extended:
                    return True
            ok = await self._redis.set(
                self._key, self._node_id, nx=True, px=self.ttl_ms
            )
            self._is_leader = bool(ok)
        except Exception as exc:  # pragma: no cover - env dependent
            # On Redis errors, do not claim leadership.
            logger.warning("LeaderLease %s tick failed: %s", self.name, exc)
            self._is_leader = False
        return self._is_leader

    async def acquire(self) -> bool:
        """Attempt to become (or stay) leader once, returning leadership."""
        return await self._tick()

    async def _renew_loop(self) -> None:
        while not self._stop.is_set():
            await self._tick()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.renew_interval)
            except asyncio.TimeoutError:
                continue

    async def start(self) -> None:
        """Begin the renewal loop (no-op / immediate-leader in single-node)."""
        if self._redis is None:
            self._is_leader = True
            return
        if self._task is not None:
            return
        self._stop.clear()
        await self._tick()
        self._task = asyncio.create_task(self._renew_loop())

    async def stop(self) -> None:
        """Stop renewing and release leadership."""
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None
        if self._redis is not None and self._is_leader:
            try:
                await self._redis.eval(_RELEASE_LUA, 1, self._key, self._node_id)
            except Exception:  # pragma: no cover
                pass
        self._is_leader = False


@asynccontextmanager
async def singleton_task(
    name: str,
    *,
    ttl_seconds: float = 15.0,
    redis_client=None,
):
    """Async context manager yielding a started :class:`LeaderLease`.

    Usage::

        async with singleton_task("reconcile") as lease:
            while running:
                if lease.is_leader:
                    await do_the_work()
                await asyncio.sleep(interval)

    The lease is renewed in the background for the duration of the ``with``
    block and released on exit.
    """
    if redis_client is None:
        redis_client = get_cluster().redis
    lease = LeaderLease(name, ttl_seconds=ttl_seconds, redis_client=redis_client)
    await lease.start()
    try:
        yield lease
    finally:
        await lease.stop()
