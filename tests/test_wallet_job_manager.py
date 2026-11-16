import asyncio
from decimal import Decimal
from typing import List, Tuple

import pytest

from txwtf.core.db import ensure_system_user, get_engine, get_session, init_db
from txwtf.core.jobs import (
    ShardedWalletJobQueue,
    WalletJobManager,
    WalletJobType,
)
from txwtf.core.model import (
    BankAccount,
    ExternalWithdrawal,
    User,
    WalletConfig,
    WithdrawalStatus,
)


@pytest.mark.asyncio
async def test_sharded_wallet_job_queue_processes_jobs():
    processed: List[Tuple[str, str]] = []

    async def handler(work_item):
        # Simulate work and capture execution order
        await asyncio.sleep(0)
        processed.append(
            (work_item.job_type.value, work_item.currency_symbol or "GLOBAL")
        )

    queue = ShardedWalletJobQueue(
        handler,
        workers_per_shard=1,
        max_queue_size=10,
        idle_poll_interval=0.01,
    )
    await queue.start()

    await queue.enqueue(WalletJobType.SCAN_DEPOSITS, currency_symbol="BTC")
    await queue.enqueue(WalletJobType.SCAN_DEPOSITS, currency_symbol="LTC")
    await queue.enqueue(WalletJobType.CLEANUP_CODES)

    await queue.wait_for_all(timeout=1)
    await queue.stop()

    assert {job for job, _ in processed} == {
        WalletJobType.SCAN_DEPOSITS.value,
        WalletJobType.CLEANUP_CODES.value,
    }
    assert any(currency == "BTC" for _, currency in processed)
    assert any(currency == "LTC" for _, currency in processed)


@pytest.mark.asyncio
async def test_wallet_job_manager_processes_withdrawals(monkeypatch):
    engine = get_engine("sqlite+aiosqlite://")
    await init_db(engine)
    await ensure_system_user(engine)

    async with get_session(engine) as session:
        session.add(WalletConfig(currency_symbol="BTC", enabled=True))
        session.add(WalletConfig(currency_symbol="LTC", enabled=True))
        await session.commit()

        users: List[User] = []
        accounts: List[BankAccount] = []
        for idx, symbol in enumerate(["BTC", "LTC"], start=1):
            user = User(
                username=f"user{idx}",
                email=f"user{idx}@example.com",
                password="hashed",
                name=f"User {idx}",
            )
            session.add(user)
            await session.commit()
            await session.refresh(user)
            account = BankAccount(user_id=user.id, name="primary", enabled=True)
            session.add(account)
            await session.commit()
            await session.refresh(account)
            users.append(user)
            accounts.append(account)
            withdrawal = ExternalWithdrawal(
                user_id=user.id,
                account_id=account.id,
                currency_symbol=symbol,
                to_address=f"addr{idx}",
                amount=Decimal("0.01"),
                network_fee=Decimal("0.0001"),
                total_deducted=Decimal("0.0101"),
                status=WithdrawalStatus.APPROVED,
            )
            session.add(withdrawal)
            await session.commit()

    processed: List[Tuple[str, int]] = []

    async def fake_process_withdrawal(session, withdrawal):
        processed.append((withdrawal.currency_symbol, withdrawal.id))
        withdrawal.status = WithdrawalStatus.BROADCAST
        session.add(withdrawal)
        await session.commit()

    monkeypatch.setattr(
        "txwtf.core.jobs.process_approved_withdrawal",
        fake_process_withdrawal,
    )

    manager = WalletJobManager(
        engine,
        interval_seconds=3600,
        deposit_interval_seconds=3600,
        confirmation_interval_seconds=3600,
        withdrawal_interval_seconds=1,
        code_cleanup_interval_seconds=3600,
        workers_per_currency=1,
        withdrawal_batch_size=5,
    )

    await manager.process_withdrawals_job()
    await manager.wait_for_idle(timeout=2)
    await manager.stop()
    await engine.dispose()

    assert {currency for currency, _ in processed} == {"BTC", "LTC"}
    assert len(processed) == 2
