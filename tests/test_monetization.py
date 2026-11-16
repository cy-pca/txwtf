"""
Tests for account monetization & revenue sharing (POST_TYPES feature 16).

Two layers:

- Core math/logic (in-memory SQLite, direct sessions): engagement-score
  computation, the monetization status toggle (emblem + audit event +
  notification + idempotency), and the revenue-share payout cycle
  (proportional distribution, zero-score and dust skipping).
- HTTP API surface: admin-only permission gating on the admin endpoints,
  the self-service status endpoint, and the new ``/user/list`` filters
  (``is_monetized`` + ``order_by=engagement_score``).
"""

from contextlib import asynccontextmanager
import unittest
from decimal import Decimal
from uuid import uuid4

import pytest
from asgi_lifespan import LifespanManager
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlmodel import SQLModel, select

from txwtf.api import create_app
from txwtf.core import gen_user
from txwtf.core.bank import Bank
from txwtf.core.db import ensure_system_user, get_engine, get_session
from txwtf.core.model import (
    EmblemType,
    Emoji,
    MonetizationEvent,
    MonetizationPayout,
    Notification,
    Post,
    PostTip,
    PostUnlock,
    PostView,
    Reaction,
    User,
    UserEmblem,
)
from txwtf.core.monetization import (
    compute_engagement_score,
    get_window_revenue,
    refresh_monetized_engagement_scores,
    run_payout_cycle,
    set_user_monetization,
)
from txwtf.core.scrip import (
    SCRIP_SYMBOL,
    _root_context,
    _treasury_account_id,
    ensure_scrip_currency,
    ensure_treasury_account,
    get_monetization_settings,
    get_scrip_balance,
    get_treasury_balance,
    parse_payout_tiers,
    tier_for_score,
    update_monetization_settings,
)
from tests.utils import reset_test_database

# ===========================================================================
# Core helpers (in-memory engine)
# ===========================================================================


async def _init_db():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    await ensure_system_user(engine)
    return engine


async def _make_user(session, *, user_id: int, username: str) -> int:
    session.add(
        User(
            id=user_id,
            username=username,
            email=f"{username}@example.invalid",
            password="x",
            name=username,
        )
    )
    await session.commit()
    return user_id


async def _fund_treasury(session, amount) -> None:
    await ensure_scrip_currency(session)
    await ensure_treasury_account(session)
    bank = Bank(session)
    bank_id = await bank.get_bank_account_id()
    with _root_context(session):
        tid = await _treasury_account_id(session)
        await bank.transfer(bank_id, tid, Decimal(amount), SCRIP_SYMBOL)
    await session.commit()


def _weights(settings):
    return {
        "views": Decimal(settings["score_weight_views"]),
        "reactions": Decimal(settings["score_weight_reactions"]),
        "replies": Decimal(settings["score_weight_replies"]),
        "tips": Decimal(settings["score_weight_tips"]),
        "unlocks": Decimal(settings["score_weight_unlocks"]),
        "posts": Decimal(settings["score_weight_posts"]),
    }


# ===========================================================================
# Engagement score
# ===========================================================================


@pytest.mark.asyncio
async def test_engagement_score_weighted_sum():
    engine = await _init_db()
    async with get_session(engine) as s:
        a = await _make_user(s, user_id=100, username="alice")
        b = await _make_user(s, user_id=101, username="bob")

        # Alice authors two posts.
        s.add(Emoji(id=1, name=":heart:", shortcode="heart", unicode="\u2764"))
        s.add(Post(id=10, user_id=a, content="first"))
        s.add(Post(id=11, user_id=a, content="second"))
        await s.commit()

        # Activity ON Alice's posts within the window.
        for _ in range(3):
            s.add(PostView(post_id=10, viewer_user_id=b))
        s.add(Reaction(user_id=b, post_id=10, emoji_id=1))
        s.add(Post(id=12, user_id=b, content="reply", reply_to_id=10))  # reply
        s.add(
            PostTip(
                user_id=b,
                post_id=10,
                amount=Decimal("5"),
                fee_amount=Decimal("0"),
                net_amount=Decimal("5"),
            )
        )
        s.add(
            PostUnlock(
                user_id=b,
                post_id=11,
                amount_paid=Decimal("3"),
                fee_amount=Decimal("0"),
                net_amount=Decimal("3"),
            )
        )
        await s.commit()

        settings = await get_monetization_settings(s)
        w = _weights(settings)
        # views=3, reactions=1, replies=1, tips=1, unlocks=1, posts=2
        expected = (
            3 * w["views"]
            + 1 * w["reactions"]
            + 1 * w["replies"]
            + 1 * w["tips"]
            + 1 * w["unlocks"]
            + 2 * w["posts"]
        ).quantize(Decimal("0.0001"))

        score, breakdown = await compute_engagement_score(s, a)
        assert score == expected
        assert breakdown["components"]["views"]["count"] == 3
        assert breakdown["components"]["posts"]["count"] == 2
        # Bob's score should not include Alice's activity (only his reply post).
        bob_score, _ = await compute_engagement_score(s, b)
        assert bob_score == (1 * w["posts"]).quantize(Decimal("0.0001"))

    await engine.dispose()


@pytest.mark.asyncio
async def test_deleted_posts_excluded_from_score():
    engine = await _init_db()
    async with get_session(engine) as s:
        a = await _make_user(s, user_id=100, username="alice")
        s.add(Post(id=10, user_id=a, content="live"))
        s.add(Post(id=11, user_id=a, content="gone", deleted=True))
        await s.commit()
        settings = await get_monetization_settings(s)
        w = _weights(settings)
        score, _ = await compute_engagement_score(s, a)
        # Only the one non-deleted post counts.
        assert score == (1 * w["posts"]).quantize(Decimal("0.0001"))
    await engine.dispose()


@pytest.mark.asyncio
async def test_refresh_monetized_engagement_scores_only_touches_monetized():
    """``refresh_monetized_engagement_scores`` recomputes and persists cached
    scores for monetized users (and only those), keeping the directory current
    between payout cycles (gap G4)."""
    engine = await _init_db()
    async with get_session(engine) as s:
        a = await _make_user(s, user_id=100, username="alice")  # monetized
        b = await _make_user(s, user_id=101, username="bob")  # not monetized
        viewer = await _make_user(s, user_id=102, username="vince")

        s.add(Post(id=10, user_id=a, content="a1"))
        s.add(Post(id=20, user_id=b, content="b1"))
        for _ in range(4):
            s.add(PostView(post_id=10, viewer_user_id=viewer))
        await s.commit()

        await set_user_monetization(s, a, True, set_by_user_id=1)
        await s.commit()

        # Both users start with the default (zero) cached score.
        alice = await s.get(User, a)
        bob = await s.get(User, b)
        assert alice.engagement_score_updated_at is None
        assert bob.engagement_score_updated_at is None

        count = await refresh_monetized_engagement_scores(s)
        await s.commit()

        assert count == 1  # only Alice is monetized

        alice = await s.get(User, a)
        bob = await s.get(User, b)
        # Alice's cached score is now populated and reflects her engagement.
        assert alice.engagement_score > Decimal("0")
        assert alice.engagement_score_updated_at is not None
        expected, _ = await compute_engagement_score(s, a)
        assert alice.engagement_score == expected
        # Bob (not monetized) was untouched.
        assert bob.engagement_score_updated_at is None
    await engine.dispose()


# ===========================================================================
# Monetization status toggle
# ===========================================================================


@pytest.mark.asyncio
async def test_set_monetization_grants_emblem_event_and_notification():
    engine = await _init_db()
    async with get_session(engine) as s:
        a = await _make_user(s, user_id=100, username="alice")

        user = await set_user_monetization(
            s, a, True, set_by_user_id=1, reason="great creator"
        )
        await s.commit()
        assert user.is_monetized is True
        assert user.monetized_at is not None

        emblem = await s.scalar(
            select(UserEmblem)
            .where(UserEmblem.user_id == a)
            .where(UserEmblem.emblem_type == EmblemType.MONETIZED.value)
        )
        assert emblem is not None

        event = await s.scalar(
            select(MonetizationEvent).where(MonetizationEvent.user_id == a)
        )
        assert event is not None and event.action == "monetized"
        assert event.set_by_user_id == 1

        notif = await s.scalar(select(Notification).where(Notification.user_id == a))
        assert notif is not None

        # Idempotent: setting True again records no new event.
        await set_user_monetization(s, a, True, set_by_user_id=1)
        await s.commit()
        events = (
            await s.exec(
                select(MonetizationEvent).where(MonetizationEvent.user_id == a)
            )
        ).all()
        assert len(events) == 1

        # Demonetize revokes the emblem and records a second event.
        await set_user_monetization(s, a, False, set_by_user_id=1)
        await s.commit()
        emblem2 = await s.scalar(
            select(UserEmblem)
            .where(UserEmblem.user_id == a)
            .where(UserEmblem.emblem_type == EmblemType.MONETIZED.value)
        )
        assert emblem2 is None
        events2 = (
            await s.exec(
                select(MonetizationEvent).where(MonetizationEvent.user_id == a)
            )
        ).all()
        assert len(events2) == 2

    await engine.dispose()


# ===========================================================================
# Payout cycle
# ===========================================================================


@pytest.mark.asyncio
async def test_payout_cycle_distributes_pool_proportionally():
    engine = await _init_db()
    async with get_session(engine) as s:
        a = await _make_user(s, user_id=100, username="alice")
        b = await _make_user(s, user_id=101, username="bob")
        c = await _make_user(s, user_id=102, username="carol")  # zero-score
        viewer = await _make_user(s, user_id=103, username="vince")

        # Fund the treasury and create windowed revenue.
        await _fund_treasury(s, Decimal("1000"))
        s.add(Post(id=10, user_id=a, content="a1"))
        s.add(Post(id=20, user_id=b, content="b1"))
        # Revenue inflow (fee) within the cycle window.
        s.add(
            PostTip(
                user_id=viewer,
                post_id=10,
                amount=Decimal("10"),
                fee_amount=Decimal("100"),
                net_amount=Decimal("10"),
            )
        )
        # Give Alice more engagement than Bob.
        for _ in range(6):
            s.add(PostView(post_id=10, viewer_user_id=viewer))
        for _ in range(2):
            s.add(PostView(post_id=20, viewer_user_id=viewer))
        await s.commit()

        # Monetize Alice, Bob and Carol.
        for uid in (a, b, c):
            await set_user_monetization(s, uid, True, set_by_user_id=1)
        await s.commit()

        settings = await get_monetization_settings(s)
        share = Decimal(settings["revenue_share_percent"])

        # Compute the expected window revenue + pool independently.
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        interval = int(settings["revenue_share_interval_hours"])
        revenue = await get_window_revenue(s, now - timedelta(hours=interval), now)
        assert revenue >= Decimal("100")

        a_before = await get_scrip_balance(s, a)
        b_before = await get_scrip_balance(s, b)

        summary = await run_payout_cycle(s, now=now)
        await s.commit()

        pool = Decimal(summary["pool_total"])
        assert pool == (revenue * share).quantize(Decimal("0.0001"))
        assert summary["paid_accounts"] == 2  # Carol skipped (zero score)

        # Carol got no payout record.
        carol_payout = await s.scalar(
            select(MonetizationPayout).where(MonetizationPayout.user_id == c)
        )
        assert carol_payout is None

        a_after = await get_scrip_balance(s, a)
        b_after = await get_scrip_balance(s, b)
        a_paid = a_after - a_before
        b_paid = b_after - b_before
        assert a_paid > 0 and b_paid > 0
        # Alice earned strictly more than Bob (higher engagement).
        assert a_paid > b_paid
        # Total distributed equals the pool (within rounding).
        assert abs((a_paid + b_paid) - pool) <= Decimal("0.0002")

    await engine.dispose()


@pytest.mark.asyncio
async def test_window_revenue_nets_out_refunds():
    """``get_window_revenue`` subtracts scrip clawed back via refunds in the
    same window and clamps the result at zero."""
    from datetime import datetime, timedelta, timezone

    from txwtf.core.model import BillingRefund

    engine = await _init_db()
    async with get_session(engine) as s:
        a = await _make_user(s, user_id=100, username="alice")
        viewer = await _make_user(s, user_id=101, username="vince")
        s.add(Post(id=10, user_id=a, content="a1"))
        # 100 scrip of fee revenue in the window.
        s.add(
            PostTip(
                user_id=viewer,
                post_id=10,
                amount=Decimal("10"),
                fee_amount=Decimal("100"),
                net_amount=Decimal("10"),
            )
        )
        # A refund clawing back 30 scrip in the same window.
        s.add(
            BillingRefund(
                payment_id=1,
                square_refund_id="ref-1",
                amount_cents=500,
                status="COMPLETED",
                scrip_clawed_back=Decimal("30"),
            )
        )
        await s.commit()

        # ``created_time`` on these rows is stamped by the *database* clock at
        # insert time (``server_default=func.now()``), which on SQLite has
        # whole-second resolution. Take the (exclusive) window end *after* the
        # rows have been committed, with a one-second margin: if it were
        # captured before an insert and the wall clock ticked over to the next
        # second in between, that row would land at or past the window end
        # and be excluded, making the test flake.
        def _window_end() -> datetime:
            return datetime.now(timezone.utc) + timedelta(seconds=1)

        start = datetime.now(timezone.utc) - timedelta(hours=24)
        revenue = await get_window_revenue(s, start, _window_end())
        assert revenue == Decimal("70")

        # A larger clawback drives gross negative → clamped at zero.
        s.add(
            BillingRefund(
                payment_id=1,
                square_refund_id="ref-2",
                amount_cents=5000,
                status="COMPLETED",
                scrip_clawed_back=Decimal("500"),
            )
        )
        await s.commit()
        revenue2 = await get_window_revenue(s, start, _window_end())
        assert revenue2 == Decimal("0")

    await engine.dispose()


async def test_payout_tiers_parsing_and_lookup():
    # Empty / blank → no tiers, flat 1.0 multiplier.
    assert parse_payout_tiers("") == []
    assert parse_payout_tiers("[]") == []
    mult, name = tier_for_score(Decimal("500"), [])
    assert mult == Decimal("1") and name is None

    raw = (
        '[{"name":"established","min_score":1000,"multiplier":1.5},'
        '{"name":"rising","min_score":100,"multiplier":1.25}]'
    )
    tiers = parse_payout_tiers(raw)
    # Sorted ascending by min_score.
    assert [t[2] for t in tiers] == ["rising", "established"]
    # Below the lowest threshold → flat.
    assert tier_for_score(Decimal("50"), tiers) == (Decimal("1"), None)
    # Within the rising band.
    assert tier_for_score(Decimal("500"), tiers) == (Decimal("1.25"), "rising")
    # At/above the established band.
    assert tier_for_score(Decimal("1000"), tiers) == (Decimal("1.5"), "established")
    assert tier_for_score(Decimal("9999"), tiers) == (Decimal("1.5"), "established")

    # Malformed payloads raise.
    with pytest.raises(ValueError):
        parse_payout_tiers("not json")
    with pytest.raises(ValueError):
        parse_payout_tiers('[{"min_score":-1,"multiplier":1}]')
    with pytest.raises(ValueError):
        parse_payout_tiers('[{"min_score":10,"multiplier":0}]')


@pytest.mark.asyncio
async def test_payout_cycle_honors_min_score_floor():
    engine = await _init_db()
    async with get_session(engine) as s:
        a = await _make_user(s, user_id=100, username="alice")
        b = await _make_user(s, user_id=101, username="bob")
        viewer = await _make_user(s, user_id=103, username="vince")

        await _fund_treasury(s, Decimal("1000"))
        s.add(Post(id=10, user_id=a, content="a1"))
        s.add(Post(id=20, user_id=b, content="b1"))
        s.add(
            PostTip(
                user_id=viewer,
                post_id=10,
                amount=Decimal("10"),
                fee_amount=Decimal("100"),
                net_amount=Decimal("10"),
            )
        )
        # Alice gets lots of views; Bob gets a single view (tiny score).
        for _ in range(20):
            s.add(PostView(post_id=10, viewer_user_id=viewer))
        s.add(PostView(post_id=20, viewer_user_id=viewer))
        await s.commit()

        for uid in (a, b):
            await set_user_monetization(s, uid, True, set_by_user_id=1)
        # Floor at 5: Bob (score ~1) is excluded, Alice (score ~20) qualifies.
        await update_monetization_settings(s, {"payout_min_score": "5"})
        await s.commit()

        b_before = await get_scrip_balance(s, b)
        summary = await run_payout_cycle(s)
        await s.commit()

        assert summary["paid_accounts"] == 1
        assert summary["payouts"][0]["user_id"] == a
        # Bob earned nothing (below the floor) and has no payout record.
        assert (await get_scrip_balance(s, b)) == b_before
        bob_payout = await s.scalar(
            select(MonetizationPayout).where(MonetizationPayout.user_id == b)
        )
        assert bob_payout is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_payout_cycle_applies_tier_multiplier():
    engine = await _init_db()
    async with get_session(engine) as s:
        a = await _make_user(s, user_id=100, username="alice")
        b = await _make_user(s, user_id=101, username="bob")
        viewer = await _make_user(s, user_id=103, username="vince")

        await _fund_treasury(s, Decimal("1000"))
        s.add(Post(id=10, user_id=a, content="a1"))
        s.add(Post(id=20, user_id=b, content="b1"))
        s.add(
            PostTip(
                user_id=viewer,
                post_id=10,
                amount=Decimal("10"),
                fee_amount=Decimal("100"),
                net_amount=Decimal("10"),
            )
        )
        # Alice: 50 views (score 50). Bob: 10 views (score 10).
        for _ in range(50):
            s.add(PostView(post_id=10, viewer_user_id=viewer))
        for _ in range(10):
            s.add(PostView(post_id=20, viewer_user_id=viewer))
        await s.commit()

        for uid in (a, b):
            await set_user_monetization(s, uid, True, set_by_user_id=1)
        # Tier boosts the score≥40 band 3x; Alice qualifies, Bob does not.
        await update_monetization_settings(
            s,
            {
                "payout_tiers": [
                    {"name": "top", "min_score": 40, "multiplier": 3},
                ]
            },
        )
        await s.commit()

        a_before = await get_scrip_balance(s, a)
        b_before = await get_scrip_balance(s, b)
        summary = await run_payout_cycle(s)
        await s.commit()
        paid_a = (await get_scrip_balance(s, a)) - a_before
        paid_b = (await get_scrip_balance(s, b)) - b_before

        assert paid_a > 0 and paid_b > 0
        entry_a = next(e for e in summary["payouts"] if e["user_id"] == a)
        assert entry_a["tier"] == "top"
        assert Decimal(entry_a["tier_multiplier"]) == Decimal("3")
        entry_b = next(e for e in summary["payouts"] if e["user_id"] == b)
        assert entry_b["tier"] is None
        assert Decimal(entry_b["tier_multiplier"]) == Decimal("1")
        # Weighted ratio is (50×3):(10×1) = 15:1, so Alice earns >10× Bob.
        assert paid_a > paid_b * 10
    await engine.dispose()


@pytest.mark.asyncio
async def test_payout_cycle_no_revenue_pays_nothing():
    engine = await _init_db()
    async with get_session(engine) as s:
        a = await _make_user(s, user_id=100, username="alice")
        await _fund_treasury(s, Decimal("1000"))
        s.add(Post(id=10, user_id=a, content="a1"))
        await s.commit()
        await set_user_monetization(s, a, True, set_by_user_id=1)
        await s.commit()

        summary = await run_payout_cycle(s)
        await s.commit()
        assert summary["paid_accounts"] == 0
        assert Decimal(summary["pool_total"]) == Decimal("0")
    await engine.dispose()


# ===========================================================================
# HTTP API surface
# ===========================================================================


@asynccontextmanager
async def get_client(app: FastAPI, headers=None):
    if headers is None:
        headers = {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://localhost", headers=headers
    ) as ac:
        yield ac


class TestMonetizationAPI(unittest.IsolatedAsyncioTestCase):
    """Permission gating + self-service + user-list filters."""

    async def asyncSetUp(self):
        await reset_test_database()
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_user(self, manager):
        fakeuser = gen_user()
        username = f"{fakeuser.username[:20]}_{uuid4().hex[:8]}"
        email = f"{uuid4().hex[:8]}_{fakeuser.email}"
        async with get_client(manager.app) as ac:
            reg = await ac.post(
                "/user/register",
                json={
                    "username": username,
                    "password": fakeuser.password,
                    "verify_password": fakeuser.password,
                    "name": fakeuser.name,
                    "email": email,
                    "add_user_to_default_group": True,
                },
            )
            assert reg.status_code == 200, reg.text
            login = await ac.post(
                "/user/login",
                json={"username": username, "password": fakeuser.password},
            )
            assert login.status_code == 200, login.text
            token = login.json()["token"]
        async with get_session(self._app._engine) as session:
            res = await session.exec(select(User).where(User.username == username))
            uid = res.first().id
        return {"Authorization": f"Bearer {token}"}, uid, username

    async def test_admin_endpoints_require_permission(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            admin_h, admin_id, _ = await self._register_user(manager)  # id==1 admin
            user_h, user_id, _ = await self._register_user(manager)

            # Non-admin is denied on admin endpoints.
            async with get_client(manager.app, user_h) as ac:
                r = await ac.get("/admin/monetization/accounts")
                self.assertIn(r.status_code, (401, 403), r.text)
                r = await ac.put(
                    f"/admin/users/{user_id}/monetization",
                    json={"is_monetized": True},
                )
                self.assertIn(r.status_code, (401, 403), r.text)
                r = await ac.get("/admin/monetization/analytics")
                self.assertIn(r.status_code, (401, 403), r.text)

            # Admin can toggle and read.
            async with get_client(manager.app, admin_h) as ac:
                r = await ac.put(
                    f"/admin/users/{user_id}/monetization",
                    json={"is_monetized": True, "reason": "good"},
                )
                self.assertEqual(r.status_code, 200, r.text)
                self.assertTrue(r.json()["is_monetized"])

                r = await ac.get("/admin/monetization/accounts?status=monetized")
                self.assertEqual(r.status_code, 200, r.text)
                ids = [a["user_id"] for a in r.json()["accounts"]]
                self.assertIn(user_id, ids)

                r = await ac.get("/admin/monetization/analytics")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertGreaterEqual(r.json()["total_monetized"], 1)

    async def test_self_monetization_status(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            await self._register_user(manager)  # admin
            user_h, user_id, _ = await self._register_user(manager)
            async with get_client(manager.app, user_h) as ac:
                r = await ac.get("/social/monetization/me")
                self.assertEqual(r.status_code, 200, r.text)
                body = r.json()
                self.assertEqual(body["user_id"], user_id)
                self.assertFalse(body["is_monetized"])
                self.assertIn("breakdown", body)

    async def test_user_list_monetization_filter_and_sort(self):
        async with LifespanManager(self._app, startup_timeout=30) as manager:
            admin_h, _, _ = await self._register_user(manager)
            user_h, user_id, _ = await self._register_user(manager)

            # Monetize the second user via admin.
            async with get_client(manager.app, admin_h) as ac:
                r = await ac.put(
                    f"/admin/users/{user_id}/monetization",
                    json={"is_monetized": True},
                )
                self.assertEqual(r.status_code, 200, r.text)

            # Filter to monetized only.
            async with get_client(manager.app, admin_h) as ac:
                r = await ac.get("/user/list?is_monetized=true")
                self.assertEqual(r.status_code, 200, r.text)
                users = r.json()["users"]
                self.assertTrue(users)
                self.assertTrue(all(u["is_monetized"] for u in users))
                self.assertIn(user_id, [u["id"] for u in users])

                # Sort by engagement score is accepted and returns the field.
                r = await ac.get("/user/list?order_by=engagement_score&order_desc=true")
                self.assertEqual(r.status_code, 200, r.text)
                self.assertIn("engagement_score", r.json()["users"][0])
