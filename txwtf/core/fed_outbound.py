"""Durable outbound federation queue (enqueue + drain with retry/backoff).

The propagation engine in :mod:`txwtf.core.propagation` can build, sign, and
deliver locally-originated activities, but its ``propagate`` helper delivers
inline and best-effort: if a peer is down at send time, the activity is only
recovered on the next anti-entropy pull. This module makes push delivery
durable and reliable:

- :func:`enqueue_activity` builds + signs a local object and inserts one
  :class:`~txwtf.core.model.FederationOutbox` row per subscribed relay target,
  holding the signed base envelope to deliver.
- :func:`drain_outbox` is run by a leader-elected background worker. It picks
  up due rows, advances + re-signs the envelope per peer, delivers to the
  peer's inbox, and on failure reschedules with exponential backoff until a max
  attempt cap (after which the row is marked ``failed`` and anti-entropy remains
  the backstop).

Enqueue is idempotent per ``(object_id, peer_domain)`` and delivery is
idempotent (peers dedup by Object-ID), so retries after an ambiguous outcome
are safe.
"""

import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlmodel import select
from sqlalchemy import func as _func
from sqlalchemy.ext.asyncio import AsyncSession

from txwtf.core import federation as fed
from txwtf.core import propagation as prop
from txwtf.core.model import FederatedObject, FederationOutbox
from txwtf.core.traffic import observe_federation

logger = logging.getLogger(__name__)

# Outbox row lifecycle states.
STATUS_PENDING = "pending"
STATUS_DELIVERED = "delivered"
STATUS_FAILED = "failed"

# Retry policy.
MAX_ATTEMPTS = 8
BASE_BACKOFF_SECONDS = 30
MAX_BACKOFF_SECONDS = 3600


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _backoff_seconds(attempts: int) -> int:
    """Exponential backoff (capped) for the ``attempts``-th failure."""
    delay = BASE_BACKOFF_SECONDS * (2 ** max(0, attempts - 1))
    return int(min(delay, MAX_BACKOFF_SECONDS))


async def get_outbox_row(
    session: AsyncSession, object_id: str, peer_domain: str
) -> Optional[FederationOutbox]:
    return (
        await session.exec(
            select(FederationOutbox).where(
                FederationOutbox.object_id == object_id,
                FederationOutbox.peer_domain == peer_domain,
            )
        )
    ).first()


async def enqueue_object(
    session: AsyncSession,
    envelope: Dict[str, Any],
    *,
    do_commit: bool = True,
) -> List[FederationOutbox]:
    """Fan a signed local ``envelope`` out to its subscribed relay targets.

    One :class:`FederationOutbox` row is created per qualifying peer (reusing
    :func:`propagation.select_relay_targets` so the same TTL / trust /
    subscription / loop / fan-out gating applies). Idempotent per
    ``(object_id, peer_domain)``.
    """
    object_id = envelope["object_id"]
    obj_type = envelope.get("type")
    local_domain = await fed.get_local_domain(session)
    targets = await prop.select_relay_targets(session, envelope, local_domain)
    envelope_json = json.dumps(envelope, default=str)
    rows: List[FederationOutbox] = []
    for peer in targets:
        existing = await get_outbox_row(session, object_id, peer.domain)
        if existing is not None:
            rows.append(existing)
            continue
        row = FederationOutbox(
            object_id=object_id,
            peer_domain=peer.domain,
            obj_type=obj_type,
            envelope=envelope_json,
            status=STATUS_PENDING,
            attempts=0,
            # Floor to whole seconds. next_attempt_at maps to a MySQL DATETIME
            # with no fractional-second precision, which ROUNDS a sub-second
            # value UP to the next whole second on insert. A row enqueued at
            # e.g. 10:00:00.6 would be stored as 10:00:01 and then be skipped by
            # drain_outbox's `next_attempt_at <= now` due-filter when `now` is
            # captured in the same second (10:00:00.x < 10:00:01) -- the row is
            # never delivered. Flooring guarantees the stored due-time is <= any
            # later `now`. Harmless on SQLite/Postgres (they keep sub-second
            # precision); the row is simply due at the top of the current second.
            next_attempt_at=_now().replace(microsecond=0),
        )
        session.add(row)
        rows.append(row)
    if do_commit and rows:
        await session.commit()
    return rows


async def enqueue_activity(
    session: AsyncSession,
    *,
    activity: str,
    obj_type: str,
    actor: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    audience: Optional[List[str]] = None,
    ref: Optional[str] = None,
    object_uuid: Optional[str] = None,
    ttl: Optional[int] = None,
    do_commit: bool = True,
) -> Tuple[Dict[str, Any], FederatedObject, List[FederationOutbox]]:
    """Build + sign a local object, then enqueue it for durable push delivery.

    Returns ``(signed_envelope, federated_object, outbox_rows)``. Only enqueues
    when federation is enabled; otherwise returns an empty row list (the object
    is still built/stored so it is available for pull/anti-entropy).
    """
    signed, obj = await prop.build_local_object(
        session,
        activity=activity,
        obj_type=obj_type,
        actor=actor,
        payload=payload,
        audience=audience,
        ref=ref,
        object_uuid=object_uuid,
        ttl=ttl,
        do_commit=do_commit,
    )
    rows = await enqueue_object(session, signed, do_commit=do_commit)
    return signed, obj, rows


async def _due_rows(
    session: AsyncSession, *, limit: int, now: datetime
) -> List[FederationOutbox]:
    result = await session.exec(
        select(FederationOutbox)
        .where(
            FederationOutbox.status == STATUS_PENDING,
            FederationOutbox.next_attempt_at <= now,
        )
        .order_by(FederationOutbox.next_attempt_at)
        .limit(limit)
    )
    return list(result.all())


async def drain_outbox(
    session: AsyncSession,
    *,
    deliver=None,
    limit: int = 100,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Deliver due pending outbox rows, retrying failures with backoff.

    ``deliver`` may be injected (in-process transport in tests). Returns a
    summary dict. Each row is advanced + re-signed for its peer before delivery
    so loop control / trust gating hold across the network.
    """
    now = now or _now()
    local_domain = await fed.get_local_domain(session)
    rows = await _due_rows(session, limit=limit, now=now)
    delivered = 0
    retried = 0
    failed = 0
    for row in rows:
        peer = await fed.get_peer(session, row.peer_domain)
        try:
            envelope = json.loads(row.envelope)
        except (ValueError, TypeError) as exc:  # pragma: no cover - defensive
            row.status = STATUS_FAILED
            row.last_error = f"corrupt envelope: {exc}"
            session.add(row)
            failed += 1
            continue

        ok = False
        err: Optional[str] = None
        if peer is None:
            err = "peer not found"
        else:
            advanced = prop.advance_envelope(envelope, local_domain)
            signed = await prop.resign_for_relay(session, advanced)
            try:
                res = await prop.deliver_envelope(peer, signed, deliver=deliver)
                ok = bool(res.get("ok"))
                if not ok:
                    err = res.get("error") or f"status={res.get('status_code')}"
            except Exception as exc:  # noqa: BLE001
                err = str(exc)

        observe_federation(
            "out", "delivered" if ok else "failed", getattr(peer, "domain", None)
        )
        if ok:
            row.status = STATUS_DELIVERED
            row.delivered_time = _now()
            row.last_error = None
            delivered += 1
        else:
            row.attempts = int(row.attempts or 0) + 1
            row.last_error = err
            if row.attempts >= MAX_ATTEMPTS:
                row.status = STATUS_FAILED
                failed += 1
            else:
                row.next_attempt_at = _now() + timedelta(
                    seconds=_backoff_seconds(row.attempts)
                )
                retried += 1
        session.add(row)

    if rows:
        # Mark the delivered objects' last_relayed_at for observability.
        await session.commit()

    return {
        "processed": len(rows),
        "delivered": delivered,
        "retried": retried,
        "failed": failed,
    }


async def outbox_stats(session: AsyncSession) -> Dict[str, int]:
    """Return counts of outbox rows grouped by status (for admin/observability)."""
    result = await session.exec(
        select(FederationOutbox.status, _func.count()).group_by(FederationOutbox.status)
    )
    counts = {STATUS_PENDING: 0, STATUS_DELIVERED: 0, STATUS_FAILED: 0}
    for status, count in result.all():
        counts[status] = int(count)
    return counts
