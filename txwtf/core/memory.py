"""
Per-account semantic memory store for bots — durable and queryable.

Backs the "remembers you / remembers the thread" bot behavior described in
atxcf-catx's docs/roadmap/durable-bot-memory.md. Every operation is confined
to a single ``user_id`` (the owning account), which is the per-account
isolation boundary: an account can only ever read or write its own memory.

``audience`` scopes visibility (``public`` | ``user:<id>`` | ``group:<convo>``)
and recall filters by the audiences allowed in the caller's current reply
context, so a fact learned in a DM is never returned in a public context —
enforced here in the query, not in the caller's prompt.

Ranking: with a query embedding and stored embeddings, memories are ordered
by cosine similarity to the query (those without a stored vector fall behind,
by salience); otherwise by salience then recency. There is no pgvector in the
prod Postgres image, so cosine is computed in Python over the small candidate
set for a subject — cheap, portable across SQLite (dev/tests) and Postgres.
"""

import json
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from sqlmodel import select

from txwtf.core.model import Memory

logger = logging.getLogger(__name__)

# Hard cap on how many candidate rows a single recall considers before
# ranking/limiting, so a pathological subject can't load an unbounded set.
MAX_RECALL_CANDIDATES = 200


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _epoch(dt: Optional[datetime]) -> float:
    """Sortable epoch for a possibly-naive datetime (SQLite returns naive)."""
    if dt is None:
        return 0.0
    try:
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:  # noqa: BLE001
        return 0.0


def _cosine(a, b) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


async def remember(
    session,
    *,
    user_id: int,
    subject_type: str,
    subject_id,
    slot: str,
    kind: str,
    content: str,
    audience: str,
    salience: float = 0.5,
    source_ref: Optional[str] = None,
    ttl: Optional[int] = None,
    embedding: Optional[List[float]] = None,
) -> Memory:
    """Upsert one memory for *user_id*, keyed by
    (user_id, subject_type, subject_id, slot). Returns the stored row."""
    subject_id = str(subject_id)
    now = _now()
    expires_at = now + timedelta(seconds=ttl) if ttl else None
    emb_json = json.dumps(list(embedding)) if embedding else None

    stmt = select(Memory).where(
        Memory.user_id == user_id,
        Memory.subject_type == subject_type,
        Memory.subject_id == subject_id,
        Memory.slot == slot,
    )
    row = (await session.exec(stmt)).one_or_none()
    if row is None:
        row = Memory(
            user_id=user_id,
            subject_type=subject_type,
            subject_id=subject_id,
            slot=slot,
            kind=kind,
            content=content,
            audience=audience,
            salience=salience,
            source_ref=source_ref,
            embedding=emb_json,
            expires_at=expires_at,
        )
        session.add(row)
    else:
        row.kind = kind
        row.content = content
        row.audience = audience
        row.salience = salience
        row.source_ref = source_ref
        row.embedding = emb_json
        row.expires_at = expires_at
    await session.commit()
    await session.refresh(row)
    return row


async def recall(
    session,
    *,
    user_id: int,
    subject_type: str,
    subject_id,
    audiences: List[str],
    kinds: Optional[List[str]] = None,
    limit: int = 6,
    query_embedding: Optional[List[float]] = None,
) -> List[dict]:
    """Return up to *limit* of *user_id*'s memories about a subject whose
    audience is in the allowed set (never any other account's, never an
    audience outside *audiences*)."""
    subject_id = str(subject_id)
    audiences = list(audiences)
    if not audiences:
        return []

    stmt = select(Memory).where(
        Memory.user_id == user_id,
        Memory.subject_type == subject_type,
        Memory.subject_id == subject_id,
        Memory.audience.in_(audiences),
    )
    if kinds:
        stmt = stmt.where(Memory.kind.in_(list(kinds)))
    stmt = stmt.limit(MAX_RECALL_CANDIDATES)

    rows = list((await session.exec(stmt)).all())
    # Compare via epochs: SQLite returns naive datetimes even for
    # DateTime(timezone=True), so a direct naive-vs-aware compare would raise.
    now_ts = _now().timestamp()
    rows = [r for r in rows if r.expires_at is None or _epoch(r.expires_at) > now_ts]

    if query_embedding:

        def _score(r):
            if r.embedding:
                try:
                    return (1, _cosine(query_embedding, json.loads(r.embedding)))
                except (ValueError, TypeError):
                    pass
            return (0, r.salience or 0.0)

        rows.sort(key=lambda r: (_score(r), _epoch(r.updated_at)), reverse=True)
    else:
        rows.sort(key=lambda r: (r.salience or 0.0, _epoch(r.updated_at)), reverse=True)

    return [
        {"kind": r.kind, "content": r.content, "audience": r.audience}
        for r in rows[: max(0, int(limit))]
    ]


async def forget(session, *, user_id: int, subject_type: str, subject_id) -> int:
    """Delete all of *user_id*'s memories about a subject. Returns the count."""
    subject_id = str(subject_id)
    stmt = select(Memory).where(
        Memory.user_id == user_id,
        Memory.subject_type == subject_type,
        Memory.subject_id == subject_id,
    )
    rows = list((await session.exec(stmt)).all())
    for r in rows:
        await session.delete(r)
    await session.commit()
    return len(rows)
