"""Anti-regression security tests for the financial subsystems.

These tests are audit proofs: each exercises the ATTACKER PATH and asserts it
is BLOCKED, and (where useful) that the LEGITIMATE path still works. Each test
is designed so that REVERTING the corresponding hardening fix would make the
test FAIL.

Security findings proven here
-----------------------------
* FIN-1  Bank.transfer OVERDRAFT rejection (non-negative invariant).
    ``txwtf/core/bank.py`` — a transfer exceeding the source balance MUST
    raise ``BankError`` and leave both accounts untouched when
    ``allow_negative`` is off; the balance-checked / row-locked path must
    still commit a legitimate transfer. Reverting the balance guard would
    allow a negative balance and fail ``test_overdraft_transfer_rejected``.

* FIN-2  WITHDRAWAL double-spend safety (anti-double-spend proof).
    ``txwtf/core/wallet/withdrawal.py::process_approved_withdrawal`` — after
    the user is debited, if ``rpc.send_to_address`` raises:
      - ``WalletRPCUnavailable`` (transport/timeout — broadcast status
        AMBIGUOUS): the debit is NOT refunded and the withdrawal is held in
        FAILED state (refunding here would risk a double-spend).
      - plain ``WalletError`` (node REJECTED, tx never broadcast): the debit
        IS refunded and the withdrawal is FAILED with the balance restored.
    Reverting the ``node_rejected`` discrimination (i.e. refunding on every
    error, or refunding on none) would fail these two tests.

* FIN-3a Loan single-accept (conditional UPDATE guard).
    ``txwtf/core/loan.py::accept_offer`` — an already-ACCEPTED offer cannot be
    accepted again; exactly one loan is created and principal is funded once.

* FIN-3b Invite ``use_count`` cap (atomic UPDATE guard).
    ``txwtf/core/invites.py::use_invite_code`` — a code at ``max_uses`` cannot
    be consumed again; ``use_count`` never exceeds ``max_uses``.

* FIN-4a Billing ``create_contract`` ignores client-supplied pricing params.
    ``txwtf/core/billing.py::create_contract`` (SECURITY item #6) — the metered
    billing knobs in ``params_json`` (included_gb / overage_per_gb) are derived
    from the SKU's config, NOT from the caller-supplied ``params`` dict.

* FIN-4b Billing ``create_contract`` mailbox-ownership check.
    ``txwtf/api/billing.py::create_contract_endpoint`` (SECURITY item #7) —
    binding a contract to an ``email_address_id`` the caller does not own is
    rejected with 403 (someone else's mailbox) / 404 (nonexistent mailbox).
"""

from __future__ import annotations

import json
import unittest
from decimal import Decimal
from typing import Any, Dict, Tuple
from unittest.mock import patch

from asgi_lifespan import LifespanManager
from httpx import ASGITransport, AsyncClient
from sqlmodel import SQLModel, select

from txwtf.api import create_app
from txwtf.core import (
    add_group_permission,
    add_user_to_group,
    create_group,
    gen_user,
    register_user,
)
from txwtf.core.bank import Bank
from txwtf.core.billing import create_contract, upsert_sku
from txwtf.core.codes import ErrorCode, PermissionGroups
from txwtf.core.db import get_engine, get_session, init_db
from txwtf.core.errors import (
    BankError,
    InviteError,
    LoanError,
    WalletError,
    WalletRPCUnavailable,
)
from txwtf.core.invites import create_invite_code, use_invite_code
from txwtf.core.loan import InterestType, LoanService, LoanStatus
from txwtf.core.model import (
    BankAccount,
    EmailAddress,
    ExternalWithdrawal,
    InviteCodeUse,
    Loan,
    SKUKind,
    UserWalletSettings,
    WalletConfig,
    WithdrawalStatus,
    QuotaContract,
)

# ===========================================================================
# FIN-1: Bank.transfer overdraft rejection
# ===========================================================================


class TestBankOverdraft(unittest.IsolatedAsyncioTestCase):
    """FIN-1: a transfer exceeding the source balance must raise (no negative
    balance) when ``allow_negative`` is off, while the balance-checked path
    still commits a legitimate transfer."""

    async def _init_bank_db(self):
        # Mirror tests/test_bank.py: bare in-memory engine with the schema
        # created, no user context (bank ops run on the bootstrap session).
        engine = get_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        return engine

    async def test_overdraft_transfer_rejected(self):
        engine = await self._init_bank_db()
        async with get_session(engine) as session:
            bank = Bank(session)

            bank_id = await bank.account("__bank__")
            alice_id = await bank.account("alice")
            bob_id = await bank.account("bob")

            await bank.set_currency_description("USD", "US Dollar")
            # Fund alice with exactly 100 USD from the bank.
            await bank.allow_negative(bank_id, "USD", True, Decimal("1000"))
            await bank.transfer(bank_id, alice_id, Decimal("100.00"), "USD")

            self.assertEqual(await bank.balance(alice_id, "USD"), Decimal("100.00"))
            self.assertEqual(await bank.balance(bob_id, "USD"), Decimal("0"))

            # ATTACKER PATH: overdraft. alice has 100 but tries to send 200
            # to bob. allow_negative is OFF for alice, so this MUST raise and
            # move no money.
            with self.assertRaises(BankError):
                await bank.transfer(alice_id, bob_id, Decimal("200.00"), "USD")

            # Non-negative invariant: balances unchanged, no negative balance.
            self.assertEqual(await bank.balance(alice_id, "USD"), Decimal("100.00"))
            self.assertEqual(await bank.balance(bob_id, "USD"), Decimal("0"))

            # A boundary overdraft (100.01 > 100.00) is also rejected.
            with self.assertRaises(BankError):
                await bank.transfer(alice_id, bob_id, Decimal("100.01"), "USD")
            self.assertEqual(await bank.balance(alice_id, "USD"), Decimal("100.00"))

            # LEGITIMATE PATH: a transfer within balance still commits through
            # the (FOR-UPDATE-locked) balance-checked path.
            await bank.transfer(alice_id, bob_id, Decimal("60.00"), "USD")
            self.assertEqual(await bank.balance(alice_id, "USD"), Decimal("40.00"))
            self.assertEqual(await bank.balance(bob_id, "USD"), Decimal("60.00"))

            # The commit is durable in the ledger (proves the path committed,
            # not just mutated in-memory).
            ledger = await bank.ledger(bob_id, "USD")
            self.assertEqual(len(ledger), 1)
            self.assertEqual(ledger[0].amount, Decimal("60.00"))
            self.assertTrue(ledger[0].is_credit)


# ===========================================================================
# FIN-2: Withdrawal double-spend safety
# ===========================================================================


class _RaisingRPC:
    """Async-context wallet RPC stub whose ``send_to_address`` raises.

    ``validate_address`` succeeds so ``create_withdrawal_request`` proceeds all
    the way to the broadcast leg where ``send_to_address`` fails with the
    configured exception (mirrors ``StubRPC`` in tests/test_wallet.py)."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc
        self.send_called = False

    async def __aenter__(self) -> "_RaisingRPC":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def validate_address(self, address: str) -> Dict[str, Any]:
        return {"isvalid": True}

    async def send_to_address(
        self,
        address: str,
        amount: Decimal,
        comment: str = "",
        comment_to: str = "",
        subtract_fee: bool = False,
    ) -> str:
        self.send_called = True
        raise self._exc


class TestWithdrawalDoubleSpend(unittest.IsolatedAsyncioTestCase):
    """FIN-2: anti-double-spend proof for the withdrawal broadcast leg."""

    # --- setup helpers (mirror tests/test_wallet.py) -----------------------

    def _wallet_defaults(self) -> Dict[str, Any]:
        return {
            "rpc_host": "localhost",
            "rpc_port": 18443,
            "rpc_user": "user",
            "rpc_password": "pass",
            "required_confirmations": 1,
            "min_deposit": Decimal("0.0001"),
            "min_withdrawal": Decimal("0.0001"),
            "max_withdrawal": Decimal("0"),
            "default_fee_rate": Decimal("0.0001"),
            "min_fee_rate": Decimal("0.00001"),
            "max_fee_rate": Decimal("0.01"),
            "system_auto_approve_threshold": Decimal("1"),
            "verification_required_for_withdrawals": False,
            "enabled": True,
        }

    async def _setup_wallet_env(self, engine) -> Tuple[int, int]:
        """Register a user + funded BTC account with an enabled wallet config
        and an auto-approve threshold that lets a 0.5 BTC withdrawal auto-run
        straight through to the broadcast leg."""
        fake = gen_user()
        async with get_session(engine) as session:
            user = await register_user(
                session,
                fake.username,
                fake.password,
                fake.password,
                fake.name,
                fake.email,
                add_user_to_default_group=False,
            )
            account = BankAccount(user_id=user.id, name=f"user{user.id}", enabled=True)
            session.add(account)
            await session.commit()
            await session.refresh(account)
            user_id, account_id = user.id, account.id

        async with get_session(engine) as session:
            config = WalletConfig(currency_symbol="BTC", **self._wallet_defaults())
            session.add(config)
            await session.commit()

        async with get_session(engine) as session:
            bank = Bank(session)
            try:
                await bank.create_currency(
                    "BTC", description="BTC", max_issuance=Decimal("1000000")
                )
            except BankError:
                await bank.set_currency_max_issuance("BTC", Decimal("1000000"))

        # Fund the account with 1.5 BTC.
        async with get_session(engine) as session:
            bank = Bank(session)
            bank_account_id = await bank.get_bank_account_id()
            await bank.allow_negative(bank_account_id, "BTC", True, Decimal("1000000"))
            await bank.transfer(bank_account_id, account_id, Decimal("1.5"), "BTC")

        async with get_session(engine) as session:
            settings = UserWalletSettings(
                user_id=user_id,
                currency_symbol="BTC",
                auto_approve_threshold=Decimal("1"),
                require_2fa_for_withdrawals=False,
            )
            session.add(settings)
            await session.commit()

        return user_id, account_id

    async def _run_failing_withdrawal(self, engine, user_id, account_id, exc):
        """Import lazily to avoid import cycles; drive a withdrawal whose
        broadcast raises ``exc`` and return the RPC stub used."""
        from txwtf.core.wallet.withdrawal import create_withdrawal_request

        rpc = _RaisingRPC(exc)
        with patch(
            "txwtf.core.wallet.withdrawal.get_rpc_client",
            lambda config, endpoint=None: rpc,
        ):
            async with get_session(engine) as session:
                with self.assertRaises(type(exc)):
                    await create_withdrawal_request(
                        session,
                        user_id,
                        account_id,
                        "BTC",
                        "bc1qdestination",
                        Decimal("0.5"),
                        user_fee_rate=Decimal("0.0002"),
                    )
        return rpc

    async def _load_only_withdrawal(self, engine) -> ExternalWithdrawal:
        async with get_session(engine) as session:
            rows = (await session.exec(select(ExternalWithdrawal))).all()
            self.assertEqual(len(rows), 1)
            return rows[0]

    async def _balance(self, engine, account_id) -> Decimal:
        async with get_session(engine) as session:
            bank = Bank(session)
            return await bank.balance(account_id, "BTC")

    # --- the two proofs ----------------------------------------------------

    async def test_rpc_unavailable_is_held_not_refunded(self):
        """WalletRPCUnavailable (ambiguous transport failure): the user is NOT
        refunded and the withdrawal is held FAILED. Refunding here would risk a
        double-spend if the tx actually reached the chain."""
        engine = get_engine("sqlite+aiosqlite:///:memory:")
        await init_db(engine)
        try:
            user_id, account_id = await self._setup_wallet_env(engine)

            rpc = await self._run_failing_withdrawal(
                engine,
                user_id,
                account_id,
                WalletRPCUnavailable(ErrorCode.WalletRPCError, "connection timed out"),
            )
            self.assertTrue(rpc.send_called, "broadcast leg was never reached")

            withdrawal = await self._load_only_withdrawal(engine)
            self.assertEqual(withdrawal.status, WithdrawalStatus.FAILED)

            # NOT refunded: balance stays debited by total_deducted.
            balance = await self._balance(engine, account_id)
            expected = Decimal("1.5") - Decimal(str(withdrawal.total_deducted))
            self.assertEqual(balance, expected)
            self.assertLess(balance, Decimal("1.5"))
            # The row is explicitly marked as held-for-reconciliation, not
            # auto-refunded.
            self.assertIn("NOT auto-refunded", withdrawal.error_message or "")
        finally:
            await engine.dispose()

    async def test_node_rejected_is_refunded(self):
        """Plain WalletError (node rejected, tx never broadcast): the debit IS
        refunded and the balance is restored, withdrawal FAILED."""
        engine = get_engine("sqlite+aiosqlite:///:memory:")
        await init_db(engine)
        try:
            user_id, account_id = await self._setup_wallet_env(engine)

            rpc = await self._run_failing_withdrawal(
                engine,
                user_id,
                account_id,
                WalletError(ErrorCode.WalletRPCError, "node rejected: bad-txns"),
            )
            self.assertTrue(rpc.send_called, "broadcast leg was never reached")

            withdrawal = await self._load_only_withdrawal(engine)
            self.assertEqual(withdrawal.status, WithdrawalStatus.FAILED)

            # Refunded: full balance restored.
            balance = await self._balance(engine, account_id)
            self.assertEqual(balance, Decimal("1.5"))
            self.assertIn("rejected by node", withdrawal.error_message or "")
        finally:
            await engine.dispose()


# ===========================================================================
# FIN-3: Loan single-accept + Invite use_count cap
# ===========================================================================


class TestLoanAndInviteAtomicGuards(unittest.IsolatedAsyncioTestCase):
    """FIN-3a/3b: single-accept and single-use atomic guards."""

    async def _new_engine(self):
        engine = get_engine("sqlite+aiosqlite:///:memory:")
        await init_db(engine)
        return engine

    async def _setup_loan_env(self, engine):
        """Mirror tests/test_loan.py setup: two registered users in a group
        with bank_admin (which includes loan) permissions, funded accounts."""
        lender_fake = gen_user()
        borrower_fake = gen_user()

        async with get_session(engine) as session:
            lender = await register_user(
                session,
                lender_fake.username,
                lender_fake.password,
                lender_fake.password,
                lender_fake.name,
                lender_fake.email,
                add_user_to_default_group=False,
            )
            lender_user_id = lender.id  # first user => admin (id 1)

        async with get_session(engine) as session:
            borrower = await register_user(
                session,
                borrower_fake.username,
                borrower_fake.password,
                borrower_fake.password,
                borrower_fake.name,
                borrower_fake.email,
                add_user_to_default_group=False,
            )
            borrower_user_id = borrower.id

        async with get_session(engine, user_id=lender_user_id) as session:
            group = await create_group(session, "loan_test_users")
            await add_user_to_group(session, group.id, lender_user_id)
            await add_user_to_group(session, group.id, borrower_user_id)
            await add_group_permission(
                session, group.id, list(PermissionGroups.bank_admin)
            )

        async with get_session(engine) as session:
            bank = Bank(session)
            await bank.set_currency_description("USD", "US Dollar")
            bank_id = await bank.account("__bank__")
            await bank.allow_negative(bank_id, "USD", True, Decimal("10000000"))
            lender_acc_id = await bank.account(lender_fake.username)
            await bank.transfer(bank_id, lender_acc_id, Decimal("100000.00"), "USD")
            borrower_acc_id = await bank.account(borrower_fake.username)
            await bank.transfer(bank_id, borrower_acc_id, Decimal("5000.00"), "USD")

        return (
            lender_user_id,
            borrower_user_id,
            lender_acc_id,
            borrower_acc_id,
        )

    async def test_loan_offer_cannot_be_double_accepted(self):
        engine = await self._new_engine()
        (
            lender_user_id,
            borrower_user_id,
            lender_acc_id,
            borrower_acc_id,
        ) = await self._setup_loan_env(engine)

        # Lender creates an open, no-collateral offer.
        async with get_session(engine, user_id=lender_user_id) as session:
            loan_service = LoanService(Bank(session))
            offer = await loan_service.create_offer(
                currency_symbol="USD",
                principal_amount=Decimal("1000.00"),
                interest_rate=Decimal("0.10"),
                term_days=30,
                interest_type=InterestType.SIMPLE,
            )
            offer_id = offer.id

        # Borrower accepts once — legitimate, principal is funded.
        async with get_session(engine, user_id=borrower_user_id) as session:
            bank = Bank(session)
            loan_service = LoanService(bank)
            before = await bank.balance(borrower_acc_id, "USD")
            loan = await loan_service.accept_offer(offer_id)
            self.assertEqual(loan.status, LoanStatus.ACTIVE)
            after = await bank.balance(borrower_acc_id, "USD")
            self.assertEqual(after, before + Decimal("1000.00"))

        # ATTACKER PATH: accept the already-ACCEPTED offer again. The
        # conditional OPEN->ACCEPTED UPDATE (and the status precheck) must
        # reject it, funding no second loan.
        async with get_session(engine, user_id=borrower_user_id) as session:
            bank = Bank(session)
            loan_service = LoanService(bank)
            with self.assertRaises(LoanError):
                await loan_service.accept_offer(offer_id)

        # Exactly one loan exists and the borrower was funded exactly once.
        async with get_session(engine) as session:
            loans = (
                await session.exec(select(Loan).where(Loan.offer_id == offer_id))
            ).all()
            self.assertEqual(len(loans), 1)
            bank = Bank(session)
            final = await bank.balance(borrower_acc_id, "USD")
            self.assertEqual(final, Decimal("5000.00") + Decimal("1000.00"))

    async def test_invite_code_cannot_exceed_max_uses(self):
        engine = await self._new_engine()

        # A creator plus two users who will attempt to redeem the code.
        creator = gen_user()
        redeemer1 = gen_user()
        redeemer2 = gen_user()

        async with get_session(engine) as session:
            from txwtf.core import set_setting

            await set_setting(session, "registration", "invite_only", "false")
            await session.commit()

            creator_user = await register_user(
                session,
                creator.username,
                creator.password,
                creator.password,
                creator.name,
                creator.email,
                add_user_to_default_group=False,
            )
            u1 = await register_user(
                session,
                redeemer1.username,
                redeemer1.password,
                redeemer1.password,
                redeemer1.name,
                redeemer1.email,
                add_user_to_default_group=False,
            )
            u2 = await register_user(
                session,
                redeemer2.username,
                redeemer2.password,
                redeemer2.password,
                redeemer2.name,
                redeemer2.email,
                add_user_to_default_group=False,
            )

            invite = await create_invite_code(
                session, creator_user_id=creator_user.id, max_uses=1
            )
            code = invite.code
            invite_id = invite.id

            # First use consumes the single available slot.
            await use_invite_code(session, code, u1.id)

            # ATTACKER PATH: redeem the code past its cap. The atomic
            # ``use_count < max_uses`` UPDATE guard must reject it.
            with self.assertRaises(InviteError):
                await use_invite_code(session, code, u2.id)

        # use_count is exactly 1 (never exceeded max_uses) and only one use
        # record was written.
        async with get_session(engine) as session:
            from txwtf.core.invites import get_invite_code_by_id

            refreshed = await get_invite_code_by_id(session, invite_id)
            self.assertEqual(refreshed.use_count, 1)
            self.assertEqual(refreshed.max_uses, 1)
            uses = (
                await session.exec(
                    select(InviteCodeUse).where(
                        InviteCodeUse.invite_code_id == invite_id
                    )
                )
            ).all()
            self.assertEqual(len(uses), 1)


# ===========================================================================
# FIN-4: Billing contract hardening
# ===========================================================================


class TestBillingContractParams(unittest.IsolatedAsyncioTestCase):
    """FIN-4a: create_contract must ignore client-supplied favorable pricing
    params and derive params_json from the SKU config instead."""

    async def test_client_params_are_ignored_for_pricing(self):
        engine = get_engine("sqlite+aiosqlite:///:memory:")
        await init_db(engine)

        fake = gen_user()
        async with get_session(engine) as session:
            user = await register_user(
                session,
                fake.username,
                fake.password,
                fake.password,
                fake.name,
                fake.email,
                add_user_to_default_group=False,
            )
            user_id = user.id

            # SKU carries the server-authoritative metered-billing config.
            await upsert_sku(
                session,
                code="attach-quota",
                kind=SKUKind.QUOTA_USER_ATTACHMENT,
                name="Attachment quota",
                daily_scrip_cost=Decimal("0"),
                config={
                    "default_included_gb": "5",
                    "default_overage_per_gb": "0.25",
                },
            )
            await session.commit()

        async with get_session(engine) as session:
            # ATTACKER PATH: attempt to set a huge free allowance and zero
            # overage rate via the client-supplied params dict.
            contract = await create_contract(
                session,
                user_id=user_id,
                sku_code="attach-quota",
                params={
                    "included_gb": "100000",
                    "overage_per_gb": "0",
                    "daily_scrip_cost": "0",
                },
                charge_today=False,
            )
            await session.commit()

            stored = json.loads(contract.params_json)
            # Derived from the SKU config, NOT the attacker input.
            self.assertEqual(stored.get("included_gb"), "5")
            self.assertEqual(stored.get("overage_per_gb"), "0.25")
            self.assertNotEqual(stored.get("included_gb"), "100000")
            self.assertNotEqual(stored.get("overage_per_gb"), "0")

            # And re-loading from the DB confirms it was persisted, not just
            # returned.
            fresh = await session.get(QuotaContract, contract.id)
            fresh_params = json.loads(fresh.params_json)
            self.assertEqual(fresh_params.get("included_gb"), "5")
            self.assertEqual(fresh_params.get("overage_per_gb"), "0.25")

        await engine.dispose()


class TestBillingContractOwnership(unittest.IsolatedAsyncioTestCase):
    """FIN-4b: create_contract endpoint must reject an email_address_id the
    caller does not own (403) or that does not exist (404)."""

    async def asyncSetUp(self):
        self._app = create_app()

    async def asyncTearDown(self):
        if hasattr(self._app, "_engine") and self._app._engine is not None:
            await self._app._engine.dispose()

    async def _register_and_login(self, ac):
        fake = gen_user()
        async with get_session(self._app._engine) as session:
            user = await register_user(
                session,
                fake.username,
                fake.password,
                fake.password,
                fake.name,
                fake.email,
                add_user_to_default_group=True,
            )
        resp = await ac.post(
            "/user/login",
            json={"username": fake.username, "password": fake.password},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return user, resp.json()["token"]

    async def test_contract_rejects_foreign_and_missing_mailbox(self):
        async with LifespanManager(
            self._app, startup_timeout=30, shutdown_timeout=60
        ) as manager:
            async with AsyncClient(
                transport=ASGITransport(app=manager.app),
                base_url="http://localhost",
            ) as ac:
                attacker, attacker_token = await self._register_and_login(ac)
                victim, _victim_token = await self._register_and_login(ac)

                # Seed a quota SKU (server-side) and a mailbox owned by the
                # VICTIM.
                async with get_session(self._app._engine) as session:
                    await upsert_sku(
                        session,
                        code="mailbox-daily",
                        kind=SKUKind.QUOTA_MAILBOX,
                        name="Daily Mailbox Quota",
                        daily_scrip_cost=Decimal("5"),
                    )
                    victim_mailbox = EmailAddress(
                        email=f"victim-{victim.id}@test.tx.wtf",
                        domain="test.tx.wtf",
                        owner_user_id=victim.id,
                        owner_type="user",
                    )
                    session.add(victim_mailbox)
                    await session.commit()
                    await session.refresh(victim_mailbox)
                    victim_mailbox_id = victim_mailbox.id

                # ATTACKER PATH #1: bind a contract to the victim's mailbox.
                resp = await ac.post(
                    "/billing/contracts",
                    json={
                        "sku_code": "mailbox-daily",
                        "email_address_id": victim_mailbox_id,
                    },
                    headers={"Authorization": f"Bearer {attacker_token}"},
                )
                self.assertEqual(resp.status_code, 403, resp.text)

                # ATTACKER PATH #2: bind a contract to a nonexistent mailbox.
                resp = await ac.post(
                    "/billing/contracts",
                    json={
                        "sku_code": "mailbox-daily",
                        "email_address_id": 999999,
                    },
                    headers={"Authorization": f"Bearer {attacker_token}"},
                )
                self.assertEqual(resp.status_code, 404, resp.text)

                # LEGITIMATE PATH: a contract with no mailbox binding succeeds.
                resp = await ac.post(
                    "/billing/contracts",
                    json={"sku_code": "mailbox-daily"},
                    headers={"Authorization": f"Bearer {attacker_token}"},
                )
                self.assertEqual(resp.status_code, 201, resp.text)


if __name__ == "__main__":
    unittest.main()
