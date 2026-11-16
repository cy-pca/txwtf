"""
Cluster node registry — observability for the intra-domain (Part I) cluster.

Live liveness is tracked in Redis with a short TTL heartbeat; a durable
``ClusterNode`` row is kept in the database for history/observability so the
admin dashboard can show which nodes are (or recently were) part of the
cluster, their region/version/role flags, whether they currently hold the
singleton-jobs leader lease, and when each was last seen.

Everything degrades gracefully: without a Redis client only the DB rows are
maintained (a single-node deployment still registers itself and heartbeats its
own row), and ``list_nodes`` simply reports DB state.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import select

from txwtf.core.db import get_session, SYSTEM_USER_ID
from txwtf.core.model import ClusterNode

logger = logging.getLogger(__name__)

# Redis key namespace for live heartbeats: ``txwtf:node:<node_id>``.
HEARTBEAT_KEY_PREFIX = "txwtf:node:"

# A node is considered stale/offline in the DB view if its last heartbeat is
# older than this many seconds (used when no Redis liveness is available).
DEFAULT_STALE_AFTER_SECONDS = 60


def _heartbeat_key(node_id: str) -> str:
    return f"{HEARTBEAT_KEY_PREFIX}{node_id}"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def register_node(
    engine,
    node_id: str,
    *,
    region: Optional[str] = None,
    version: Optional[str] = None,
    role_flags: Optional[str] = None,
    is_leader: bool = False,
    status: str = "online",
) -> None:
    """Create or update the durable ``ClusterNode`` row for ``node_id``."""
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        result = await session.execute(
            select(ClusterNode).where(ClusterNode.node_id == node_id)
        )
        node = result.scalars().first()
        now = _utcnow()
        if node is None:
            node = ClusterNode(
                node_id=node_id,
                region=region,
                version=version,
                role_flags=role_flags,
                is_leader=is_leader,
                status=status,
                last_heartbeat=now,
            )
            session.add(node)
        else:
            node.region = region
            node.version = version
            node.role_flags = role_flags
            node.is_leader = is_leader
            node.status = status
            node.last_heartbeat = now
            session.add(node)
        await session.commit()


async def heartbeat(
    engine,
    redis_client,
    node_id: str,
    *,
    is_leader: bool = False,
    status: str = "online",
    ttl_seconds: int = 30,
) -> None:
    """Refresh liveness for ``node_id`` in Redis (TTL) and the DB row."""
    now = _utcnow()

    # Live heartbeat in Redis with a TTL so dead nodes expire automatically.
    if redis_client is not None:
        try:
            await redis_client.set(
                _heartbeat_key(node_id),
                now.isoformat(),
                ex=max(1, ttl_seconds),
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("cluster heartbeat: redis set failed: %s", exc)

    # Durable observability row.
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        result = await session.execute(
            select(ClusterNode).where(ClusterNode.node_id == node_id)
        )
        node = result.scalars().first()
        if node is not None:
            node.last_heartbeat = now
            node.is_leader = is_leader
            node.status = status
            session.add(node)
            await session.commit()


async def mark_status(engine, node_id: str, status: str) -> None:
    """Set the coarse ``status`` (e.g. ``draining``/``offline``) for a node."""
    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        result = await session.execute(
            select(ClusterNode).where(ClusterNode.node_id == node_id)
        )
        node = result.scalars().first()
        if node is not None:
            node.status = status
            node.last_heartbeat = _utcnow()
            session.add(node)
            await session.commit()


async def deregister(engine, redis_client, node_id: str) -> None:
    """Mark a node offline in the DB and drop its Redis liveness key."""
    if redis_client is not None:
        try:
            await redis_client.delete(_heartbeat_key(node_id))
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("cluster deregister: redis delete failed: %s", exc)
    await mark_status(engine, node_id, "offline")


async def _live_node_ids(redis_client) -> Optional[set]:
    """Return the set of node ids with a live Redis heartbeat, or None."""
    if redis_client is None:
        return None
    try:
        keys = await redis_client.keys(f"{HEARTBEAT_KEY_PREFIX}*")
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("cluster list: redis keys failed: %s", exc)
        return None
    live = set()
    for key in keys or []:
        if isinstance(key, bytes):
            key = key.decode("utf-8", "replace")
        live.add(key[len(HEARTBEAT_KEY_PREFIX) :])
    return live


async def list_nodes(
    engine,
    redis_client=None,
    *,
    stale_after_seconds: int = DEFAULT_STALE_AFTER_SECONDS,
) -> List[Dict[str, Any]]:
    """Return cluster nodes with a derived ``live`` flag for the admin UI.

    When a Redis client is available, ``live`` reflects the presence of a
    (TTL'd) heartbeat key; otherwise it falls back to the DB ``last_heartbeat``
    being newer than ``stale_after_seconds``.
    """
    live_ids = await _live_node_ids(redis_client)
    cutoff = _utcnow() - timedelta(seconds=stale_after_seconds)

    async with get_session(engine, user_id=SYSTEM_USER_ID) as session:
        result = await session.execute(
            select(ClusterNode).order_by(ClusterNode.node_id)
        )
        nodes = result.scalars().all()

    out: List[Dict[str, Any]] = []
    for node in nodes:
        hb = node.last_heartbeat
        if live_ids is not None:
            live = node.node_id in live_ids
        else:
            live = (
                hb is not None
                and (hb if hb.tzinfo else hb.replace(tzinfo=timezone.utc)) >= cutoff
            )
        out.append(
            {
                "node_id": node.node_id,
                "region": node.region,
                "version": node.version,
                "role_flags": node.role_flags,
                "is_leader": bool(node.is_leader),
                "status": node.status,
                "live": bool(live),
                "last_heartbeat": hb.isoformat() if hb is not None else None,
            }
        )
    return out


class ClusterHeartbeat:
    """Background task that registers this node and heartbeats periodically.

    On :meth:`start` it upserts the ``ClusterNode`` row, then refreshes the
    Redis TTL heartbeat + DB row on a timer. On :meth:`stop` it marks the node
    offline and drops the Redis key. ``leader_lease`` (optional) is polled so
    the row's ``is_leader`` flag reflects reality.
    """

    def __init__(
        self,
        engine,
        node_id: str,
        *,
        redis_client=None,
        region: Optional[str] = None,
        version: Optional[str] = None,
        role_flags: Optional[str] = None,
        leader_lease=None,
        ttl_seconds: int = 30,
        interval_seconds: Optional[int] = None,
    ):
        self._engine = engine
        self._node_id = node_id
        self._redis = redis_client
        self._region = region
        self._version = version
        self._role_flags = role_flags
        self._leader_lease = leader_lease
        self._ttl_seconds = ttl_seconds
        # Refresh well before the TTL expires (default: a third of the TTL).
        self._interval = interval_seconds or max(1, ttl_seconds // 3)
        self._task: Optional[asyncio.Task] = None
        self._stop = asyncio.Event()

    @property
    def is_leader(self) -> bool:
        return bool(self._leader_lease is not None and self._leader_lease.is_leader)

    async def start(self) -> None:
        await register_node(
            self._engine,
            self._node_id,
            region=self._region,
            version=self._version,
            role_flags=self._role_flags,
            is_leader=self.is_leader,
            status="online",
        )
        self._stop.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                pass
            if self._stop.is_set():
                break
            try:
                await heartbeat(
                    self._engine,
                    self._redis,
                    self._node_id,
                    is_leader=self.is_leader,
                    status="online",
                    ttl_seconds=self._ttl_seconds,
                )
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("cluster heartbeat loop error: %s", exc)

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None
        try:
            await deregister(self._engine, self._redis, self._node_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("cluster heartbeat stop/deregister error: %s", exc)
