"""Batched writes to ``RequestLog``.

Before this, every HTTP request opened a session and committed one row on its
way out. That is a database round trip per request, and it was skipped for
requests the rate limiter refused, so floods and refusals never showed up.

Now a request is :meth:`RequestLogWriter.record`-ed into a bounded in-memory
queue, and a background task writes the queue in one transaction every
``flush_seconds`` (and on shutdown). Recording is a list append, cheap enough
for the rate limiter to log its own 429s before anything else runs.

With ``flush_seconds`` 0 the writer is write-through instead: the middleware
flushes at the end of each request, as the old code wrote. create_app uses
that on SQLite, where every session shares one connection and a background
commit could land in the middle of a request's statements.

When the queue is full (the database is down, or a flood outruns the flusher)
new rows are dropped and counted in :attr:`RequestLogWriter.dropped`, rather
than growing memory without bound.

Part of TA1 in docs/roadmap/TRAFFIC_ANALYTICS.md.
"""

import asyncio
import logging
from typing import Any, Dict, List, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from txwtf.core.db import SYSTEM_USER_ID, get_session
from txwtf.core.model import RequestLog

logger = logging.getLogger(__name__)

_writer: Optional["RequestLogWriter"] = None


class RequestLogWriter:
    """Collects request-log rows in memory and writes them in batches."""

    def __init__(
        self,
        engine: AsyncEngine,
        flush_seconds: float = 2.0,
        max_queue: int = 20000,
        max_batch: int = 1000,
        truncate_addresses: bool = False,
    ):
        self.engine = engine
        self.flush_seconds = flush_seconds
        self.max_queue = max_queue
        self.max_batch = max_batch
        #: Store ``remote_addr`` cut to its /24 (IPv4) or /48 (IPv6) network
        #: (``TXWTF_REQUEST_LOG_TRUNCATE_ADDRESSES``). The traffic counters
        #: see the full address first, so the distinct-client counts and the
        #: country and region are unchanged.
        self.truncate_addresses = truncate_addresses
        self.dropped = 0
        #: TA2's counters (txwtf.core.traffic): each recorded row is counted
        #: into the traffic series too. Set by create_app.
        self.traffic = None
        self.written = 0
        self._queue: List[Dict[str, Any]] = []
        self._task: Optional[asyncio.Task] = None
        self._lock = asyncio.Lock()

    def record(self, **fields: Any) -> None:
        """Queue one ``RequestLog`` row (its column values). Never blocks.

        ``_refusal`` (not a column) names why the request was refused, for the
        traffic series' ``refusals{reason}``: ``rate_limit``, ``country``.
        ``_route`` (not a column) is the matched route's path template, which
        the series' ``group`` label comes from. ``_region`` (the client's ISO
        3166-2 region) and ``_tls`` (whether its connection was TLS) are
        labels of the series only.
        """
        refusal = fields.pop("_refusal", None)
        route = fields.pop("_route", None)
        region = fields.pop("_region", None)
        tls = fields.pop("_tls", None)
        if self.traffic is not None:
            try:
                self.traffic.observe_request(
                    fields, refusal, route=route, region=region, tls=tls
                )
            except Exception as e:  # counting must never fail a request
                logger.debug("Could not count a request: %s", e)
        if self.truncate_addresses and fields.get("remote_addr"):
            from txwtf.core.ratelimit import truncated_address

            fields["remote_addr"] = truncated_address(fields["remote_addr"])
        if len(self._queue) >= self.max_queue:
            self.dropped += 1
            if self.dropped == 1 or self.dropped % 10000 == 0:
                logger.warning(
                    "Request log queue is full (%d rows); %d row(s) dropped",
                    self.max_queue,
                    self.dropped,
                )
            return
        self._queue.append(fields)

    @property
    def write_through(self) -> bool:
        """Whether the caller flushes after each record (no background task)."""
        return self.flush_seconds <= 0

    @property
    def pending(self) -> int:
        return len(self._queue)

    async def _write(self, batch) -> None:
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            s.add_all([RequestLog(**row) for row in batch])
            await s.commit()

    async def _known_users_only(self, batch):
        """The batch with ``user_id`` cleared where that user no longer
        exists."""
        from sqlmodel import col, select

        from txwtf.core.model import User

        ids = {row.get("user_id") for row in batch if row.get("user_id")}
        async with get_session(self.engine, user_id=SYSTEM_USER_ID) as s:
            known = set(
                (await s.exec(select(User.id).where(col(User.id).in_(ids)))).all()
            )
        return [
            (
                {**row, "user_id": None}
                if row.get("user_id") and row["user_id"] not in known
                else row
            )
            for row in batch
        ]

    async def flush(self, final: bool = False) -> int:
        """Write everything queued so far; returns how many rows were written.

        Also writes the traffic counters' complete 10-second buckets (every
        bucket when ``final``), so they share this writer's schedule: batched
        on PostgreSQL and MySQL, at the end of each request on SQLite.

        Writes in chunks of ``max_batch``. A failed chunk is dropped and
        logged, not retried, so a broken database can't wedge the queue.
        """
        async with self._lock:
            total = 0
            while self._queue:
                batch = self._queue[: self.max_batch]
                del self._queue[: self.max_batch]
                try:
                    try:
                        await self._write(batch)
                    except IntegrityError:
                        # A row names a user deleted since its request (a
                        # guest removed or merged): keep the row, unattributed.
                        await self._write(await self._known_users_only(batch))
                    total += len(batch)
                except Exception as e:
                    self.dropped += len(batch)
                    logger.warning(
                        "Failed to write %d request log row(s): %s", len(batch), e
                    )
            self.written += total
        if self.traffic is not None:
            try:
                self.traffic.sample_gauges()
                await self.traffic.flush(final=final)
            except Exception as e:
                logger.warning("Failed to write traffic points: %s", e)
        return total

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.flush_seconds)
            try:
                await self.flush()
            except Exception:  # pragma: no cover - flush already logs
                logger.exception("Request log flush failed")

    def start(self) -> None:
        if self.write_through:
            return
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name="request-log-writer")

    async def stop(self) -> None:
        """Stop the background task and write what's left."""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self.flush(final=True)


def set_request_log_writer(writer: Optional[RequestLogWriter]) -> None:
    """Make ``writer`` the one :func:`record_request` uses (create_app does)."""
    global _writer
    _writer = writer


def get_request_log_writer() -> Optional[RequestLogWriter]:
    return _writer


def record_request(**fields: Any) -> None:
    """Queue a ``RequestLog`` row on the app's writer; a no-op without one."""
    if _writer is not None:
        _writer.record(**fields)


def connection_tls(scope) -> bool:
    """Whether the client's connection was TLS, for the series' ``tls`` label.

    Behind a proxy that terminates TLS, ``X-Forwarded-Proto`` counts only
    from a trusted proxy (the rate limiter's rule, as for the address).
    """
    if scope.get("scheme") in ("https", "wss"):
        return True
    forwarded = None
    for key, value in scope.get("headers") or ():
        if key == b"x-forwarded-proto":
            forwarded = value.decode("latin-1")
            break
    if not forwarded:
        return False
    from txwtf.core.ratelimit import _is_trusted, _trusted_networks

    peer = (scope.get("client") or (None,))[0]
    if not peer or not _is_trusted(peer, _trusted_networks()):
        return False
    return forwarded.split(",")[0].strip().lower() in ("https", "wss")


def client_region(addr: Optional[str]) -> Optional[str]:
    """The ISO 3166-2 region of a client address, or None when unknown."""
    if not addr:
        return None
    from txwtf.core import geo

    try:
        return geo.get_geo_service().region_code(addr)
    except Exception:
        return None


async def flush_request_log() -> int:
    """Write the queued rows now (tests, and before reading the log)."""
    if _writer is None:
        return 0
    return await _writer.flush()
