"""Tests for `txwtf.core.billing` — SKU registry, scrip-pack order
lifecycle, refunds with claw-back, and quota-contract create/cancel/resume.

All currency goes through the Bank API via `txwtf.core.scrip` — no
direct ledger writes here.
"""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal

import pytest
from sqlmodel import SQLModel, select

from txwtf.core.bank import Bank
from txwtf.core.billing import (
    BillingError,
    cancel_contract,
    create_contract,
    create_order,
    credit_order,
    get_sku,
    list_contracts,
    list_skus,
    mark_order_failed,
    mark_order_paid,
    mark_order_pending,
    refund_order,
    resume_contract,
    upsert_sku,
)
from txwtf.core.db import get_engine, get_session, ensure_system_user
from txwtf.core.events import (
    EventType,
    init_event_bus,
    is_event_bus_initialized,
    shutdown_event_bus,
)
from txwtf.core.model import (
    BillingPayment,
    BillingRefund,
    ContractStatus,
    OrderStatus,
    QuotaContract,
    SKUKind,
    User,
)
from txwtf.core.scrip import get_scrip_balance, mint_scrip


async def _init_db():
    engine = get_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    await ensure_system_user(engine)
    return engine


async def _make_user(session, *, user_id: int = 100, username: str = "alice") -> int:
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


# ---------------------------------------------------------------------------
# SKU registry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upsert_scrip_pack_validates_inputs():
    engine = await _init_db()
    async with get_session(engine) as s:
        with pytest.raises(BillingError):
            await upsert_sku(
                s,
                code="bad",
                kind=SKUKind.SCRIP_PACK,
                name="Bad",
                price_cents=0,
                scrip_amount=Decimal("1"),
            )
        with pytest.raises(BillingError):
            await upsert_sku(
                s,
                code="bad",
                kind=SKUKind.SCRIP_PACK,
                name="Bad",
                price_cents=500,
                scrip_amount=Decimal("0"),
            )


@pytest.mark.asyncio
async def test_upsert_quota_validates_inputs():
    engine = await _init_db()
    async with get_session(engine) as s:
        with pytest.raises(BillingError):
            await upsert_sku(
                s,
                code="bad",
                kind=SKUKind.QUOTA_MAILBOX,
                name="Bad",
            )


@pytest.mark.asyncio
async def test_upsert_creates_then_updates():
    engine = await _init_db()
    async with get_session(engine) as s:
        sku = await upsert_sku(
            s,
            code="pack-5",
            kind=SKUKind.SCRIP_PACK,
            name="Pack $5",
            price_cents=500,
            scrip_amount=Decimal("5"),
        )
        await s.commit()
        sku_id = sku.id
        sku2 = await upsert_sku(
            s,
            code="pack-5",
            kind=SKUKind.SCRIP_PACK,
            name="Pack $5 v2",
            price_cents=500,
            scrip_amount=Decimal("6"),
        )
        await s.commit()
        assert sku2.id == sku_id
        assert sku2.scrip_amount == Decimal("6")


@pytest.mark.asyncio
async def test_list_skus_filters_by_kind_and_enabled():
    engine = await _init_db()
    async with get_session(engine) as s:
        await upsert_sku(
            s,
            code="pack-5",
            kind=SKUKind.SCRIP_PACK,
            name="Pack",
            price_cents=500,
            scrip_amount=Decimal("5"),
        )
        await upsert_sku(
            s,
            code="mb",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Mailbox",
            daily_scrip_cost=Decimal("0.10"),
        )
        await upsert_sku(
            s,
            code="off",
            kind=SKUKind.QUOTA_ALIAS,
            name="Off",
            daily_scrip_cost=Decimal("0.01"),
            enabled=False,
        )
        await s.commit()
        all_packs = await list_skus(s, kind=SKUKind.SCRIP_PACK)
        assert {x.code for x in all_packs} == {"pack-5"}
        only_enabled = await list_skus(s)
        assert {x.code for x in only_enabled} == {"pack-5", "mb"}
        with_disabled = await list_skus(s, enabled_only=False)
        assert {x.code for x in with_disabled} == {"pack-5", "mb", "off"}


# ---------------------------------------------------------------------------
# Order lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_order_for_quota_sku_rejected():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await upsert_sku(
            s,
            code="mb",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Mailbox",
            daily_scrip_cost=Decimal("0.10"),
        )
        await s.commit()
        with pytest.raises(BillingError):
            await create_order(s, user_id=100, sku_code="mb")


@pytest.mark.asyncio
async def test_full_happy_path_creates_credits_scrip():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await upsert_sku(
            s,
            code="pack-5",
            kind=SKUKind.SCRIP_PACK,
            name="Pack $5",
            price_cents=500,
            scrip_amount=Decimal("5"),
        )
        await s.commit()

        order = await create_order(s, user_id=100, sku_code="pack-5")
        await s.commit()
        assert order.status == OrderStatus.DRAFT
        assert order.idempotency_key

        await mark_order_pending(s, order.id, square_order_id="sq-1")
        await s.commit()

        payment = await mark_order_paid(
            s,
            order.id,
            square_payment_id="pay-1",
            amount_cents=500,
            currency="USD",
            raw_json={"id": "pay-1"},
        )
        await s.commit()
        assert payment.id is not None

        await s.refresh(order)
        assert order.status == OrderStatus.PAID

        await credit_order(s, order.id)
        await s.commit()

        await s.refresh(order)
        assert order.status == OrderStatus.CREDITED
        assert await get_scrip_balance(s, 100) == Decimal("5.0000")


@pytest.mark.asyncio
async def test_credit_order_emits_balance_changed_on_buyer_bank_channel():
    # The SPA's live SCRIP balance listens for this exact event type on this
    # channel (cy-pca/txwtf-spa's frontend/__tests__/scrip-topup-wiring.test.js pins that side).
    if is_event_bus_initialized():
        await shutdown_event_bus()
    bus = await init_event_bus()
    received = []

    async def capture(event):
        if event.event_type == EventType.BANK_BALANCE_CHANGED:
            received.append(event)

    await bus.subscribe("events.bank.100", capture)
    try:
        engine = await _init_db()
        async with get_session(engine) as s:
            await _make_user(s)
            await upsert_sku(
                s,
                code="pack-5",
                kind=SKUKind.SCRIP_PACK,
                name="Pack $5",
                price_cents=500,
                scrip_amount=Decimal("5"),
            )
            order = await create_order(s, user_id=100, sku_code="pack-5")
            await s.commit()
            await mark_order_paid(
                s,
                order.id,
                square_payment_id="pay-1",
                amount_cents=500,
                currency="USD",
                raw_json={"id": "pay-1"},
            )
            await s.commit()
            await credit_order(s, order.id)
            await s.commit()
            buyer_account = await Bank(s).account("alice")

        await asyncio.sleep(0.1)
        assert len(received) == 1
        event = received[0]
        assert event.event_type.value == "bank.balance_changed"
        assert event.channel == "events.bank.100"
        assert event.target_user_ids == [100]
        assert event.data["account_id"] == buyer_account
        assert event.data["currency"] == "SCRIP"
        assert Decimal(event.data["balance"]) == Decimal("5")
    finally:
        await shutdown_event_bus()


@pytest.mark.asyncio
async def test_credit_order_idempotent():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await upsert_sku(
            s,
            code="pack-5",
            kind=SKUKind.SCRIP_PACK,
            name="Pack",
            price_cents=500,
            scrip_amount=Decimal("5"),
        )
        await s.commit()
        order = await create_order(s, user_id=100, sku_code="pack-5")
        await mark_order_paid(
            s,
            order.id,
            square_payment_id="p1",
            amount_cents=500,
            currency="USD",
        )
        await credit_order(s, order.id)
        await s.commit()
        # Second call is a no-op.
        await credit_order(s, order.id)
        await s.commit()
        assert await get_scrip_balance(s, 100) == Decimal("5.0000")


@pytest.mark.asyncio
async def test_mark_order_paid_idempotent_on_payment_id():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await upsert_sku(
            s,
            code="pack-5",
            kind=SKUKind.SCRIP_PACK,
            name="Pack",
            price_cents=500,
            scrip_amount=Decimal("5"),
        )
        await s.commit()
        order = await create_order(s, user_id=100, sku_code="pack-5")
        p1 = await mark_order_paid(
            s,
            order.id,
            square_payment_id="P",
            amount_cents=500,
            currency="USD",
        )
        await s.commit()
        p2 = await mark_order_paid(
            s,
            order.id,
            square_payment_id="P",
            amount_cents=500,
            currency="USD",
        )
        assert p1.id == p2.id
        rows = (await s.exec(select(BillingPayment))).all()
        assert len(rows) == 1


@pytest.mark.asyncio
async def test_mark_order_failed_blocks_credit():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await upsert_sku(
            s,
            code="pack-5",
            kind=SKUKind.SCRIP_PACK,
            name="Pack",
            price_cents=500,
            scrip_amount=Decimal("5"),
        )
        await s.commit()
        order = await create_order(s, user_id=100, sku_code="pack-5")
        await mark_order_failed(s, order.id, "card_declined")
        await s.commit()
        with pytest.raises(BillingError):
            await credit_order(s, order.id)


@pytest.mark.asyncio
async def test_refund_claws_back_scrip_pro_rata():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await upsert_sku(
            s,
            code="pack-10",
            kind=SKUKind.SCRIP_PACK,
            name="Pack $10",
            price_cents=1000,
            scrip_amount=Decimal("10"),
        )
        await s.commit()
        order = await create_order(s, user_id=100, sku_code="pack-10")
        payment = await mark_order_paid(
            s,
            order.id,
            square_payment_id="p",
            amount_cents=1000,
            currency="USD",
        )
        await credit_order(s, order.id)
        await s.commit()
        assert await get_scrip_balance(s, 100) == Decimal("10.0000")

        # Half-refund: $5 of $10 → 5 SCRIP clawed back.
        refund = await refund_order(
            s,
            order.id,
            payment_id=payment.id,
            square_refund_id="r1",
            amount_cents=500,
        )
        await s.commit()
        assert refund.scrip_clawed_back == Decimal("5.0000")
        assert await get_scrip_balance(s, 100) == Decimal("5.0000")

        # Idempotent on square_refund_id.
        again = await refund_order(
            s,
            order.id,
            payment_id=payment.id,
            square_refund_id="r1",
            amount_cents=500,
        )
        assert again.id == refund.id
        rows = (await s.exec(select(BillingRefund))).all()
        assert len(rows) == 1


# ---------------------------------------------------------------------------
# Contract lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_contract_charges_day_zero_when_funded():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, 100, Decimal("10"), "seed")
        await s.commit()
        await upsert_sku(
            s,
            code="mb",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Mailbox",
            daily_scrip_cost=Decimal("1"),
        )
        await s.commit()
        contract = await create_contract(
            s,
            user_id=100,
            sku_code="mb",
            today=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await s.commit()
        assert contract.status == ContractStatus.ACTIVE
        assert await get_scrip_balance(s, 100) == Decimal("9")


@pytest.mark.asyncio
async def test_create_contract_lapses_when_underfunded():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await upsert_sku(
            s,
            code="mb",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Mailbox",
            daily_scrip_cost=Decimal("1"),
        )
        await s.commit()
        contract = await create_contract(
            s,
            user_id=100,
            sku_code="mb",
            today=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await s.commit()
        assert contract.status == ContractStatus.LAPSED


@pytest.mark.asyncio
async def test_cancel_contract_is_idempotent():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, 100, Decimal("10"), "seed")
        await s.commit()
        await upsert_sku(
            s,
            code="mb",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Mailbox",
            daily_scrip_cost=Decimal("1"),
        )
        await s.commit()
        contract = await create_contract(
            s,
            user_id=100,
            sku_code="mb",
            today=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await s.commit()
        await cancel_contract(s, contract.id)
        await cancel_contract(s, contract.id)  # no-op
        await s.commit()
        await s.refresh(contract)
        assert contract.status == ContractStatus.CANCELLED


@pytest.mark.asyncio
async def test_resume_after_topup_succeeds():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await upsert_sku(
            s,
            code="mb",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Mailbox",
            daily_scrip_cost=Decimal("1"),
        )
        await s.commit()
        contract = await create_contract(
            s,
            user_id=100,
            sku_code="mb",
            today=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await s.commit()
        assert contract.status == ContractStatus.LAPSED
        await mint_scrip(s, 100, Decimal("10"), "topup")
        await s.commit()
        await resume_contract(
            s, contract.id, today=datetime(2026, 1, 2, tzinfo=timezone.utc)
        )
        await s.commit()
        await s.refresh(contract)
        assert contract.status == ContractStatus.ACTIVE


@pytest.mark.asyncio
async def test_resume_cancelled_contract_rejected():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s)
        await mint_scrip(s, 100, Decimal("10"), "seed")
        await s.commit()
        await upsert_sku(
            s,
            code="mb",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Mailbox",
            daily_scrip_cost=Decimal("1"),
        )
        await s.commit()
        contract = await create_contract(
            s,
            user_id=100,
            sku_code="mb",
            today=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await cancel_contract(s, contract.id)
        await s.commit()
        with pytest.raises(BillingError):
            await resume_contract(s, contract.id)


@pytest.mark.asyncio
async def test_list_contracts_filters_by_user_and_status():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=100, username="alice")
        await _make_user(s, user_id=101, username="bob")
        await mint_scrip(s, 100, Decimal("10"), "seed")
        await mint_scrip(s, 101, Decimal("10"), "seed")
        await s.commit()
        await upsert_sku(
            s,
            code="mb",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Mailbox",
            daily_scrip_cost=Decimal("1"),
        )
        await s.commit()
        await create_contract(
            s,
            user_id=100,
            sku_code="mb",
            today=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await create_contract(
            s,
            user_id=101,
            sku_code="mb",
            today=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await s.commit()
        only_alice = await list_contracts(s, user_id=100)
        assert len(only_alice) == 1 and only_alice[0].user_id == 100
        active = await list_contracts(s, status=ContractStatus.ACTIVE)
        assert len(active) == 2


# ---------------------------------------------------------------------------
# Conservation: bank balance always mirrors total user scrip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_total_scrip_sums_to_zero_via_bank_api():
    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=100, username="alice")
        await _make_user(s, user_id=101, username="bob")
        await upsert_sku(
            s,
            code="pack-5",
            kind=SKUKind.SCRIP_PACK,
            name="Pack",
            price_cents=500,
            scrip_amount=Decimal("5"),
        )
        await s.commit()

        for uid in (100, 101):
            order = await create_order(s, user_id=uid, sku_code="pack-5")
            await mark_order_paid(
                s,
                order.id,
                square_payment_id=f"p-{uid}",
                amount_cents=500,
                currency="USD",
            )
            await credit_order(s, order.id)
            await s.commit()

        bank = Bank(s)
        bank_id = await bank.get_bank_account_id()
        bank_bal = await bank.balance(bank_id, "SCRIP")
        alice_bal = await get_scrip_balance(s, 100)
        bob_bal = await get_scrip_balance(s, 101)
        from txwtf.core.scrip import get_scrip_reserve_balance

        reserve_bal = await get_scrip_reserve_balance(s)
        # All currency sums to zero relative to __bank__'s negative balance.
        assert bank_bal + reserve_bal + alice_bal + bob_bal == Decimal("0")


@pytest.mark.asyncio
async def test_reserve_absorbs_quota_charges_and_funds_next_purchase():
    """Daily quota debits accumulate in __scrip_reserve__; the next
    scrip-pack purchase draws from the reserve before minting from
    __bank__.
    """
    from txwtf.core.scrip import (
        _charge_one_contract,
        _midnight_utc,
        ensure_scrip_currency,
        get_scrip_reserve_balance,
    )

    engine = await _init_db()
    async with get_session(engine) as s:
        # Two users: payer (will buy a pack), worker (will burn scrip via
        # contract so the reserve has stock)
        await _make_user(s, user_id=200, username="payer")
        await _make_user(s, user_id=201, username="worker")
        await ensure_scrip_currency(s)

        # Pre-fund worker so contract charges succeed.
        await mint_scrip(
            s, user_id=201, amount=Decimal("20"), reason="seed_for_reserve_test"
        )

        # SKUs: a quota contract and a scrip pack.
        await upsert_sku(
            s,
            code="mb-daily",
            kind=SKUKind.QUOTA_MAILBOX,
            name="MB",
            daily_scrip_cost=Decimal("10"),
        )
        await upsert_sku(
            s,
            code="pack-3",
            kind=SKUKind.SCRIP_PACK,
            name="Pack3",
            price_cents=300,
            scrip_amount=Decimal("3"),
        )
        await s.commit()

        # Worker takes a contract and gets billed twice — reserve gains 20.
        contract = await create_contract(
            s,
            user_id=201,
            sku_code="mb-daily",
        )
        await s.commit()
        await _charge_one_contract(s, contract, _midnight_utc())
        await s.commit()
        from datetime import timedelta

        await _charge_one_contract(
            s,
            contract,
            _midnight_utc() + timedelta(days=1),
        )
        await s.commit()

        reserve_before = await get_scrip_reserve_balance(s)
        assert reserve_before == Decimal("20")

        bank = Bank(s)
        bank_id = await bank.get_bank_account_id()
        bank_before = await bank.balance(bank_id, "SCRIP")

        # Payer buys a 3-scrip pack — should be served entirely from reserve;
        # __bank__ does NOT mint anything new.
        order = await create_order(s, user_id=200, sku_code="pack-3")
        await mark_order_paid(
            s,
            order.id,
            square_payment_id="sq-1",
            amount_cents=300,
            currency="USD",
        )
        await credit_order(s, order.id)
        await s.commit()

        reserve_after = await get_scrip_reserve_balance(s)
        bank_after = await bank.balance(bank_id, "SCRIP")
        assert reserve_after == Decimal("17")  # 20 - 3
        assert bank_after == bank_before  # no new mint


@pytest.mark.asyncio
async def test_reserve_short_falls_through_to_bank_mint():
    """When the reserve has less than the requested scrip-pack amount,
    only the shortfall is minted from __bank__ and the rest is drawn
    from the reserve.
    """
    from txwtf.core.scrip import (
        ensure_scrip_currency,
        get_scrip_reserve_balance,
    )

    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=300, username="charlie")
        await ensure_scrip_currency(s)

        # Manually seed the reserve with a small balance via a contrived
        # round-trip: mint to a throwaway user, then debit-to-reserve.
        await _make_user(s, user_id=301, username="seed")
        await mint_scrip(s, user_id=301, amount=Decimal("2"), reason="seed")
        from txwtf.core.scrip import debit_user_to_reserve

        await debit_user_to_reserve(
            s,
            user_id=301,
            amount=Decimal("2"),
            reason="seed_reserve",
        )
        assert (await get_scrip_reserve_balance(s)) == Decimal("2")

        await upsert_sku(
            s,
            code="pack-5",
            kind=SKUKind.SCRIP_PACK,
            name="Pack",
            price_cents=500,
            scrip_amount=Decimal("5"),
        )
        await s.commit()

        bank = Bank(s)
        bank_id = await bank.get_bank_account_id()
        bank_before = await bank.balance(bank_id, "SCRIP")

        order = await create_order(s, user_id=300, sku_code="pack-5")
        await mark_order_paid(
            s,
            order.id,
            square_payment_id="sq-x",
            amount_cents=500,
            currency="USD",
        )
        await credit_order(s, order.id)
        await s.commit()

        # Reserve drained, bank minted only the 3-unit shortfall.
        assert (await get_scrip_reserve_balance(s)) == Decimal("0")
        bank_after = await bank.balance(bank_id, "SCRIP")
        assert bank_before - bank_after == Decimal("3")
        assert (await get_scrip_balance(s, 300)) == Decimal("5")


@pytest.mark.asyncio
async def test_suspended_contract_marks_mailbox_suspended():
    """When a QUOTA_MAILBOX contract is suspended for non-payment, the
    linked EmailAddress row is flipped to MailboxStatus.SUSPENDED so the
    mailbox API can refuse access.  When the user tops up and the
    contract resumes, the mailbox returns to ACTIVE.
    """
    from txwtf.core.model import (
        EmailAddress,
        EmailAddressType,
        MailboxStatus,
    )
    from txwtf.core.scrip import _charge_one_contract

    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=400, username="dave")
        await upsert_sku(
            s,
            code="mb-sus",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Mailbox",
            daily_scrip_cost=Decimal("1"),
        )
        await s.commit()

        # Provision a real EmailAddress row and link it to the contract.
        addr = EmailAddress(
            email="dave@example.invalid",
            domain="example.invalid",
            owner_user_id=400,
            address_type=EmailAddressType.PRIMARY,
            status=MailboxStatus.ACTIVE,
        )
        s.add(addr)
        await s.commit()
        await s.refresh(addr)

        contract = await create_contract(
            s,
            user_id=400,
            sku_code="mb-sus",
            today=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        contract.email_address_id = addr.id
        s.add(contract)
        await s.commit()
        # Day 0: no funds → LAPSED.
        assert contract.status == ContractStatus.LAPSED
        await s.refresh(addr)
        assert addr.status == MailboxStatus.ACTIVE  # still active in grace

        # Drive past the grace period: charge_one_contract for many days.
        for d in range(2, 12):
            await _charge_one_contract(
                s,
                contract,
                datetime(2026, 1, d, tzinfo=timezone.utc),
            )
        await s.commit()
        await s.refresh(contract)
        await s.refresh(addr)
        assert contract.status == ContractStatus.SUSPENDED
        assert addr.status == MailboxStatus.SUSPENDED

        # Top up + resume → mailbox returns to ACTIVE.
        await mint_scrip(s, 400, Decimal("10"), "topup")
        await s.commit()
        await resume_contract(
            s,
            contract.id,
            today=datetime(2026, 1, 13, tzinfo=timezone.utc),
        )
        await s.commit()
        await s.refresh(contract)
        await s.refresh(addr)
        assert contract.status == ContractStatus.ACTIVE
        assert addr.status == MailboxStatus.ACTIVE


@pytest.mark.asyncio
async def test_change_contract_sku_reduces_daily_charge():
    """When a user downgrades their quota the contract is re-priced;
    subsequent daily charges use the new (lower) rate, not the old one.
    """
    from txwtf.core.billing import change_contract_sku
    from txwtf.core.scrip import _charge_one_contract

    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=500, username="erin")
        await upsert_sku(
            s,
            code="mb-big",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Big mailbox",
            daily_scrip_cost=Decimal("5"),
        )
        await upsert_sku(
            s,
            code="mb-small",
            kind=SKUKind.QUOTA_MAILBOX,
            name="Small mailbox",
            daily_scrip_cost=Decimal("1"),
        )
        await s.commit()
        await mint_scrip(s, 500, Decimal("100"), "topup")
        await s.commit()

        contract = await create_contract(
            s,
            user_id=500,
            sku_code="mb-big",
            today=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await s.commit()
        await s.refresh(contract)
        assert contract.daily_scrip_cost == Decimal("5")
        # Day 0 charged 5 → 95
        assert (await get_scrip_balance(s, 500)) == Decimal("95")

        # Downgrade.
        await change_contract_sku(
            s,
            contract.id,
            new_sku_code="mb-small",
        )
        await s.commit()
        await s.refresh(contract)
        assert contract.sku_code == "mb-small"
        assert contract.daily_scrip_cost == Decimal("1")

        # Next-day charge should be 1, not 5.
        await _charge_one_contract(
            s,
            contract,
            datetime(2026, 1, 2, tzinfo=timezone.utc),
        )
        await s.commit()
        # Balance: 95 - 1 = 94
        assert (await get_scrip_balance(s, 500)) == Decimal("94")


@pytest.mark.asyncio
async def test_change_contract_sku_rejects_kind_mismatch():
    from txwtf.core.billing import change_contract_sku

    engine = await _init_db()
    async with get_session(engine) as s:
        await _make_user(s, user_id=600, username="frank")
        await upsert_sku(
            s,
            code="mb-x",
            kind=SKUKind.QUOTA_MAILBOX,
            name="MB",
            daily_scrip_cost=Decimal("1"),
        )
        await upsert_sku(
            s,
            code="al-x",
            kind=SKUKind.QUOTA_ALIAS,
            name="Alias",
            daily_scrip_cost=Decimal("1"),
        )
        await s.commit()
        await mint_scrip(s, 600, Decimal("10"), "topup")
        await s.commit()
        contract = await create_contract(
            s,
            user_id=600,
            sku_code="mb-x",
            today=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await s.commit()
        with pytest.raises(BillingError, match="kind mismatch"):
            await change_contract_sku(
                s,
                contract.id,
                new_sku_code="al-x",
            )
