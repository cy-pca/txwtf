"""
Account monetization & revenue sharing (POST_TYPES feature 16).

Monetized accounts earn a share of platform treasury revenue proportional
to their *engagement score* — a weighted sum of the activity their posts
attracted over a rolling window. A periodic payout cycle distributes a
configurable percentage of the treasury's recent inflows across all
monetized accounts.

All tunables live in the ``monetization`` GlobalSettings group (seeded in
:mod:`txwtf.core.scrip`): engagement weights, the rolling score window, the
revenue-share percentage, the payout interval and whether new accounts start
monetized.
"""

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from txwtf.core.bank import Bank
from txwtf.core.events import EventCategory, EventType, TxEvent, get_event_bus
from txwtf.core.model import (
    EmblemType,
    MonetizationEvent,
    MonetizationPayout,
    NotificationType,
    Post,
    PostTip,
    PostUnlock,
    PostView,
    Reaction,
    User,
    UserEmblem,
)
from txwtf.core.notification import create_notification
from txwtf.core.scrip import (
    SCRIP_SYMBOL,
    MONETIZATION_SETTINGS_DEFAULTS,
    _root_context,
    _treasury_account_id,
    _user_scrip_account_id,
    ensure_scrip_currency,
    get_monetization_settings,
    get_treasury_balance,
    parse_payout_tiers,
    tier_for_score,
)

logger = logging.getLogger(__name__)

# Smallest payout we bother transferring; shares below this are skipped as dust.
MIN_PAYOUT = Decimal("0.01")

# Quantization step for scrip amounts (matches the rest of the scrip system).
_SCRIP_Q = Decimal("0.0001")

# Emblem granted to monetized accounts.
MONETIZED_EMBLEM_NAME = "Monetized"
MONETIZED_EMBLEM_ICON = "fa-sack-dollar"
MONETIZED_EMBLEM_COLOR = "#2ecc71"


def _q(amount: Decimal) -> Decimal:
    """Quantize a scrip amount to the standard 4-decimal step."""
    with localcontext() as ctx:
        ctx.prec = 28
        return Decimal(amount).quantize(_SCRIP_Q)


def _setting_decimal(settings: Dict[str, str], key: str) -> Decimal:
    try:
        return Decimal(str(settings.get(key, MONETIZATION_SETTINGS_DEFAULTS[key])))
    except Exception:
        return Decimal(str(MONETIZATION_SETTINGS_DEFAULTS[key]))


def _setting_int(settings: Dict[str, str], key: str) -> int:
    try:
        return int(settings.get(key, MONETIZATION_SETTINGS_DEFAULTS[key]))
    except (TypeError, ValueError):
        return int(MONETIZATION_SETTINGS_DEFAULTS[key])


# ---------------------------------------------------------------------------
# Engagement score
# ---------------------------------------------------------------------------


async def compute_engagement_score(
    session: AsyncSession,
    user_id: int,
    window_days: Optional[int] = None,
    settings: Optional[Dict[str, str]] = None,
) -> Tuple[Decimal, Dict[str, Any]]:
    """Compute a user's engagement score over a rolling window.

    The score is ``Σ(count × weight)`` across the activity that the user's
    non-deleted posts attracted within ``window_days``:

    - views received      (``score_weight_views``)
    - reactions received  (``score_weight_reactions``)
    - replies received    (``score_weight_replies``)
    - tips received       (``score_weight_tips``)
    - unlocks received    (``score_weight_unlocks``)
    - posts created       (``score_weight_posts``)

    Returns ``(score, breakdown)`` where ``breakdown`` is a dict with per
    component counts, weights and weighted subtotals (all JSON-friendly).
    """
    if settings is None:
        settings = await get_monetization_settings(session)
    if window_days is None:
        window_days = _setting_int(settings, "score_window_days")
    cutoff = datetime.now(timezone.utc) - timedelta(days=window_days)

    w_views = _setting_decimal(settings, "score_weight_views")
    w_reactions = _setting_decimal(settings, "score_weight_reactions")
    w_replies = _setting_decimal(settings, "score_weight_replies")
    w_tips = _setting_decimal(settings, "score_weight_tips")
    w_unlocks = _setting_decimal(settings, "score_weight_unlocks")
    w_posts = _setting_decimal(settings, "score_weight_posts")

    # All of the user's non-deleted posts (the surface that attracts activity).
    user_posts_subq = (
        select(Post.id)
        .where(Post.user_id == user_id)
        .where(Post.deleted == False)  # noqa: E712
    ).subquery()
    user_post_ids = select(user_posts_subq.c.id)

    async def _count(stmt) -> int:
        result = await session.scalar(stmt)
        return int(result or 0)

    views = await _count(
        select(func.count(PostView.id))
        .where(PostView.post_id.in_(user_post_ids))
        .where(PostView.viewed_at >= cutoff)
    )
    reactions = await _count(
        select(func.count(Reaction.id))
        .where(Reaction.post_id.in_(user_post_ids))
        .where(Reaction.deleted == False)  # noqa: E712
        .where(Reaction.created_at >= cutoff)
    )
    replies = await _count(
        select(func.count(Post.id))
        .where(Post.reply_to_id.in_(user_post_ids))
        .where(Post.deleted == False)  # noqa: E712
        .where(Post.user_id != user_id)
        .where(Post.created_at >= cutoff)
    )
    tips = await _count(
        select(func.count(PostTip.id))
        .where(PostTip.post_id.in_(user_post_ids))
        .where(PostTip.created_at >= cutoff)
    )
    unlocks = await _count(
        select(func.count(PostUnlock.id))
        .where(PostUnlock.post_id.in_(user_post_ids))
        .where(PostUnlock.created_at >= cutoff)
    )
    posts = await _count(
        select(func.count(Post.id))
        .where(Post.user_id == user_id)
        .where(Post.deleted == False)  # noqa: E712
        .where(Post.created_at >= cutoff)
    )

    components = [
        ("views", views, w_views),
        ("reactions", reactions, w_reactions),
        ("replies", replies, w_replies),
        ("tips", tips, w_tips),
        ("unlocks", unlocks, w_unlocks),
        ("posts", posts, w_posts),
    ]

    breakdown: Dict[str, Any] = {"window_days": window_days, "components": {}}
    total = Decimal("0")
    for name, count, weight in components:
        subtotal = _q(Decimal(count) * weight)
        total += subtotal
        breakdown["components"][name] = {
            "count": count,
            "weight": str(weight),
            "subtotal": str(subtotal),
        }
    total = _q(total)
    breakdown["score"] = str(total)
    return total, breakdown


async def update_cached_engagement_score(
    session: AsyncSession,
    user_id: int,
    settings: Optional[Dict[str, str]] = None,
) -> Decimal:
    """Recompute and persist a user's cached ``engagement_score``.

    Does not commit; the caller owns the transaction.
    """
    score, _ = await compute_engagement_score(session, user_id, settings=settings)
    user = await session.get(User, user_id)
    if user is not None:
        user.engagement_score = score
        user.engagement_score_updated_at = datetime.now(timezone.utc)
        session.add(user)
    return score


async def get_engagement_breakdown(
    session: AsyncSession, user_id: int
) -> Dict[str, Any]:
    """Return the full per-component engagement breakdown for a user."""
    _, breakdown = await compute_engagement_score(session, user_id)
    return breakdown


# ---------------------------------------------------------------------------
# Monetization status toggle
# ---------------------------------------------------------------------------


async def _grant_monetized_emblem(session: AsyncSession, user_id: int) -> None:
    existing = await session.scalar(
        select(UserEmblem)
        .where(UserEmblem.user_id == user_id)
        .where(UserEmblem.emblem_type == EmblemType.MONETIZED.value)
    )
    if existing is not None:
        return
    session.add(
        UserEmblem(
            user_id=user_id,
            emblem_type=EmblemType.MONETIZED.value,
            name=MONETIZED_EMBLEM_NAME,
            icon=MONETIZED_EMBLEM_ICON,
            color=MONETIZED_EMBLEM_COLOR,
        )
    )


async def _revoke_monetized_emblem(session: AsyncSession, user_id: int) -> None:
    from sqlalchemy import delete

    await session.execute(
        delete(UserEmblem)
        .where(UserEmblem.user_id == user_id)
        .where(UserEmblem.emblem_type == EmblemType.MONETIZED.value)
    )


async def _emit_monetization_event(
    event_type: EventType, channel: str, data: Dict[str, Any], user_id: int
) -> None:
    try:
        event_bus = get_event_bus()
    except RuntimeError:
        return
    if event_bus is None:
        return
    await event_bus.publish(
        TxEvent(
            event_type=event_type,
            category=EventCategory.SOCIAL,
            channel=channel,
            data=data,
            user_id=user_id,
        )
    )


async def set_user_monetization(
    session: AsyncSession,
    user_id: int,
    is_monetized: bool,
    set_by_user_id: int,
    reason: Optional[str] = None,
) -> User:
    """Set a user's monetization status.

    Updates ``User.is_monetized`` and the relevant timestamp, records a
    :class:`MonetizationEvent` audit row, grants/revokes the ``Monetized``
    emblem, notifies the affected user, and emits a domain event.

    Idempotent: setting a status that's already in effect is a no-op (still
    returns the user) and does not record a duplicate event.
    """
    user = await session.get(User, user_id)
    if user is None:
        raise ValueError(f"unknown user_id={user_id}")

    if bool(user.is_monetized) == bool(is_monetized):
        return user

    now = datetime.now(timezone.utc)
    user.is_monetized = bool(is_monetized)
    user.monetization_set_by = set_by_user_id
    if is_monetized:
        user.monetized_at = now
        await _grant_monetized_emblem(session, user_id)
        action = "monetized"
        notif_type = NotificationType.ACCOUNT_MONETIZED
        message = "🎉 Your account is now monetized — you'll earn a share of platform revenue."
        event_type = EventType.ACCOUNT_MONETIZED
    else:
        user.demonetized_at = now
        await _revoke_monetized_emblem(session, user_id)
        action = "demonetized"
        notif_type = NotificationType.ACCOUNT_DEMONETIZED
        message = "Your account is no longer monetized."
        event_type = EventType.ACCOUNT_DEMONETIZED
    session.add(user)

    session.add(
        MonetizationEvent(
            user_id=user_id,
            action=action,
            set_by_user_id=set_by_user_id,
            reason=(reason[:256] if reason else None),
        )
    )

    await create_notification(
        session,
        user_id=user_id,
        notification_type=notif_type,
        message=message,
        related_id=user_id,
        related_type="monetization",
    )

    await _emit_monetization_event(
        event_type,
        channel=f"social.user.{user_id}",
        data={"user_id": user_id, "is_monetized": bool(is_monetized)},
        user_id=user_id,
    )
    return user


# ---------------------------------------------------------------------------
# Payout cycle
# ---------------------------------------------------------------------------


async def get_window_revenue(
    session: AsyncSession, cycle_start: datetime, cycle_end: datetime
) -> Decimal:
    """Sum platform treasury inflows recorded between ``cycle_start`` and
    ``cycle_end`` (inclusive of start, exclusive of end).

    Mirrors :func:`txwtf.core.scrip.get_treasury_revenue_breakdown` but over
    an explicit window: tip + unlock + DM-unlock fees plus 100% of promotion
    spend, with refunds netted out. Any scrip clawed back via
    :class:`BillingRefund` rows created in the same window is subtracted from
    the gross inflow; the result is clamped at zero so a refund-heavy window
    never produces a negative payout pool.
    """
    from txwtf.core.model import BillingRefund, DMUnlock, PostPromotion

    zero = Decimal("0")

    async def _sum(column, ts_column) -> Decimal:
        stmt = (
            select(func.coalesce(func.sum(column), zero))
            .where(ts_column >= cycle_start)
            .where(ts_column < cycle_end)
        )
        result = await session.scalar(stmt)
        return Decimal(str(result)) if result is not None else zero

    tip_fees = await _sum(PostTip.fee_amount, PostTip.created_at)
    unlock_fees = await _sum(PostUnlock.fee_amount, PostUnlock.created_at)
    dm_unlock_fees = await _sum(DMUnlock.fee_amount, DMUnlock.created_at)
    promotions = await _sum(PostPromotion.amount_paid, PostPromotion.created_at)
    refunds = await _sum(BillingRefund.scrip_clawed_back, BillingRefund.created_time)
    gross = tip_fees + unlock_fees + dm_unlock_fees + promotions
    net = gross - refunds
    return net if net > zero else zero


async def get_monetized_users(session: AsyncSession) -> List[User]:
    """Return all currently-monetized users."""
    result = await session.exec(
        select(User).where(User.is_monetized == True)  # noqa: E712
    )
    return list(result.all())


async def refresh_monetized_engagement_scores(
    session: AsyncSession,
    settings: Optional[Dict[str, str]] = None,
) -> int:
    """Recompute and persist cached engagement scores for every monetized user.

    Keeps the creator directory / dashboard scores fresh between payout cycles
    (otherwise scores only refresh during a payout, leaving them stale for up
    to the full revenue-share interval). Does not commit; the caller owns the
    transaction. Returns the number of users refreshed.
    """
    users = await get_monetized_users(session)
    for user in users:
        if user.id is None:
            continue
        await update_cached_engagement_score(session, user.id, settings=settings)
    return len(users)


async def run_payout_cycle(
    session: AsyncSession,
    cycle_hours: Optional[int] = None,
    now: Optional[datetime] = None,
    triggered_by: Optional[int] = None,
) -> Dict[str, Any]:
    """Run a single revenue-share payout cycle.

    Algorithm:

    1. Determine the cycle window ``[cycle_start, cycle_end]`` ending *now*.
    2. ``window_revenue`` = treasury inflows during the window.
    3. ``pool`` = ``window_revenue × revenue_share_percent``, clamped to the
       treasury's current balance.
    4. Compute the engagement score of each monetized account (also refreshing
       its cached value).
    5. Apply the eligibility floor (``payout_min_score``) and per-tier
       multipliers (``payout_tiers``) to turn scores into distribution
       weights, then distribute the pool proportionally to those weights;
       skip ineligible/zero-weight accounts and sub-``MIN_PAYOUT`` dust.
    6. Transfer treasury → recipient, record a :class:`MonetizationPayout`,
       and notify each recipient.
    7. Emit ``MONETIZATION_PAYOUT_COMPLETED``.

    Returns a summary dict. Does not commit; the caller owns the transaction.
    """
    settings = await get_monetization_settings(session)
    if cycle_hours is None:
        cycle_hours = _setting_int(settings, "revenue_share_interval_hours")
    share_percent = _setting_decimal(settings, "revenue_share_percent")

    cycle_end = now or datetime.now(timezone.utc)
    cycle_start = cycle_end - timedelta(hours=cycle_hours)

    await ensure_scrip_currency(session)

    window_revenue = await get_window_revenue(session, cycle_start, cycle_end)
    treasury_balance = await get_treasury_balance(session)

    pool = _q(window_revenue * share_percent)
    if pool > treasury_balance:
        pool = _q(treasury_balance)

    summary: Dict[str, Any] = {
        "cycle_start": cycle_start.isoformat(),
        "cycle_end": cycle_end.isoformat(),
        "window_revenue": str(_q(window_revenue)),
        "share_percent": str(share_percent),
        "pool_total": str(pool),
        "treasury_balance": str(_q(treasury_balance)),
        "eligible_accounts": 0,
        "paid_accounts": 0,
        "total_paid": "0",
        "payouts": [],
    }

    monetized = await get_monetized_users(session)
    summary["eligible_accounts"] = len(monetized)

    # Tiered payouts (feature 16): an eligibility floor below which an account
    # earns nothing, and score-threshold tiers that scale the proportional
    # share by a multiplier. An empty tier list + zero floor reproduces the
    # flat proportional-by-score behaviour.
    min_score = _setting_decimal(settings, "payout_min_score")
    try:
        tiers = parse_payout_tiers(settings.get("payout_tiers"))
    except ValueError:
        tiers = []
    summary["payout_min_score"] = str(min_score)

    # Refresh and collect scores even if there's no pool, so cached scores and
    # the directory stay current. Eligible accounts clear the floor; each gets
    # a tier multiplier applied to its score to form a distribution weight.
    scored: List[Tuple[User, Decimal, Decimal, Optional[str]]] = []
    total_weight = Decimal("0")
    for user in monetized:
        score = await update_cached_engagement_score(session, user.id, settings)
        if score <= 0 or score < min_score:
            continue
        multiplier, tier_name = tier_for_score(score, tiers)
        weight = _q(score * multiplier)
        if weight <= 0:
            continue
        scored.append((user, score, multiplier, tier_name))
        total_weight += weight

    if pool < MIN_PAYOUT or total_weight <= 0:
        return summary

    bank = Bank(session)
    total_paid = Decimal("0")
    with _root_context(session):
        treasury_id = await _treasury_account_id(session)
        for user, score, multiplier, tier_name in scored:
            weight = _q(score * multiplier)
            with localcontext() as ctx:
                ctx.prec = 28
                raw_share = (pool * weight) / total_weight
            share = _q(raw_share)
            if share < MIN_PAYOUT:
                continue
            user_acct = await _user_scrip_account_id(session, user.id)
            await bank.transfer(treasury_id, user_acct, share, SCRIP_SYMBOL)
            session.add(
                MonetizationPayout(
                    user_id=user.id,
                    amount=share,
                    engagement_score=score,
                    window_revenue=_q(window_revenue),
                    pool_total=pool,
                    share_percent=_q(weight / total_weight),
                    cycle_start=cycle_start,
                    cycle_end=cycle_end,
                )
            )
            total_paid += share
            summary["payouts"].append(
                {
                    "user_id": user.id,
                    "amount": str(share),
                    "engagement_score": str(score),
                    "tier_multiplier": str(multiplier),
                    "tier": tier_name,
                }
            )

    # Notifications are created outside the root context (system function,
    # bypasses permission checks anyway).
    for entry in summary["payouts"]:
        await create_notification(
            session,
            user_id=entry["user_id"],
            notification_type=NotificationType.MONETIZATION_PAYOUT,
            message=f"💰 You earned {entry['amount']} scrip from the revenue share pool.",
            related_type="monetization_payout",
            extra_data={
                "amount": entry["amount"],
                "engagement_score": entry["engagement_score"],
            },
        )

    summary["paid_accounts"] = len(summary["payouts"])
    summary["total_paid"] = str(_q(total_paid))

    if summary["paid_accounts"] > 0:
        await _emit_monetization_event(
            EventType.MONETIZATION_PAYOUT_COMPLETED,
            channel="social.monetization",
            data={
                "pool_total": summary["pool_total"],
                "paid_accounts": summary["paid_accounts"],
                "total_paid": summary["total_paid"],
                "cycle_end": summary["cycle_end"],
                "triggered_by": triggered_by,
            },
            user_id=triggered_by or 0,
        )

    return summary


# ---------------------------------------------------------------------------
# Admin / reporting queries
# ---------------------------------------------------------------------------


async def get_monetized_accounts(
    session: AsyncSession, status: str = "monetized"
) -> List[Dict[str, Any]]:
    """List accounts and their monetization status / engagement score.

    ``status`` is ``"monetized"`` (default), ``"unmonetized"`` or ``"all"``.
    """
    stmt = select(User)
    if status == "monetized":
        stmt = stmt.where(User.is_monetized == True)  # noqa: E712
    elif status == "unmonetized":
        stmt = stmt.where(User.is_monetized == False)  # noqa: E712
    stmt = stmt.order_by(User.engagement_score.desc())
    result = await session.exec(stmt)
    users = result.all()
    out: List[Dict[str, Any]] = []
    for u in users:
        out.append(
            {
                "user_id": u.id,
                "username": u.username,
                "name": u.name,
                "is_monetized": bool(u.is_monetized),
                "engagement_score": str(u.engagement_score or Decimal("0")),
                "monetized_at": (
                    u.monetized_at.isoformat() if u.monetized_at else None
                ),
                "demonetized_at": (
                    u.demonetized_at.isoformat() if u.demonetized_at else None
                ),
            }
        )
    return out


def _payout_to_dict(p: MonetizationPayout) -> Dict[str, Any]:
    return {
        "id": p.id,
        "user_id": p.user_id,
        "amount": str(p.amount),
        "engagement_score": str(p.engagement_score),
        "window_revenue": str(p.window_revenue),
        "pool_total": str(p.pool_total),
        "share_percent": str(p.share_percent),
        "cycle_start": p.cycle_start.isoformat() if p.cycle_start else None,
        "cycle_end": p.cycle_end.isoformat() if p.cycle_end else None,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


async def get_payout_history(
    session: AsyncSession, hours: int = 720, limit: int = 500
) -> List[Dict[str, Any]]:
    """Return individual payout records over the trailing ``hours`` window."""
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    result = await session.exec(
        select(MonetizationPayout)
        .where(MonetizationPayout.cycle_end >= cutoff)
        .order_by(MonetizationPayout.id.desc())
        .limit(limit)
    )
    return [_payout_to_dict(p) for p in result.all()]


async def get_user_payouts(
    session: AsyncSession, user_id: int, limit: int = 50
) -> List[Dict[str, Any]]:
    """Return a user's own payout history (most recent first)."""
    result = await session.exec(
        select(MonetizationPayout)
        .where(MonetizationPayout.user_id == user_id)
        .order_by(MonetizationPayout.id.desc())
        .limit(limit)
    )
    return [_payout_to_dict(p) for p in result.all()]


async def get_monetization_events(
    session: AsyncSession, limit: int = 100
) -> List[Dict[str, Any]]:
    """Return the monetization status-change audit log (most recent first)."""
    result = await session.exec(
        select(MonetizationEvent).order_by(MonetizationEvent.id.desc()).limit(limit)
    )
    return [
        {
            "id": e.id,
            "user_id": e.user_id,
            "action": e.action,
            "set_by_user_id": e.set_by_user_id,
            "reason": e.reason,
            "created_at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in result.all()
    ]


async def get_monetization_analytics(session: AsyncSession) -> Dict[str, Any]:
    """Return an aggregate snapshot for the admin monetization dashboard."""
    settings = await get_monetization_settings(session)
    share_percent = _setting_decimal(settings, "revenue_share_percent")
    cycle_hours = _setting_int(settings, "revenue_share_interval_hours")

    treasury_balance = await get_treasury_balance(session)

    total_monetized = int(
        await session.scalar(
            select(func.count(User.id)).where(User.is_monetized == True)  # noqa: E712
        )
        or 0
    )
    total_users = int(await session.scalar(select(func.count(User.id))) or 0)

    # Lifetime payout totals.
    total_paid = Decimal(
        str(
            await session.scalar(
                select(func.coalesce(func.sum(MonetizationPayout.amount), 0))
            )
            or 0
        )
    )
    total_payout_count = int(
        await session.scalar(select(func.count(MonetizationPayout.id))) or 0
    )
    avg_payout = (
        _q(total_paid / Decimal(total_payout_count))
        if total_payout_count
        else Decimal("0")
    )

    # Next-cycle pool estimate based on the trailing cycle window.
    cycle_end = datetime.now(timezone.utc)
    cycle_start = cycle_end - timedelta(hours=cycle_hours)
    window_revenue = await get_window_revenue(session, cycle_start, cycle_end)
    next_pool = _q(window_revenue * share_percent)
    if next_pool > treasury_balance:
        next_pool = _q(treasury_balance)

    # Last payout cycle (by cycle_end).
    last_cycle_end = await session.scalar(
        select(func.max(MonetizationPayout.cycle_end))
    )
    last_cycle: Optional[Dict[str, Any]] = None
    if last_cycle_end is not None:
        result = await session.exec(
            select(MonetizationPayout).where(
                MonetizationPayout.cycle_end == last_cycle_end
            )
        )
        cycle_rows = result.all()
        last_cycle = {
            "cycle_end": last_cycle_end.isoformat(),
            "paid_accounts": len(cycle_rows),
            "total_paid": str(_q(sum((r.amount for r in cycle_rows), Decimal("0")))),
            "pool_total": str(cycle_rows[0].pool_total) if cycle_rows else "0",
        }

    # Top earners by cumulative payouts.
    top_rows = await session.exec(
        select(
            MonetizationPayout.user_id,
            func.sum(MonetizationPayout.amount).label("total"),
        )
        .group_by(MonetizationPayout.user_id)
        .order_by(func.sum(MonetizationPayout.amount).desc())
        .limit(10)
    )
    top_earners: List[Dict[str, Any]] = []
    for uid, total in top_rows.all():
        u = await session.get(User, uid)
        top_earners.append(
            {
                "user_id": uid,
                "username": u.username if u else None,
                "total_earned": str(Decimal(str(total))),
            }
        )

    # Top engagement scores among monetized accounts.
    top_score_rows = await session.exec(
        select(User)
        .where(User.is_monetized == True)  # noqa: E712
        .order_by(User.engagement_score.desc())
        .limit(10)
    )
    top_scores = [
        {
            "user_id": u.id,
            "username": u.username,
            "engagement_score": str(u.engagement_score or Decimal("0")),
        }
        for u in top_score_rows.all()
    ]

    return {
        "treasury_balance": str(_q(treasury_balance)),
        "total_users": total_users,
        "total_monetized": total_monetized,
        "revenue_share_percent": str(share_percent),
        "payout_interval_hours": cycle_hours,
        "next_pool_estimate": str(next_pool),
        "window_revenue": str(_q(window_revenue)),
        "lifetime_total_paid": str(_q(total_paid)),
        "total_payout_count": total_payout_count,
        "avg_payout": str(avg_payout),
        "last_cycle": last_cycle,
        "top_earners": top_earners,
        "top_scores": top_scores,
    }
